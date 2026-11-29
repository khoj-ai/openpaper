"""Compare two CorpusQA runs question by question.

    cd server
    uv run python -m evals.corpus_qa.compare <baseline run dir> <candidate run dir>

Both runs answered the same questions, so the comparison is paired: the change
on each question (averaged over its repeats) is what gets bootstrapped. That
removes the spread between easy and hard questions from the interval, which is
most of the spread, so a real difference shows up with far fewer questions
than comparing two independent cell means would need.
"""

from __future__ import annotations

import argparse
import json
import os
from typing import Any

from evals.corpus_qa.report import bootstrap_ci, question_scores
from evals.corpus_qa.schema import PERSONAS, QUESTION_TYPES

# Run metadata that must agree for two runs to be comparable at all.
MUST_MATCH = ("dataset_version", "manifest_version", "corpus_size", "judge_model")


def load(run_dir: str) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    with open(os.path.join(run_dir, "report.json")) as f:
        report = json.load(f)
    return report["run"], question_scores(report["rows"])


def paired(
    base: dict[str, dict[str, Any]], cand: dict[str, dict[str, Any]], **match: str
) -> dict[str, Any]:
    qids = [
        q
        for q in sorted(set(base) & set(cand))
        if all(base[q][k] == v for k, v in match.items())
    ]
    diffs = [cand[q]["score"] - base[q]["score"] for q in qids]
    if not diffs:
        return {"count": 0}
    ci = bootstrap_ci(diffs)
    return {
        "count": len(diffs),
        "baseline": sum(base[q]["score"] for q in qids) / len(qids),
        "candidate": sum(cand[q]["score"] for q in qids) / len(qids),
        "delta": sum(diffs) / len(diffs),
        "ci95": ci,
        "significant": bool(ci and (ci[0] > 0 or ci[1] < 0)),
    }


def compare(base_dir: str, cand_dir: str) -> dict[str, Any]:
    base_run, base = load(base_dir)
    cand_run, cand = load(cand_dir)
    mismatched = {
        k: (base_run.get(k), cand_run.get(k))
        for k in MUST_MATCH
        if base_run.get(k) != cand_run.get(k)
    }
    return {
        "mismatched_metadata": mismatched,
        "overall": paired(base, cand),
        "by_type": {t: paired(base, cand, type=t) for t in QUESTION_TYPES},
        "by_persona": {p: paired(base, cand, persona=p) for p in PERSONAS},
    }


def _line(label: str, row: dict[str, Any]) -> str:
    if not row.get("count"):
        return f"{label:<18}{'—':>10}"
    lo, hi = row["ci95"] or (float("nan"), float("nan"))
    flag = "  *" if row["significant"] else ""
    return (
        f"{label:<18}{row['baseline']:>10.3f}{row['candidate']:>11.3f}"
        f"{row['delta']:>+10.3f}   [{lo:+.3f}, {hi:+.3f}]{row['count']:>6}{flag}"
    )


def render(result: dict[str, Any]) -> str:
    lines = []
    for key, (a, b) in result["mismatched_metadata"].items():
        lines.append(f"WARNING: {key} differs ({a} vs {b}); scores are not comparable")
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
