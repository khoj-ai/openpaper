"""What happens when the provider behind an answer stream fails outright.

Gemini's own retries cover a blip: the SDK re-issues a 503, a dropped connection
is re-sent, a recitation or stray function call is re-sampled. When those run
out the failure used to reach the user as a dead turn, even though two other
providers were configured and idle. These tests hold the seam where the request
is handed to one of them instead: the fallback answers when the primary is
overloaded, rate-limited, or keeps landing on a verdict a fresh draw could
clear; whatever the primary already streamed is discarded first; and a failure
a different provider cannot fix is raised as-is. Non-streaming generation, which
the multi-paper evidence loop runs on, is handed off the same way.

The usage tests hold the token counts every provider reports to one meaning,
and check that a turn is charged for each call made on its behalf.
"""

import asyncio
import os
import unittest
from types import SimpleNamespace
from typing import Optional
from unittest.mock import AsyncMock, patch

import aiohttp
import anthropic
import httpx
import openai
from app.llm.base import BaseLLMClient, _fallback_provider_from_env
from app.llm.provider import GeminiProvider, LLMProvider, LLMResponse, StreamChunk
from app.llm.usage import LLMUsage, start_usage_meter
from app.llm.utils import EmptyResponseError, LLMBlockedError, is_provider_outage
from google.genai import errors as genai_errors
from google.genai.types import FinishReason, GenerateContentResponseUsageMetadata
from openai.types.completion_usage import (
    CompletionTokensDetails,
    CompletionUsage,
    PromptTokensDetails,
)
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
    script's first item."""

    def __init__(self, provider: LLMProvider, script):
        self.provider = provider
        self.script = list(script)
        self.calls = 0
        self.schemas = []
        self.usage: Optional[LLMUsage] = None

    def get_default_model(self) -> str:
        return f"{self.provider.value}-default"

    def get_fast_model(self) -> str:
        return f"{self.provider.value}-fast"

    async def send_message_stream(
        self, model, message, history, system_prompt, file=None, **kwargs
    ):
        self.calls += 1
        for item in self.script:
            if isinstance(item, BaseException):
                raise item
            yield StreamChunk(text=item, model=model, provider=self.provider)

    def generate_content(self, model, contents, schema=None, **kwargs):
        self.calls += 1
        self.schemas.append(schema)
        item = self.script[0]
        if isinstance(item, BaseException):
            raise item
        return LLMResponse(
            text=item, model=model, provider=self.provider, usage=self.usage
        )


class ScriptedProviders:
    def make_client(
        self,
        primary_script,
        fallback_script=("a fallback answer",),
        fallback=LLMProvider.OPENAI,
    ) -> BaseLLMClient:
        # __init__ builds live provider clients from API keys; the seam under
        # test sits above that.
        client = BaseLLMClient.__new__(BaseLLMClient)
        client.default_provider = LLMProvider.GEMINI
        client.fallback_provider = fallback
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

    async def test_stable_block_is_not_handed_to_another_provider(self):
        client = self.make_client([LLMBlockedError("unsafe", reason="SAFETY")])

        with self.assertRaises(LLMBlockedError):
            await self.stream(client)

        self.assertEqual(self.secondary.calls, 0)

    async def test_our_own_bugs_are_not_handed_to_another_provider(self):
        client = self.make_client([ValueError("paper not found")])

        with self.assertRaises(ValueError):
            await self.stream(client)

        self.assertEqual(self.secondary.calls, 0)

    async def test_without_a_fallback_the_failure_surfaces(self):
        client = self.make_client([gemini_status(503, "UNAVAILABLE")], fallback=None)

        with self.assertRaises(genai_errors.ServerError):
            await self.stream(client)

    async def test_the_fallback_provider_is_not_retried_on_itself(self):
        """The user picked the fallback provider explicitly and it is down.
        There is nowhere else to go, and re-sending to the same provider would
        only fail the same way."""
        client = self.make_client(
            [], fallback_script=[sdk_status(openai.APIStatusError, 503)]
        )

        with self.assertRaises(openai.APIStatusError):
            await self.stream(client, provider=LLMProvider.OPENAI)

        self.assertEqual((self.primary.calls, self.secondary.calls), (0, 1))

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
        client = self.make_client([gemini_status(503, "UNAVAILABLE")])

        response = client.generate_content("q", schema=Answer)

        self.assertEqual(
            (response.text, response.provider),
            ("a fallback answer", LLMProvider.OPENAI),
        )
        self.assertEqual((self.primary.calls, self.secondary.calls), (1, 1))
        # Gemini gets the class as written. OpenAI's strict structured output
        # needs every object closed, every property required, and no keyword
        # beside a $ref, so the nested, described, optional field is rewritten.
        self.assertIs(self.primary.schemas[0], Answer)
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

        response = client.generate_content("q")

        self.assertEqual(
            (response.text, response.provider),
            ("a fallback answer", LLMProvider.OPENAI),
        )

    def test_a_failure_another_provider_cannot_fix_is_not_handed_off(self):
        client = self.make_client([gemini_status(400, "INVALID_ARGUMENT")])

        with self.assertRaises(genai_errors.ClientError):
            client.generate_content("q")

        self.assertEqual(self.secondary.calls, 0)


class ProviderOutageClassificationTest(unittest.TestCase):
    def test_what_another_provider_can_and_cannot_fix(self):
        cases = [
            (gemini_status(503, "UNAVAILABLE"), True),
            (gemini_status(429, "RESOURCE_EXHAUSTED"), True),
            (gemini_status(400, "INVALID_ARGUMENT"), False),
            (sdk_status(openai.APIStatusError, 502), True),
            (sdk_status(openai.APIStatusError, 401), False),
            (sdk_status(anthropic.APIStatusError, 529), True),
            (httpx.RemoteProtocolError("incomplete chunked read"), True),
            (aiohttp.ClientPayloadError("Response payload is not completed"), True),
            (aiohttp.ServerDisconnectedError(), True),
            (EmptyResponseError("no answer text"), True),
            (LLMBlockedError("recited", reason="RECITATION"), True),
            (LLMBlockedError("unsafe", reason="SAFETY"), False),
            (ValueError("bug"), False),
        ]
        for exc, expected in cases:
            with self.subTest(exc=exc):
                self.assertIs(is_provider_outage(exc), expected)


class FallbackProviderConfigTest(unittest.TestCase):
    def test_defaults_to_openai_and_can_be_switched_off(self):
        with patch.dict(os.environ):
            os.environ.pop("LLM_FALLBACK_PROVIDER", None)
            self.assertEqual(_fallback_provider_from_env(), LLMProvider.OPENAI)
        with patch.dict(os.environ, {"LLM_FALLBACK_PROVIDER": "anthropic"}):
            self.assertEqual(_fallback_provider_from_env(), LLMProvider.ANTHROPIC)
        with patch.dict(os.environ, {"LLM_FALLBACK_PROVIDER": ""}):
            self.assertIsNone(_fallback_provider_from_env())


if __name__ == "__main__":
    unittest.main()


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
            "openai": LLMUsage.from_openai(
                CompletionUsage(
                    prompt_tokens=1000,
                    completion_tokens=200,
                    total_tokens=1200,
                    prompt_tokens_details=PromptTokensDetails(cached_tokens=600),
                    completion_tokens_details=CompletionTokensDetails(
                        reasoning_tokens=120
                    ),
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
        """A tool-loop step on a worker thread, then the streamed answer, whose
        every chunk reports the usage of the attempt so far. The first attempt
        only thinks and is resampled, and its tokens were spent too."""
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
        await asyncio.to_thread(
            client.generate_content, "q", provider=LLMProvider.OPENAI
        )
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
            (2, "gemini", gemini.get_default_model()),
        )
