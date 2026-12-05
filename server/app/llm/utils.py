import asyncio
import difflib
import logging
import random
from typing import Any, AsyncIterator, Callable, Tuple

import aiohttp
import anthropic
import httpx2
import openai
from google.genai import errors as genai_errors

logger = logging.getLogger(__name__)


class LLMBlockedError(Exception):
    """The model declined to produce output: a safety filter, a recitation, a
    prompt-level block, a refusal, a malformed function call.

    `reason` is the provider's finish reason as a bare name (e.g. "RECITATION"),
    so callers can tell the verdicts a fresh draw from the same model may clear
    from the ones it would repeat. Another model may answer either way, since
    safety thresholds differ between providers (see another_model_may_answer).
    """

    # Verdicts that are a property of the draw rather than of the request, so a
    # fresh sample usually clears them. RECITATION fires when a continuation
    # wanders into memorized text. MALFORMED_FUNCTION_CALL fires when the model
    # emits a function call the request never offered it — which, on a request
    # carrying no tools at all, is purely a sampling accident.
    RESAMPLABLE_REASONS = frozenset({"RECITATION", "MALFORMED_FUNCTION_CALL"})

    def __init__(self, message: str, reason: str | None = None):
        super().__init__(message)
        self.reason = reason

    @property
    def is_resamplable(self) -> bool:
        return self.reason in self.RESAMPLABLE_REASONS


class EmptyResponseError(Exception):
    """A response finished cleanly without producing any answer.

    Distinct from LLMBlockedError: nothing refused the request. The model ran
    out of output budget mid-thought, or stopped with nothing visible to show.
    Re-issuing the request is worth a try.
    """


class ResponseFailedError(Exception):
    """The provider failed a response it had already started, reporting it in
    the body rather than as an HTTP status: the counterpart of a 5xx for a
    Responses API stream (a response.failed or error event)."""


# Transport-level failures that kill a response mid-body or time it out. These
# are not model errors: the connection died with bytes still owed or went
# quiet, so the same request sent again will usually succeed. The Gemini SDK
# sends async requests over aiohttp when it is installed and everything else
# over httpx2, and lets their exceptions through raw; the OpenAI and Anthropic
# SDKs wrap theirs in APIConnectionError, timeouts included. TimeoutError is an
# answer stream that went idle (see stream_with_retry), or aiohttp's timeout.
RETRYABLE_STREAM_EXCEPTIONS = (
    TimeoutError,
    aiohttp.ClientPayloadError,
    aiohttp.ClientConnectionError,
    httpx2.RemoteProtocolError,
    httpx2.ReadError,
    httpx2.WriteError,
    httpx2.ConnectError,
    httpx2.TimeoutException,
    openai.APIConnectionError,
    anthropic.APIConnectionError,
)


# What a re-issued request can plausibly fix: the connection died with bytes
# still owed, the response ran to completion having produced nothing to read,
# or the provider gave up on it partway.
RETRYABLE_STREAM_FAILURES = RETRYABLE_STREAM_EXCEPTIONS + (
    EmptyResponseError,
    ResponseFailedError,
)


def is_provider_outage(exc: BaseException) -> bool:
    """Whether a request that failed like this would plausibly succeed if sent
    again, to the same model or the next.

    True for what is wrong with the provider rather than the request: the
    connection died or timed out, the upstream is overloaded or rate-limiting
    (429/5xx), the answer came back empty, or the model landed on a verdict a
    fresh draw could have cleared. A malformed request or a bug in our own code
    would fail the same way anywhere.
    """
    if isinstance(exc, RETRYABLE_STREAM_FAILURES):
        return True
    if isinstance(exc, LLMBlockedError):
        return exc.is_resamplable
    if isinstance(exc, genai_errors.APIError):
        status = exc.code or 0
    elif isinstance(exc, (openai.APIStatusError, anthropic.APIStatusError)):
        status = exc.status_code
    else:
        return False
    return status == 429 or status >= 500


def another_model_may_answer(exc: BaseException) -> bool:
    """Whether the role's next model is worth a try: after an outage, and after
    any block. The model that declined would most likely decline again, but
    another model's safety thresholds may let a legitimate request through."""
    return isinstance(exc, LLMBlockedError) or is_provider_outage(exc)


# Every attempt a model gets at one request, the SDK's included: one more after
# a failure another draw could clear (see is_provider_outage), then the request
# moves to the role's next model. A block skips the second attempt unless a
# fresh draw may clear it. The SDKs retry nothing themselves.
ATTEMPTS_PER_MODEL = 2


def retry_delay(attempt: int, delay: float = 1.0) -> float:
    """Seconds to wait before retrying after the given failed attempt."""
    return delay * 2.0**attempt * (0.5 + 0.5 * random.random())


# How long an answer stream may go without a chunk or a heartbeat, its first
# included, before it counts as hung. It bounds the wait between them, not the
# stream, so an answer that keeps arriving, or a model that keeps reporting its
# reasoning, can run as long as it needs to.
STREAM_IDLE_TIMEOUT_SECONDS = 60


class _StreamRestart:
    """Marker yielded when a dropped stream is being retried from scratch."""

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return "STREAM_RESTART"


STREAM_RESTART = _StreamRestart()


class _StreamHeartbeat:
    """Marker a provider stream yields to show it is working with nothing to
    show yet, such as a reasoning model thinking before its first token. It
    resets the idle timeout and is not passed on."""

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return "STREAM_HEARTBEAT"


STREAM_HEARTBEAT = _StreamHeartbeat()


async def stream_with_retry(
    open_stream: Callable[[], Any],
    *,
    max_retries: int = ATTEMPTS_PER_MODEL - 1,
    delay: float = 1.0,
    description: str = "stream",
    on_complete: Callable[[], None] | None = None,
    idle_timeout: float = STREAM_IDLE_TIMEOUT_SECONDS,
) -> AsyncIterator[Any]:
    """Iterate an upstream LLM stream, re-issuing the whole request if the
    connection drops mid-body, or the provider fails it in a way another
    attempt could clear (see is_provider_outage).

    `open_stream` is an awaitable factory returning a fresh async iterator, so
    each attempt is a brand new HTTP request. Chunks are passed through
    untouched.

    A partially-streamed answer cannot be resumed — the retry produces different
    text, not a continuation — so when chunks were already emitted before the
    drop, STREAM_RESTART is yielded first. Callers must treat it as "discard
    everything received so far"; what follows is a complete replacement answer.

    `on_complete` runs after a stream ends without a transport error, and is
    where the caller decides whether what arrived was actually an answer. A
    stream can finish cleanly having produced nothing a reader can see — every
    part a thought, a recitation verdict, an output budget spent before the
    first visible token — and without this hook that is indistinguishable from
    a model that chose to say nothing. Raising from it re-enters the retry
    logic below.

    A stream that goes `idle_timeout` seconds without a chunk or a
    STREAM_HEARTBEAT, waiting for its first included, raises TimeoutError, and
    is re-issued like a dropped one. A heartbeat is not a chunk: it is not
    passed on and does not count as part of the answer.
    """
    loop = asyncio.get_running_loop()
    for attempt in range(max_retries + 1):
        emitted = False
        try:
            # Opening the stream counts towards the wait for its first chunk.
            deadline = loop.time() + idle_timeout
            stream = aiter(await asyncio.wait_for(open_stream(), idle_timeout))
            while True:
                try:
                    chunk = await asyncio.wait_for(
                        anext(stream), deadline - loop.time()
                    )
                except StopAsyncIteration:
                    break
                if chunk is not STREAM_HEARTBEAT:
                    emitted = True
                    yield chunk
                deadline = loop.time() + idle_timeout
            if on_complete is not None:
                on_complete()
            return
        except LLMBlockedError as e:
            # Some verdicts are a property of the sampled continuation, not of
            # the request, so one fresh draw usually clears them. The rest —
            # safety, blocklist, prohibited content — are stable, and
            # re-sampling only burns time and tokens.
            if not e.is_resamplable or attempt >= max_retries:
                raise
            logger.warning(
                f"{description}: {e.reason} block after emitting={emitted}. "
                f"Resampling {attempt+1}/{max_retries}."
            )
            await asyncio.sleep(retry_delay(attempt, delay))
            if emitted:
                yield STREAM_RESTART
        except Exception as e:
            # Besides a stream that dropped or came back empty, this is a
            # provider that is overloaded or rate-limiting, which turns the
            # request away before any of it streams.
            if not is_provider_outage(e):
                raise
            if attempt >= max_retries:
                logger.error(
                    f"{description}: stream failed after {max_retries} retries: "
                    f"{type(e).__name__}: {e}",
                    exc_info=e,
                )
                raise

            backoff_time = retry_delay(attempt, delay)
            logger.warning(
                f"{description}: stream failed ({type(e).__name__}: {str(e)[:120]}) "
                f"after emitting={emitted}. Retry {attempt+1}/{max_retries} "
                f"in {backoff_time:.2f}s"
            )
            await asyncio.sleep(backoff_time)

            # Only signal a restart if the caller already saw part of the
            # answer. Dropping before the first chunk is invisible downstream.
            if emitted:
                yield STREAM_RESTART


def find_offsets(target: str, full_text: str) -> Tuple[int, int]:
    """
    Find the start and end offsets of a target string within a full text.
    Returns a tuple of (start_offset, end_offset).
    """
    start_offset = full_text.find(target)
    if start_offset == -1:
        # Run a fuzzy search if exact match not found
        matcher = difflib.SequenceMatcher(None, full_text, target)
        match = matcher.find_longest_match(0, len(full_text), 0, len(target))
        if match.size == 0:
            return -1, -1  # No match found

        start_offset = match.a  # Start index of the match in full_text
        end_offset = start_offset + match.size

    if start_offset == -1:
        return -1, -1

    end_offset = start_offset + len(target)
    return start_offset, end_offset
