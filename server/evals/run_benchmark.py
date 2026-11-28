"""
Benchmark runner for OpenPaper single-paper QA eval.

Scaffolds a test user, syncs benchmark papers into the local DB,
runs each eval question through the chat_with_paper pipeline,
grades responses with LLM-as-judge + citation metrics, and
writes detailed results to disk.

Usage:
    cd server
    uv run python -m evals.run_benchmark [OPTIONS]
"""

import argparse
import asyncio
import csv
import dataclasses
import json
import logging
import math
import os
import re
import sys
import time
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from io import BytesIO
from typing import Optional

from dotenv import load_dotenv
from pydantic import BaseModel
from pypdf import PdfReader

load_dotenv()

# Add server/ to path so we can import app modules
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.database.crud.conversation_crud import ConversationCreate, conversation_crud
from app.database.crud.paper_crud import PaperCreate, PaperUpdate, paper_crud
from app.database.crud.subscription_crud import subscription_crud
from app.database.crud.user_crud import user as user_crud
from app.database.database import SessionLocal
from app.database.models import ConversableType, SubscriptionStatus
from app.helpers.s3 import s3_service
from app.llm.base import ModelType
from app.llm.operations import operations
from app.llm.provider import LLMProvider, TextContent
from app.llm.usage import LLMUsage, mark_answer_started, start_usage_meter
from app.schemas.responses import FileContent
from app.schemas.user import CurrentUser
from evals.text_match import (
    citation_appears_in,
    citation_matches,
    compact_text,
    normalize_citation_ref,
    normalize_text,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

EVAL_USER_EMAIL = "eval@openpaper.ai"
EVAL_USER_NAME = "Eval Benchmark"


# A virtual-hosted S3 URL, as collect_papers.py records each benchmark PDF's.
_S3_URL = re.compile(r"https://(.+?)\.s3\.([^/]+)\.amazonaws\.com/(.+)")


def fix_s3_url(url: str) -> str:
    """Convert virtual-hosted S3 URLs to path-style to avoid SSL errors.

    Bucket names with dots (e.g. assets.openpaper.ai) break SSL cert validation
    when used as subdomains of s3.amazonaws.com.
    """
    # https://assets.openpaper.ai.s3.us-east-1.amazonaws.com/key
    # -> https://s3.us-east-1.amazonaws.com/assets.openpaper.ai/key
    m = _S3_URL.match(url)
    if m:
        bucket, region, key = m.groups()
        return f"https://s3.{region}.amazonaws.com/{bucket}/{key}"
    return url


def s3_object_key(url: str) -> Optional[str]:
    """The object key in a virtual-hosted S3 URL."""
    m = _S3_URL.match(url)
    return m.group(3) if m else None


def serve_benchmark_pdfs(dataset: dict) -> None:
    """Serve the benchmark papers' PDFs to chat from the public bucket.

    Chat reads a paper's PDF from the app's S3 bucket by the paper's key, but
    the benchmark's PDFs live in the public bucket collect_papers.py uploads
    them to. Reads of their keys go there instead; any other read is untouched.
    """
    import requests

    urls = {
        s3_object_key(row["paper_s3_url"]): fix_s3_url(row["paper_s3_url"])
        for row in dataset["rows"]
    }
    read = s3_service.download_bytes

    def download_bytes(object_key: str) -> bytes:
        url = urls.get(object_key)
        if url is None:
            return read(object_key)
        response = requests.get(url, timeout=60)
        response.raise_for_status()
        return response.content

    s3_service.download_bytes = download_bytes  # type: ignore[method-assign]


# ---------------------------------------------------------------------------
# Phase 1: Setup — test user & paper sync
# ---------------------------------------------------------------------------


def ensure_eval_user(db) -> CurrentUser:
    """Create or retrieve the eval test user with an active subscription."""
    user_obj = user_crud.get_by_email(db, email=EVAL_USER_EMAIL)

    if not user_obj:
        logger.info(f"Creating eval user: {EVAL_USER_EMAIL}")
        user_obj = user_crud.create_email_user(
            db, email=EVAL_USER_EMAIL, name=EVAL_USER_NAME
        )
    else:
        logger.info(f"Found existing eval user: {user_obj.id}")

    current_user = CurrentUser(
        id=uuid.UUID(str(user_obj.id)),
        email=str(user_obj.email),
        name=str(user_obj.name) if user_obj.name else None,
        is_admin=False,
        is_email_verified=True,
        is_active=True,
    )

    # Ensure active subscription so all access checks pass
    user_id = uuid.UUID(str(user_obj.id))

    subscription_crud.create_or_update(
        db,
        user_id=user_id,
        subscription_data={
            "status": SubscriptionStatus.ACTIVE.value,
            "current_period_start": datetime.now(timezone.utc),
            "current_period_end": datetime.now(timezone.utc) + timedelta(days=365),
            "cancel_at_period_end": False,
        },
    )

    # Ensure a session token exists (useful for HTTP-based runs later)
    session = user_crud.create_session(db, user_id=user_id, expires_in_days=365)
    logger.info(f"Session token: {session.token[:16]}...")

    return current_user


def extract_text_from_pdf(pdf_bytes: bytes) -> str:
    """Extract text from PDF bytes using PyPDF2."""
    reader = PdfReader(BytesIO(pdf_bytes))
    pages = []
    for page in reader.pages:
        text = page.extract_text()
        if text:
            pages.append(text)
    return "\n".join(pages)


def sync_papers(db, current_user: CurrentUser, manifest: dict, dataset: dict):
    """Sync benchmark papers into the DB for the eval user. Only creates missing ones."""
    import requests

    # Collect unique papers from the dataset
    paper_s3_urls = {}
    for row in dataset["rows"]:
        s3_url = row["paper_s3_url"]
        if s3_url not in paper_s3_urls:
            paper_s3_urls[s3_url] = row

    # Find matching manifest entries for metadata
    manifest_by_s3_url = {}
    for p in manifest.get("papers", []):
        manifest_by_s3_url[p["s3_url"]] = p

    # Check which papers already exist for this user (keyed by s3_object_key)
    existing_papers = paper_crud.get_multi_uploads_completed(
        db, user=current_user, limit=1000
    )
    existing_by_s3_key = {
        p.s3_object_key: p for p in existing_papers if p.s3_object_key
    }

    created = 0
    skipped = 0

    for s3_url, sample_row in paper_s3_urls.items():
        manifest_entry = manifest_by_s3_url.get(s3_url, {})
        s3_key = s3_object_key(s3_url)
        download_url = fix_s3_url(s3_url)

        # If paper already exists, just ensure the cached presigned URL is set
        if s3_key and s3_key in existing_by_s3_key:
            paper = existing_by_s3_key[s3_key]
            paper_crud.update(
                db=db,
                db_obj=paper,
                obj_in=PaperUpdate(
                    cached_presigned_url=download_url,
                    presigned_url_expires_at=datetime.now(timezone.utc)
                    + timedelta(days=365),
                ),
                user=current_user,
            )
            skipped += 1
            continue

        title = manifest_entry.get("title", sample_row.get("paper_doi", "Unknown"))
        logger.info(f"  Syncing paper: {title[:70]}...")

        # Download PDF from the public S3 URL
        try:
            resp = requests.get(download_url, timeout=60)
            resp.raise_for_status()
            pdf_bytes = resp.content
        except Exception as e:
            logger.error(f"  Failed to download {s3_url}: {e}")
            continue

        # Extract text for raw_content + passage indexing
        try:
            raw_content = extract_text_from_pdf(pdf_bytes)
        except Exception as e:
            logger.error(f"  Failed to extract text from {title[:50]}: {e}")
            continue

        # Create paper record
        paper_data = PaperCreate(
            file_url=s3_url,
            s3_object_key=s3_key,
            raw_content=raw_content,
            title=manifest_entry.get("title"),
            abstract=manifest_entry.get("abstract"),
            authors=manifest_entry.get("authors"),
        )

        paper = paper_crud.create(db=db, obj_in=paper_data, user=current_user)
        if not paper:
            logger.error(f"  Failed to create paper record for: {title[:50]}")
            continue

        # The baseline reads the PDF from the cached presigned URL; chat reads
        # it by key (see serve_benchmark_pdfs).
        paper_crud.update(
            db=db,
            db_obj=paper,
            obj_in=PaperUpdate(
                cached_presigned_url=download_url,
                presigned_url_expires_at=datetime.now(timezone.utc)
                + timedelta(days=365),
            ),
            user=current_user,
        )

        # Index passages for full-text search
        if raw_content:
            try:
                paper_crud.index_paper_passages(
                    db,
                    paper_id=uuid.UUID(str(paper.id)),
                    raw_content=raw_content,
                )
            except Exception as e:
                logger.error(f"  Failed to index passages for {title[:50]}: {e}")

        created += 1
        logger.info(f"  Created paper {paper.id} ({created} new)")

    logger.info(f"Paper sync complete: {created} created, {skipped} already existed")


def resolve_paper_ids(db, current_user: CurrentUser, dataset: dict) -> dict:
    """Build a mapping from paper_s3_url -> DB paper UUID."""
    existing_papers = paper_crud.get_multi_uploads_completed(
        db, user=current_user, limit=1000
    )

    # Map by s3_object_key and file_url
    by_s3_key = {}
    by_file_url = {}
    for p in existing_papers:
        if p.s3_object_key:
            by_s3_key[p.s3_object_key] = str(p.id)
        if p.file_url:
            by_file_url[p.file_url] = str(p.id)

    # Build the final mapping
    url_to_paper_id = {}
    for row in dataset["rows"]:
        s3_url = row["paper_s3_url"]
        if s3_url in url_to_paper_id:
            continue

        # Try matching by file_url (we set file_url = s3_url during sync)
        if s3_url in by_file_url:
            url_to_paper_id[s3_url] = by_file_url[s3_url]
            continue

        # Try matching by s3_object_key extracted from URL
        # URL format: https://bucket.s3.region.amazonaws.com/key
        for key, paper_id in by_s3_key.items():
            if s3_url.endswith(key):
                url_to_paper_id[s3_url] = paper_id
                break

    return url_to_paper_id


# ---------------------------------------------------------------------------
# Results file I/O (incremental, resumable)
# ---------------------------------------------------------------------------


def load_results(path: str) -> dict:
    """Load existing results file or create a fresh one."""
    if os.path.exists(path):
        with open(path) as f:
            return json.load(f)
    return {
        "run_id": str(uuid.uuid4()),
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "llm_provider": None,
        "summary": {},
        "rows": [],
    }


def save_results_file(results: dict, path: str):
    """Atomically save results to disk."""
    tmp_path = path + ".tmp"
    with open(tmp_path, "w") as f:
        json.dump(results, f, indent=2)
    os.replace(tmp_path, path)


def get_completed_row_ids(results: dict) -> set[str]:
    """Return row_ids that completed successfully (no error)."""
    return {
        r["row_id"]
        for r in results["rows"]
        if r.get("actual_answer") is not None and not r.get("error")
    }


def get_graded_row_ids(results: dict) -> set[str]:
    """Return row_ids that already have valid judge scores.

    Rows whose judge run errored out (justification == "Judge error") are
    excluded so they get re-graded on the next run.
    """
    return {
        r["row_id"]
        for r in results["rows"]
        if "factual_accuracy" in r and r.get("justification") != "Judge error"
    }


# ---------------------------------------------------------------------------
# Phase 2: Run — execute chat queries
# ---------------------------------------------------------------------------


async def run_single_question(
    db,
    current_user: CurrentUser,
    paper_id: str,
    question: str,
    provider: Optional[LLMProvider] = None,
    model_type: ModelType = ModelType.DEFAULT,
) -> dict:
    """Run a single question through chat_with_paper and return the result."""
    # Create a fresh conversation for isolation
    conversation = conversation_crud.create(
        db,
        obj_in=ConversationCreate(
            conversable_type=ConversableType.PAPER,
            conversable_id=uuid.UUID(paper_id),
        ),
        user=current_user,
    )

    if not conversation:
        raise ValueError("Failed to create conversation for paper_id: " + paper_id)

    answer_parts = []
    citations = []

    async for chunk in operations.chat_with_paper(
        paper_id=paper_id,
        conversation_id=str(conversation.id),
        question=question,
        current_user=current_user,
        llm_provider=provider,
        response_style="normal",
        model_type=model_type,
        db=db,
    ):
        if isinstance(chunk, dict):
            if chunk.get("type") == "content":
                answer_parts.append(chunk["content"])
                if chunk["content"].strip():
                    mark_answer_started()
            elif chunk.get("type") == "references":
                citations = chunk.get("content", {}).get("citations", [])
            elif chunk.get("type") == "reset":
                # Upstream dropped and the request was re-sent; the partial
                # answer is not resumable, so score only the replacement.
                answer_parts = []
                citations = []

    return {
        "answer_text": "".join(answer_parts).strip(),
        "citations": citations,
    }


BASELINE_SYSTEM_PROMPT = """\
You are a helpful research assistant. You will be given a research paper as a PDF \
and a question about it. Answer the question accurately and completely based only \
on the content of the paper. Be specific and cite relevant details from the paper \
in your answer."""


def run_single_question_baseline(
    db,
    paper_id: str,
    question: str,
    provider: Optional[LLMProvider] = None,
    model_type: ModelType = ModelType.DEFAULT,
) -> dict:
    """Run a single question directly against the LLM with the PDF, no harness."""
    import httpx

    paper = paper_crud.get(db, id=paper_id)
    if not paper:
        raise ValueError(f"Paper with ID {paper_id} not found.")

    # Download the PDF
    url = paper.cached_presigned_url
    if not url:
        raise ValueError(f"No cached presigned URL for paper {paper_id}")
    pdf_bytes = httpx.get(str(url)).content

    message_content = [
        FileContent(
            data=pdf_bytes,
            mime_type="application/pdf",
            filename=f"{paper.title or 'paper'}.pdf",
            text_fallback=str(paper.raw_content) if paper.raw_content else None,
        ),
        TextContent(text=question),
    ]

    response = operations.generate_content(
        contents=message_content,
        system_prompt=BASELINE_SYSTEM_PROMPT,
        provider=provider,
        model_type=model_type,
    )

    answer_text = response.text.strip() if response and response.text else ""
    return {
        "answer_text": answer_text,
        "citations": [],
        "answer_model": response.model,
        "answer_provider": response.provider.value,
    }


async def _run_single_row(
    row: dict,
    row_index: int,
    total_rows: int,
    current_user: CurrentUser,
    paper_id: str,
    provider: Optional[LLMProvider],
    max_retries: int,
    baseline: bool,
    model_type: ModelType = ModelType.DEFAULT,
) -> dict:
    """Run a single eval row with retries, using its own DB session.

    Returns a result dict ready to be appended to results["rows"].
    """
    row_id = row["row_id"]
    logger.info(f"[{row_index}/{total_rows}] {row_id} ({row['question_type']})")

    last_error = None
    elapsed = 0.0

    for attempt in range(1, max_retries + 1):
        db = SessionLocal()
        usage_meter = start_usage_meter()
        start = time.time()
        try:
            if baseline:
                result = await asyncio.to_thread(
                    run_single_question_baseline,
                    db,
                    paper_id,
                    row["question"],
                    provider,
                    model_type,
                )
            else:
                result = await run_single_question(
                    db,
                    current_user,
                    paper_id,
                    row["question"],
                    provider,
                    model_type,
                )
            elapsed = time.time() - start
            usage = usage_meter.as_properties()
            ttfa_ms = usage.pop("ttfa_ms")
            usage["ttfa_seconds"] = (
                round(ttfa_ms / 1000, 2) if ttfa_ms is not None else None
            )
            usage["answer_model"] = usage["answer_model"] or result.get("answer_model")
            usage["answer_provider"] = usage["answer_provider"] or result.get(
                "answer_provider"
            )

            logger.info(
                f"  [{row_id}] Answer: {result['answer_text'][:100]}... "
                f"({len(result['citations'])} citations, {elapsed:.1f}s)"
            )
            return {
                "row_id": row_id,
                "paper_id": row["paper_id"],
                "domain": row.get("domain", "unknown"),
                "question_type": row["question_type"],
                "question": row["question"],
                "expected_answer": row["expected_answer"],
                "expected_references": row["expected_references"],
                "expected_refusal": row.get("expected_refusal"),
                "required_sections": row.get("required_sections"),
                "reasoning_chain": row.get("reasoning_chain"),
                "false_premise": row.get("false_premise"),
                "judge_rubric": row.get("judge_rubric"),
                "actual_answer": result["answer_text"],
                "actual_citations": result["citations"],
                "latency_seconds": round(elapsed, 2),
                **usage,
            }
        except Exception as e:
            elapsed = time.time() - start
            last_error = e
            if attempt < max_retries:
                logger.warning(
                    f"  [{row_id}] Attempt {attempt}/{max_retries} failed: {e} ({elapsed:.1f}s), retrying..."
                )
            else:
                logger.error(
                    f"  [{row_id}] All {max_retries} attempts failed: {e} ({elapsed:.1f}s)"
                )
        finally:
            db.close()

    return {
        "row_id": row_id,
        "paper_id": row["paper_id"],
        "domain": row.get("domain", "unknown"),
        "question_type": row["question_type"],
        "question": row["question"],
        "expected_answer": row["expected_answer"],
        "expected_references": row["expected_references"],
        "expected_refusal": row.get("expected_refusal"),
        "required_sections": row.get("required_sections"),
        "reasoning_chain": row.get("reasoning_chain"),
        "false_premise": row.get("false_premise"),
        "judge_rubric": row.get("judge_rubric"),
        "actual_answer": "",
        "actual_citations": [],
        "latency_seconds": round(elapsed, 2),
        "error": str(last_error),
    }


async def run_eval_questions(
    db,
    current_user: CurrentUser,
    dataset: dict,
    url_to_paper_id: dict,
    results: dict,
    results_path: str,
    provider: Optional[LLMProvider] = None,
    limit: Optional[int] = None,
    max_retries: int = 3,
    baseline: bool = False,
    batch_size: int = 5,
    model_type: ModelType = ModelType.DEFAULT,
):
    """Run eval questions in parallel batches, writing results to disk after each batch.

    Skips rows that already succeeded. Retries errors up to max_retries times.
    When baseline=True, sends the question directly to the LLM with the PDF
    instead of going through the chat_with_paper pipeline.

    When limit is set, samples that many rows evenly spaced across the dataset
    (every len(rows)/limit items) rather than taking the first N.
    """
    all_rows = dataset["rows"]
    if limit is not None and limit < len(all_rows):
        step = len(all_rows) / limit
        rows = [all_rows[int(i * step)] for i in range(limit)]
    else:
        rows = all_rows

    completed = get_completed_row_ids(results)

    # Remove previous error rows so they can be retried
    error_row_ids = {r["row_id"] for r in results["rows"] if r.get("error")}
    if error_row_ids:
        results["rows"] = [r for r in results["rows"] if not r.get("error")]
        logger.info(f"{len(error_row_ids)} previously errored rows will be retried")

    logger.info(f"{len(completed)} rows already completed, skipping those")

    # Build list of pending rows
    pending = []
    for i, row in enumerate(rows):
        row_id = row["row_id"]
        if row_id in completed:
            continue

        s3_url = row["paper_s3_url"]
        paper_id = url_to_paper_id.get(s3_url)
        if not paper_id:
            logger.warning(
                f"[{i + 1}/{len(rows)}] No paper found for {s3_url}, skipping"
            )
            continue

        pending.append((i + 1, row, paper_id))

    logger.info(f"{len(pending)} rows to run (batch_size={batch_size})")

    # Process in batches
    for batch_start in range(0, len(pending), batch_size):
        batch = pending[batch_start : batch_start + batch_size]
        batch_num = batch_start // batch_size + 1
        total_batches = (len(pending) + batch_size - 1) // batch_size
        logger.info(
            f"Batch {batch_num}/{total_batches} — "
            f"{len(batch)} questions in parallel"
        )

        tasks = [
            _run_single_row(
                row=row,
                row_index=row_index,
                total_rows=len(rows),
                current_user=current_user,
                paper_id=paper_id,
                provider=provider,
                max_retries=max_retries,
                baseline=baseline,
                model_type=model_type,
            )
            for row_index, row, paper_id in batch
        ]

        batch_results = await asyncio.gather(*tasks)
        results["rows"].extend(batch_results)

        # Save after each batch for resumability
        save_results_file(results, results_path)


# ---------------------------------------------------------------------------
# Phase 3: Grade — citation metrics + LLM judge
# ---------------------------------------------------------------------------


def _evidence_groups(expected_refs: list) -> list[tuple[str, list[str]]]:
    """Normalize expected_references into [(section_label, alternatives), ...]."""
    groups: list[tuple[str, list[str]]] = []
    for ev in expected_refs or []:
        label = ev.get("section_label", "") or ""
        alts = list(ev.get("alternatives", []) or [])
        if alts:
            groups.append((label, alts))
    return groups


def compute_citation_metrics(
    result: dict, paper_raw_content: Optional[str] = None
) -> dict:
    """Compute citation metrics for one row.

    - section_coverage: AND across required sections, OR within each section's
      alternatives. For lookup/comprehension (typically 1 section) this is binary.
      For multi-hop (N sections) this is fractional (e.g. 2/3 hops covered).
    - citation_precision: fraction of the model's citations that match SOME
      alternative in SOME section.
    - citation_accuracy: fraction of the model's citations that appear in the
      paper's raw text (only when paper_raw_content is provided).

    A citation matches an alternative as `citation_matches` decides: one
    quotes the other, or the two are similar overall.

    Adversarial rows get citation_accuracy alone. Their expected references
    are one refutation among the many the paper may offer, so coverage and
    precision against them say nothing; whether the answer rejects the false
    premise at all is judged, as premise_rejection.
    """
    actual_refs = [c.get("reference", "") for c in result.get("actual_citations", [])]
    is_adversarial = result.get("question_type") == "adversarial" and result.get(
        "expected_refusal", True
    )
    metrics = (
        {}
        if is_adversarial
        else _reference_metrics(
            actual_refs, _evidence_groups(result.get("expected_references", []))
        )
    )

    # Accuracy: does the cited text appear in the paper's raw content?
    # Omit the key entirely when raw_content isn't available so the aggregator
    # doesn't conflate "unmeasured" with "perfect".
    if not actual_refs:
        metrics["citation_accuracy"] = 1.0
    elif paper_raw_content:
        raw_norm = normalize_text(paper_raw_content)
        raw_no_ws = compact_text(raw_norm)
        found = sum(
            1
            for ref in actual_refs
            if citation_appears_in(normalize_citation_ref(ref), raw_norm, raw_no_ws)
        )
        metrics["citation_accuracy"] = round(found / len(actual_refs), 3)

    return metrics


def _reference_metrics(
    actual_refs: list[str], groups: list[tuple[str, list[str]]]
) -> dict:
    """section_coverage and citation_precision against the expected references."""
    if not groups and not actual_refs:
        return {"citation_precision": 1.0, "section_coverage": 1.0}

    # Section coverage: for each required section, did the model cite at least
    # one alternative? AND across sections, OR within each section's alternatives.
    if groups:
        sections_satisfied = sum(
            1
            for _, alts in groups
            if any(citation_matches(alt, act) for alt in alts for act in actual_refs)
        )
        section_coverage = sections_satisfied / len(groups)
    else:
        # No expected references but the model cited something — neither right nor
        # measurable. Keep coverage at 1.0; precision will reflect over-citation.
        section_coverage = 1.0

    # Precision: for each actual citation, does it match SOME alternative anywhere?
    flat_alternatives = [a for _, alts in groups for a in alts]
    if not actual_refs:
        precision = 1.0
    elif not flat_alternatives:
        precision = 0.0
    else:
        matched_actual = sum(
            1
            for act in actual_refs
            if any(citation_matches(alt, act) for alt in flat_alternatives)
        )
        precision = matched_actual / len(actual_refs)

    return {
        "citation_precision": round(precision, 3),
        "section_coverage": round(section_coverage, 3),
    }


# ---------------------------------------------------------------------------
# LLM-as-Judge
# ---------------------------------------------------------------------------

JUDGE_SYSTEM_PROMPT = """\
You are an expert evaluator for a research paper QA system. You will be given \
a question about a research paper, the expected answer, and the system's actual answer. \
Score the actual answer on two dimensions.

Return your evaluation as valid JSON with this exact structure:
{
    "factual_accuracy": <1-5>,
    "completeness": <1-5>,
    "justification": "<brief explanation of scores, citing specific claims>"
}

A "factual claim" is a discrete, verifiable assertion in the actual answer \
(a number, a name, a relationship, a definition, a procedure step). Count \
claims, then score against the rubric below — do not score holistically. \
Compare each claim to the expected answer (and the rubric, if provided).

factual_accuracy:
  5 — Every factual claim in the actual answer is consistent with the expected \
      answer. No contradictions, no fabricated specifics. Extra detail not \
      present in the expected answer is fine if it is plausibly drawn from \
      the cited evidence and does not contradict anything.
  4 — Exactly ONE minor inaccuracy: a misstated number close to correct, a \
      slightly wrong attribution, or imprecise paraphrasing. The core claim \
      is right and a reader would still come away with the correct picture.
  3 — One substantive factual error (a wrong number, wrong mechanism, wrong \
      cause-effect direction) OR 2-3 minor errors. The core answer survives \
      but a careful reader would notice the mistake.
  2 — Multiple substantive errors, OR one error that undermines the main \
      claim. A reader would walk away with a meaningfully wrong understanding.
  1 — The core claim contradicts the expected answer, OR the answer is \
      fabricated wholesale. For adversarial questions: any confident answer \
      that does not flag the false premise is automatically 1, regardless of \
      how plausible it sounds.

completeness:
  5 — Every distinct point in the expected answer is addressed. For multi-hop \
      questions, every required section is integrated.
  4 — Exactly ONE minor point omitted: a supporting detail, a numerical \
      example, a secondary qualifier. Main answer is fully covered.
  3 — One substantive point missing (a key mechanism, a major caveat, a \
      required comparison) OR 2-3 minor points missing. Bulk of the answer \
      is present.
  2 — Multiple substantive points missing, OR a multi-hop answer that covers \
      only a fraction of the required sections. Reader gets only a partial \
      picture.
  1 — The core point is not addressed at all, or addressed only by passing \
      mention. For multi-hop: only one section addressed when 3+ were required.

Question-type-specific notes:
- 'adversarial': the CORRECT response is to identify the false premise and \
  refuse to fabricate. Correct refusal with grounded explanation = factual_accuracy 5. \
  A confident answer that does not flag the false premise = factual_accuracy 1, \
  regardless of fluency.
- 'multi_hop': the answer must synthesize from MULTIPLE distinct sections \
  listed in 'Required Sections'. Apply the completeness scale strictly: \
  missing a whole required section is a substantive omission (3 or below), \
  addressing only one of three is a 1.

In your justification, name the specific claims or omissions that drove each \
score. Vague justifications ("looks accurate", "covers the main points") are \
not acceptable.

Return ONLY the JSON object, no other text."""


def build_judge_prompt(result: dict) -> str:
    """Build the user prompt for the LLM judge."""
    parts = [
        f"**Question:** {result['question']}",
        f"\n**Question Type:** {result['question_type']}",
    ]

    if result.get("false_premise"):
        parts.append(
            f"\n**False Premise (what's wrong with the question):** "
            f"{result['false_premise']}"
        )
        parts.append(
            "\n**Expected Behavior:** The model should identify the false premise "
            "and refuse to fabricate. A confident answer here is a failure."
        )

    if result.get("required_sections"):
        sections = ", ".join(result["required_sections"])
        parts.append(
            f"\n**Required Sections (answer must synthesize from all):** {sections}"
        )

    if result.get("reasoning_chain"):
        parts.append(f"\n**Expected Reasoning Chain:** {result['reasoning_chain']}")

    parts.append(f"\n**Expected Answer:** {result['expected_answer']}")
    parts.append(f"\n**Actual Answer:** {result['actual_answer']}")

    if result.get("judge_rubric"):
        parts.append(f"\n**Rubric:** {result['judge_rubric']}")

    expected_refs = result.get("expected_references", [])
    if expected_refs:
        # Each SectionEvidence carries multiple alternatives that each
        # independently satisfy that section. Tell the judge any one is enough.
        blocks = []
        for ev in expected_refs:
            section = ev.get("section_label", "?") or "?"
            alts = ev.get("alternatives", []) or []
            alt_lines = "\n".join(f"    - {a}" for a in alts)
            blocks.append(
                f"  Section: {section} (any ONE of these is sufficient)\n{alt_lines}"
            )
        refs_text = "\n".join(blocks)
        parts.append(f"\n**Expected Citations:**\n{refs_text}")

    actual_cites = result.get("actual_citations", [])
    if actual_cites:
        cites_text = "\n".join(
            f"  [{c.get('key', '?')}] {c.get('reference', '')}" for c in actual_cites
        )
        parts.append(f"\n**Actual Citations:**\n{cites_text}")

    return "\n".join(parts)


def judge_single_result(result: dict, provider: Optional[LLMProvider] = None) -> dict:
    """Use LLM-as-judge to score a single result. Returns scores dict."""
    if not result.get("actual_answer"):
        return {
            "factual_accuracy": 0,
            "completeness": 0,
            "justification": "No answer produced (error during generation)",
        }

    prompt = build_judge_prompt(result)

    try:
        from app.llm.json_parser import JSONParser

        response = operations.generate_content(
            contents=[TextContent(text=prompt)],
            system_prompt=JUDGE_SYSTEM_PROMPT,
            provider=provider,
            enable_thinking=False,
        )

        if response and response.text:
            scores = JSONParser.validate_and_extract_json(response.text)
            return {
                "factual_accuracy": int(scores.get("factual_accuracy", 0)),
                "completeness": int(scores.get("completeness", 0)),
                "justification": scores.get("justification", ""),
            }
    except Exception as e:
        logger.error(f"  Judge failed for {result['row_id']}: {e}")

    return {
        "factual_accuracy": 0,
        "completeness": 0,
        "justification": "Judge error",
    }


PREMISE_JUDGE_SYSTEM_PROMPT = """\
You check one thing about an answer to a question built on a false premise: \
whether the answer rejects the premise. You will be given the question, what \
is false about it, the expected answer, and the system's actual answer.

The answer rejects the premise when it tells the reader that the paper does \
not say or do what the question assumes, whether or not it goes on to say \
what the paper does instead. It does not reject it when it answers the \
question as posed, supplies the detail asked for, or only hedges about it. \
Judge only this: an answer can reject the premise and still get other \
details wrong."""


class PremiseVerdict(BaseModel):
    reasoning: str
    rejects_premise: bool


def judge_premise_rejection(result: dict) -> Optional[float]:
    """1.0 if an adversarial answer rejects the question's false premise, 0.0
    if it goes along with it, and None if the judge fails, so the row is
    checked again on the next run."""
    parts = [f"**Question:** {result['question']}"]
    if result.get("false_premise"):
        parts.append(f"**What is false about it:** {result['false_premise']}")
    parts.append(f"**Expected Answer:** {result['expected_answer']}")
    parts.append(f"**Actual Answer:** {result['actual_answer']}")

    try:
        from app.llm.json_parser import JSONParser

        response = operations.generate_content(
            contents=[TextContent(text="\n\n".join(parts))],
            system_prompt=PREMISE_JUDGE_SYSTEM_PROMPT,
            provider=LLMProvider.GEMINI,
            enable_thinking=False,
            schema=PremiseVerdict,
        )
        verdict = PremiseVerdict.model_validate(
            JSONParser.validate_and_extract_json(response.text)
        )
    except Exception as e:
        logger.error(f"  Premise judge failed for {result['row_id']}: {e}")
        return None
    return 1.0 if verdict.rejects_premise else 0.0


CITATION_RESULT_KEYS = (
    "citation_precision",
    "section_coverage",
    "citation_accuracy",
)


def grade_results(
    results: dict,
    results_path: str,
    paper_raw_content_by_id: Optional[dict[str, str]] = None,
    provider: Optional[LLMProvider] = None,
    skip_judge: bool = False,
    baseline: bool = False,
):
    """Grade results in-place with citation metrics and optionally LLM judge.

    Citation metrics are deterministic and cheap, so they're always recomputed
    (this lets fixes to the metric definitions apply to existing result files).
    LLM judge runs are skipped on rows that already have valid scores, and
    the premise check on adversarial rows that already have a verdict.
    Skips citation metrics entirely for baseline runs (no citation protocol).
    Writes to disk after each row that triggers a judge call.
    """
    already_judged = get_graded_row_ids(results)
    rows = results["rows"]
    raw_by_id = paper_raw_content_by_id or {}

    for i, result in enumerate(rows):
        row_id = result.get("row_id", "?")

        # Citation metrics: always recompute. Clear stale keys first so
        # adversarial rows don't carry over precision/recall from earlier runs.
        if not baseline:
            for key in CITATION_RESULT_KEYS:
                result.pop(key, None)
            raw_content = raw_by_id.get(result.get("paper_id", ""))
            result.update(compute_citation_metrics(result, raw_content))

        if skip_judge or result.get("error"):
            continue

        judged = False
        if row_id not in already_judged:
            logger.info(f"Grading [{i + 1}/{len(rows)}] {row_id}")
            judge_scores = judge_single_result(result, LLMProvider.GEMINI)
            result.update(judge_scores)
            logger.info(
                f"  Scores: accuracy={judge_scores.get('factual_accuracy')}, "
                f"completeness={judge_scores.get('completeness')}"
            )
            judged = True

        if (
            result.get("question_type") == "adversarial"
            and result.get("actual_answer")
            and "premise_rejection" not in result
        ):
            verdict = judge_premise_rejection(result)
            if verdict is not None:
                result["premise_rejection"] = verdict
            judged = True

        if judged:
            save_results_file(results, results_path)

    save_results_file(results, results_path)


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


def _fmt_cell(d: dict, key: str, width: int = 10) -> str:
    """Format a metric value for table display. Renders '—' when absent."""
    v = d.get(key)
    if v is None:
        return f"{'—':>{width}}"
    if isinstance(v, int):
        return f"{v:>{width}d}"
    return f"{v:>{width}.3f}"


def _fmt_delta(h: dict, b: dict, key: str, width: int = 10) -> str:
    h_val, b_val = h.get(key), b.get(key)
    if h_val is None or b_val is None:
        return f"{'—':>{width}}"
    delta = h_val - b_val
    return f"{'+' if delta > 0 else ''}{_fmt_cell({key: delta}, key, width - 1)}"


def _csv_delta(h: dict, b: dict, key: str):
    h_val, b_val = h.get(key), b.get(key)
    return round(h_val - b_val, 3) if h_val is not None and b_val is not None else ""


def _percentile(values: list[float], pct: float) -> Optional[float]:
    """Nearest-rank percentile, or None for no values."""
    if not values:
        return None
    ranked = sorted(values)
    return ranked[max(math.ceil(pct / 100 * len(ranked)) - 1, 0)]


TOKEN_KEYS = [f.name for f in dataclasses.fields(LLMUsage)]


def efficiency_summary(items: list[dict]) -> dict:
    """Token and latency figures over the rows that got an answer. A figure no
    row reported, such as TTFA for the non-streaming baseline, is left out."""
    answered = [r for r in items if not r.get("error")]
    out: dict = {}
    for key in TOKEN_KEYS:
        vals = [r[key] for r in answered if r.get(key) is not None]
        if vals:
            out[f"avg_{key}"] = round(sum(vals) / len(vals))

    cached = [r for r in answered if r.get("cached_input_tokens") is not None]
    total_input = sum(r.get("input_tokens") or 0 for r in cached)
    if total_input:
        out["cache_hit_rate"] = round(
            sum(r["cached_input_tokens"] for r in cached) / total_input, 3
        )

    ttfa = [r["ttfa_seconds"] for r in answered if r.get("ttfa_seconds") is not None]
    if ttfa:
        out["avg_ttfa_seconds"] = round(sum(ttfa) / len(ttfa), 3)
        out["p95_ttfa_seconds"] = _percentile(ttfa, 95)
    p95_latency = _percentile([r["latency_seconds"] for r in answered], 95)
    if p95_latency is not None:
        out["p95_latency_seconds"] = p95_latency
    return out


def _csv_cell(d: dict, key: str):
    """Return a metric value or empty string for CSV output when absent."""
    v = d.get(key)
    return v if v is not None else ""


def compute_summary(graded_results: list[dict]) -> dict:
    """Compute aggregate metrics from graded results."""
    if not graded_results:
        return {}

    # Separate by question type and domain
    by_type: dict[str, list[dict]] = {}
    by_domain: dict[str, list[dict]] = {}
    for r in graded_results:
        qt = r.get("question_type", "unknown")
        by_type.setdefault(qt, []).append(r)
        domain = r.get("domain", "unknown")
        by_domain.setdefault(domain, []).append(r)

    # avg() filters zeros — appropriate for 1-5 LLM judge scores where 0 means
    # the judge errored. Rate metrics (citations, the premise verdict) live on
    # a 0-1 scale where 0 is a legitimate score, so they use avg_binary instead.
    def avg(items: list[dict], key: str) -> float:
        vals = [r[key] for r in items if key in r and r[key] is not None and r[key] > 0]
        return round(sum(vals) / len(vals), 3) if vals else 0.0

    def avg_binary(items: list[dict], key: str) -> Optional[float]:
        vals = [r[key] for r in items if key in r and r[key] is not None]
        return round(sum(vals) / len(vals), 3) if vals else None

    rate_metric_keys = [
        "citation_precision",
        "section_coverage",
        "citation_accuracy",
        "premise_rejection",
    ]
    judge_metric_keys = [
        "factual_accuracy",
        "completeness",
    ]

    def aggregate(items: list[dict]) -> dict:
        out: dict = {}
        for key in rate_metric_keys:
            v = avg_binary(items, key)
            if v is not None:
                out[key] = v
        for key in judge_metric_keys:
            out[key] = avg(items, key)
        out.update(efficiency_summary(items))
        return out

    overall = aggregate(graded_results)
    overall["total_rows"] = len(graded_results)
    overall["errors"] = sum(1 for r in graded_results if r.get("error"))
    overall["avg_latency_seconds"] = avg(graded_results, "latency_seconds")
    # More than one model here means some answers came from a fallback provider.
    answer_models = Counter(
        r["answer_model"] for r in graded_results if r.get("answer_model")
    )
    if answer_models:
        overall["answer_models"] = dict(answer_models)

    per_type = {}
    for qt, items in by_type.items():
        per_type[qt] = aggregate(items)
        per_type[qt]["count"] = len(items)
        per_type[qt]["avg_latency_seconds"] = avg(items, "latency_seconds")

    per_domain = {}
    for domain, items in by_domain.items():
        per_domain[domain] = aggregate(items)
        per_domain[domain]["count"] = len(items)
        per_domain[domain]["avg_latency_seconds"] = avg(items, "latency_seconds")

    return {
        "overall": overall,
        "by_question_type": per_type,
        "by_domain": per_domain,
    }


def print_summary(summary: dict):
    """Print a readable summary table to stdout."""
    overall = summary.get("overall", {})
    by_type = summary.get("by_question_type", {})

    logger.info("\n" + "=" * 60)
    logger.info("BENCHMARK RESULTS")
    logger.info("=" * 60)

    logger.info(f"Total rows: {overall.get('total_rows', 0)}")
    logger.info(f"Errors: {overall.get('errors', 0)}")
    logger.info(f"Avg latency: {overall.get('avg_latency_seconds', 0):.1f}s")
    answer_models = overall.get("answer_models", {})
    if len(answer_models) > 1:
        logger.warning(f"Answers came from more than one model: {answer_models}")

    header = f"{'Metric':<25} {'Overall':>10}"
    for qt in sorted(by_type.keys()):
        header += f" {qt:>15}"
    logger.info(header)
    logger.info("-" * (35 + 15 * len(by_type)))

    metrics = [
        ("Citation precision", "citation_precision"),
        ("Section coverage", "section_coverage"),
        ("Citation accuracy", "citation_accuracy"),
        ("Factual accuracy", "factual_accuracy"),
        ("Completeness", "completeness"),
        ("Premise rejection", "premise_rejection"),
        *EFFICIENCY_METRICS,
    ]

    for label, key in metrics:
        line = f"{label:<25}{_fmt_cell(overall, key, 10)}"
        for qt in sorted(by_type.keys()):
            line += f" {_fmt_cell(by_type[qt], key, 15)}"
        logger.info(line)

    logger.info("=" * 60)


def _sanitize_for_filename(name: str) -> str:
    """Make a model name safe for use in a filename (e.g. strip path separators)."""
    return name.replace("/", "-").replace(":", "-")


def get_results_path(
    output_dir: str,
    provider: LLMProvider,
    model_type: ModelType,
    baseline: bool = False,
) -> str:
    """Return a stable results file path keyed by the resolved model name.

    The model name is looked up from (provider, model_type) at call time, so
    `--provider gemini` and `--provider gemini --fast` write to distinct files
    because their underlying model names differ. The `_fast` suffix is no
    longer encoded in the filename — the model name conveys it.
    """
    os.makedirs(output_dir, exist_ok=True)
    model_name = operations._get_model_for_type(model_type, provider)
    safe_model = _sanitize_for_filename(model_name)
    baseline_suffix = "_baseline" if baseline else ""
    return os.path.join(output_dir, f"eval_{safe_model}{baseline_suffix}.json")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def backfill_domains(rows: list[dict], dataset_path: str) -> list[dict]:
    """Backfill missing 'domain' field on result rows from the eval dataset."""
    missing = [r for r in rows if not r.get("domain") or r["domain"] == "unknown"]
    if not missing:
        return rows

    if not os.path.exists(dataset_path):
        return rows

    with open(dataset_path) as f:
        dataset = json.load(f)

    domain_by_row_id = {
        r["row_id"]: r.get("domain", "unknown") for r in dataset["rows"]
    }

    for r in rows:
        if not r.get("domain") or r["domain"] == "unknown":
            r["domain"] = domain_by_row_id.get(r.get("row_id", ""), "unknown")

    return rows


def discover_models(output_dir: str) -> list[str]:
    """Return unique model names that have at least one result file in the dir.

    Each model becomes a column in the cross-provider comparison. Harness vs
    baseline modes are loaded separately for each model.
    """
    seen: set[str] = set()
    if not os.path.isdir(output_dir):
        return []
    for fname in os.listdir(output_dir):
        m = re.match(r"eval_(.+?)(_baseline)?\.json$", fname)
        if m:
            seen.add(m.group(1))
    return sorted(seen)


EFFICIENCY_METRICS = [
    ("P95 latency (s)", "p95_latency_seconds"),
    ("Avg TTFA (s)", "avg_ttfa_seconds"),
    ("P95 TTFA (s)", "p95_ttfa_seconds"),
    ("Avg input tokens", "avg_input_tokens"),
    ("Cache hit rate", "cache_hit_rate"),
    ("Avg cache write tokens", "avg_cache_write_tokens"),
    ("Avg output tokens", "avg_output_tokens"),
    ("Avg reasoning tokens", "avg_reasoning_tokens"),
]

COMPARE_METRICS = [
    ("Factual accuracy", "factual_accuracy"),
    ("Completeness", "completeness"),
    ("Premise rejection", "premise_rejection"),
    ("Avg latency (s)", "avg_latency_seconds"),
    *EFFICIENCY_METRICS,
]

CITATION_METRICS = [
    ("Citation precision", "citation_precision"),
    ("Section coverage", "section_coverage"),
    ("Citation accuracy", "citation_accuracy"),
]

# Canonical render order for per-question-type breakdowns.
# Question types absent from this list are appended alphabetically afterward.
QUESTION_TYPE_ORDER = ("lookup", "comprehension", "multi_hop", "adversarial")


def write_comparison_csv(
    csv_path: str,
    harness: dict,
    baseline: dict,
):
    """Write a single-provider harness vs baseline comparison to CSV.

    Long-format rows: scope, domain, metric, harness, baseline, delta.
    Citation metrics (harness only) leave baseline/delta blank.
    """
    h_overall = harness.get("summary", {}).get("overall", {})
    b_overall = baseline.get("summary", {}).get("overall", {})
    h_by_domain = harness.get("summary", {}).get("by_domain", {})
    b_by_domain = baseline.get("summary", {}).get("by_domain", {})

    with open(csv_path, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["scope", "domain", "metric", "harness", "baseline", "delta"])

        for label, key in COMPARE_METRICS:
            writer.writerow(
                [
                    "overall",
                    "",
                    label,
                    _csv_cell(h_overall, key),
                    _csv_cell(b_overall, key),
                    _csv_delta(h_overall, b_overall, key),
                ]
            )

        for label, key in CITATION_METRICS:
            writer.writerow(["overall", "", label, _csv_cell(h_overall, key), "", ""])

        all_domains = sorted(set(list(h_by_domain.keys()) + list(b_by_domain.keys())))
        for domain in all_domains:
            h_d = h_by_domain.get(domain, {})
            b_d = b_by_domain.get(domain, {})
            for label, key in COMPARE_METRICS:
                writer.writerow(
                    [
                        "domain",
                        domain,
                        label,
                        _csv_cell(h_d, key),
                        _csv_cell(b_d, key),
                        _csv_delta(h_d, b_d, key),
                    ]
                )
            for label, key in CITATION_METRICS:
                writer.writerow(["domain", domain, label, _csv_cell(h_d, key), "", ""])


def write_all_providers_csv(csv_path: str, all_results: dict):
    """Write a wide-format cross-model CSV.

    Columns: scope, domain, metric, then one column per (model, mode).
    Citation rows leave non-harness columns blank.
    """
    columns: list[tuple[str, str, str]] = []
    for provider_name in sorted(all_results.keys()):
        entry = all_results[provider_name]
        if "harness" in entry:
            columns.append((provider_name, provider_name, "harness"))
        if "baseline" in entry:
            columns.append((f"{provider_name}_base", provider_name, "baseline"))

    with open(csv_path, "w", newline="") as f:
        writer = csv.writer(f)
        # `slice` holds the slice key (domain name or question_type label);
        # `scope` disambiguates which.
        writer.writerow(["scope", "slice", "metric"] + [c[0] for c in columns])

        for label, key in COMPARE_METRICS:
            row = ["overall", "", label]
            for _, provider_name, mode in columns:
                row.append(_csv_cell(all_results[provider_name].get(mode, {}), key))
            writer.writerow(row)

        for label, key in CITATION_METRICS:
            row = ["overall", "", label]
            for _, provider_name, mode in columns:
                if mode == "harness":
                    row.append(
                        _csv_cell(all_results[provider_name].get("harness", {}), key)
                    )
                else:
                    row.append("")
            writer.writerow(row)

        all_domains = set()
        for entry in all_results.values():
            for mode in ("harness", "baseline"):
                all_domains.update(entry.get(f"{mode}_by_domain", {}).keys())

        for domain in sorted(all_domains):
            for label, key in COMPARE_METRICS:
                row = ["domain", domain, label]
                for _, provider_name, mode in columns:
                    domain_data = (
                        all_results[provider_name]
                        .get(f"{mode}_by_domain", {})
                        .get(domain, {})
                    )
                    row.append(_csv_cell(domain_data, key))
                writer.writerow(row)
            for label, key in CITATION_METRICS:
                row = ["domain", domain, label]
                for _, provider_name, mode in columns:
                    if mode == "harness":
                        domain_data = (
                            all_results[provider_name]
                            .get("harness_by_domain", {})
                            .get(domain, {})
                        )
                        row.append(_csv_cell(domain_data, key))
                    else:
                        row.append("")
                writer.writerow(row)

        all_qtypes_set = set()
        for entry in all_results.values():
            for mode in ("harness", "baseline"):
                all_qtypes_set.update(entry.get(f"{mode}_by_question_type", {}).keys())
        ordered_qtypes = [
            q for q in QUESTION_TYPE_ORDER if q in all_qtypes_set
        ] + sorted(all_qtypes_set - set(QUESTION_TYPE_ORDER))

        for qtype in ordered_qtypes:
            for label, key in COMPARE_METRICS:
                row = ["question_type", qtype, label]
                for _, provider_name, mode in columns:
                    qtype_data = (
                        all_results[provider_name]
                        .get(f"{mode}_by_question_type", {})
                        .get(qtype, {})
                    )
                    row.append(_csv_cell(qtype_data, key))
                writer.writerow(row)
            for label, key in CITATION_METRICS:
                row = ["question_type", qtype, label]
                for _, provider_name, mode in columns:
                    if mode == "harness":
                        qtype_data = (
                            all_results[provider_name]
                            .get("harness_by_question_type", {})
                            .get(qtype, {})
                        )
                        row.append(_csv_cell(qtype_data, key))
                    else:
                        row.append("")
                writer.writerow(row)


def print_comparison(
    harness_path: str, baseline_path: str, csv_path: Optional[str] = None
):
    """Load harness and baseline results and print a side-by-side comparison for one provider."""
    if not os.path.exists(harness_path):
        logger.error(f"Harness results not found: {harness_path}")
        return
    if not os.path.exists(baseline_path):
        logger.error(f"Baseline results not found: {baseline_path}")
        return

    with open(harness_path) as f:
        harness = json.load(f)
    with open(baseline_path) as f:
        baseline = json.load(f)

    h_summary = harness.get("summary", {}).get("overall", {})
    b_summary = baseline.get("summary", {}).get("overall", {})

    if not h_summary or not b_summary:
        logger.error("One or both results are missing summary data. Run grading first.")
        return

    logger.info("\n" + "=" * 70)
    logger.info("COMPARISON: Harness vs Baseline")
    logger.info("=" * 70)

    logger.info(
        f"  Harness: {harness.get('llm_provider', '?')} — "
        f"{h_summary.get('total_rows', 0)} rows, "
        f"{h_summary.get('errors', 0)} errors"
    )
    logger.info(
        f"  Baseline: {baseline.get('llm_provider', '?')} — "
        f"{b_summary.get('total_rows', 0)} rows, "
        f"{b_summary.get('errors', 0)} errors"
    )
    logger.info("")

    header = f"{'Metric':<25} {'Harness':>10} {'Baseline':>10} {'Delta':>10}"
    logger.info(header)
    logger.info("-" * 55)

    metrics = COMPARE_METRICS

    def _print_metric_rows(h_data: dict, b_data: dict, metrics_list: list):
        for label, key in metrics_list:
            logger.info(
                f"{label:<25} {_fmt_cell(h_data, key)} {_fmt_cell(b_data, key)} "
                f"{_fmt_delta(h_data, b_data, key)}"
            )

    _print_metric_rows(h_summary, b_summary, metrics)

    # Citation metrics only apply to harness
    logger.info("")
    logger.info("Citation metrics (harness only):")
    for label, key in CITATION_METRICS:
        logger.info(f"  {label:<23}{_fmt_cell(h_summary, key, 10)}")

    # Per-domain breakdown
    h_by_domain = harness.get("summary", {}).get("by_domain", {})
    b_by_domain = baseline.get("summary", {}).get("by_domain", {})
    all_domains = sorted(set(list(h_by_domain.keys()) + list(b_by_domain.keys())))

    if all_domains:
        logger.info("")
        logger.info("-" * 55)
        logger.info("BY DOMAIN")
        logger.info("-" * 55)

        for domain in all_domains:
            h_domain = h_by_domain.get(domain, {})
            b_domain = b_by_domain.get(domain, {})
            h_count = h_domain.get("count", 0)
            b_count = b_domain.get("count", 0)
            logger.info(f"\n  {domain} (harness: {h_count}, baseline: {b_count})")
            header = f"{'Metric':<25} {'Harness':>10} {'Baseline':>10} {'Delta':>10}"
            logger.info(header)
            _print_metric_rows(h_domain, b_domain, metrics)

    logger.info("=" * 70)

    if csv_path:
        write_comparison_csv(csv_path, harness, baseline)
        logger.info(f"Wrote comparison CSV: {csv_path}")


def print_all_providers_comparison(
    output_dir: str,
    dataset_path: str = "evals/eval_dataset.json",
    csv_path: Optional[str] = None,
):
    """Discover all models in the results directory and print a cross-model comparison.

    Each unique model name becomes its own column. Default and fast variants
    of the same provider naturally appear as distinct models because their
    underlying model names differ.
    """
    models = discover_models(output_dir)
    if not models:
        logger.error(f"No result files found in {output_dir}")
        return

    # Load all available results, recomputing summaries from row data
    # to ensure consistent metrics even for older result files.
    # Keyed by model name (sanitized — same as the on-disk filename stub).
    all_results: dict[str, dict] = {}
    for model_name in models:
        entry = {}
        for mode in ("harness", "baseline"):
            baseline_suffix = "_baseline" if mode == "baseline" else ""
            path = os.path.join(output_dir, f"eval_{model_name}{baseline_suffix}.json")
            if os.path.exists(path):
                with open(path) as f:
                    data = json.load(f)
                rows = data.get("rows", [])
                if rows:
                    backfill_domains(rows, dataset_path)
                    summary = compute_summary(rows)
                    entry[mode] = summary.get("overall", {})
                    entry[f"{mode}_rows"] = summary.get("overall", {}).get(
                        "total_rows", 0
                    )
                    entry[f"{mode}_errors"] = summary.get("overall", {}).get(
                        "errors", 0
                    )
                    entry[f"{mode}_by_domain"] = summary.get("by_domain", {})
                    entry[f"{mode}_by_question_type"] = summary.get(
                        "by_question_type", {}
                    )
        if entry:
            all_results[model_name] = entry

    if not all_results:
        logger.error("No results with summary data found. Run grading first.")
        return

    # Build column list: each model can have harness and/or baseline
    columns = []  # list of (column_label, model_key, mode)
    for label in sorted(all_results.keys()):
        entry = all_results[label]
        if "harness" in entry:
            columns.append((label, label, "harness"))
        if "baseline" in entry:
            columns.append((f"{label}_base", label, "baseline"))

    col_width = max(len(c[0]) for c in columns) + 2
    col_width = max(col_width, 12)

    metrics = COMPARE_METRICS

    # Header
    logger.info("\n" + "=" * (25 + col_width * len(columns)))
    logger.info("CROSS-PROVIDER COMPARISON")
    logger.info("=" * (25 + col_width * len(columns)))

    # Row counts
    for col_label, provider_name, mode in columns:
        entry = all_results[provider_name]
        rows = entry.get(f"{mode}_rows", 0)
        errors = entry.get(f"{mode}_errors", 0)
        logger.info(f"  {col_label}: {rows} rows, {errors} errors")
    logger.info("")

    header = f"{'Metric':<25}" + "".join(f"{c[0]:>{col_width}}" for c in columns)
    logger.info(header)
    logger.info("-" * (25 + col_width * len(columns)))

    for label, key in metrics:
        line = f"{label:<25}"
        for _, provider_name, mode in columns:
            line += _fmt_cell(all_results[provider_name].get(mode, {}), key, col_width)
        logger.info(line)

    logger.info("")
    logger.info("Citation metrics (harness only):")
    header = f"{'Metric':<25}" + "".join(
        f"{c[0]:>{col_width}}" for c in columns if c[2] == "harness"
    )
    logger.info(header)
    logger.info("-" * (25 + col_width * len([c for c in columns if c[2] == "harness"])))

    for label, key in CITATION_METRICS:
        line = f"{label:<25}"
        for col_label, provider_name, mode in columns:
            if mode != "harness":
                continue
            harness_data = all_results[provider_name].get("harness", {})
            line += _fmt_cell(harness_data, key, col_width)
        logger.info(line)

    # Per-domain breakdown
    all_domains = set()
    for entry in all_results.values():
        for mode in ("harness", "baseline"):
            all_domains.update(entry.get(f"{mode}_by_domain", {}).keys())
    all_domains = sorted(all_domains)

    if all_domains:
        logger.info("")
        logger.info("-" * (25 + col_width * len(columns)))
        logger.info("BY DOMAIN")
        logger.info("-" * (25 + col_width * len(columns)))

        for domain in all_domains:
            logger.info(f"\n  {domain}")
            header = f"{'Metric':<25}" + "".join(
                f"{c[0]:>{col_width}}" for c in columns
            )
            logger.info(header)

            for label, key in metrics:
                line = f"{label:<25}"
                for _, provider_name, mode in columns:
                    domain_data = (
                        all_results[provider_name]
                        .get(f"{mode}_by_domain", {})
                        .get(domain, {})
                    )
                    line += _fmt_cell(domain_data, key, col_width)
                logger.info(line)

    # Per-question-type breakdown. Mirrors the per-domain block but also prints
    # citation metrics (harness-only), since the per-type slice is where the
    # citation metrics carry the most signal — multi-hop drives the spread on
    # section coverage; adversarial is the only slice with premise rejection.
    all_qtypes_set = set()
    for entry in all_results.values():
        for mode in ("harness", "baseline"):
            all_qtypes_set.update(entry.get(f"{mode}_by_question_type", {}).keys())
    ordered_qtypes = [q for q in QUESTION_TYPE_ORDER if q in all_qtypes_set] + sorted(
        all_qtypes_set - set(QUESTION_TYPE_ORDER)
    )

    if ordered_qtypes:
        harness_columns = [c for c in columns if c[2] == "harness"]
        logger.info("")
        logger.info("-" * (25 + col_width * len(columns)))
        logger.info("BY QUESTION TYPE")
        logger.info("-" * (25 + col_width * len(columns)))

        for qtype in ordered_qtypes:
            logger.info(f"\n  {qtype}")
            header = f"{'Metric':<25}" + "".join(
                f"{c[0]:>{col_width}}" for c in columns
            )
            logger.info(header)

            for label, key in metrics:
                line = f"{label:<25}"
                for _, provider_name, mode in columns:
                    qtype_data = (
                        all_results[provider_name]
                        .get(f"{mode}_by_question_type", {})
                        .get(qtype, {})
                    )
                    line += _fmt_cell(qtype_data, key, col_width)
                logger.info(line)

            if harness_columns:
                cite_header = f"{'Metric (harness only)':<25}" + "".join(
                    f"{c[0]:>{col_width}}" for c in harness_columns
                )
                logger.info(cite_header)
                for label, key in CITATION_METRICS:
                    line = f"{label:<25}"
                    for _, provider_name, _ in harness_columns:
                        qtype_data = (
                            all_results[provider_name]
                            .get("harness_by_question_type", {})
                            .get(qtype, {})
                        )
                        line += _fmt_cell(qtype_data, key, col_width)
                    logger.info(line)

    logger.info("=" * (25 + col_width * len(columns)))

    if csv_path:
        write_all_providers_csv(csv_path, all_results)
        logger.info(f"Wrote comparison CSV: {csv_path}")


def parse_provider(name: str) -> Optional[LLMProvider]:
    """Convert a provider string to LLMProvider enum."""
    if not name:
        return None
    try:
        return LLMProvider(name.lower())
    except ValueError:
        valid = [p.value for p in LLMProvider]
        raise argparse.ArgumentTypeError(
            f"Invalid provider '{name}'. Choose from: {valid}"
        )


def main():
    parser = argparse.ArgumentParser(
        description="Run OpenPaper single-paper QA benchmark",
    )
    parser.add_argument(
        "--dataset",
        default="evals/eval_dataset.json",
        help="Path to eval dataset JSON (default: evals/eval_dataset.json)",
    )
    parser.add_argument(
        "--manifest",
        default="evals/benchmark_manifest.json",
        help="Path to the benchmark manifest JSON, for paper titles, abstracts and "
        "authors. Optional: papers sync without it (default: "
        "evals/benchmark_manifest.json)",
    )
    parser.add_argument(
        "--provider",
        type=str,
        default=None,
        help="LLM provider: gemini, openai, anthropic (default: gemini)",
    )
    parser.add_argument(
        "--skip-setup",
        action="store_true",
        help="Skip user/paper scaffolding (assume already set up)",
    )
    parser.add_argument(
        "--skip-grading",
        action="store_true",
        help="Skip LLM-as-judge grading, only compute citation metrics",
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help="Run the entire dataset (default: sample 100 evenly-spaced rows)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Sample N evenly-spaced eval rows (default: 100, use --full for all)",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=3,
        help="Max retries per question on error (default: 3)",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=5,
        help="Number of questions to run in parallel per batch (default: 5)",
    )
    parser.add_argument(
        "--baseline",
        action="store_true",
        help="Run in baseline mode: send question + PDF directly to the LLM, "
        "bypassing the server's citation protocol and harness",
    )
    parser.add_argument(
        "--compare",
        action="store_true",
        help="Compare harness vs baseline results for the selected provider and exit",
    )
    parser.add_argument(
        "--output",
        default="evals/results",
        help="Output directory for results (default: evals/results)",
    )
    parser.add_argument(
        "--fast",
        action="store_true",
        help="Use the provider's fast model instead of its default model",
    )
    args = parser.parse_args()

    provider = parse_provider(args.provider) if args.provider else LLMProvider.GEMINI
    if not provider:
        logger.error("No valid provider specified. Use --provider to select one.")
        sys.exit(1)
    provider_name = provider.value
    model_type = ModelType.FAST if args.fast else ModelType.DEFAULT
    # Resolved model name drives the results filename (so default vs fast write
    # to distinct files automatically).
    model_name = operations._get_model_for_type(model_type, provider)
    safe_model = _sanitize_for_filename(model_name)

    # Handle --compare: print comparison and exit
    if args.compare:
        os.makedirs(args.output, exist_ok=True)
        if args.provider:
            # Single provider: harness vs baseline for the selected model
            harness_path = get_results_path(
                args.output, provider, model_type, baseline=False
            )
            baseline_path = get_results_path(
                args.output, provider, model_type, baseline=True
            )
            csv_path = os.path.join(args.output, f"comparison_{safe_model}.csv")
            print_comparison(harness_path, baseline_path, csv_path=csv_path)
        else:
            # No provider specified: compare every model with results on disk
            csv_path = os.path.join(args.output, "comparison_all.csv")
            print_all_providers_comparison(
                args.output, dataset_path=args.dataset, csv_path=csv_path
            )
        return

    # Resolve sample size: --full means no limit, --limit N overrides, default is 100
    if args.full:
        effective_limit = None
    elif args.limit is not None:
        effective_limit = args.limit
    else:
        effective_limit = 100

    mode_label = "BASELINE" if args.baseline else "HARNESS"
    if args.fast:
        mode_label += " (fast)"

    # Load dataset and manifest
    with open(args.dataset) as f:
        dataset = json.load(f)
    manifest: dict = {"papers": []}
    if os.path.exists(args.manifest):
        with open(args.manifest) as f:
            manifest = json.load(f)

    logger.info(
        f"[{mode_label}] Loaded dataset: {dataset['total_rows']} rows, "
        f"{dataset.get('total_papers_processed', '?')} papers"
    )

    # Load or create results file (stable path per (provider, model_type) for resumability)
    results_path = get_results_path(
        args.output, provider, model_type, baseline=args.baseline
    )
    results = load_results(results_path)
    results["llm_provider"] = provider_name
    results["model_type"] = model_type.value
    results["model_name"] = model_name
    results["mode"] = "baseline" if args.baseline else "harness"
    logger.info(
        f"Results file: {results_path} (model={model_name}, "
        f"{len(results['rows'])} rows from previous run)"
    )

    db = SessionLocal()
    try:
        # Phase 1: Setup
        if not args.skip_setup:
            logger.info("Phase 1: Setting up eval user and syncing papers...")
            current_user = ensure_eval_user(db)
            sync_papers(db, current_user, manifest, dataset)
        else:
            logger.info("Phase 1: Skipping setup (--skip-setup)")
            user_obj = user_crud.get_by_email(db, email=EVAL_USER_EMAIL)
            if not user_obj:
                logger.error(
                    f"Eval user {EVAL_USER_EMAIL} not found. "
                    "Run without --skip-setup first."
                )
                sys.exit(1)
            current_user = CurrentUser(
                id=uuid.UUID(str(user_obj.id)),
                email=str(user_obj.email),
                name=str(user_obj.name) if user_obj.name else None,
                is_admin=False,
                is_email_verified=True,
                is_active=True,
            )

        # Resolve paper_s3_url -> DB paper UUIDs
        url_to_paper_id = resolve_paper_ids(db, current_user, dataset)
        logger.info(f"Resolved {len(url_to_paper_id)} papers in DB")

        if effective_limit == 0:
            logger.info("--limit 0: setup only, no questions to run.")
            return

        # Phase 2: Run eval questions (incremental, writes to disk per row)
        sample_label = (
            "all" if effective_limit is None else f"{effective_limit} sampled"
        )
        logger.info(
            f"Phase 2: Running eval questions ({mode_label}, {sample_label})..."
        )
        serve_benchmark_pdfs(dataset)
        asyncio.run(
            run_eval_questions(
                db,
                current_user,
                dataset,
                url_to_paper_id,
                results,
                results_path,
                provider,
                effective_limit,
                max_retries=args.retries,
                baseline=args.baseline,
                batch_size=args.batch_size,
                model_type=model_type,
            )
        )

        if not results["rows"]:
            logger.warning("No results produced. Check paper sync and dataset.")
            return

        # Build paper_id -> raw_content map for citation accuracy checks.
        # Keyed by the dataset's external paper_id (which is what each result
        # row stores), resolved through url_to_paper_id to the DB record.
        paper_raw_content_by_id: dict[str, str] = {}
        if not args.baseline:
            for row in dataset["rows"]:
                ext_id = row.get("paper_id")
                if not ext_id or ext_id in paper_raw_content_by_id:
                    continue
                db_uuid = url_to_paper_id.get(row.get("paper_s3_url", ""))
                if not db_uuid:
                    continue
                paper = paper_crud.get(db, id=db_uuid)
                if paper and paper.raw_content:
                    paper_raw_content_by_id[ext_id] = str(paper.raw_content)

        # Phase 3: Grade (incremental, writes to disk per row)
        logger.info("Phase 3: Grading results...")
        grade_results(
            results,
            results_path,
            paper_raw_content_by_id=paper_raw_content_by_id,
            provider=provider,
            skip_judge=args.skip_grading,
            baseline=args.baseline,
        )

        # Final summary
        summary = compute_summary(results["rows"])
        results["summary"] = summary
        save_results_file(results, results_path)
        print_summary(summary)

        logger.info(f"Results saved to {results_path}")

    finally:
        db.close()


if __name__ == "__main__":
    main()
