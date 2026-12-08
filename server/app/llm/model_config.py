"""The models each capability tier runs on, configured in env.

Each tier lists its models in priority order, comma-separated, each written
`provider:model`, optionally with `@reasoning_effort`:

    LLM_SMART_MODELS=gemini:gemini-3.8-flash,openai:gpt-6.1-terra
    LLM_LITE_MODELS=gemini:gemini-3.5-flash-lite,openai:gpt-6-luna@low

The smart tier writes the answers that take the most judgment, the lite tier
does quick, frequent work such as gathering evidence, and the medium tier sits
between them. LLM_MEDIUM_MODELS is optional: unset, the medium tier runs on
the smart tier's models.

A call runs on its tier's first model and moves down the list when a model
fails outright (see is_provider_outage). An entry without an effort runs at
the model's own default.

gemini, openai and anthropic have clients of their own. Any other provider
name is served over the OpenAI Responses API from `<NAME>_BASE_URL`, with
`<NAME>_API_KEY`:

    LLM_LITE_MODELS=meta:muse-ember-1.0@xhigh,openai:gpt-6-luna@low
    META_BASE_URL=https://api.meta.ai/v1
"""

import os
import re
from dataclasses import dataclass
from enum import Enum
from typing import Dict, List, Literal, Optional, get_args

from app.llm.provider import LLMProvider


class ModelType(Enum):
    SMART = "smart"
    MEDIUM = "medium"
    LITE = "lite"


# Every level a provider names; which ones a model accepts is the model's call.
ReasoningEffort = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"]
REASONING_EFFORTS: tuple[str, ...] = get_args(ReasoningEffort)

MODEL_ENV_VARS = {
    ModelType.SMART: "LLM_SMART_MODELS",
    ModelType.MEDIUM: "LLM_MEDIUM_MODELS",
    ModelType.LITE: "LLM_LITE_MODELS",
}

# Tiers that may be left unset, and the tier whose models they run on then.
OPTIONAL_TIERS = {ModelType.MEDIUM: ModelType.SMART}

FORMAT_HINT = (
    "Expected comma-separated provider:model[@reasoning_effort] entries, "
    "e.g. gemini:gemini-3.8-flash,openai:gpt-6.1-terra@low"
)


# A provider name doubles as the prefix of its env vars.
PROVIDER_NAME = re.compile(r"[a-z][a-z0-9_]*")


@dataclass(frozen=True)
class ModelEntry:
    provider: str
    model: str
    reasoning_effort: Optional[ReasoningEffort] = None

    @classmethod
    def parse(cls, spec: str) -> "ModelEntry":
        rest, _, effort = spec.strip().partition("@")
        provider, _, model = rest.partition(":")
        provider, model = provider.strip().lower(), model.strip()
        effort = effort.strip().lower()
        if not PROVIDER_NAME.fullmatch(provider):
            raise ValueError(
                f"invalid provider {provider!r} in {spec!r}; use "
                f"{', '.join(LLMProvider)}, or a name of letters, digits and "
                "underscores served from <NAME>_BASE_URL"
            )
        if not model:
            raise ValueError(f"no model named in {spec!r}")
        if "@" in spec and effort not in REASONING_EFFORTS:
            raise ValueError(
                f"unknown reasoning effort {effort!r} in {spec!r}; "
                f"use one of {', '.join(REASONING_EFFORTS)}"
            )
        return cls(provider, model, effort or None)  # type: ignore[arg-type]

    def as_dict(self) -> Dict[str, Optional[str]]:
        return {
            "provider": self.provider,
            "model": self.model,
            "reasoning_effort": self.reasoning_effort,
        }

    def __str__(self) -> str:
        effort = f"@{self.reasoning_effort}" if self.reasoning_effort else ""
        return f"{self.provider}:{self.model}{effort}"


def parse_model_chain(value: str) -> List[ModelEntry]:
    return [ModelEntry.parse(spec) for spec in value.split(",") if spec.strip()]


def model_chains_from_env() -> Dict[ModelType, List[ModelEntry]]:
    """Read every tier's models from env, raising on any that are missing or
    malformed so a misconfigured server fails at startup, not on a request."""
    chains: Dict[ModelType, List[ModelEntry]] = {}
    for model_type, var in MODEL_ENV_VARS.items():
        try:
            chains[model_type] = parse_model_chain(os.getenv(var, ""))
        except ValueError as e:
            raise ValueError(f"{var}: {e}. {FORMAT_HINT}") from None
        if not chains[model_type] and model_type not in OPTIONAL_TIERS:
            raise ValueError(f"{var} is not set. {FORMAT_HINT}")
    for model_type, fallback in OPTIONAL_TIERS.items():
        chains[model_type] = chains[model_type] or chains[fallback]
    return chains
