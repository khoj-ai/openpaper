"""The models the jobs service extracts with, configured in env.

LLM_FAST_MODELS lists them in priority order, the same variable and format
the server reads: comma-separated `provider:model` entries, each optionally
with `@reasoning_effort`.

    LLM_FAST_MODELS=gemini:gemini-3.5-flash-lite,openai:gpt-6-luna

Metadata and data table extraction run on the first model and move down the
list when one fails on the provider's side. An entry without an effort runs at
the model's own default.
"""

import os
from dataclasses import dataclass
from typing import List, Optional

MODELS_ENV_VAR = "LLM_FAST_MODELS"

# The providers this service can call, and the env var holding each one's key.
API_KEY_ENV_VARS = {"gemini": "GOOGLE_API_KEY", "openai": "OPENAI_API_KEY"}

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
        if provider not in API_KEY_ENV_VARS:
            raise ValueError(
                f"unknown provider {provider!r} in {spec!r}; the jobs service "
                f"runs on {', '.join(API_KEY_ENV_VARS)}"
            )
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


def models_from_env() -> List[ModelEntry]:
    """Read the models from env, raising when they are missing or malformed,
    or name a provider whose API key is unset, so a misconfigured worker fails
    at startup instead of on its first paper."""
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
        if not os.getenv(API_KEY_ENV_VARS[provider]):
            raise ValueError(
                f"{MODELS_ENV_VAR} names {provider}, but "
                f"{API_KEY_ENV_VARS[provider]} is not set"
            )
    return models
