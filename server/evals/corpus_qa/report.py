"""Aggregation and reporting for CorpusQA runs.

The headline artifact is the persona x question-type score matrix: one
comparable number per cell, reported for a stated corpus size. That matrix is
what architecture changes are compared on, so it is printed first and stored
first.
"""

from __future__ import annotations

import json
import math
import os
import random
from typing import Any, Optional

from evals.corpus_qa.schema import PERSONAS, QUESTION_TYPES
from evals.efficiency import answer_models, efficiency_summary

# Sub-metrics worth breaking out per question type in the written report.
TYPE_METRICS = {
    "exhaustive": ["set_precision", "set_recall", "set_f1", "abstention_correct"],
    "synthesis": ["rubric_coverage", "citation_recall"],
    "needle": ["fact_coverage", "source_recall"],
    "multi_hop": ["fact_coverage", "source_recall"],
    "scoped": ["set_f1", "fact_coverage", "source_recall", "scope_respected"],
    "visual": ["fact_coverage", "source_recall"],
    "conversation": ["turns_reached", "callback_score"],
}
SHARED_METRICS = ["citation_grounding"]

# The cost and speed table: column label, summary key, format.
COST_COLUMNS = [
    ("latency s", "avg_latency_seconds", "{:.1f}"),
    ("p95 s", "p95_latency_seconds", "{:.1f}"),
    ("TTFA s", "avg_ttfa_seconds", "{:.1f}"),
    ("p95 TTFA", "p95_ttfa_seconds", "{:.1f}"),
    ("input tok", "avg_input_tokens", "{:,}"),
    ("cache hit", "cache_hit_rate", "{:.3f}"),
    ("cache write", "avg_cache_write_tokens", "{:,}"),
    ("output tok", "avg_output_tokens", "{:,}"),
    ("reasoning", "avg_reasoning_tokens", "{:,}"),
    ("LLM calls", "avg_llm_calls", "{:.1f}"),
]

BOOTSTRAP_ITERATIONS = 2000
BOOTSTRAP_SEED = 20261127


def _mean(values: list[float]) -> Optional[float]:
    return round(sum(values) / len(values), 4) if values else None


def _collect(rows: list[dict[str, Any]], key: str) -> list[float]:
    out = []
    for row in rows:
        value = row.get("grade", {}).get("metrics", {}).get(key)
        if value is not None:
            out.append(float(value))
    return out


def bootstrap_ci(
    values: list[float], iterations: int = BOOTSTRAP_ITERATIONS
) -> Optional[tuple[float, float]]:
    """95% percentile bootstrap interval for the mean of ``values``.

    The unit resampled is the question: a cell's score generalises over the
    questions one could have asked, which is where most of its uncertainty is.
    """
    if len(values) < 2:
        return None
    rng = random.Random(BOOTSTRAP_SEED)
    n = len(values)
    means = sorted(
        sum(rng.choice(values) for _ in range(n)) / n for _ in range(iterations)
    )
    return (
        round(means[int(0.025 * iterations)], 4),
        round(means[int(0.975 * iterations) - 1], 4),
    )


def question_scores(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Each question's score averaged over its repeats."""
    by_question: dict[str, dict[str, Any]] = {}
    for row in rows:
        entry = by_question.setdefault(
            row["question_id"],
            {"persona": row["persona"], "type": row["type"], "scores": []},
        )
        entry["scores"].append(float(row["grade"]["score"]))
    for entry in by_question.values():
        entry["score"] = sum(entry["scores"]) / len(entry["scores"])
    return by_question


def question_values(rows: list[dict[str, Any]], key: str) -> dict[str, dict[str, Any]]:
    """Each question's mean of a row figure, such as its latency or input
    tokens, over the answered repeats that reported it."""
    by_question: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row.get("error") or row.get(key) is None:
            continue
        entry = by_question.setdefault(
            row["question_id"],
            {"persona": row["persona"], "type": row["type"], "values": []},
        )
        entry["values"].append(float(row[key]))
    for entry in by_question.values():
        entry["value"] = sum(entry["values"]) / len(entry["values"])
    return by_question


def _summary(scores: list[float]) -> dict[str, Any]:
    return {
        "score": _mean(scores),
        "count": len(scores),
        "ci95": bootstrap_ci(scores),
    }


def repeat_sd(per_question: dict[str, dict[str, Any]]) -> Optional[float]:
    """Mean within-question standard deviation across repeats.

    This is the run-to-run noise of the system and judge on a fixed question:
    the floor under which two runs cannot be told apart question by question.
    """
    sds = []
    for entry in per_question.values():
        scores = entry["scores"]
        if len(scores) > 1:
            mu = sum(scores) / len(scores)
            sds.append(
                math.sqrt(sum((x - mu) ** 2 for x in scores) / (len(scores) - 1))
            )
    return _mean(sds)


def thread_depth(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Conversation turns by position: score, and the input tokens a turn sent.

    How score holds up turn by turn, against how much context each turn
    carries, is what a long thread tests.
    """
    by_turn: dict[int, dict[str, list[float]]] = {}
    for row in rows:
        if row["type"] != "conversation":
            continue
        grades = row["grade"].get("detail", {}).get("turns", [])
        answers = row.get("turns", [])
        for index, graded in enumerate(grades):
            cell = by_turn.setdefault(index + 1, {"scores": [], "tokens": []})
            cell["scores"].append(float(graded["score"]))
            if index < len(answers) and answers[index].get("input_tokens") is not None:
                cell["tokens"].append(float(answers[index]["input_tokens"]))
    return [
        {
            "turn": turn,
            "count": len(cell["scores"]),
            "score": _mean(cell["scores"]),
            "input_tokens": _mean(cell["tokens"]),
        }
        for turn, cell in sorted(by_turn.items())
    ]


def _depth_lines(depth: list[dict[str, Any]]) -> list[str]:
    lines = [f"{'turn':>6}{'answers':>10}{'score':>10}{'input tokens':>15}"]
    for d in depth:
        tokens = "—" if d["input_tokens"] is None else f"{d['input_tokens']:,.0f}"
        lines.append(
            f"{d['turn']:>6}{d['count']:>10}{_cell(d['score']):>10}{tokens:>15}"
        )
    return lines


def aggregate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Build the score matrix plus per-slice metric breakdowns."""
    per_question = question_scores(rows)
    personas = [p for p in PERSONAS if any(r["persona"] == p for r in rows)]
    types = [t for t in QUESTION_TYPES if any(r["type"] == t for r in rows)]

    def scores_where(**match: str) -> list[float]:
        return [
            q["score"]
            for q in per_question.values()
            if all(q[k] == v for k, v in match.items())
        ]

    matrix: dict[str, dict[str, Any]] = {}
    for persona in personas:
        matrix[persona] = {
            qtype: _summary(scores_where(persona=persona, type=qtype))
            for qtype in types
        }
        matrix[persona]["all"] = _summary(scores_where(persona=persona))

    by_type: dict[str, Any] = {}
    for qtype in types:
        cell = [r for r in rows if r["type"] == qtype]
        metrics = {}
        for key in TYPE_METRICS.get(qtype, []) + SHARED_METRICS:
            value = _mean(_collect(cell, key))
            if value is not None:
                metrics[key] = value
        by_type[qtype] = {
            **_summary(scores_where(type=qtype)),
            "metrics": metrics,
            "avg_latency_seconds": _mean([r["latency_seconds"] for r in cell]),
            **efficiency_summary(cell),
        }

    errors = [r for r in rows if r.get("error")]
    return {
        "matrix": matrix,
        "by_type": by_type,
        "overall": {
            **_summary([q["score"] for q in per_question.values()]),
            "rows": len(rows),
            "repeats": max(
                (len(q["scores"]) for q in per_question.values()), default=0
            ),
            "repeat_sd": repeat_sd(per_question),
            "errors": len(errors),
            "avg_latency_seconds": _mean([r["latency_seconds"] for r in rows]),
            **efficiency_summary(rows),
            "answer_models": answer_models(rows),
            "total_judge_tokens": sum(r.get("judge_tokens", 0) for r in rows),
        },
        "thread_depth": thread_depth(rows),
        "questions": dict(sorted(per_question.items())),
    }


def _cell(value: Optional[float]) -> str:
    return "  —  " if value is None else f"{value:.3f}"


def _num(value: Optional[float]) -> str:
    """Format a number that may be absent when a run produced no rows."""
    return "n/a" if value is None else f"{value:.1f}"


def _with_ci(cell: dict[str, Any]) -> str:
    """``0.812±0.061 (6)``: score, half-width of its 95% interval, questions."""
    score, ci = cell.get("score"), cell.get("ci95")
    if score is None:
        return "—"
    spread = f"±{(ci[1] - ci[0]) / 2:.3f}" if ci else ""
    return f"{score:.3f}{spread} ({cell.get('count', 0)})"


def _cost_cells(data: dict[str, Any]) -> list[str]:
    cells = []
    for _, key, fmt in COST_COLUMNS:
        value = data.get(key)
        cells.append("—" if value is None else fmt.format(value))
    return cells


def _cost_rows(summary: dict[str, Any]) -> list[tuple[str, list[str]]]:
    """The cost and speed table, per answer: one row per type, then all."""
    rows = [(t, _cost_cells(d)) for t, d in summary["by_type"].items()]
    return rows + [("all", _cost_cells(summary["overall"]))]


def _models_warning(summary: dict[str, Any]) -> Optional[str]:
    models = summary["overall"].get("answer_models", {})
    if len(models) > 1:
        return f"WARNING: answers came from more than one model: {models}"
    return None


def _header_lines(run: dict[str, Any]) -> list[tuple[str, str]]:
    return [
        ("run id", run["run_id"]),
        ("started", run["started_at"]),
        ("git sha", run["git_sha"]),
        (
            "dataset",
            f"v{run['dataset_version']} / manifest v{run['manifest_version']}",
        ),
        ("repeats", str(run.get("repeats", 1))),
        ("judge model", run["judge_model"]),
        ("answer model", run["answer_model"]),
        ("evidence model", run.get("evidence_model", "unknown")),
    ]


def render_text(run: dict[str, Any], summary: dict[str, Any]) -> str:
    matrix = summary["matrix"]
    types = [t for t in QUESTION_TYPES if any(t in row for row in matrix.values())]
    personas = list(matrix)

    lines: list[str] = []
    lines.append("=" * 100)
    lines.append(f"CorpusQA — corpus size {run['corpus_size']}")
    lines.append("=" * 100)
    for label, value in _header_lines(run):
        lines.append(f"{label:<15}: {value}")
    lines.append("")

    width = max([len(p) for p in personas] + [8]) + 2
    col = 20
    header = "persona".ljust(width) + "".join(f"{t:>{col}}" for t in types + ["all"])
    lines.append("PERSONA × QUESTION TYPE (score ±95% CI half-width, questions)")
    lines.append(header)
    lines.append("-" * len(header))
    for persona in personas:
        lines.append(
            persona.ljust(width)
            + "".join(
                f"{_with_ci(matrix[persona].get(t, {})):>{col}}"
                for t in types + ["all"]
            )
        )
    lines.append("-" * len(header))
    lines.append(
        "by type".ljust(width)
        + "".join(f"{_with_ci(summary['by_type'][t]):>{col}}" for t in types)
        + f"{_with_ci(summary['overall']):>{col}}"
    )
    lines.append("")

    overall = summary["overall"]
    lines.append(
        f"repeat noise: mean per-question SD {_cell(overall['repeat_sd'])} "
        f"over {overall['repeats']} repeat(s)"
    )
    lines.append("")
    lines.append("SUB-METRICS BY QUESTION TYPE")
    for qtype, data in summary["by_type"].items():
        lines.append(
            f"  {qtype} — score {_cell(data['score'])} over {data['count']} questions, "
            f"avg {_num(data['avg_latency_seconds'])}s"
        )
        for key, value in data["metrics"].items():
            lines.append(f"      {key:<26}{value:.3f}")
    if summary["thread_depth"]:
        lines.append("")
        lines.append("CONVERSATIONS BY TURN")
        lines += ["  " + line for line in _depth_lines(summary["thread_depth"])]
    lines.append("")
    lines.append(
        "COST AND SPEED BY QUESTION TYPE (mean per answer; a conversation is its "
        "whole thread)"
    )
    col = 12
    header = "type".ljust(width) + "".join(f"{c[0]:>{col}}" for c in COST_COLUMNS)
    lines.append(header)
    lines.append("-" * len(header))
    for label, cells in _cost_rows(summary):
        lines.append(label.ljust(width) + "".join(f"{c:>{col}}" for c in cells))
    warning = _models_warning(summary)
    if warning:
        lines.append(warning)
    lines.append("")
    lines.append(
        f"rows: {overall['rows']}  |  errors: {overall['errors']}  |  avg latency: "
        f"{_num(overall['avg_latency_seconds'])}s  |  judge tokens: "
        f"{overall['total_judge_tokens']:,}"
    )
    lines.append("=" * 100)
    return "\n".join(lines)


def render_markdown(
    run: dict[str, Any], summary: dict[str, Any], rows: list[dict]
) -> str:
    matrix = summary["matrix"]
    types = [t for t in QUESTION_TYPES if any(t in row for row in matrix.values())]

    out: list[str] = [f"# CorpusQA report — corpus size {run['corpus_size']}", ""]
    for label, value in _header_lines(run):
        out.append(f"- {label}: `{value}`")
    out.append("")

    out.append("## Persona × question type")
    out.append("")
    out.append("Score ± half-width of the 95% bootstrap interval (questions).")
    out.append("")
    out.append("| persona | " + " | ".join(types) + " | all |")
    out.append("|---|" + "---|" * (len(types) + 1))
    for persona, cells in matrix.items():
        out.append(
            f"| {persona} | "
            + " | ".join(_with_ci(cells.get(t, {})) for t in types + ["all"])
            + " |"
        )
    out.append(
        "| **by type** | "
        + " | ".join(_with_ci(summary["by_type"][t]) for t in types)
        + f" | **{_with_ci(summary['overall'])}** |"
    )
    out.append("")
    overall = summary["overall"]
    out.append(
        f"{overall['rows']} answers ({overall['errors']} errored) over "
        f"{overall['count']} questions × {overall['repeats']} repeat(s); mean "
        f"per-question SD across repeats {_cell(overall['repeat_sd'])}; avg latency "
        f"{_num(overall['avg_latency_seconds'])}s."
    )
    out.append("")

    if summary["thread_depth"]:
        out.append("## Conversations by turn")
        out.append("")
        out.append("```")
        out += _depth_lines(summary["thread_depth"])
        out.append("```")
        out.append("")

    out.append("## Cost and speed")
    out.append("")
    out.append(
        "Mean per answer, over the answers that reported each figure. A "
        "conversation counts its whole thread."
    )
    out.append("")
    out.append("| type | " + " | ".join(c[0] for c in COST_COLUMNS) + " |")
    out.append("|---|" + "---|" * len(COST_COLUMNS))
    for label, cells in _cost_rows(summary):
        out.append(f"| {label} | " + " | ".join(cells) + " |")
    warning = _models_warning(summary)
    if warning:
        out.append("")
        out.append(f"**{warning}**")
    out.append("")

    out.append("## Sub-metrics")
    out.append("")
    for qtype, data in summary["by_type"].items():
        out.append(f"### {qtype}")
        out.append("")
        out.append("| metric | value |")
        out.append("|---|---|")
        out.append(f"| score | {_cell(data['score'])} |")
        for key, value in data["metrics"].items():
            out.append(f"| {key} | {value:.3f} |")
        out.append("")

    out.append("## Weakest questions")
    out.append("")
    questions = {r["question_id"]: r for r in rows}
    worst = sorted(summary["questions"].items(), key=lambda kv: kv[1]["score"])[:12]
    out.append("| question | type | persona | score | repeats |")
    out.append("|---|---|---|---|---|")
    for qid, q in worst:
        text = questions[qid]["question"].replace("|", "\\|")
        out.append(
            f"| {qid}: {text[:80]} | {q['type']} | {q['persona']} | "
            f"{q['score']:.3f} | {', '.join(f'{x:.2f}' for x in q['scores'])} |"
        )
    return "\n".join(out) + "\n"


def write(
    out_dir: str, run: dict[str, Any], rows: list[dict[str, Any]]
) -> dict[str, Any]:
    summary = aggregate(rows)
    os.makedirs(out_dir, exist_ok=True)

    with open(os.path.join(out_dir, "report.json"), "w") as f:
        json.dump({"run": run, "summary": summary, "rows": rows}, f, indent=2)
    with open(os.path.join(out_dir, "report.md"), "w") as f:
        f.write(render_markdown(run, summary, rows))
    with open(os.path.join(out_dir, "report.txt"), "w") as f:
        f.write(render_text(run, summary) + "\n")
    return summary
