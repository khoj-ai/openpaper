"""Idempotent, resumable ingestion of the persona libraries.

Every paper goes in as a PDF through ``POST /api/paper/upload/`` — the same
route the web client uses — so the corpus under test is parsed, chunked, and
indexed exactly the way a user's library is.

State lives in a small JSON file next to the PDF cache. It maps corpus paper
keys to the database paper ids they became, which is what lets a rerun skip
everything already ingested, and what lets grading translate a citation's
``paper_id`` back into a gold paper key.
"""

from __future__ import annotations

import json
import logging
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Any, Optional

import requests
from evals.corpus_qa import pdf_store
from evals.corpus_qa.harness import ApiError, OpenPaperClient, project_title
from evals.corpus_qa.paths import INGEST_STATE_PATH
from evals.corpus_qa.schema import Manifest, Paper

logger = logging.getLogger(__name__)


@dataclass
class IngestState:
    papers: dict[str, str] = field(default_factory=dict)  # paper_key -> paper_id
    projects: dict[str, str] = field(default_factory=dict)  # "persona:tier" -> id
    path: str = INGEST_STATE_PATH

    @staticmethod
    def load(path: str = INGEST_STATE_PATH) -> "IngestState":
        if os.path.exists(path):
            with open(path) as f:
                raw = json.load(f)
            return IngestState(
                papers=raw.get("papers", {}),
                projects=raw.get("projects", {}),
                path=path,
            )
        return IngestState(path=path)

    def save(self) -> None:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"papers": self.papers, "projects": self.projects}, f, indent=2)
        os.replace(tmp, self.path)

    def paper_id_to_key(self) -> dict[str, str]:
        return {paper_id: key for key, paper_id in self.papers.items()}


def _project_key(persona: str, corpus_size: int) -> str:
    return f"{persona}:{corpus_size}"


def ensure_project(
    client: OpenPaperClient,
    state: IngestState,
    manifest: Manifest,
    persona: str,
    corpus_size: int,
) -> str:
    key = _project_key(persona, corpus_size)
    if key in state.projects:
        return state.projects[key]

    meta = manifest.personas.get(persona, {})
    display = meta.get("display_name", persona)
    project_id = client.ensure_project(
        project_title(display, corpus_size),
        f"CorpusQA benchmark library — {display}, {corpus_size}-paper tier. "
        f"{meta.get('description', '')}",
    )
    state.projects[key] = project_id
    state.save()
    return project_id


def ensure_corpus(
    client: OpenPaperClient,
    manifest: Manifest,
    state: IngestState,
    persona: str,
    corpus_size: int,
    *,
    limit_keys: Optional[set[str]] = None,
    concurrency: int = 4,
) -> str:
    """Ensure the persona's tier-``corpus_size`` project holds its papers.

    Papers already ingested for a smaller tier are re-used as project
    associations, never re-uploaded. Uploads run concurrently because the jobs
    worker processes them in parallel anyway; going one at a time would make a
    cold start take half an hour.
    """
    project_id = ensure_project(client, state, manifest, persona, corpus_size)
    papers = manifest.active(corpus_size, persona)
    if limit_keys is not None:
        papers = [p for p in papers if p.paper_key in limit_keys]

    in_project = {str(p["id"]) for p in client.project_papers(project_id)}
    # An upload still in flight when a run was killed finishes into the
    # project without ever reaching the state file. Left there, it would be an
    # unlisted extra paper in the library under test.
    known = set(state.papers.values())
    for orphan in sorted(in_project - known):
        try:
            delete_paper(client, state, orphan)
            logger.info(f"[{persona}] deleted untracked paper {orphan}")
        except ApiError as e:
            logger.warning(f"[{persona}] could not delete untracked {orphan}: {e}")
    in_project &= known
    to_associate: list[str] = []
    pending: list[Paper] = []

    for paper in papers:
        paper_id = state.papers.get(paper.paper_key)
        if paper_id:
            if paper_id not in in_project:
                to_associate.append(paper_id)
        else:
            pending.append(paper)

    if pending:
        logger.info(
            f"[{persona}] ingesting {len(pending)} papers (concurrency={concurrency})"
        )
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            futures = {
                pool.submit(_upload, client, paper, project_id): paper
                for paper in pending
            }
            for done, future in enumerate(as_completed(futures), start=1):
                paper = futures[future]
                paper_id = future.result()
                if paper_id is None:
                    continue
                state.papers[paper.paper_key] = paper_id
                state.save()
                logger.info(
                    f"[{persona} {done}/{len(pending)}] {paper.paper_key} ready: "
                    f"{paper.title[:70]}"
                )

    if to_associate:
        logger.info(
            f"[{persona}] adding {len(to_associate)} already-ingested papers "
            f"to the tier-{corpus_size} project"
        )
        client.add_papers_to_project(project_id, to_associate)

    for paper in papers:
        paper_id = state.papers.get(paper.paper_key)
        if paper_id and pdf_store.ingested_text(paper.paper_key) is None:
            pdf_store.store_ingested(paper.paper_key, client.paper_text(paper_id))

    return project_id


def _upload(client: OpenPaperClient, paper: Paper, project_id: str) -> Optional[str]:
    try:
        parsed = pdf_store.ensure_cached(paper.paper_key, paper.pdf_url)
    except Exception as e:  # noqa: BLE001 - a dead source URL shouldn't stop the run
        logger.error(f"  {paper.paper_key}: could not fetch PDF ({e})")
        return None
    if paper.sha256 and parsed.sha256 != paper.sha256:
        logger.warning(
            f"  {paper.paper_key}: PDF content changed at source "
            f"(manifest sha256 {paper.sha256[:12]}, fetched {parsed.sha256[:12]})"
        )

    pdf_bytes = pdf_store.cached_pdf(paper.paper_key)
    assert pdf_bytes is not None
    try:
        job_id = client.upload_pdf(pdf_bytes, f"{paper.paper_key}.pdf", project_id)
        return client.wait_for_upload(job_id)
    except (ApiError, requests.RequestException) as e:
        logger.error(f"  {paper.paper_key}: upload failed ({e})")
        return None


def delete_paper(client: OpenPaperClient, state: IngestState, paper_id: str) -> None:
    """Delete a paper, first taking it out of the benchmark's projects.

    The server refuses to delete a paper that is still in a project.
    """
    for project_id in state.projects.values():
        try:
            client.remove_from_project(project_id, paper_id)
        except ApiError:
            pass  # not in this project
    client.delete_paper(paper_id)


def prune(client: OpenPaperClient, state: IngestState, manifest: Manifest) -> None:
    """Delete what the eval account holds that the manifest does not list.

    A paper dropped in curation is deleted, which also removes it from every
    project, so a library never keeps a paper its gold no longer accounts for.
    A project for a persona the manifest has no papers for is deleted too.
    """
    personas = {p.persona for p in manifest.papers}
    for key, project_id in sorted(state.projects.items()):
        if key.split(":")[0] in personas:
            continue
        try:
            client.delete_project(project_id)
            logger.info(f"Deleted project {key}: no such library in the manifest")
        except ApiError as e:
            logger.warning(f"Could not delete project {key}: {e}")
            continue
        del state.projects[key]
        state.save()

    known = {p.paper_key for p in manifest.papers}
    for paper_key in sorted(set(state.papers) - known):
        try:
            delete_paper(client, state, state.papers[paper_key])
            logger.info(f"Deleted {paper_key}: no longer in the manifest")
        except ApiError as e:
            logger.warning(f"Could not delete dropped paper {paper_key}: {e}")
            continue
        del state.papers[paper_key]
        state.save()


def reset(client: OpenPaperClient, state: IngestState) -> None:
    """Delete the benchmark's projects and papers so the next run starts clean."""
    for key, project_id in list(state.projects.items()):
        try:
            client.delete_project(project_id)
            logger.info(f"Deleted project {key} ({project_id})")
        except ApiError as e:
            logger.warning(f"Could not delete project {key}: {e}")

    for paper_key, paper_id in list(state.papers.items()):
        try:
            client.delete_paper(paper_id)
        except ApiError as e:
            logger.warning(f"Could not delete paper {paper_key}: {e}")

    state.papers.clear()
    state.projects.clear()
    state.save()
    logger.info("Ingest state cleared")


def ingest_summary(
    state: IngestState, manifest: Manifest, corpus_size: int
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for persona in sorted({p.persona for p in manifest.papers}):
        active = manifest.active(corpus_size, persona)
        out[persona] = {
            "expected": len(active),
            "ingested": sum(1 for p in active if p.paper_key in state.papers),
        }
    return out
