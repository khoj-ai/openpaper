"""CorpusQA — multi-paper library QA benchmark runner.

One command takes a cold local stack to a scored report: ingest each persona's
library through the real upload pipeline, ask every question through the real
project chat endpoint, grade deterministically where possible and with a
temperature-0 judge where not, and write a persona x question-type matrix.

    cd server
    uv run python -m evals.run_corpus_qa --smoke      # a handful of questions
    uv run python -m evals.run_corpus_qa              # every question, 3 repeats
    uv run python -m evals.run_corpus_qa --reset      # wipe the eval library first

Requires the local dev stack (jobs on :8001, server on :8000) to be running.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Any, Optional

import requests
from dotenv import load_dotenv

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from evals.corpus_qa.paths import ENV_PATH

load_dotenv(ENV_PATH)

from app.database.database import SessionLocal
from app.llm.base import ModelType
from app.llm.operations import operations
from app.llm.provider import LLMProvider
from evals.corpus_qa import grading, ingest, llm_util, report
from evals.corpus_qa.harness import (
    DEFAULT_BASE_URL,
    ApiError,
    ChatResult,
    OpenPaperClient,
    ensure_eval_user,
)
from evals.corpus_qa.paths import DATASET_PATH, MANIFEST_PATH, RESULTS_DIR
from evals.corpus_qa.schema import (
    DEFAULT_TIER,
    PERSONAS,
    QUESTION_TYPES,
    Dataset,
    Manifest,
    Question,
    resolve_gold,
)
from evals.efficiency import TOKEN_KEYS

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logging.getLogger("pypdf._reader").setLevel(logging.ERROR)
logger = logging.getLogger("corpus_qa")

# Smoke mode: one question of each type, from one persona. Enough to prove the
# whole path works end to end without paying for a full run.
SMOKE_PERSONA = "rag"

# Each question is asked this many times in fresh threads. The answer path is
# not deterministic, so one ask per question confounds a change with luck; the
# report's per-question SD across repeats shows how much.
DEFAULT_REPEATS = 3


def git_sha() -> str:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"], stderr=subprocess.DEVNULL, text=True
        ).strip()
    except Exception:  # noqa: BLE001
        return "unknown"


# What a row records of the server's `usage` event, as flat keys.
USAGE_FIELDS = TOKEN_KEYS + ["llm_calls", "answer_model", "answer_provider"]


def server_models(client: OpenPaperClient) -> dict[str, str]:
    """Which models this run is actually measuring.

    The API exposes the default provider; the concrete model names come from the
    same provider config the server uses, so a run records what it ran against
    rather than just "gemini". Multi-paper chat uses two: the fast model drives
    the evidence-gathering agent loop, the default model writes the answer.
    """
    try:
        provider_name = str(
            client._request("GET", "/api/message/models").json().get("default", "")
        )
        provider = LLMProvider(provider_name)
    except Exception:  # noqa: BLE001
        return {
            "provider": "unknown",
            "answer_model": "unknown",
            "evidence_model": "unknown",
        }
    return {
        "provider": provider_name,
        "answer_model": operations._get_model_for_type(ModelType.DEFAULT, provider),
        "evidence_model": operations._get_model_for_type(ModelType.FAST, provider),
    }


def select_questions(
    dataset: Dataset,
    corpus_size: int,
    personas: Optional[list[str]],
    types: Optional[list[str]],
    limit: Optional[int],
    smoke: bool,
) -> list[Question]:
    questions = [q for q in dataset.questions if q.valid_at(corpus_size)]
    if personas:
        questions = [q for q in questions if q.persona in personas]
    if types:
        questions = [q for q in questions if q.type in types]

    if smoke:
        smoke_persona = (personas or [SMOKE_PERSONA])[0]
        picked: list[Question] = []
        for qtype in QUESTION_TYPES:
            match = next(
                (
                    q
                    for q in questions
                    if q.persona == smoke_persona and q.type == qtype
                ),
                None,
            )
            if match:
                picked.append(match)
        questions = picked

    if limit is not None:
        questions = questions[:limit]
    return questions


def ask(
    client: OpenPaperClient,
    question: Question,
    repeat: int,
    project_id: str,
    paper_key_to_id: dict[str, str],
) -> list[ChatResult]:
    """Ask every turn of a question in one fresh thread, in order."""
    try:
        final, earlier = client.converse(
            project_id,
            f"CorpusQA {question.question_id} r{repeat}",
            question.asked_turns(),
            mentioned_paper_ids=[
                paper_key_to_id[k] for k in question.mentioned_paper_keys
            ],
        )
        return earlier + [final]
    except (ApiError, KeyError, requests.RequestException) as e:
        # Recorded as an errored answer, scored zero: a dropped connection is
        # a failure the user would have seen, not a hole in the run.
        logger.error(f"[{question.question_id} r{repeat}] chat failed: {e!r}")
        failed = ChatResult(
            answer="",
            citations=[],
            status_messages=[],
            trace=None,
            latency_seconds=0.0,
            conversation_id="",
            error=repr(e),
        )
        return [failed]


def _answer_record(result: ChatResult) -> dict[str, Any]:
    """What a row keeps of one answer."""
    return {
        "answer": result.answer,
        "citations": result.citations,
        "cited_paper_ids": result.cited_paper_ids,
        "tool_calls": result.tool_call_names(),
        "status_messages": result.status_messages,
        "conversation_id": result.conversation_id,
        "latency_seconds": round(result.latency_seconds, 2),
        "ttfa_seconds": (
            round(result.ttfa_seconds, 2) if result.ttfa_seconds is not None else None
        ),
        **{k: (result.usage or {}).get(k) for k in USAGE_FIELDS},
        "error": result.error,
    }


def _thread_totals(turns: list[dict[str, Any]]) -> dict[str, Any]:
    """A conversation's cost and time is the whole thread's, and its time to
    first answer text the mean over its turns: each turn makes the user
    wait."""
    totals: dict[str, Any] = {}
    for key in ["latency_seconds"] + TOKEN_KEYS + ["llm_calls"]:
        values = [t[key] for t in turns if t.get(key) is not None]
        totals[key] = round(sum(values), 2) if values else None
    waits = [t["ttfa_seconds"] for t in turns if t.get("ttfa_seconds") is not None]
    totals["ttfa_seconds"] = round(sum(waits) / len(waits), 2) if waits else None
    return totals


def _result_from(record: dict[str, Any]) -> ChatResult:
    return ChatResult(
        answer=record["answer"],
        citations=record["citations"],
        status_messages=record.get("status_messages", []),
        trace={"tool_calls": [{"name": n} for n in record.get("tool_calls", [])]},
        latency_seconds=record["latency_seconds"],
        conversation_id=record.get("conversation_id", ""),
        error=record.get("error"),
        ttfa_seconds=record.get("ttfa_seconds"),
        usage={k: record.get(k) for k in USAGE_FIELDS},
    )


def score(
    question: Question,
    repeat: int,
    results: list[ChatResult],
    manifest: Manifest,
    corpus_size: int,
    paper_id_to_key: dict[str, str],
    judge_model: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Grade one asked question into a report row, plus its raw judge exchanges.

    ``results`` holds every turn asked, in order. A conversation grades each
    of them; any other question grades its last, the earlier turns being
    context.
    """
    gold = resolve_gold(question, manifest, corpus_size)
    papers = manifest.active(corpus_size, question.persona)
    final = results[-1]
    judge_error: Optional[str] = None
    try:
        if question.type == "conversation":
            graded = grading.grade_conversation(
                question, gold, results, papers, paper_id_to_key, judge_model
            )
        else:
            graded = grading.grade(
                question, gold, final, papers, paper_id_to_key, judge_model
            )
    except llm_util.LlmCallFailed as e:
        # A judge that will not answer is a hole in the run, not a zero for the
        # system under test: the row records it as an error so the report says
        # so. The answer's own record stays as it was, so a regrade can still
        # score it.
        logger.error(f"[{question.question_id} r{repeat}] judge failed: {e}")
        judge_error = f"judge failed: {e}"
        graded = grading.Grade(score=0.0, detail={"judge_error": str(e)})

    row: dict[str, Any] = {
        "question_id": question.question_id,
        "repeat": repeat,
        "persona": question.persona,
        "type": question.type,
        "context_turns": question.context_turns,
        "mentioned_paper_keys": question.mentioned_paper_keys,
        "question": question.question,
        "gold": gold,
        **_answer_record(final),
    }
    if question.type == "conversation":
        turns = [
            {"question": q, **_answer_record(r)}
            for q, r in zip(question.asked_turns(), results)
        ]
        row.update(turns=turns, **_thread_totals(turns))
    else:
        row["context_answers"] = [r.answer for r in results[:-1]]
    if judge_error:
        row["error"] = row["error"] or judge_error
    row["judge_tokens"] = sum(
        r.get("prompt_tokens", 0) + r.get("output_tokens", 0)
        for r in graded.judge_records
    )
    row["grade"] = graded.to_dict()
    logger.info(
        f"[{question.question_id} r{repeat}] {question.type} "
        f"score={graded.score:.3f} ({row['latency_seconds']:.0f}s, "
        f"{len(results)} turn(s))"
    )
    return row, graded.judge_records


def run_question(
    client: OpenPaperClient,
    question: Question,
    repeat: int,
    project_id: str,
    manifest: Manifest,
    corpus_size: int,
    paper_key_to_id: dict[str, str],
    judge_model: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    results = ask(client, question, repeat, project_id, paper_key_to_id)
    return score(
        question,
        repeat,
        results,
        manifest,
        corpus_size,
        {v: k for k, v in paper_key_to_id.items()},
        judge_model,
    )


def asked_in(row: dict[str, Any]) -> list[str]:
    """The user turns a row's answers were given to."""
    if row.get("turns"):
        return [t["question"] for t in row["turns"]]
    return row.get("context_turns", []) + [row["question"]]


def regrade(
    source_dir: str,
    dataset: Dataset,
    manifest: Manifest,
    state: ingest.IngestState,
    judge_model: str,
    concurrency: int,
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    """Re-score a finished run's answers against the current gold and judge.

    Nothing is asked again, so a gold fix or a judge change is measured on the
    very answers it applies to. Citations map back to papers through the ingest
    state, so this needs the library the run was asked against.
    """
    with open(os.path.join(source_dir, "report.json")) as f:
        source = json.load(f)
    questions = {q.question_id: q for q in dataset.questions}
    corpus_size = source["run"]["corpus_size"]
    paper_id_to_key = state.paper_id_to_key()

    def one(row: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        results = [_result_from(t) for t in row.get("turns") or [row]]
        return score(
            questions[row["question_id"]],
            row.get("repeat", 1),
            results,
            manifest,
            corpus_size,
            paper_id_to_key,
            judge_model,
        )

    # An answer to a question that has since been reworded or replaced is not
    # an answer to the current one. A thread cut short keeps the turns it
    # reached, so only those are compared.
    def unchanged(row: dict[str, Any]) -> bool:
        question = questions.get(row["question_id"])
        if question is None:
            return False
        asked = asked_in(row)
        return question.asked_turns()[: len(asked)] == asked

    kept = [r for r in source["rows"] if unchanged(r)]
    skipped = sorted(
        {r["question_id"] for r in source["rows"]} - {r["question_id"] for r in kept}
    )
    if skipped:
        logger.warning(f"Not regrading questions changed since the run: {skipped}")
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        graded = list(pool.map(one, kept))
    run = {
        **source["run"],
        "run_id": str(uuid.uuid4())[:8],
        "started_at": datetime.now(timezone.utc).isoformat(),
        "regraded_from": source["run"]["run_id"],
        "git_sha": git_sha(),
        "dataset_version": dataset.version,
        "manifest_version": manifest.version,
        "judge_model": judge_model,
    }
    records = {f"{r['question_id']}-r{r['repeat']}": j for r, j in graded}
    return run, [r for r, _ in graded], records


def _write_judge_records(
    out_dir: str, name: str, records: list[dict[str, Any]]
) -> None:
    """Persist one answer's raw judge exchanges, never sinking a finished run."""
    judge_dir = os.path.join(out_dir, "judge")
    try:
        os.makedirs(judge_dir, exist_ok=True)
        with open(os.path.join(judge_dir, f"{name}.json"), "w") as f:
            json.dump(records, f, indent=2)
    except OSError as e:
        logger.warning(f"[{name}] could not persist judge records: {e}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run the CorpusQA multi-paper benchmark"
    )
    parser.add_argument(
        "--corpus-size",
        type=int,
        default=DEFAULT_TIER,
        help="Library scale tier per persona (only 30 has data so far)",
    )
    parser.add_argument(
        "--persona", action="append", choices=list(PERSONAS), help="Limit to persona(s)"
    )
    parser.add_argument(
        "--type", action="append", choices=list(QUESTION_TYPES), help="Limit to type(s)"
    )
    parser.add_argument("--limit", type=int, help="Cap the number of questions")
    parser.add_argument(
        "--smoke",
        action="store_true",
        help="One question per type from a single persona, asked once — minutes, cheap",
    )
    parser.add_argument("--judge-model", default=llm_util.JUDGE_MODEL)
    parser.add_argument(
        "--base-url", default=os.getenv("CORPUS_QA_BASE_URL", DEFAULT_BASE_URL)
    )
    parser.add_argument("--manifest", default=MANIFEST_PATH)
    parser.add_argument("--dataset", default=DATASET_PATH)
    parser.add_argument("--output", default=RESULTS_DIR)
    parser.add_argument(
        "--repeats",
        type=int,
        help="Times each question is asked, in fresh threads "
        f"(default {DEFAULT_REPEATS}, or 1 with --smoke)",
    )
    parser.add_argument(
        "--concurrency", type=int, default=4, help="Questions answered in parallel"
    )
    parser.add_argument(
        "--ingest-concurrency", type=int, default=4, help="Parallel PDF uploads"
    )
    parser.add_argument(
        "--skip-ingest", action="store_true", help="Assume papers are ingested"
    )
    parser.add_argument("--ingest-only", action="store_true", help="Ingest, then stop")
    parser.add_argument(
        "--regrade",
        metavar="RUN_DIR",
        help="Re-score a finished run's answers against the current gold; asks nothing",
    )
    parser.add_argument(
        "--reset",
        action="store_true",
        help="Delete the eval user's benchmark projects and papers before running",
    )
    args = parser.parse_args()

    manifest = Manifest.load(args.manifest)

    if args.regrade:
        run, rows, records = regrade(
            args.regrade,
            Dataset.load(args.dataset),
            manifest,
            ingest.IngestState.load(),
            args.judge_model,
            args.concurrency,
        )
        write_run(args.output, run, rows, records)
        return

    db = SessionLocal()
    try:
        eval_user = ensure_eval_user(db)
    finally:
        db.close()

    client = OpenPaperClient(token=eval_user.token, base_url=args.base_url)
    try:
        client.health()
    except Exception as e:  # noqa: BLE001
        logger.error(
            f"Cannot reach the server at {args.base_url} ({e}). "
            "Start the dev stack first: `cd jobs && uv run start`, `cd server && uv run start`."
        )
        sys.exit(1)

    state = ingest.IngestState.load()

    if args.reset:
        ingest.reset(client, state)
    ingest.prune(client, state, manifest)

    personas = args.persona or (
        [SMOKE_PERSONA] if args.smoke else sorted({p.persona for p in manifest.papers})
    )

    if not args.skip_ingest:
        for persona in personas:
            ingest.ensure_corpus(
                client,
                manifest,
                state,
                persona,
                args.corpus_size,
                concurrency=args.ingest_concurrency,
            )
    summary_counts = ingest.ingest_summary(state, manifest, args.corpus_size)
    logger.info(f"Ingest state: {summary_counts}")

    if args.ingest_only:
        return

    dataset = Dataset.load(args.dataset)
    questions = select_questions(
        dataset, args.corpus_size, personas, args.type, args.limit, args.smoke
    )
    if not questions:
        logger.error("No questions selected — check --persona/--type/--corpus-size")
        sys.exit(1)

    missing = [
        p.paper_key
        for persona in personas
        for p in manifest.active(args.corpus_size, persona)
        if p.paper_key not in state.papers
    ]
    if missing:
        logger.warning(
            f"{len(missing)} papers are not ingested; gold sets that reference "
            f"them cannot be satisfied: {missing[:8]}"
        )

    missing_projects = [
        p for p in personas if f"{p}:{args.corpus_size}" not in state.projects
    ]
    if missing_projects:
        logger.error(
            f"No tier-{args.corpus_size} project for {missing_projects}. "
            "Run without --skip-ingest first."
        )
        sys.exit(1)

    repeats = args.repeats or (1 if args.smoke else DEFAULT_REPEATS)
    started_at = datetime.now(timezone.utc)
    run = {
        "run_id": str(uuid.uuid4())[:8],
        "started_at": started_at.isoformat(),
        "corpus_size": args.corpus_size,
        "personas": personas,
        "question_count": len(questions),
        "repeats": repeats,
        "git_sha": git_sha(),
        "dataset_version": dataset.version,
        "manifest_version": manifest.version,
        "judge_model": args.judge_model,
        **server_models(client),
        "base_url": args.base_url,
        "smoke": args.smoke,
        "papers_not_ingested": missing,
    }

    logger.info(f"Running {len(questions)} questions × {repeats} repeat(s)")

    # Longest threads first: they set how long the run takes, and starting
    # them last leaves a tail of one thread running on an idle pool.
    jobs = sorted(
        (
            (question, repeat)
            for repeat in range(1, repeats + 1)
            for question in questions
        ),
        key=lambda job: -len(job[0].asked_turns()),
    )
    rows: list[dict[str, Any]] = []
    records: dict[str, list[dict[str, Any]]] = {}
    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        futures = {
            pool.submit(
                run_question,
                client,
                question,
                repeat,
                state.projects[f"{question.persona}:{args.corpus_size}"],
                manifest,
                args.corpus_size,
                state.papers,
                args.judge_model,
            ): (question, repeat)
            for question, repeat in jobs
        }
        for future in as_completed(futures):
            question, repeat = futures[future]
            try:
                row, judge_records = future.result()
            except (
                Exception
            ) as e:  # noqa: BLE001 - one bad question shouldn't sink the run
                logger.exception(f"[{question.question_id} r{repeat}] failed: {e}")
                continue
            rows.append(row)
            records[f"{question.question_id}-r{repeat}"] = judge_records

    run["finished_at"] = datetime.now(timezone.utc).isoformat()
    if rows and all(r.get("llm_calls") is None for r in rows):
        logger.warning(
            "The server reported no LLM usage for any answer, so the run has no "
            "token figures. It reports usage to admins only, from a version that "
            "supports include_usage."
        )
    write_run(args.output, run, rows, records)


def write_run(
    output: str,
    run: dict[str, Any],
    rows: list[dict[str, Any]],
    records: dict[str, list[dict[str, Any]]],
) -> None:
    # The run id is part of the directory name so two runs started in the same
    # second (or deliberately in parallel) cannot write over each other.
    started = datetime.fromisoformat(run["started_at"])
    out_dir = os.path.join(
        output,
        f"{started.strftime('%Y%m%dT%H%M%SZ')}-size{run['corpus_size']}-{run['run_id']}",
    )
    os.makedirs(os.path.join(out_dir, "judge"), exist_ok=True)
    for name, judge_records in records.items():
        if judge_records:
            _write_judge_records(out_dir, name, judge_records)
    rows.sort(key=lambda r: (r["persona"], r["type"], r["question_id"], r["repeat"]))
    summary = report.write(out_dir, run, rows)

    print()
    print(report.render_text(run, summary))
    print(f"\nFull results: {out_dir}")


if __name__ == "__main__":
    main()
