"""Compare two CorpusQA runs question by question.

    cd server
    uv run python -m evals.corpus_qa.compare <baseline run dir> <candidate run dir>

Both runs answered the same questions, so the comparison is paired: the change
on each question (averaged over its repeats) is what gets bootstrapped. That
removes the spread between easy and hard questions from the interval, which is
most of the spread, so a real difference shows up with far fewer questions
than comparing two independent cell means would need. Cost and speed are
paired the same way, so a change shows what it costs next to what it scores.
"""

from __future__ import annotations

import argparse
import json
import os
from typing import Any

from evals.corpus_qa.report import bootstrap_ci, question_scores, question_values
from evals.corpus_qa.schema import PERSONAS, QUESTION_TYPES

# Run metadata that must agree for two runs to be comparable at all.
MUST_MATCH = ("dataset_version", "manifest_version", "corpus_size", "judge_model")
# Run metadata a comparison is usually about: shown, but not required to match.
MODELS = ("answer_model", "evidence_model")

# Per-answer cost and speed figures to pair: label, row key, format.
COST_METRICS = [
    ("latency s", "latency_seconds", ".1f"),
    ("TTFA s", "ttfa_seconds", ".1f"),
    ("input tokens", "input_tokens", ",.0f"),
    ("cached input", "cached_input_tokens", ",.0f"),
    ("output tokens", "output_tokens", ",.0f"),
    ("reasoning tok", "reasoning_tokens", ",.0f"),
    ("LLM calls", "llm_calls", ".1f"),
]


def load(run_dir: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    with open(os.path.join(run_dir, "report.json")) as f:
        report = json.load(f)
    return report["run"], report["rows"]


def paired(
    base: dict[str, dict[str, Any]],
    cand: dict[str, dict[str, Any]],
    field: str = "score",
    **match: str,
) -> dict[str, Any]:
    qids = [
        q
        for q in sorted(set(base) & set(cand))
        if all(base[q][k] == v for k, v in match.items())
    ]
    diffs = [cand[q][field] - base[q][field] for q in qids]
    if not diffs:
        return {"count": 0}
    ci = bootstrap_ci(diffs)
    return {
        "count": len(diffs),
        "baseline": sum(base[q][field] for q in qids) / len(qids),
        "candidate": sum(cand[q][field] for q in qids) / len(qids),
        "delta": sum(diffs) / len(diffs),
        "ci95": ci,
        "significant": bool(ci and (ci[0] > 0 or ci[1] < 0)),
    }


def compare(base_dir: str, cand_dir: str) -> dict[str, Any]:
    base_run, base_rows = load(base_dir)
    cand_run, cand_rows = load(cand_dir)
    base, cand = question_scores(base_rows), question_scores(cand_rows)
    mismatched = {
        k: (base_run.get(k), cand_run.get(k))
        for k in MUST_MATCH
        if base_run.get(k) != cand_run.get(k)
    }
    return {
        "mismatched_metadata": mismatched,
        "models": {k: (base_run.get(k), cand_run.get(k)) for k in MODELS},
        "overall": paired(base, cand),
        "by_type": {t: paired(base, cand, type=t) for t in QUESTION_TYPES},
        "by_persona": {p: paired(base, cand, persona=p) for p in PERSONAS},
        "cost": {
            key: paired(
                question_values(base_rows, key),
                question_values(cand_rows, key),
                field="value",
            )
            for _, key, _ in COST_METRICS
        },
    }


def _line(label: str, row: dict[str, Any], fmt: str = ".3f") -> str:
    if not row.get("count"):
        return f"{label:<18}{'—':>10}"
    lo, hi = row["ci95"] or (float("nan"), float("nan"))
    flag = "  *" if row["significant"] else ""
    return (
        f"{label:<18}{row['baseline']:>10{fmt}}{row['candidate']:>11{fmt}}"
        f"{row['delta']:>+10{fmt}}   [{lo:+{fmt}}, {hi:+{fmt}}]"
        f"{row['count']:>6}{flag}"
    )


def render(result: dict[str, Any]) -> str:
    lines = []
    for key, (a, b) in result["mismatched_metadata"].items():
        lines.append(f"WARNING: {key} differs ({a} vs {b}); scores are not comparable")
    for key, (a, b) in result["models"].items():
        lines.append(f"{key}: {a} -> {b}")
    lines.append(
        f"{'slice':<18}{'baseline':>10}{'candidate':>11}{'delta':>10}"
        f"   {'95% CI of delta':<18}{'n':>4}"
    )
    lines.append(_line("overall", result["overall"]))
    for group in ("by_type", "by_persona"):
        lines.append("")
        for label, row in result[group].items():
            if row.get("count"):
                lines.append(_line(label, row))
    lines.append("")
    lines.append("cost and speed, mean per answer")
    for label, key, fmt in COST_METRICS:
        lines.append(_line(label, result["cost"][key], fmt))
    lines.append("")
    lines.append("* the interval excludes zero")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Compare two CorpusQA runs")
    parser.add_argument("baseline", help="Results directory of the baseline run")
    parser.add_argument("candidate", help="Results directory of the candidate run")
    args = parser.parse_args()
    print(render(compare(args.baseline, args.candidate)))


if __name__ == "__main__":
    main()
