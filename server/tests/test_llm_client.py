"""What a model call does when its model fails.

A call runs on its role's first model. A failure another attempt could clear
(a dropped connection, an overloaded provider, an empty answer, a recitation)
gets one more attempt on that model, and then the same request goes to the
role's next model. A block goes to the next model at once, since the model
that declined would decline again but another may not. Whatever the failed
model had already streamed is taken back first. A failure no other model
could fix, such as a malformed request or a bug, is raised as it is.

Also here: how each role's models are read from env, and how the tokens of
every call made for a turn are counted.
"""

import asyncio
import os
import unittest
import uuid
from typing import Optional
from unittest.mock import patch

import aiohttp
import anthropic
import httpx2
import openai
from app.llm.base import BaseLLMClient
from app.llm.model_config import ModelEntry, ModelType, model_chains_from_env
from app.llm.provider import LLMProvider, LLMResponse, StreamChunk
from app.llm.usage import LLMUsage, start_usage_meter
from app.llm.utils import (
    STREAM_HEARTBEAT,
    STREAM_RESTART,
    EmptyResponseError,
    LLMBlockedError,
    another_model_may_answer,
    is_provider_outage,
    stream_with_retry,
)
from google.genai import errors as genai_errors
from google.genai.types import GenerateContentResponseUsageMetadata
from openai.types.responses import ResponseUsage
from pydantic import BaseModel, Field
from tests.fakes import (
    RESPONSES_USAGE,
    FakeAPI,
    gemini,
    gemini_provider,
    llm_client,
    message,
    no_backoff,
    openai_provider,
    response,
    sse,
)


def gemini_status(code: int, status: str) -> genai_errors.APIError:
    payload = {"error": {"code": code, "status": status, "message": status}}
    cls = genai_errors.ServerError if code >= 500 else genai_errors.ClientError
    return cls(code, payload)


def sdk_status(cls, code: int):
    """An openai/anthropic APIStatusError carrying the given HTTP status."""
    response = httpx2.Response(code, request=httpx2.Request("POST", "https://api"))
    return cls("upstream", response=response, body=None)


def dropped_connection() -> httpx2.RemoteProtocolError:
    return httpx2.RemoteProtocolError(
        "peer closed connection without sending complete message body "
        "(incomplete chunked read)"
    )


async def collect(agen) -> list:
    return [item async for item in agen]


class StreamWithRetryTest(unittest.IsolatedAsyncioTestCase):
    """One model's stream. A dropped answer cannot be resumed, as asking again
    gives other words, so the request is sent again whole, and the reader is
    told to discard what it has only if it has anything."""

    def setUp(self):
        self.attempts = 0

    async def run_stream(self, script, **options) -> list:
        """Each attempt streams script(attempt), raising any exception in it."""

        async def open_stream():
            self.attempts += 1
            attempt = self.attempts

            async def gen():
                async for item in script(attempt):
                    yield item

            return gen()

        return await collect(stream_with_retry(open_stream, delay=0, **options))

    async def test_a_drop_mid_answer_resends_and_marks_the_seam(self):
        async def script(attempt):
            yield "partial"
            if attempt == 1:
                raise dropped_connection()
            yield " complete"

        out = await self.run_stream(script)

        self.assertEqual(out, ["partial", STREAM_RESTART, "partial", " complete"])

    async def test_a_drop_before_any_chunk_resends_with_nothing_to_discard(self):
        async def script(attempt):
            if attempt == 1:
                raise dropped_connection()
            yield "answer"

        self.assertEqual(await self.run_stream(script), ["answer"])

    async def test_a_stream_that_fails_to_open_is_opened_again(self):
        """The connection can die before the response body ever starts."""
        attempts = 0

        async def open_stream():
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise httpx2.ConnectError("connection reset by peer")

            async def gen():
                yield "answer"

            return gen()

        out = await collect(stream_with_retry(open_stream, delay=0))

        self.assertEqual(out, ["answer"])

    async def test_a_stream_that_ended_without_an_answer_is_sent_again(self):
        """A stream can end cleanly having shown nothing a reader can see.
        Only the provider can tell, so it says so once the stream is over."""

        async def script(attempt):
            yield "a thought"

        def on_complete():
            if self.attempts == 1:
                raise EmptyResponseError("nothing to show")

        out = await self.run_stream(script, on_complete=on_complete)

        self.assertEqual(out, ["a thought", STREAM_RESTART, "a thought"])

    async def test_a_failure_another_attempt_would_repeat_is_not_resent(self):
        async def script(attempt):
            yield "x"
            raise ValueError("a bug of our own")

        with self.assertRaises(ValueError):
            await self.run_stream(script)

        self.assertEqual(self.attempts, 1)

    async def test_an_idle_stream_times_out_but_a_steady_one_runs_on(self):
        """The timeout bounds the wait for each chunk, the first included, not
        the stream: one that goes quiet is given up on, while one whose chunks
        keep coming runs well past the timeout."""

        async def stalls(attempt):
            yield "a"
            await asyncio.sleep(1)
            yield "never"

        with self.assertRaises(TimeoutError):
            await self.run_stream(stalls, idle_timeout=0.05)

        async def steady(attempt):
            for c in "abcde":
                await asyncio.sleep(0.02)
                yield c

        out = await self.run_stream(steady, idle_timeout=0.05)
        self.assertEqual(out, list("abcde"))

    async def test_a_model_thinking_past_the_timeout_is_kept_alive(self):
        """Heartbeats reset the timeout without being passed on or counting as
        an answer begun: a drop after only heartbeats needs no restart marker."""

        async def thinks(attempt):
            for _ in range(5):
                await asyncio.sleep(0.02)
                yield STREAM_HEARTBEAT
            if attempt == 1:
                raise dropped_connection()
            yield "answer"

        out = await self.run_stream(thinks, idle_timeout=0.05)

        self.assertEqual(out, ["answer"])


class FakeProvider:
    """A provider whose every call plays back a script: text to yield, or an
    exception to raise at that point. A non-streaming call answers with the
    script's first item. A dict scripts each model separately."""

    def __init__(self, provider: str, script):
        self.provider = provider
        self.script = script if isinstance(script, dict) else list(script)
        self.requests: list[tuple[str, Optional[str]]] = []
        self.schemas: list = []

    def _play(self, model, reasoning_effort):
        self.requests.append((model, reasoning_effort))
        return self.script[model] if isinstance(self.script, dict) else self.script

    async def send_message_stream(
        self,
        model,
        message,
        history,
        system_prompt,
        file=None,
        reasoning_effort=None,
        **kwargs,
    ):
        for item in self._play(model, reasoning_effort):
            if isinstance(item, BaseException):
                raise item
            yield StreamChunk(text=item, model=model, provider=self.provider)

    def generate_content(
        self, model, contents, schema=None, reasoning_effort=None, **kwargs
    ):
        self.schemas.append(schema)
        item = self._play(model, reasoning_effort)[0]
        if isinstance(item, BaseException):
            raise item
        return LLMResponse(text=item, model=model, provider=self.provider)


GEMINI_DEFAULT = ModelEntry(LLMProvider.GEMINI, "gemini-default")
OPENAI_DEFAULT = ModelEntry(LLMProvider.OPENAI, "openai-default")
OPENAI_FAST = ModelEntry(LLMProvider.OPENAI, "openai-fast")


class ModelChainTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        no_backoff(self)

    def make_client(
        self,
        primary_script,
        fallback_script=("a fallback answer",),
        models=(GEMINI_DEFAULT, OPENAI_DEFAULT),
    ) -> BaseLLMClient:
        self.primary = FakeProvider(LLMProvider.GEMINI, primary_script)
        self.secondary = FakeProvider(LLMProvider.OPENAI, fallback_script)
        return llm_client(*models, gemini=self.primary, openai=self.secondary)

    def requests(self) -> tuple[int, int]:
        return len(self.primary.requests), len(self.secondary.requests)


class AnswerStreamFallbackTest(ModelChainTestCase):
    async def stream(self, client, **kwargs):
        return await collect(
            client.send_message_stream(
                message="q", history=[], system_prompt="s", **kwargs
            )
        )

    async def test_an_overloaded_model_is_answered_by_the_next(self):
        client = self.make_client([gemini_status(503, "UNAVAILABLE")])

        chunks = await self.stream(client)

        self.assertEqual(
            [(c.text, c.provider, c.is_restart) for c in chunks],
            [("a fallback answer", LLMProvider.OPENAI, False)],
        )

    async def test_a_partial_answer_is_taken_back_before_the_next_model_answers(self):
        """Another model cannot continue the half an answer the first one
        streamed before failing, so the reader is told to drop it."""
        client = self.make_client(
            [
                "half an ans",
                LLMBlockedError("declined", reason="MALFORMED_FUNCTION_CALL"),
            ]
        )

        chunks = await self.stream(client)

        self.assertEqual(
            [(c.text, c.is_restart) for c in chunks],
            [("half an ans", False), ("", True), ("a fallback answer", False)],
        )
        self.assertEqual(chunks[1].provider, LLMProvider.OPENAI)

    async def test_a_block_is_handed_to_the_next_model(self):
        """Safety thresholds differ between providers, so a request one model
        declines may well be answered by the next."""
        client = self.make_client([LLMBlockedError("unsafe", reason="SAFETY")])

        chunks = await self.stream(client)

        self.assertEqual([c.text for c in chunks], ["a fallback answer"])
        self.assertEqual(self.requests(), (1, 1))

    async def test_our_own_bugs_are_not_handed_to_another_model(self):
        client = self.make_client([ValueError("paper not found")])

        with self.assertRaises(ValueError):
            await self.stream(client)

        self.assertEqual(self.requests(), (1, 0))

    async def test_the_roles_models_are_tried_in_order_each_at_its_effort(self):
        """Two models on one provider, then another provider. An outage often
        hits one model and spares its sibling, so a second model on the same
        provider is worth a try before leaving it."""
        client = self.make_client(
            {
                "lite": [gemini_status(503, "UNAVAILABLE")],
                "flash": [gemini_status(429, "RESOURCE_EXHAUSTED")],
            },
            models=[
                ModelEntry(LLMProvider.GEMINI, "lite"),
                ModelEntry(LLMProvider.GEMINI, "flash", "low"),
                ModelEntry(LLMProvider.OPENAI, "terra", "high"),
            ],
            fallback_script={"terra": ["a fallback answer"]},
        )

        chunks = await self.stream(client)

        self.assertEqual([c.text for c in chunks], ["a fallback answer"])
        self.assertEqual(
            self.primary.requests + self.secondary.requests,
            [("lite", None), ("flash", "low"), ("terra", "high")],
        )


class Source(BaseModel):
    title: str
    page: Optional[int] = None


class Answer(BaseModel):
    answer: str
    source: Source = Field(description="Where the answer comes from.")


class GenerateContentFallbackTest(ModelChainTestCase):
    """The same handoff for a single non-streamed generation, e.g. one step
    of the evidence loop."""

    def test_an_overloaded_model_gets_one_more_attempt_then_the_next_answers(self):
        client = self.make_client([gemini_status(503, "UNAVAILABLE")])

        reply = client.generate_content("q", schema=Answer)

        self.assertEqual(
            (reply.text, reply.provider),
            ("a fallback answer", LLMProvider.OPENAI),
        )
        self.assertEqual(self.requests(), (2, 1))
        # Every provider gets the schema in strict form: every object closed,
        # every property required, and no keyword beside a $ref, so the nested,
        # described, optional field is rewritten.
        self.assertEqual(self.primary.schemas[0], self.secondary.schemas[0])
        strict = self.secondary.schemas[0]
        source = strict["properties"]["source"]
        self.assertEqual(
            (strict["additionalProperties"], strict["required"]),
            (False, ["answer", "source"]),
        )
        self.assertNotIn("$ref", source)
        self.assertEqual(
            (source["additionalProperties"], source["required"]),
            (False, ["title", "page"]),
        )

    def test_a_block_goes_straight_to_the_next_model(self):
        client = self.make_client([LLMBlockedError("declined", reason="REFUSAL")])

        reply = client.generate_content("q")

        self.assertEqual(reply.provider, LLMProvider.OPENAI)
        self.assertEqual(self.requests(), (1, 1))

    def test_a_failure_another_model_cannot_fix_is_not_handed_off(self):
        client = self.make_client([gemini_status(400, "INVALID_ARGUMENT")])

        with self.assertRaises(genai_errors.ClientError):
            client.generate_content("q")

        self.assertEqual(self.requests(), (1, 0))

    def test_a_calls_effort_overrides_every_models_own(self):
        """A light call, like naming a conversation, asks for low effort
        whichever model ends up serving it."""
        client = self.make_client(
            [gemini_status(503, "UNAVAILABLE")],
            models=[
                GEMINI_DEFAULT,
                ModelEntry(LLMProvider.OPENAI, "openai-default", "high"),
            ],
        )

        client.generate_content("q", reasoning_effort="low")

        self.assertEqual(
            self.primary.requests + self.secondary.requests,
            [("gemini-default", "low")] * 2 + [("openai-default", "low")],
        )


class FailureClassificationTest(unittest.TestCase):
    def test_what_another_attempt_or_model_can_and_cannot_fix(self):
        """For each failure: whether the same model gets another attempt, and
        whether the role's next model is worth a try."""
        request = httpx2.Request("POST", "https://api")
        cases = [
            (gemini_status(503, "UNAVAILABLE"), True, True),
            (gemini_status(429, "RESOURCE_EXHAUSTED"), True, True),
            (gemini_status(400, "INVALID_ARGUMENT"), False, False),
            (sdk_status(openai.APIStatusError, 502), True, True),
            (sdk_status(openai.APIStatusError, 401), False, False),
            (sdk_status(anthropic.APIStatusError, 529), True, True),
            (dropped_connection(), True, True),
            (
                aiohttp.ClientPayloadError("Response payload is not completed"),
                True,
                True,
            ),
            (aiohttp.ServerDisconnectedError(), True, True),
            (TimeoutError(), True, True),
            (httpx2.PoolTimeout("no connection free"), True, True),
            (openai.APITimeoutError(request=request), True, True),
            (anthropic.APITimeoutError(request=request), True, True),
            (EmptyResponseError("no answer text"), True, True),
            (LLMBlockedError("recited", reason="RECITATION"), True, True),
            (LLMBlockedError("unsafe", reason="SAFETY"), False, True),
            (LLMBlockedError("declined", reason="REFUSAL"), False, True),
            (ValueError("bug"), False, False),
        ]
        for exc, retry, hand_off in cases:
            with self.subTest(exc=exc):
                self.assertEqual(
                    (is_provider_outage(exc), another_model_may_answer(exc)),
                    (retry, hand_off),
                )


class ModelConfigTest(unittest.TestCase):
    def env(self, **values: str):
        """The environment with only the given model lists and keys set."""
        unset = [
            *("LLM_DEFAULT_MODELS", "LLM_FAST_MODELS", "LLM_PAPER_MODELS"),
            *("GEMINI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"),
            *("META_BASE_URL", "META_API_KEY"),
        ]
        patcher = patch.dict(os.environ, values)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in set(unset) - set(values):
            os.environ.pop(name, None)

    def test_each_role_reads_its_models_in_order_from_env(self):
        self.env(
            LLM_DEFAULT_MODELS="gemini:gemini-3.8-flash, OpenAI:gpt-6.1-terra@High",
            LLM_FAST_MODELS="anthropic:claude-haiku-5-5@low,",
        )
        default = [
            ModelEntry(LLMProvider.GEMINI, "gemini-3.8-flash"),
            ModelEntry(LLMProvider.OPENAI, "gpt-6.1-terra", "high"),
        ]
        fast = [ModelEntry(LLMProvider.ANTHROPIC, "claude-haiku-5-5", "low")]
        # Single-paper chat runs on the default role's models, unless set.
        self.assertEqual(
            model_chains_from_env(),
            {
                ModelType.DEFAULT: default,
                ModelType.FAST: fast,
                ModelType.PAPER: default,
            },
        )

        os.environ["LLM_PAPER_MODELS"] = "openai:gpt-6.2-sol@medium"
        self.assertEqual(
            model_chains_from_env()[ModelType.PAPER],
            [ModelEntry(LLMProvider.OPENAI, "gpt-6.2-sol", "medium")],
        )

    def test_a_missing_or_malformed_role_refuses_to_start(self):
        cases = {
            "": "LLM_FAST_MODELS is not set",
            "gemini": "no model named",
            "my-llm:qwen-4": "invalid provider 'my-llm'",
            "gemini:gemini-3.8-flash@fast": "unknown reasoning effort 'fast'",
        }
        for fast, error in cases.items():
            with self.subTest(fast=fast):
                self.env(
                    LLM_DEFAULT_MODELS="gemini:gemini-3.8-flash", LLM_FAST_MODELS=fast
                )
                with self.assertRaisesRegex(ValueError, error):
                    BaseLLMClient()

    def test_only_the_providers_a_role_runs_on_need_a_key(self):
        self.env(
            GEMINI_API_KEY="test-key",
            LLM_DEFAULT_MODELS="gemini:gemini-3.8-flash",
            LLM_FAST_MODELS="gemini:gemini-3.5-flash-lite",
        )
        self.assertEqual(list(BaseLLMClient()._providers), [LLMProvider.GEMINI])

        os.environ["LLM_FAST_MODELS"] = "openai:gpt-6-luna"
        with self.assertRaisesRegex(ValueError, "OPENAI_API_KEY"):
            BaseLLMClient()

    def test_any_other_provider_is_served_from_its_base_url(self):
        """A provider without a client of its own runs over the Responses API
        from <NAME>_BASE_URL with <NAME>_API_KEY, and startup refuses one that
        has either unset."""
        self.env(
            GEMINI_API_KEY="test-key",
            LLM_DEFAULT_MODELS="gemini:gemini-3.8-flash",
            LLM_FAST_MODELS="meta:muse-ember-1.0",
        )
        with self.assertRaisesRegex(ValueError, "META_BASE_URL is required"):
            BaseLLMClient()

        os.environ["META_BASE_URL"] = "https://api.meta.ai/v1"
        with self.assertRaisesRegex(ValueError, "META_API_KEY is required"):
            BaseLLMClient()

        os.environ["META_API_KEY"] = "meta-key"
        meta = BaseLLMClient()._providers["meta"].client
        self.assertEqual(
            (str(meta.base_url), meta.api_key),
            ("https://api.meta.ai/v1/", "meta-key"),
        )

    def test_only_admins_see_which_models_the_server_runs(self):
        from app.api.message_api import message_router, operations
        from app.auth.dependencies import get_current_user
        from app.schemas.user import CurrentUser
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        app = FastAPI()
        app.include_router(message_router, prefix="/api/message")
        client = TestClient(app)
        responses = {}
        for is_admin in (False, True):
            user = CurrentUser(id=uuid.uuid4(), email="u@x.org", is_admin=is_admin)
            app.dependency_overrides[get_current_user] = lambda user=user: user
            with patch.object(
                operations,
                "models",
                {ModelType.DEFAULT: [OPENAI_DEFAULT], ModelType.FAST: [OPENAI_FAST]},
            ):
                responses[is_admin] = client.get("/api/message/models")

        self.assertEqual(responses[False].status_code, 403)
        self.assertEqual(
            responses[True].json(),
            {
                "default": [OPENAI_DEFAULT.as_dict()],
                "fast": [OPENAI_FAST.as_dict()],
            },
        )


class TurnUsageTest(unittest.IsolatedAsyncioTestCase):
    def test_every_provider_counts_cache_and_reasoning_within_the_totals(self):
        """The same call as each provider reports it: 1000 prompt tokens, 600
        of them read from cache, and 200 generated, 120 of them reasoning.
        Gemini counts thoughts apart from the answer; Anthropic leaves cached
        tokens out of input_tokens."""
        reported = {
            "gemini": LLMUsage.from_gemini(
                GenerateContentResponseUsageMetadata(
                    prompt_token_count=1000,
                    cached_content_token_count=600,
                    candidates_token_count=80,
                    thoughts_token_count=120,
                )
            ),
            "openai": LLMUsage.from_responses(ResponseUsage(**RESPONSES_USAGE)),
            "anthropic": LLMUsage.from_anthropic(
                anthropic.types.Usage(
                    input_tokens=100,
                    cache_read_input_tokens=600,
                    cache_creation_input_tokens=300,
                    output_tokens=200,
                    output_tokens_details={"thinking_tokens": 120},
                )
            ),
        }
        for provider, usage in reported.items():
            with self.subTest(provider=provider):
                self.assertEqual(
                    (
                        usage.input_tokens,
                        usage.cached_input_tokens,
                        usage.output_tokens,
                        usage.reasoning_tokens,
                    ),
                    (1000, 600, 200, 120),
                )
        self.assertEqual(reported["anthropic"].cache_write_tokens, 300)

        # Gemini leaves zero counts out: a cache miss with no thinking.
        miss = LLMUsage.from_gemini(
            GenerateContentResponseUsageMetadata(
                prompt_token_count=1000, candidates_token_count=200
            )
        )
        self.assertEqual(
            (miss.cached_input_tokens, miss.output_tokens, miss.reasoning_tokens),
            (0, 200, 0),
        )

    async def test_a_turn_is_charged_for_every_call_made_for_it(self):
        """A tool-loop step on a worker thread, on the fast role's model at
        another provider, then the streamed answer, whose every chunk reports
        the usage of the attempt so far. The first attempt only thinks and is
        sent again, and its tokens were spent too."""
        no_backoff(self)
        prompt = {"promptTokenCount": 1000, "cachedContentTokenCount": 600}
        thought = {"text": "Hm.", "thought": True}
        gemini_api = FakeAPI(
            sse(
                gemini(
                    thought, **prompt, candidatesTokenCount=0, thoughtsTokenCount=300
                )
            ),
            sse(
                gemini(
                    {"text": "The answer"},
                    finish=None,
                    **prompt,
                    candidatesTokenCount=5,
                    thoughtsTokenCount=100,
                ),
                gemini(
                    {"text": " is 42."},
                    **prompt,
                    candidatesTokenCount=40,
                    thoughtsTokenCount=100,
                ),
            ),
        )
        step_usage = {
            "input_tokens": 500,
            "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
            "output_tokens": 50,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": 550,
        }
        openai_api = FakeAPI(response(message("a step"), usage=step_usage))
        client = llm_client(
            gemini=gemini_provider(gemini_api), openai=openai_provider(openai_api)
        )
        client.models = {
            ModelType.DEFAULT: [GEMINI_DEFAULT],
            ModelType.FAST: [OPENAI_FAST],
        }

        meter = start_usage_meter()
        await asyncio.to_thread(client.generate_content, "q", model_type=ModelType.FAST)
        answer = await collect(
            client.send_message_stream(message="q", history=[], system_prompt="s")
        )

        self.assertEqual("".join(c.text for c in answer), "The answer is 42.")
        self.assertEqual(
            meter.usage,
            LLMUsage(
                input_tokens=2500,
                cached_input_tokens=1200,
                cache_write_tokens=0,
                output_tokens=490,
                reasoning_tokens=400,
            ),
        )
        self.assertEqual(
            (meter.llm_calls, meter.answer_provider, meter.answer_model),
            (2, "gemini", "gemini-default"),
        )


if __name__ == "__main__":
    unittest.main()
