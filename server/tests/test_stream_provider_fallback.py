"""What happens when the model behind an answer stream fails outright.

Gemini's own retries cover a blip: the SDK re-issues a 503, a dropped connection
is re-sent, a recitation or stray function call is re-sampled. When those run
out the failure used to reach the user as a dead turn, even though other models
were configured and idle. These tests hold the seam where the request is handed
down the role's list of models instead: the next model answers when one is
overloaded, rate-limited, or keeps landing on a verdict a fresh draw could
clear; whatever was already streamed is discarded first; and a failure a
different model cannot fix is raised as-is. Non-streaming generation, which the
multi-paper evidence loop runs on, is handed off the same way.

The config tests hold how each role's models are read from env, and that a
server set up wrong refuses to start instead of failing its first request.

The usage tests hold the token counts every provider reports to one meaning,
and check that a turn is charged for each call made on its behalf.
"""

import asyncio
import os
import unittest
import uuid
from types import SimpleNamespace
from typing import Optional
from unittest.mock import AsyncMock, patch

import aiohttp
import anthropic
import httpx
import httpx2
import openai
from app.llm.base import BaseLLMClient
from app.llm.model_config import ModelEntry, ModelType, model_chains_from_env
from app.llm.provider import GeminiProvider, LLMProvider, LLMResponse, StreamChunk
from app.llm.usage import LLMUsage, start_usage_meter
from app.llm.utils import (
    EmptyResponseError,
    LLMBlockedError,
    another_model_may_answer,
    is_provider_outage,
)
from google.genai import errors as genai_errors
from google.genai.types import FinishReason, GenerateContentResponseUsageMetadata
from openai.types.responses import ResponseUsage
from pydantic import BaseModel, Field


def gemini_status(code: int, status: str) -> genai_errors.APIError:
    payload = {"error": {"code": code, "status": status, "message": status}}
    cls = genai_errors.ServerError if code >= 500 else genai_errors.ClientError
    return cls(code, payload)


def sdk_status(cls, code: int):
    """An openai/anthropic APIStatusError carrying the given HTTP status."""
    response = httpx.Response(code, request=httpx.Request("POST", "https://api"))
    return cls("upstream", response=response, body=None)


class FakeProvider:
    """A provider whose stream plays back a script: text to yield, or an
    exception to raise at that point. A non-streaming call answers with the
    script's first item. A dict scripts each model separately."""

    def __init__(self, provider: LLMProvider, script):
        self.provider = provider
        self.script = script if isinstance(script, dict) else list(script)
        self.calls = 0
        self.requests: list[tuple[str, Optional[str]]] = []
        self.schemas = []
        self.usage: Optional[LLMUsage] = None

    def _play(self, model, reasoning_effort):
        self.calls += 1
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
        return LLMResponse(
            text=item, model=model, provider=self.provider, usage=self.usage
        )


GEMINI_DEFAULT = ModelEntry(LLMProvider.GEMINI, "gemini-default")
OPENAI_DEFAULT = ModelEntry(LLMProvider.OPENAI, "openai-default")
OPENAI_FAST = ModelEntry(LLMProvider.OPENAI, "openai-fast")


class ScriptedProviders:
    def make_client(
        self,
        primary_script,
        fallback_script=("a fallback answer",),
        default_models=(GEMINI_DEFAULT, OPENAI_DEFAULT),
    ) -> BaseLLMClient:
        # __init__ builds live provider clients from API keys; the seam under
        # test sits above that.
        client = BaseLLMClient.__new__(BaseLLMClient)
        client.models = {
            ModelType.DEFAULT: list(default_models),
            ModelType.FAST: [OPENAI_FAST],
        }
        self.primary = FakeProvider(LLMProvider.GEMINI, primary_script)
        self.secondary = FakeProvider(LLMProvider.OPENAI, fallback_script)
        client._providers = {
            LLMProvider.GEMINI: self.primary,
            LLMProvider.OPENAI: self.secondary,
        }
        return client


class AnswerStreamFallbackTest(ScriptedProviders, unittest.IsolatedAsyncioTestCase):
    async def stream(self, client, **kwargs):
        return [
            chunk
            async for chunk in client.send_message_stream(
                message="q", history=[], system_prompt="s", **kwargs
            )
        ]

    async def test_overloaded_primary_is_answered_by_the_fallback(self):
        client = self.make_client([gemini_status(503, "UNAVAILABLE")])

        with patch("app.llm.base.track_event") as track_event:
            chunks = await self.stream(client)

        self.assertEqual(
            [(c.text, c.provider, c.is_restart) for c in chunks],
            [("a fallback answer", LLMProvider.OPENAI, False)],
        )
        self.assertEqual((self.primary.calls, self.secondary.calls), (1, 1))
        event, props = track_event.call_args.args
        self.assertEqual(event, "llm_stream_fallback")
        self.assertEqual(
            (props["from_provider"], props["to_provider"]), ("gemini", "openai")
        )

    async def test_partial_answer_is_discarded_before_the_fallback_answers(self):
        """The primary streamed half an answer, then kept emitting a stray
        function call until its re-samples ran out. Another model cannot
        continue that half, so the consumer is told to drop it first."""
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
        self.assertEqual((self.primary.calls, self.secondary.calls), (1, 1))

    async def test_our_own_bugs_are_not_handed_to_another_provider(self):
        client = self.make_client([ValueError("paper not found")])

        with self.assertRaises(ValueError):
            await self.stream(client)

        self.assertEqual(self.secondary.calls, 0)

    async def test_without_a_fallback_the_failure_surfaces(self):
        client = self.make_client(
            [gemini_status(503, "UNAVAILABLE")], default_models=[GEMINI_DEFAULT]
        )

        with self.assertRaises(genai_errors.ServerError):
            await self.stream(client)

    async def test_the_role_s_models_are_tried_in_order_each_at_its_effort(self):
        """Two models on one provider, then another provider. An outage often
        hits one model and spares its sibling, so a second model on the same
        provider is worth a try before leaving it."""
        client = self.make_client(
            {
                "lite": [gemini_status(503, "UNAVAILABLE")],
                "flash": [gemini_status(429, "RESOURCE_EXHAUSTED")],
            },
            default_models=[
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

    async def test_a_failing_fallback_surfaces_its_own_error(self):
        client = self.make_client(
            [gemini_status(503, "UNAVAILABLE")],
            fallback_script=[sdk_status(openai.APIStatusError, 502)],
        )

        with self.assertRaises(openai.APIStatusError):
            await self.stream(client)

        self.assertEqual((self.primary.calls, self.secondary.calls), (1, 1))


class Source(BaseModel):
    title: str
    page: Optional[int] = None


class Answer(BaseModel):
    answer: str
    source: Source = Field(description="Where the answer comes from.")


class GenerateContentFallbackTest(ScriptedProviders, unittest.TestCase):
    """The same handoff for a single non-streamed generation, e.g. one step
    of the evidence loop."""

    def test_overloaded_primary_is_answered_by_the_fallback(self):
        """A model gets one more attempt, and no more, before the next one
        answers."""
        client = self.make_client([gemini_status(503, "UNAVAILABLE")])

        with patch("time.sleep"):
            response = client.generate_content("q", schema=Answer)

        self.assertEqual(
            (response.text, response.provider),
            ("a fallback answer", LLMProvider.OPENAI),
        )
        self.assertEqual((self.primary.calls, self.secondary.calls), (2, 1))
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

    def test_an_empty_answer_is_answered_by_the_fallback(self):
        client = self.make_client([])
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            gemini = GeminiProvider()
        # Gemini spent its whole output budget thinking and answered nothing.
        thought_only = SimpleNamespace(
            text=None,
            function_calls=None,
            prompt_feedback=None,
            candidates=[
                SimpleNamespace(
                    finish_reason=FinishReason.MAX_TOKENS,
                    content=SimpleNamespace(parts=[SimpleNamespace(thought=True)]),
                )
            ],
        )
        gemini._client = SimpleNamespace(
            models=SimpleNamespace(generate_content=lambda **kwargs: thought_only)
        )
        client._providers[LLMProvider.GEMINI] = gemini

        with patch("time.sleep"):
            response = client.generate_content("q")

        self.assertEqual(
            (response.text, response.provider),
            ("a fallback answer", LLMProvider.OPENAI),
        )

    def test_a_call_s_effort_overrides_every_model_s_own(self):
        """A light call, like naming a conversation, asks for low effort
        whichever model ends up serving it."""
        client = self.make_client(
            [gemini_status(503, "UNAVAILABLE")],
            default_models=[
                GEMINI_DEFAULT,
                ModelEntry(LLMProvider.OPENAI, "openai-default", "high"),
            ],
        )

        with patch("time.sleep"):
            client.generate_content("q", reasoning_effort="low")

        self.assertEqual(
            self.primary.requests + self.secondary.requests,
            [("gemini-default", "low")] * 2 + [("openai-default", "low")],
        )

    def test_a_refusal_goes_straight_to_the_next_model(self):
        client = self.make_client([LLMBlockedError("declined", reason="REFUSAL")])

        response = client.generate_content("q")

        self.assertEqual(response.provider, LLMProvider.OPENAI)
        self.assertEqual((self.primary.calls, self.secondary.calls), (1, 1))

    def test_a_failure_another_provider_cannot_fix_is_not_handed_off(self):
        client = self.make_client([gemini_status(400, "INVALID_ARGUMENT")])

        with self.assertRaises(genai_errors.ClientError):
            client.generate_content("q")

        self.assertEqual((self.primary.calls, self.secondary.calls), (1, 0))


class ProviderOutageClassificationTest(unittest.TestCase):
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
            (httpx2.RemoteProtocolError("incomplete chunked read"), True, True),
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
    def test_each_role_reads_its_models_in_order_from_env(self):
        env = {
            "LLM_DEFAULT_MODELS": "gemini:gemini-3.8-flash, OpenAI:gpt-6.1-terra@High",
            "LLM_FAST_MODELS": "anthropic:claude-haiku-5-5@low,",
        }
        default = [
            ModelEntry(LLMProvider.GEMINI, "gemini-3.8-flash"),
            ModelEntry(LLMProvider.OPENAI, "gpt-6.1-terra", "high"),
        ]
        fast = [ModelEntry(LLMProvider.ANTHROPIC, "claude-haiku-5-5", "low")]
        with patch.dict(os.environ, env):
            os.environ.pop("LLM_PAPER_MODELS", None)
            chains = model_chains_from_env()
            # Single-paper chat runs on the default role's models, unless set.
            self.assertEqual(
                chains,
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
        valid = "gemini:gemini-3.8-flash"
        cases = {
            "": "LLM_FAST_MODELS is not set",
            "gemini": "no model named",
            "my-llm:qwen-4": "invalid provider 'my-llm'",
            "gemini:gemini-3.8-flash@fast": "unknown reasoning effort 'fast'",
        }
        for fast, error in cases.items():
            with self.subTest(fast=fast), patch.dict(
                os.environ, {"LLM_DEFAULT_MODELS": valid, "LLM_FAST_MODELS": fast}
            ):
                with self.assertRaisesRegex(ValueError, error):
                    BaseLLMClient()

    def test_only_the_providers_a_role_runs_on_need_a_key(self):
        env = {
            "GEMINI_API_KEY": "test-key",
            "LLM_DEFAULT_MODELS": "gemini:gemini-3.8-flash",
            "LLM_FAST_MODELS": "gemini:gemini-3.5-flash-lite",
        }
        with patch.dict(os.environ, env):
            os.environ.pop("OPENAI_API_KEY", None)
            os.environ.pop("ANTHROPIC_API_KEY", None)
            self.assertEqual(list(BaseLLMClient()._providers), [LLMProvider.GEMINI])

            os.environ["LLM_FAST_MODELS"] = "openai:gpt-6-luna"
            with self.assertRaisesRegex(ValueError, "OPENAI_API_KEY"):
                BaseLLMClient()

    def test_any_other_provider_is_served_from_its_base_url(self):
        """A provider without a client of its own runs over the Responses API
        from <NAME>_BASE_URL with <NAME>_API_KEY, and startup refuses one that
        has either unset."""
        env = {
            "GEMINI_API_KEY": "test-key",
            "LLM_DEFAULT_MODELS": "gemini:gemini-3.8-flash",
            "LLM_FAST_MODELS": "meta:muse-ember-1.0",
        }
        with patch.dict(os.environ, env):
            for var in ("META_BASE_URL", "META_API_KEY"):
                os.environ.pop(var, None)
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


if __name__ == "__main__":
    unittest.main()


class ConfiguredModelsEndpointTest(unittest.TestCase):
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


class TurnUsageTest(ScriptedProviders, unittest.IsolatedAsyncioTestCase):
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
            "openai": LLMUsage.from_responses(
                ResponseUsage(
                    input_tokens=1000,
                    input_tokens_details={
                        "cached_tokens": 600,
                        "cache_write_tokens": 0,
                    },
                    output_tokens=200,
                    output_tokens_details={"reasoning_tokens": 120},
                    total_tokens=1200,
                )
            ),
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
        resampled, and its tokens were spent too."""
        client = self.make_client([])
        self.secondary.usage = LLMUsage(
            input_tokens=500, cached_input_tokens=0, output_tokens=50
        )
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            gemini = GeminiProvider()

        def chunk(text, candidates, thoughts):
            return SimpleNamespace(
                text=text,
                candidates=[],
                usage_metadata=GenerateContentResponseUsageMetadata(
                    prompt_token_count=1000,
                    cached_content_token_count=600,
                    candidates_token_count=candidates,
                    thoughts_token_count=thoughts,
                ),
            )

        attempts = iter(
            [
                [chunk(None, None, 300)],
                [chunk("The answer", 5, 100), chunk(" is 42.", 40, 100)],
            ]
        )

        async def generate_content_stream(**kwargs):
            async def gen():
                for item in next(attempts):
                    yield item

            return gen()

        gemini._client = SimpleNamespace(
            aio=SimpleNamespace(
                models=SimpleNamespace(generate_content_stream=generate_content_stream)
            )
        )
        client._providers[LLMProvider.GEMINI] = gemini

        meter = start_usage_meter()
        await asyncio.to_thread(client.generate_content, "q", model_type=ModelType.FAST)
        with patch.object(asyncio, "sleep", AsyncMock()):
            answer = [
                c.text
                async for c in client.send_message_stream(
                    message="q", history=[], system_prompt="s"
                )
            ]

        self.assertEqual("".join(answer), "The answer is 42.")
        self.assertEqual(
            meter.usage,
            LLMUsage(
                input_tokens=2500,
                cached_input_tokens=1200,
                output_tokens=490,
                reasoning_tokens=400,
            ),
        )
        self.assertEqual(
            (meter.llm_calls, meter.answer_provider, meter.answer_model),
            (2, "gemini", "gemini-default"),
        )
