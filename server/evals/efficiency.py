"""Cost and speed figures over benchmark answers, shared by the benchmarks.

Each answer row carries the token counts of `LLMUsage` as flat keys, plus
`llm_calls`, `answer_model`, `ttfa_seconds` and `latency_seconds`. A count is
None when it wasn't reported, which is not the same as zero, so every figure
is taken over the rows that reported it.
"""

import dataclasses
import math
from collections import Counter
from typing import Any, Optional

from app.llm.usage import LLMUsage

TOKEN_KEYS = [f.name for f in dataclasses.fields(LLMUsage)]


def percentile(values: list[float], pct: float) -> Optional[float]:
    """Nearest-rank percentile, or None for no values."""
    if not values:
        return None
    ranked = sorted(values)
    return ranked[max(math.ceil(pct / 100 * len(ranked)) - 1, 0)]


def efficiency_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Token, call and latency figures over the rows that got an answer. A
    figure no row reported, such as TTFA for a non-streaming answer, is left
    out."""
    answered = [r for r in rows if not r.get("error")]
    out: dict[str, Any] = {}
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

    calls = [r["llm_calls"] for r in answered if r.get("llm_calls") is not None]
    if calls:
        out["avg_llm_calls"] = round(sum(calls) / len(calls), 2)

    ttfa = [r["ttfa_seconds"] for r in answered if r.get("ttfa_seconds") is not None]
    if ttfa:
        out["avg_ttfa_seconds"] = round(sum(ttfa) / len(ttfa), 3)
        out["p95_ttfa_seconds"] = percentile(ttfa, 95)
    p95_latency = percentile([r["latency_seconds"] for r in answered], 95)
    if p95_latency is not None:
        out["p95_latency_seconds"] = p95_latency
    return out


def answer_models(rows: list[dict[str, Any]]) -> dict[str, int]:
    """Answers per model that wrote them. More than one model means a fallback
    provider answered part of the run, which then measures no single model."""
    return dict(Counter(r["answer_model"] for r in rows if r.get("answer_model")))
