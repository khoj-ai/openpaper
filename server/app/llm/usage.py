"""Token usage reported by the LLM providers, in one shape, and a meter that
adds up every LLM call made on behalf of one unit of work, such as a chat turn."""

import threading
import time
from contextvars import ContextVar
from dataclasses import asdict, dataclass, fields
from typing import Any, Iterable, Optional


def _count(value: Any) -> Optional[int]:
    return value if isinstance(value, int) else None


def _total(*values: Optional[int]) -> Optional[int]:
    present = [v for v in values if v is not None]
    return sum(present) if present else None


@dataclass(frozen=True)
class LLMUsage:
    """Token counts of one or more LLM calls.

    input_tokens is the whole prompt, cached part included, and output_tokens
    is everything generated, reasoning included, so the cached, cache write and
    reasoning counts are subsets of them on every provider. A count is None
    when the provider doesn't report it, which is not the same as zero.
    """

    input_tokens: Optional[int] = None
    cached_input_tokens: Optional[int] = None
    cache_write_tokens: Optional[int] = None
    output_tokens: Optional[int] = None
    reasoning_tokens: Optional[int] = None

    def __add__(self, other: "LLMUsage") -> "LLMUsage":
        return LLMUsage(
            **{
                f.name: _total(getattr(self, f.name), getattr(other, f.name))
                for f in fields(self)
            }
        )

    def as_properties(self) -> dict[str, Optional[int]]:
        return asdict(self)

    @classmethod
    def total(cls, usages: Iterable[Optional["LLMUsage"]]) -> Optional["LLMUsage"]:
        """The sum of the usages reported, or None when none was."""
        reported = [u for u in usages if u is not None]
        return sum(reported, cls()) if reported else None

    @classmethod
    def from_gemini(cls, metadata: Any) -> Optional["LLMUsage"]:
        if metadata is None:
            return None
        prompt = _count(getattr(metadata, "prompt_token_count", None))
        # Gemini leaves out a count that is zero, such as the cached tokens of
        # a cache miss. Once it has reported the prompt, a missing count is 0.
        missing = None if prompt is None else 0

        def count(name: str) -> Optional[int]:
            value = _count(getattr(metadata, name, None))
            return missing if value is None else value

        # Thoughts are counted apart from the answer, though both are billed
        # as output.
        thoughts = count("thoughts_token_count")
        return cls(
            input_tokens=prompt,
            cached_input_tokens=count("cached_content_token_count"),
            output_tokens=_total(count("candidates_token_count"), thoughts),
            reasoning_tokens=thoughts,
        )

    @classmethod
    def from_responses(cls, usage: Any) -> Optional["LLMUsage"]:
        """Usage as the Responses API reports it, on OpenAI and Meta alike."""
        if usage is None:
            return None
        input_details = getattr(usage, "input_tokens_details", None)
        output_details = getattr(usage, "output_tokens_details", None)
        return cls(
            input_tokens=_count(getattr(usage, "input_tokens", None)),
            cached_input_tokens=_count(getattr(input_details, "cached_tokens", None)),
            cache_write_tokens=_count(
                getattr(input_details, "cache_write_tokens", None)
            ),
            output_tokens=_count(getattr(usage, "output_tokens", None)),
            reasoning_tokens=_count(getattr(output_details, "reasoning_tokens", None)),
        )

    @classmethod
    def from_anthropic(cls, usage: Any) -> Optional["LLMUsage"]:
        if usage is None:
            return None
        # Anthropic's input_tokens leaves out what was read from or written to
        # the cache.
        uncached = _count(getattr(usage, "input_tokens", None))
        cache_read = _count(getattr(usage, "cache_read_input_tokens", None))
        cache_write = _count(getattr(usage, "cache_creation_input_tokens", None))
        output_details = getattr(usage, "output_tokens_details", None)
        return cls(
            input_tokens=_total(uncached, cache_read, cache_write),
            cached_input_tokens=cache_read,
            cache_write_tokens=cache_write,
            output_tokens=_count(getattr(usage, "output_tokens", None)),
            reasoning_tokens=_count(getattr(output_details, "thinking_tokens", None)),
        )


class UsageMeter:
    """Adds up the LLM calls made while it is the current meter, and times the
    first answer token from when it was started.

    Tasks and asyncio.to_thread calls inherit the meter with their context, so
    calls made from them count too. Calls are added from several threads at
    once, hence the lock.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._started_at = time.monotonic()
        self.usage = LLMUsage()
        self.llm_calls = 0
        self.answer_model: Optional[str] = None
        self.answer_provider: Optional[str] = None
        self.ttfa_ms: Optional[float] = None

    def add_call(self, usage: Optional[LLMUsage]) -> None:
        with self._lock:
            self.llm_calls += 1
            if usage is not None:
                self.usage = self.usage + usage

    def add_answer(self, usage: Optional[LLMUsage], model: str, provider: str) -> None:
        self.add_call(usage)
        self.answer_model = model
        self.answer_provider = provider

    def mark_answer_started(self) -> None:
        if self.ttfa_ms is None:
            self.ttfa_ms = round((time.monotonic() - self._started_at) * 1000)

    def as_properties(self) -> dict[str, Any]:
        return {
            **self.usage.as_properties(),
            "llm_calls": self.llm_calls,
            "answer_model": self.answer_model,
            "answer_provider": self.answer_provider,
            "ttfa_ms": self.ttfa_ms,
        }


_current_meter: ContextVar[Optional[UsageMeter]] = ContextVar(
    "llm_usage_meter", default=None
)


def start_usage_meter() -> UsageMeter:
    """Meter the LLM calls made from now on in the current task.

    The meter is set rather than scoped with a reset token, because the
    callers are async generators, which can be closed from another context.
    Each request and each eval row runs in a task of its own, so no other
    request's calls reach it. Calls made later in the same task, such as a
    request's background tasks, still add to it after it has been reported,
    which changes nothing.
    """
    meter = UsageMeter()
    _current_meter.set(meter)
    return meter


def current_usage_meter() -> Optional[UsageMeter]:
    return _current_meter.get()


def mark_answer_started() -> None:
    """Record that the first visible answer token is on its way to the user."""
    meter = _current_meter.get()
    if meter is not None:
        meter.mark_answer_started()
