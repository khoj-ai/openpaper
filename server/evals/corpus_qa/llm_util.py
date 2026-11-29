"""Deterministic, cached LLM access for CorpusQA dataset building and judging.

Both the build-time passes (cluster classification, question drafting,
verification) and the run-time judge need the same three properties the spec
pins: temperature 0, structured output, and a raw response we can persist and
audit. The product's provider abstraction doesn't expose a temperature knob and
``app/`` is off-limits for this work, so the eval talks to the Gemini SDK
directly here — this module is the only place it does.

Build-time calls are content-addressed on disk so re-running a pass costs
nothing for prompts that haven't changed.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Optional, Sequence, Type, TypeVar

from dotenv import load_dotenv
from evals.corpus_qa.paths import ENV_PATH
from google import genai
from google.genai.types import GenerateContentConfig, HttpOptions, Part
from pydantic import BaseModel, ValidationError

# Explicit path, not find_dotenv(): the frame walk it does to locate the caller
# blows up when this module is imported from a `python -m` entry point.
load_dotenv(ENV_PATH)

logger = logging.getLogger(__name__)

# The SDK logs a line per call at INFO; the eval's own progress lines are the
# signal we want in build/run logs.
logging.getLogger("google_genai.models").setLevel(logging.WARNING)
logging.getLogger("httpx").setLevel(logging.WARNING)

# Gold is only as good as the model that labels it, so curation, drafting,
# verification and judging all use the strongest pinned model. It is also not
# the model under test, which keeps the judge from grading its own answers.
BUILD_MODEL = "gemini-3.1-pro-preview"
JUDGE_MODEL = "gemini-3.1-pro-preview"

CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cache", "llm")

# Structured verdicts are short, but the cap also covers the model's thinking
# tokens. Capping output bounds the damage when a model falls into a
# degenerate repetition loop, which at temperature 0 would otherwise repeat
# identically on every retry.
MAX_OUTPUT_TOKENS = 16384

UNPARSEABLE_RETRY_NOTE = (
    "\n\nReply with the JSON object only, and keep every free-text field to "
    "one or two sentences."
)

# Parallel build-time calls. Each call is independent and cached on its own.
BUILD_CONCURRENCY = 8

T = TypeVar("T", bound=BaseModel)
A = TypeVar("A")
R = TypeVar("R")


class LlmCallFailed(RuntimeError):
    """The call did not produce a valid response, after retries."""


_client: Optional[genai.Client] = None
_client_lock = threading.Lock()


def client() -> genai.Client:
    # Locked: two threads racing to create it would each build a client, and
    # the one dropped is closed on collection while the other thread uses it.
    global _client
    with _client_lock:
        if _client is None:
            api_key = os.getenv("GEMINI_API_KEY")
            if not api_key:
                raise RuntimeError("GEMINI_API_KEY is not set")
            # The pinned preview models are served on v1beta only; the SDK's
            # default, v1, answers them with a 404.
            _client = genai.Client(
                api_key=api_key, http_options=HttpOptions(api_version="v1beta")
            )
        return _client


@dataclass
class Completion:
    """A structured LLM call's parsed value plus everything needed to audit it."""

    value: Any
    raw_text: str
    model: str
    prompt_tokens: int
    output_tokens: int
    latency_seconds: float
    cached: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "model": self.model,
            "raw_text": self.raw_text,
            "prompt_tokens": self.prompt_tokens,
            "output_tokens": self.output_tokens,
            "latency_seconds": round(self.latency_seconds, 2),
            "cached": self.cached,
        }


def _cache_key(
    model: str, system: str, prompt: str, schema_name: str, images: Sequence[bytes]
) -> str:
    h = hashlib.sha256()
    for part in (model, system, prompt, schema_name):
        h.update(part.encode())
        h.update(b"\x00")
    for image in images:
        h.update(hashlib.sha256(image).digest())
    return h.hexdigest()[:32]


def structured(
    prompt: str,
    schema: Type[T],
    *,
    system: str = "",
    model: str = BUILD_MODEL,
    use_cache: bool = True,
    max_retries: int = 4,
    images: Sequence[bytes] = (),
) -> tuple[T, Completion]:
    """Temperature-0 structured-output call. Returns (parsed, audit record).

    ``images`` are PNGs shown to the model ahead of the prompt.
    """
    key = _cache_key(model, system, prompt, schema.__name__, images)
    cache_path = os.path.join(CACHE_DIR, f"{key}.json")

    if use_cache and os.path.exists(cache_path):
        with open(cache_path) as f:
            blob = json.load(f)
        completion = Completion(
            value=None,
            raw_text=blob["raw_text"],
            model=blob["model"],
            prompt_tokens=blob["prompt_tokens"],
            output_tokens=blob["output_tokens"],
            latency_seconds=blob["latency_seconds"],
            cached=True,
        )
        parsed = schema.model_validate_json(blob["raw_text"])
        completion.value = parsed
        return parsed, completion

    config = GenerateContentConfig(
        temperature=0,
        max_output_tokens=MAX_OUTPUT_TOKENS,
        response_mime_type="application/json",
        response_schema=schema,
    )
    if system:
        config.system_instruction = system

    last_error: Optional[Exception] = None
    asked = prompt
    for attempt in range(max_retries):
        start = time.time()
        try:
            contents: Any = asked
            if images:
                contents = [
                    *(Part.from_bytes(data=i, mime_type="image/png") for i in images),
                    asked,
                ]
            response = client().models.generate_content(
                model=model, contents=contents, config=config
            )
            elapsed = time.time() - start
            text = response.text or ""
            parsed = schema.model_validate_json(text)
            usage = response.usage_metadata
            completion = Completion(
                value=parsed,
                raw_text=text,
                model=model,
                prompt_tokens=getattr(usage, "prompt_token_count", 0) or 0,
                output_tokens=getattr(usage, "candidates_token_count", 0) or 0,
                latency_seconds=elapsed,
            )
            if use_cache:
                os.makedirs(CACHE_DIR, exist_ok=True)
                with open(cache_path, "w") as f:
                    json.dump(completion.to_dict(), f)
            return parsed, completion
        except Exception as e:  # noqa: BLE001 - retry any provider/parse failure
            last_error = e
            if isinstance(e, ValidationError):
                # At temperature 0 a reply that loops until the output cap
                # loops identically again; a fixed note sends the retry down
                # another path while keeping the call deterministic.
                asked = prompt + UNPARSEABLE_RETRY_NOTE
            wait = 2 ** (attempt + 1)
            logger.warning(
                f"LLM call failed ({type(e).__name__}: {e}); "
                f"retry {attempt + 1}/{max_retries} in {wait}s"
            )
            time.sleep(wait)

    raise LlmCallFailed(f"LLM call failed after {max_retries} attempts: {last_error}")


def map_concurrent(
    fn: Callable[[A], R], items: Iterable[A], workers: int = BUILD_CONCURRENCY
) -> list[R]:
    """``[fn(x) for x in items]``, run in parallel, results in input order."""
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(fn, items))
