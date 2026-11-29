"""Curate the CorpusQA persona libraries into ``corpus_manifest.json``.

This is the one-time (per tier) curation step:

    search sources -> download + parse-validate PDFs -> classify each paper
    against its persona's cluster criteria -> write manifest

Cluster membership is decided here from full text, not from the search query
that surfaced the paper, so a "distractor" that genuinely discusses a cluster
topic is recorded as a cluster member rather than becoming a silent false
negative in exhaustive-search gold.

Re-runs are additive: papers already in the manifest keep their key and are not
re-downloaded or re-classified unless ``--force`` is passed.

    cd server
    uv run python -m evals.corpus_qa.build_corpus --tier 30
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import sys

from pydantic import BaseModel, Field

sys.path.insert(
    0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)

from evals.corpus_qa import llm_util, pdf_store, sources
from evals.corpus_qa.corpus_plan import (
    CORPUS_PLAN,
    cluster_target,
    distractor_target,
    persona_metadata,
)
from evals.corpus_qa.paths import MANIFEST_PATH
from evals.corpus_qa.schema import PERSONA_PREFIX, Manifest, Paper

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger(__name__)


# Text budget for the classification pass. Cluster membership is decided by
# what a paper is *about*, which is settled well before the reference list.
CLASSIFY_CHARS = 40000


class ClusterVerdict(BaseModel):
    cluster: str
    reasoning: str = Field(
        description="What the paper itself contributes, weighed against the criterion"
    )
    satisfies: bool
    evidence: str = Field(
        default="", description="Short verbatim quote supporting a positive verdict"
    )


class ClassifyResponse(BaseModel):
    verdicts: list[ClusterVerdict]
    in_field: bool = Field(
        description="Would the researcher described plausibly save this paper?"
    )


CLASSIFY_SYSTEM = """\
You classify research papers into subtopic clusters for a benchmark corpus.

You are given one paper's extracted text and a numbered list of cluster criteria.
For each criterion, decide whether THIS paper satisfies it.

Rules:
- Judge the paper's own substance, not its related-work section. A paper that
  merely cites or mentions a topic in passing does NOT satisfy that criterion.
- The criterion must describe something the paper does, studies, proposes, or
  systematically evaluates.
- When you answer satisfies=true, quote a short verbatim span (<= 200 chars)
  from the paper that shows it. If you cannot find such a span, answer false.
- A paper may satisfy zero, one, or several criteria.
- Return one verdict per criterion, using the exact cluster key given.
- Separately, set in_field: would the researcher described keep this paper in
  their working library? True for their own subtopics and for adjacent work
  in their field; false for papers from another discipline."""


def _normalize_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()


def _candidate_slug(candidate: sources.Candidate) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", candidate.external_id)
    return f"_cand-{candidate.source}-{safe}"


def gather_candidates(queries: list, per_query: int) -> list[sources.Candidate]:
    """Run a cluster's queries and interleave their hits for topical diversity."""
    per_query_hits: list[list[sources.Candidate]] = []
    for source_name, query, kwargs in queries:
        searcher = sources.SEARCHERS[source_name]
        try:
            hits = searcher(query, limit=per_query, **kwargs)
        except Exception as e:  # noqa: BLE001 - one dead query shouldn't stop curation
            logger.error(f"Search failed [{source_name}] '{query}': {e}")
            hits = []
        logger.info(f"  {source_name}: '{query}' -> {len(hits)} hits")
        per_query_hits.append(hits)

    interleaved: list[sources.Candidate] = []
    for i in range(max((len(h) for h in per_query_hits), default=0)):
        for hits in per_query_hits:
            if i < len(hits):
                interleaved.append(hits[i])
    return interleaved


def acquire(
    candidates: list[sources.Candidate],
    target: int,
    seen_titles: set[str],
    seen_ids: set[str],
    persona: str,
    intended_cluster: str,
) -> list[tuple[sources.Candidate, pdf_store.ParsedPdf, list[str]]]:
    """Download, validate and classify candidates until ``target`` fit.

    A candidate fits a cluster when its full text verifies into that cluster,
    and fits as a distractor (``intended_cluster == ""``) when it verifies into
    none while still being in the persona's field. Anything else is discarded
    rather than kept under another role: a paper searched for one subtopic
    that turns out to be about none is not the near miss the distractor
    queries were written to find.
    """
    accepted: list[tuple[sources.Candidate, pdf_store.ParsedPdf, list[str]]] = []
    for candidate in candidates:
        if len(accepted) >= target:
            break
        title_key = _normalize_title(candidate.title)
        id_key = f"{candidate.source}:{candidate.source_url}"
        if not title_key or title_key in seen_titles or id_key in seen_ids:
            continue
        seen_titles.add(title_key)
        seen_ids.add(id_key)

        slug = _candidate_slug(candidate)
        try:
            parsed = pdf_store.ensure_cached(slug, candidate.pdf_url)
        except pdf_store.PdfRejected as e:
            logger.info(f"  reject {candidate.title[:60]!r}: {e}")
            continue
        except Exception as e:  # noqa: BLE001
            logger.warning(f"  fetch failed {candidate.title[:60]!r}: {e}")
            continue

        clusters, in_field = classify(persona, candidate.title, parsed.text)
        if intended_cluster:
            fits = intended_cluster in clusters
        else:
            fits = in_field and not clusters
        if not fits:
            logger.info(
                f"  discard {candidate.title[:60]!r}: wanted "
                f"{intended_cluster or 'an in-field near miss'}, verified "
                f"{clusters or 'none'}{'' if in_field else ' (out of field)'}"
            )
            for path in (pdf_store.pdf_path(slug), pdf_store.text_path(slug)):
                os.remove(path)
            continue
        accepted.append((candidate, parsed, clusters))
        logger.info(
            f"  accept [{len(accepted)}/{target}] {candidate.title[:70]!r} "
            f"({parsed.n_pages}p, {parsed.n_chars} chars) {clusters or ''}"
        )
    return accepted


def classify(persona: str, title: str, text: str) -> tuple[list[str], bool]:
    """The persona's clusters a paper belongs to, from full text, and whether
    the paper is in the persona's field at all."""
    plan = CORPUS_PLAN[persona]
    clusters = plan["clusters"]
    criteria = "\n".join(
        f"- key: {key}\n  criterion: {c['criterion']}" for key, c in clusters.items()
    )
    prompt = (
        f"# Researcher\n{plan['description']}\n\n"
        f"# Cluster criteria\n{criteria}\n\n"
        f"# Paper title\n{title}\n\n"
        f"# Paper text (truncated)\n{text[:CLASSIFY_CHARS]}"
    )
    parsed, _ = llm_util.structured(prompt, ClassifyResponse, system=CLASSIFY_SYSTEM)
    member = sorted(
        v.cluster for v in parsed.verdicts if v.cluster in clusters and v.satisfies
    )
    return member, parsed.in_field


def reclassify_papers(persona: str, papers: list[Paper]) -> None:
    """Re-decide cluster membership for papers already in the manifest.

    Needed whenever a criterion or the classifying model changes: membership
    recorded under the old wording would otherwise drift out of step with it.
    """
    texts = [pdf_store.cached_text(p.paper_key) or "" for p in papers]
    verdicts = llm_util.map_concurrent(
        lambda pair: classify(persona, pair[0].title, pair[1]), list(zip(papers, texts))
    )
    for paper, (clusters, in_field) in zip(papers, verdicts):
        if not in_field:
            logger.warning(f"  [{persona}] {paper.paper_key} looks out of field")
        if clusters != paper.clusters:
            logger.info(
                f"  [{persona}] {paper.paper_key} reclassified "
                f"{paper.clusters or 'none'} -> {clusters or 'none'}"
            )
        paper.clusters = clusters
        paper.role = "cluster" if clusters else "distractor"


def build_persona(
    persona: str,
    tier: int,
    manifest_papers: list[Paper],
    per_query: int,
    seen_titles: set[str],
    seen_ids: set[str],
    reclassify: bool = False,
) -> list[Paper]:
    plan = CORPUS_PLAN[persona]
    prefix = PERSONA_PREFIX[persona]
    existing = [p for p in manifest_papers if p.persona == persona]
    if reclassify:
        reclassify_papers(persona, existing)
    # Continue past the highest key ever assigned, not the count: papers
    # dropped during curation must not free their key for reuse.
    next_index = 1 + max(
        (int(p.paper_key.rsplit("-", 1)[1]) for p in existing), default=0
    )

    def shortfall(cluster_key: str) -> int:
        have = sum(1 for p in existing if cluster_key in p.clusters)
        return max(0, cluster_target(persona, cluster_key, tier) - have)

    distractor_shortfall = max(
        0,
        distractor_target(persona, tier)
        - sum(1 for p in existing if p.role == "distractor"),
    )
    if not distractor_shortfall and not any(shortfall(k) for k in plan["clusters"]):
        logger.info(
            f"[{persona}] tier {tier} already complete ({len(existing)} papers)"
        )
        return existing

    acquired: list[tuple[sources.Candidate, pdf_store.ParsedPdf, list[str]]] = []

    for cluster_key, cluster in plan["clusters"].items():
        need = shortfall(cluster_key)
        if not need:
            continue
        logger.info(f"[{persona}/{cluster_key}] need {need}")
        candidates = gather_candidates(cluster["queries"], per_query)
        acquired += acquire(
            candidates, need, seen_titles, seen_ids, persona, cluster_key
        )

    if distractor_shortfall:
        logger.info(f"[{persona}/distractors] need {distractor_shortfall}")
        # Few hits per distractor query keeps the off-cluster papers spread
        # across subfields instead of clumping into an accidental cluster.
        candidates = gather_candidates(plan["distractors"]["queries"], 6)
        acquired += acquire(
            candidates, distractor_shortfall, seen_titles, seen_ids, persona, ""
        )

    new_papers: list[Paper] = []
    for cand, parsed, clusters in acquired:
        cand = sources.hydrate_authors(cand)
        license_name = cand.license
        if cand.source == "arxiv":
            license_name = sources.arxiv_license(cand.external_id)

        paper_key = f"{prefix}-{next_index:03d}"
        next_index += 1
        os.replace(
            pdf_store.pdf_path(_candidate_slug(cand)), pdf_store.pdf_path(paper_key)
        )
        os.replace(
            pdf_store.text_path(_candidate_slug(cand)), pdf_store.text_path(paper_key)
        )

        new_papers.append(
            Paper(
                paper_key=paper_key,
                persona=persona,
                tier=tier,
                role="cluster" if clusters else "distractor",
                clusters=clusters,
                title=cand.title,
                authors=cand.authors,
                year=cand.year,
                source=cand.source,
                source_url=cand.source_url,
                pdf_url=cand.pdf_url,
                license=license_name,
                doi=cand.doi,
                n_pages=parsed.n_pages,
                n_chars=parsed.n_chars,
                sha256=parsed.sha256,
            )
        )

    return existing + new_papers


def main() -> None:
    parser = argparse.ArgumentParser(description="Curate the CorpusQA paper libraries")
    parser.add_argument("--tier", type=int, default=30, help="Scale tier to fill")
    parser.add_argument(
        "--persona", action="append", help="Limit to persona(s); repeatable"
    )
    parser.add_argument(
        "--per-query", type=int, default=30, help="Search hits to consider per query"
    )
    parser.add_argument(
        "--reclassify",
        action="store_true",
        help="Re-decide cluster membership of papers already in the manifest",
    )
    parser.add_argument("--manifest", default=MANIFEST_PATH)
    args = parser.parse_args()

    if os.path.exists(args.manifest):
        manifest = Manifest.load(args.manifest)
    else:
        manifest = Manifest(version="1.0", personas=persona_metadata(), papers=[])
    manifest.personas = persona_metadata()

    personas = args.persona or list(CORPUS_PLAN)
    kept = [p for p in manifest.papers if p.persona not in personas]
    # Shared across personas: one PDF in two libraries would be one paper in
    # the eval user's account, so a title is taken once per run, not per persona.
    seen_titles = {_normalize_title(p.title) for p in manifest.papers}
    seen_ids = {f"{p.source}:{p.source_url}" for p in manifest.papers}
    for persona in personas:
        kept += build_persona(
            persona,
            args.tier,
            manifest.papers,
            args.per_query,
            seen_titles,
            seen_ids,
            args.reclassify,
        )

    manifest.papers = sorted(kept, key=lambda p: (p.persona, p.paper_key))
    manifest.save(args.manifest)

    logger.info(f"Wrote {args.manifest}: {len(manifest.papers)} papers")
    for persona in sorted({p.persona for p in manifest.papers}):
        papers = [p for p in manifest.papers if p.persona == persona]
        by_cluster: dict[str, int] = {}
        for p in papers:
            for c in p.clusters:
                by_cluster[c] = by_cluster.get(c, 0) + 1
        distractors = sum(1 for p in papers if p.role == "distractor")
        logger.info(
            f"  {persona}: {len(papers)} papers | clusters {by_cluster} | "
            f"distractors {distractors}"
        )


if __name__ == "__main__":
    main()
