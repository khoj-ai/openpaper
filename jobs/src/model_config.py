"""The models the jobs service extracts with, configured in env.

LLM_FAST_MODELS lists them in priority order, the same variable and format
the server reads: comma-separated `provider:model` entries, each optionally
with `@reasoning_effort`.

    LLM_FAST_MODELS=gemini:gemini-3.5-flash-lite,openai:gpt-6-luna

Metadata and data table extraction run on the first model and move down the
list when one fails on the provider's side. An entry without an effort runs at
the model's own default.

gemini and openai have clients of their own here. Any other provider name but
anthropic is served over the OpenAI Responses API from `<NAME>_BASE_URL`, with
`<NAME>_API_KEY`, as on the server:

    LLM_FAST_MODELS=meta:muse-ember-1.0@xhigh,openai:gpt-6-luna@low
    META_BASE_URL=https://api.meta.ai/v1
"""

import os
import re
from dataclasses import dataclass
from typing import List, Optional

MODELS_ENV_VAR = "LLM_FAST_MODELS"

# A provider name doubles as the prefix of its env vars.
PROVIDER_NAME = re.compile(r"[a-z][a-z0-9_]*")

# Every level a provider names; which ones a model accepts is the model's call.
REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")

FORMAT_HINT = (
    "Expected comma-separated provider:model[@reasoning_effort] entries, "
    "e.g. gemini:gemini-3.5-flash-lite,openai:gpt-6-luna@low"
)


@dataclass(frozen=True)
class ModelEntry:
    provider: str
    model: str
    reasoning_effort: Optional[str] = None

    @classmethod
    def parse(cls, spec: str) -> "ModelEntry":
        rest, _, effort = spec.strip().partition("@")
        provider, _, model = rest.partition(":")
        provider, model = provider.strip().lower(), model.strip()
        effort = effort.strip().lower()
        if not PROVIDER_NAME.fullmatch(provider):
            raise ValueError(
                f"invalid provider {provider!r} in {spec!r}; use gemini, openai, "
                "or a name of letters, digits and underscores served from "
                "<NAME>_BASE_URL"
            )
        if provider == "anthropic":
            raise ValueError("the jobs service has no anthropic client")
        if not model:
            raise ValueError(f"no model named in {spec!r}")
        if "@" in spec and effort not in REASONING_EFFORTS:
            raise ValueError(
                f"unknown reasoning effort {effort!r} in {spec!r}; "
                f"use one of {', '.join(REASONING_EFFORTS)}"
            )
        return cls(provider, model, effort or None)

    def __str__(self) -> str:
        effort = f"@{self.reasoning_effort}" if self.reasoning_effort else ""
        return f"{self.provider}:{self.model}{effort}"


@dataclass(frozen=True)
class ResponsesEndpoint:
    """Where a Responses API provider is served (None is OpenAI's own API),
    and the key it takes."""

    base_url: Optional[str]
    api_key: str


def responses_endpoint(provider: str) -> ResponsesEndpoint:
    """The endpoint of a provider served over the Responses API, from env,
    raising when env leaves it out."""
    if provider == "openai":
        api_key = os.getenv("OPENAI_API_KEY")
        if not api_key:
            raise ValueError(
                f"{MODELS_ENV_VAR} names openai, but OPENAI_API_KEY is not set"
            )
        return ResponsesEndpoint(None, api_key)
    prefix = provider.upper()
    base_url = os.getenv(f"{prefix}_BASE_URL")
    if not base_url:
        raise ValueError(
            f"{MODELS_ENV_VAR} names {provider}, but {prefix}_BASE_URL is not set"
        )
    api_key = os.getenv(f"{prefix}_API_KEY")
    if not api_key:
        raise ValueError(
            f"{MODELS_ENV_VAR} names {provider}, but {prefix}_API_KEY is not set"
        )
    return ResponsesEndpoint(base_url, api_key)


def models_from_env() -> List[ModelEntry]:
    """Read the models from env, raising when they are missing or malformed,
    or name a provider env doesn't say how to reach, so a misconfigured worker
    fails at startup instead of on its first paper."""
    try:
        models = [
            ModelEntry.parse(spec)
            for spec in os.getenv(MODELS_ENV_VAR, "").split(",")
            if spec.strip()
        ]
    except ValueError as e:
        raise ValueError(f"{MODELS_ENV_VAR}: {e}. {FORMAT_HINT}") from None
    if not models:
        raise ValueError(f"{MODELS_ENV_VAR} is not set. {FORMAT_HINT}")
    for provider in {m.provider for m in models}:
        if provider != "gemini":
            responses_endpoint(provider)
        elif not os.getenv("GOOGLE_API_KEY"):
            raise ValueError(
                f"{MODELS_ENV_VAR} names gemini, but GOOGLE_API_KEY is not set"
            )
    return models


def pdf_detail_from_env() -> str:
    """How finely a Responses API provider renders a data table's PDF:
    LLM_PDF_DETAIL, low unless set. The text is read either way, so high detail
    only pays for itself when figures must be read closely."""
    detail = (os.getenv("LLM_PDF_DETAIL") or "low").strip().lower()
    if detail not in ("low", "high"):
        raise ValueError(f"LLM_PDF_DETAIL must be low or high, not {detail!r}")
    return detail
