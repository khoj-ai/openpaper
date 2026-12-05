"""Each provider's adapter, with only the provider's HTTP API faked.

What a call puts on the wire for Gemini, Claude and the Responses API (the
conversation, the paper, tools, schema, reasoning effort and cache
breakpoints), what it reads back from a reply or an event stream, and what it
makes of a reply that is not an answer: a draw worth taking again, a block
for the role's next model, or a connection that dropped.
"""

import base64
import json
import os
import unittest
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import patch

import openai
from app.database.models import Message
from app.llm import utils
from app.llm.model_config import ModelEntry
from app.llm.provider import FileContent, LLMProvider, OpenAIProvider, TextContent
from app.llm.usage import LLMUsage
from app.llm.utils import EmptyResponseError, LLMBlockedError
from tests.fakes import (
    REASONING,
    RESPONSES_USAGE,
    SEARCH,
    Dropped,
    FakeAPI,
    Paced,
    call,
    claude,
    claude_events,
    claude_provider,
    completed,
    delta,
    gemini,
    gemini_provider,
    llm_client,
    message,
    meta_provider,
    no_backoff,
    openai_provider,
    response,
    sse,
    thinking,
)

GEMINI = ModelEntry(LLMProvider.GEMINI, "gemini-3.8-flash")
CLAUDE = ModelEntry(LLMProvider.ANTHROPIC, "claude-haiku-5-5")
OPENAI = ModelEntry(LLMProvider.OPENAI, "gpt-6-luna")
META = ModelEntry("meta", "muse-ember-1.0")

PDF = FileContent(data=b"%PDF-1.7", mime_type="application/pdf")
PDF_BASE64 = base64.b64encode(PDF.data).decode()

# An earlier turn of a chat, its answer saved with the passage it cited.
HISTORY = [
    Message(role="user", content="What does it measure?", references=None),
    Message(
        role="assistant",
        content="Accuracy [^1].",
        references={"citations": [{"key": 1, "reference": '"We measure accuracy."'}]},
    ),
]
CITED_ANSWER = (
    "Accuracy [^1].\n\n"
    '---EVIDENCE---\n@cite[1]\n"We measure accuracy."\n---END-EVIDENCE---'
)
QUESTION = [TextContent(text="And how accurate is it?")]

ANSWER_SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "string"}},
    "required": ["answer"],
    "additionalProperties": False,
}


async def collect(stream: Any) -> list:
    return [chunk async for chunk in stream]


def answer(chunks: list) -> List[tuple]:
    """The text chunks of a stream, and where it started over."""
    return [(c.text, c.is_restart) for c in chunks if c.text or c.is_restart]


class AdapterTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        no_backoff(self)


class GeminiRequestTest(AdapterTestCase):
    def test_a_generation_carries_the_conversation_tools_schema_and_effort(self):
        api = FakeAPI(
            gemini(
                {"text": "Weighing it.", "thought": True},
                {"text": '{"answer": "91%"}'},
                thoughtsTokenCount=7,
                cachedContentTokenCount=3,
            )
        )

        reply = gemini_provider(api).generate_content(
            "gemini-4-carbon",
            QUESTION,
            system_prompt="Answer from the paper.",
            history=HISTORY,
            function_declarations=[SEARCH],
            tool_choice="none",
            enable_thinking=True,
            schema=ANSWER_SCHEMA,
            reasoning_effort="max",
        )

        self.assertEqual(api.paths, ["v1/models/gemini-4-carbon:generateContent"])
        (sent,) = api.requests
        # An earlier answer goes back with the passages it cited.
        self.assertEqual(
            [(c["role"], c["parts"][0]["text"]) for c in sent["contents"]],
            [
                ("user", "What does it measure?"),
                ("model", CITED_ANSWER),
                ("user", "And how accurate is it?"),
            ],
        )
        self.assertEqual(
            sent["systemInstruction"]["parts"], [{"text": "Answer from the paper."}]
        )
        # The tool stays declared, as JSON Schema, though it may not be called.
        (declaration,) = sent["tools"][0]["functionDeclarations"]
        self.assertEqual(
            (declaration["name"], declaration["parameters_json_schema"]),
            ("search", SEARCH["parameters"]),
        )
        self.assertEqual(
            sent["toolConfig"], {"functionCallingConfig": {"mode": "NONE"}}
        )
        # The SDK does not list the level MAX, and sends it as given.
        self.assertEqual(
            sent["generationConfig"],
            {
                "responseMimeType": "application/json",
                "responseJsonSchema": ANSWER_SCHEMA,
                "thinkingConfig": {"include_thoughts": True, "thinking_level": "MAX"},
            },
        )
        self.assertEqual(
            (reply.text, reply.thinking), ('{"answer": "91%"}', "Weighing it.")
        )
        # Thoughts are output too, and the cached tokens part of the prompt.
        self.assertEqual(
            reply.usage,
            LLMUsage(
                input_tokens=10,
                cached_input_tokens=3,
                output_tokens=12,
                reasoning_tokens=7,
            ),
        )

    async def test_a_stream_leads_with_the_paper(self):
        api = FakeAPI(
            sse(
                gemini({"text": "It is "}, finish=None),
                gemini({"text": "91%."}, thoughtsTokenCount=7),
            )
        )

        chunks = await collect(
            gemini_provider(api).send_message_stream(
                "gemini-3.8-flash",
                QUESTION,
                HISTORY,
                "Answer from the paper.",
                file=PDF,
                reasoning_effort="low",
            )
        )

        self.assertEqual(
            api.paths, ["v1/models/gemini-3.8-flash:streamGenerateContent?alt=sse"]
        )
        (sent,) = api.requests
        # The paper comes first, ahead of the history, so every turn of the
        # conversation shares the longest prefix there is to cache.
        paper, *conversation = sent["contents"]
        self.assertEqual(
            paper["parts"],
            [{"inlineData": {"data": PDF_BASE64, "mime_type": "application/pdf"}}],
        )
        self.assertEqual([c["role"] for c in conversation], ["user", "model", "user"])
        self.assertEqual(
            sent["generationConfig"], {"thinkingConfig": {"thinking_level": "LOW"}}
        )
        self.assertEqual(answer(chunks), [("It is ", False), ("91%.", False)])
        # Each chunk reports the usage so far; the stream's is its last.
        self.assertEqual(
            chunks[-1].usage,
            LLMUsage(
                input_tokens=10,
                cached_input_tokens=0,
                output_tokens=12,
                reasoning_tokens=7,
            ),
        )


class GeminiVerdictTest(AdapterTestCase):
    """A reply can finish without an answer. A recitation or a malformed
    function call belongs to the draw, and another draw usually clears it. A
    safety verdict belongs to the request, and is the next model's to answer.
    Output spent on thoughts alone is an empty answer, worth one more try."""

    def test_a_recitation_is_drawn_again_and_a_safety_block_is_not(self):
        api = FakeAPI(gemini(finish="RECITATION"), gemini({"text": "Narrated."}))
        client = llm_client(GEMINI, gemini=gemini_provider(api))

        self.assertEqual(client.generate_content("Narrate it.").text, "Narrated.")

        api = FakeAPI(gemini(finish="SAFETY"), gemini({"text": "Narrated."}))
        client = llm_client(GEMINI, gemini=gemini_provider(api))

        with self.assertRaises(LLMBlockedError) as blocked:
            client.generate_content("Narrate it.")
        self.assertEqual((blocked.exception.reason, len(api.requests)), ("SAFETY", 1))

    def test_an_answer_of_thoughts_alone_goes_to_the_next_model(self):
        thought_only = gemini({"text": "Hm.", "thought": True}, finish="MAX_TOKENS")
        gemini_api = FakeAPI(thought_only, thought_only)
        openai_api = FakeAPI(response(message("91%.")))
        client = llm_client(
            GEMINI,
            OPENAI,
            gemini=gemini_provider(gemini_api),
            openai=openai_provider(openai_api),
        )

        reply = client.generate_content("How accurate is it?")

        self.assertEqual((reply.text, reply.provider), ("91%.", LLMProvider.OPENAI))
        self.assertEqual(len(gemini_api.requests), 2)

    async def stream(self, *replies: Any) -> list:
        self.api = FakeAPI(*replies)
        return await collect(
            gemini_provider(self.api).send_message_stream(
                "gemini-3.8-flash", "How accurate is it?", [], "Answer from the paper."
            )
        )

    async def test_a_streamed_draw_that_went_wrong_is_taken_again(self):
        for reason in ("MALFORMED_FUNCTION_CALL", "RECITATION"):
            with self.subTest(reason=reason):
                chunks = await self.stream(
                    sse(gemini(finish=reason)), sse(gemini({"text": "91%."}))
                )

                self.assertEqual([c.text for c in chunks if c.text], ["91%."])
                self.assertEqual(len(self.api.requests), 2)

    async def test_a_safety_block_ends_the_stream_whatever_came_before_it(self):
        cut_off = sse(gemini({"text": "It is"}, finish=None), gemini(finish="SAFETY"))
        for name, body in (("at once", sse(gemini(finish="SAFETY"))), ("cut", cut_off)):
            with self.subTest(blocked=name):
                with self.assertRaises(LLMBlockedError) as blocked:
                    await self.stream(body, sse(gemini({"text": "91%."})))

                self.assertEqual(
                    (blocked.exception.reason, len(self.api.requests)), ("SAFETY", 1)
                )

    async def test_a_stream_of_thoughts_alone_is_not_an_answer(self):
        thought_only = sse(
            gemini({"text": "Hm.", "thought": True}, finish="MAX_TOKENS")
        )

        with self.assertRaises(EmptyResponseError):
            await self.stream(thought_only, thought_only)


class ClaudeRequestTest(AdapterTestCase):
    async def test_a_stream_sends_the_chat_and_reads_its_events(self):
        usage = {
            "input_tokens": 100,
            "cache_read_input_tokens": 600,
            "cache_creation_input_tokens": 300,
            "output_tokens": 200,
        }
        api = FakeAPI(
            sse(
                *claude_events(
                    thinking("sig-1"),
                    {"type": "text", "text": "It is 91%."},
                    usage=usage,
                )
            )
        )

        chunks = await collect(
            claude_provider(api).send_message_stream(
                "claude-haiku-5-5",
                QUESTION,
                HISTORY,
                "Answer from the paper.",
                file=PDF,
                reasoning_effort="high",
            )
        )

        self.assertEqual(api.paths, ["v1/messages"])
        (sent,) = api.requests
        self.assertEqual(
            (sent["stream"], sent["model"], sent["output_config"]),
            (True, "claude-haiku-5-5", {"effort": "high"}),
        )
        cached = {"cache_control": {"type": "ephemeral"}}
        self.assertEqual(
            sent["system"],
            [{"type": "text", "text": "Answer from the paper.", **cached}],
        )
        # The paper leads the first message, and the history ends on a
        # breakpoint, so the next turn reads both from the cache. The new
        # question is not part of what that turn will share.
        document = {
            "type": "base64",
            "media_type": "application/pdf",
            "data": PDF_BASE64,
        }
        self.assertEqual(
            sent["messages"],
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "document", "source": document, **cached},
                        {"type": "text", "text": "What does it measure?"},
                    ],
                },
                {
                    "role": "assistant",
                    "content": [{"type": "text", "text": CITED_ANSWER, **cached}],
                },
                {
                    "role": "user",
                    "content": [{"type": "text", "text": "And how accurate is it?"}],
                },
            ],
        )
        # The text deltas are the answer; the thinking is not shown.
        self.assertEqual("".join(c.text for c in chunks), "It is 91%.")
        # Claude counts what it read from and wrote to the cache apart from
        # its input tokens.
        self.assertEqual(
            chunks[-1].usage,
            LLMUsage(
                input_tokens=1000,
                cached_input_tokens=600,
                cache_write_tokens=300,
                output_tokens=200,
            ),
        )

    def test_a_request_stays_within_the_four_cache_breakpoints_claude_allows(self):
        def breakpoints(node: Any) -> int:
            if isinstance(node, dict):
                return ("cache_control" in node) + sum(map(breakpoints, node.values()))
            if isinstance(node, list):
                return sum(map(breakpoints, node))
            return 0

        api = FakeAPI(claude({"type": "text", "text": "It is 91%."}))

        claude_provider(api).generate_content(
            "claude-haiku-5-5",
            [PDF, *QUESTION],
            system_prompt="Answer from the paper.",
            history=HISTORY,
            function_declarations=[SEARCH],
        )

        # The system prompt, the paper, the history and, in a tool loop, the
        # whole request.
        (sent,) = api.requests
        self.assertEqual(breakpoints(sent), 4)
        self.assertEqual(sent["cache_control"], {"type": "ephemeral"})
        self.assertEqual(breakpoints(sent["messages"][-1]["content"][-1]), 0)
        (tool,) = sent["tools"]
        self.assertEqual(
            (tool["strict"], tool["input_schema"]["required"]),
            (True, ["query", "limit"]),
        )

    def test_a_generation_shows_its_thinking_or_keeps_its_effort_low(self):
        api = FakeAPI(
            claude(thinking("sig-1"), {"type": "text", "text": '{"answer": "91%"}'}),
            claude({"type": "text", "text": "Accuracy of a classifier"}),
        )
        provider = claude_provider(api)

        reply = provider.generate_content(
            "claude-haiku-5-5", "q", enable_thinking=True, schema=ANSWER_SCHEMA
        )
        provider.generate_content("claude-haiku-5-5", "Name this conversation.")

        thought, plain = api.requests
        self.assertEqual(
            (thought["thinking"], thought["output_config"]),
            (
                {"type": "adaptive", "display": "summarized"},
                {"format": {"type": "json_schema", "schema": ANSWER_SCHEMA}},
            ),
        )
        self.assertEqual(
            (reply.text, reply.thinking), ('{"answer": "91%"}', "Search both.")
        )
        # Claude thinks by default, and some models can't be told not to, so
        # a call that doesn't want thinking asks for little of it.
        self.assertNotIn("thinking", plain)
        self.assertEqual(plain["output_config"], {"effort": "low"})

    async def test_a_refusal_mid_answer_goes_to_the_next_model(self):
        claude_api = FakeAPI(
            sse(
                *claude_events(
                    {"type": "text", "text": "I can't"}, stop_reason="refusal"
                )
            )
        )
        openai_api = FakeAPI(sse(delta("91%."), completed(message("91%."))))
        client = llm_client(
            CLAUDE,
            OPENAI,
            anthropic=claude_provider(claude_api),
            openai=openai_provider(openai_api),
        )

        chunks = await collect(
            client.send_message_stream(message="q", history=[], system_prompt="s")
        )

        # What the refusal cut short is taken back before the answer.
        self.assertEqual(answer(chunks)[-2:], [("", True), ("91%.", False)])
        self.assertEqual(len(claude_api.requests), 1)


class ResentStreamTest(AdapterTestCase):
    """What gets an answer stream sent again to the same model."""

    async def test_an_overloaded_provider_is_asked_once_more(self):
        """A provider that is overloaded or rate-limiting turns the request
        away before any of it streams, each SDK with an error of its own."""
        cases: Dict[str, tuple] = {
            "gemini": (gemini_provider, 429, sse(gemini({"text": "91%."}))),
            "claude": (
                claude_provider,
                529,
                sse(*claude_events({"type": "text", "text": "91%."})),
            ),
            "openai": (
                openai_provider,
                503,
                sse(delta("91%."), completed(message("91%."))),
            ),
        }
        for name, (make_provider, status, stream) in cases.items():
            with self.subTest(provider=name):
                api = FakeAPI(status, stream)

                chunks = await collect(
                    make_provider(api).send_message_stream("m", "q", [], "s")
                )

                self.assertEqual("".join(c.text for c in chunks), "91%.")
                self.assertEqual(len(api.requests), 2)

    async def test_an_answer_cut_off_mid_stream_is_sent_again(self):
        """Each SDK reports a connection that dies mid-body in its own way.
        All of them count as the stream dropping: the request is sent again,
        and the reader told to discard the half it has."""
        cases: Dict[str, tuple] = {
            # Gemini streams over aiohttp, the other two over httpx2.
            "gemini": (
                gemini_provider,
                [gemini({"text": "It is "}, finish=None), gemini({"text": "91%."})],
            ),
            "claude": (
                claude_provider,
                claude_events({"type": "text", "text": "It is 91%."}),
            ),
            "openai": (
                openai_provider,
                [delta("It is "), delta("91%."), completed(message("It is 91%."))],
            ),
        }
        for name, (make_provider, events) in cases.items():
            with self.subTest(provider=name):
                cut = next(i for i, e in enumerate(events) if "It is" in str(e)) + 1
                api = FakeAPI(Dropped(sse(*events[:cut])), sse(*events))

                chunks = await collect(
                    make_provider(api).send_message_stream("m", "q", [], "s")
                )

                self.assertEqual(len(api.requests), 2)
                texts = answer(chunks)
                restart = texts.index(("", True))
                self.assertTrue(texts[:restart])
                self.assertEqual(
                    "".join(text for text, _ in texts[restart:]), "It is 91%."
                )


class ResponsesRequestTest(AdapterTestCase):
    async def test_openai_marks_the_prefix_the_next_turn_shares(self):
        """OpenAI caches a prompt only up to a breakpoint in its input, so the
        system prompt, the paper and the history's last question each end
        one; the new question does not, as the next turn won't share it."""
        history = [
            SimpleNamespace(role=role, content=text)
            for role, text in [
                ("user", "q1"),
                ("assistant", "a1"),
                ("user", "q2"),
                ("assistant", "a2"),
            ]
        ]
        sent = {}
        for name, make in (("openai", openai_provider), ("meta", meta_provider)):
            api = FakeAPI(sse(delta("ok"), completed(message("ok"))))
            await collect(
                make(api).send_message_stream(
                    "m", "q3", history, "system", file=PDF, reasoning_effort="high"
                )
            )
            sent[name] = api.requests[0]

        breakpoint = {"mode": "explicit"}
        self.assertEqual(
            (sent["openai"]["stream"], sent["openai"]["reasoning"]),
            (True, {"effort": "high"}),
        )
        self.assertNotIn("instructions", sent["openai"])
        self.assertEqual(
            [
                (
                    (
                        i["role"],
                        [p.get("prompt_cache_breakpoint") for p in i["content"]],
                    )
                    if isinstance(i["content"], list)
                    else (i["role"], i["content"])
                )
                for i in sent["openai"]["input"]
            ],
            [
                ("developer", [breakpoint]),
                ("user", [breakpoint]),
                ("user", "q1"),
                ("assistant", "a1"),
                ("user", [breakpoint]),
                ("assistant", "a2"),
                ("user", "q3"),
            ],
        )
        # A provider configured in env gets the plain request.
        self.assertEqual(sent["meta"]["instructions"], "system")
        self.assertNotIn("prompt_cache_breakpoint", json.dumps(sent["meta"]["input"]))

    def test_pdfs_go_at_the_configured_detail_unless_the_caller_needs_more(self):
        api = FakeAPI(*[response(message("ok"))] * 3)
        chart_pdf = FileContent(
            data=b"%PDF-1.7", mime_type="application/pdf", detail="high"
        )

        with patch.dict(os.environ):
            os.environ.pop("LLM_PDF_DETAIL", None)
            provider = openai_provider(api)
            os.environ["LLM_PDF_DETAIL"] = "high"
            high_provider = openai_provider(api)
            os.environ["LLM_PDF_DETAIL"] = "medium"
            with self.assertRaisesRegex(ValueError, "LLM_PDF_DETAIL"):
                OpenAIProvider(api_key="k")

        for p, file in ((provider, PDF), (provider, chart_pdf), (high_provider, PDF)):
            p.generate_content("m", [file, TextContent(text="q")])

        parts = [r["input"][0]["content"][0] for r in api.requests]
        self.assertEqual(
            [(p["type"], p["detail"]) for p in parts],
            [("input_file", "low"), ("input_file", "high"), ("input_file", "high")],
        )
        self.assertTrue(parts[0]["file_data"].startswith("data:application/pdf;"))


class ResponsesVerdictTest(AdapterTestCase):
    async def test_a_stream_the_provider_fails_partway_is_sent_again(self):
        failed = {
            "type": "response.failed",
            "sequence_number": 2,
            "response": response(
                status="failed", error={"code": "server_error", "message": "boom"}
            ),
        }
        api = FakeAPI(
            sse(delta("half"), failed),
            sse(delta("whole"), completed(message("whole"), usage=RESPONSES_USAGE)),
        )

        chunks = await collect(
            openai_provider(api).send_message_stream("m", "q", [], "s")
        )

        self.assertEqual(
            answer(chunks), [("half", False), ("", True), ("whole", False)]
        )
        self.assertEqual(chunks[-1].usage.cached_input_tokens, 600)

    async def test_a_model_reasoning_past_the_idle_timeout_is_not_cut_off(self):
        """Before its first token a reasoning model streams only its reasoning
        items, often for longer than the idle timeout. They keep it alive."""
        item = {"output_index": 0, "item": REASONING}
        reasoning = [
            {"type": f"response.output_item.{kind}", "sequence_number": i, **item}
            for i, kind in enumerate(["added", "done"] * 4)
        ]
        events = [*reasoning, delta("answer"), completed(message("answer"))]
        api = FakeAPI(Paced([sse(event) for event in events], every=0.03))
        real = utils.stream_with_retry

        def short_timeout(open_stream, **kwargs):
            return real(open_stream, **{**kwargs, "idle_timeout": 0.1})

        with patch("app.llm.provider.stream_with_retry", short_timeout):
            chunks = await collect(
                openai_provider(api).send_message_stream("m", "q", [], "s")
            )

        self.assertEqual(answer(chunks), [("answer", False)])
        self.assertEqual(len(api.requests), 1)

    def test_a_malformed_tool_call_is_drawn_again_then_handed_on(self):
        """Arguments that are not JSON make a malformed call, which a fresh
        draw usually clears and another model may answer, as Gemini's do."""
        bad = {**call("a", "accuracy"), "arguments": '{"query": "accur'}

        def generate(meta_api: FakeAPI, openai_api: FakeAPI):
            client = llm_client(
                META,
                OPENAI,
                meta=meta_provider(meta_api),
                openai=openai_provider(openai_api),
            )
            reply = client.generate_content("q", function_declarations=[SEARCH])
            return reply.provider, [c.args for c in reply.tool_calls]

        redrawn = FakeAPI(response(bad), response(call("b", "latency")))
        self.assertEqual(generate(redrawn, FakeAPI()), ("meta", [{"query": "latency"}]))

        twice_bad = FakeAPI(response(bad), response(bad))
        handed_on = FakeAPI(response(call("c", "memory")))
        self.assertEqual(
            generate(twice_bad, handed_on),
            (LLMProvider.OPENAI, [{"query": "memory"}]),
        )


def refused(status: int, code: str) -> tuple:
    error = {"code": code, "message": "refused", "param": None, "type": "error"}
    return status, {"error": error}


class RefusedRequestTest(AdapterTestCase):
    """A request refused by moderation or by a block on the account is a
    block, not a broken request: another provider may take it."""

    def chain(self, refusing: FakeAPI, fallback: FakeAPI):
        return llm_client(
            META,
            OPENAI,
            meta=meta_provider(refusing),
            openai=openai_provider(fallback),
        )

    async def test_it_goes_straight_to_the_next_model(self):
        for status, code in ((400, "content_policy_violation"), (403, "user_blocked")):
            with self.subTest(code=code):
                refusing = FakeAPI(refused(status, code), refused(status, code))
                fallback = FakeAPI(
                    sse(delta("streamed"), completed(message("streamed"))),
                    response(message("generated")),
                )
                client = self.chain(refusing, fallback)

                chunks = await collect(
                    client.send_message_stream(
                        message="q", history=[], system_prompt="s"
                    )
                )
                reply = client.generate_content("q")

                self.assertEqual(answer(chunks), [("streamed", False)])
                self.assertEqual(reply.text, "generated")
                # One request each: a second draw would be refused the same way.
                self.assertEqual(len(refusing.requests), 2)

    def test_any_other_rejected_request_is_raised(self):
        fallback = FakeAPI()
        client = self.chain(FakeAPI(refused(400, "invalid_value")), fallback)

        with self.assertRaises(openai.BadRequestError):
            client.generate_content("q")

        self.assertEqual(fallback.requests, [])


def strict_violations(schema: Dict[str, Any]) -> List[str]:
    """Where a schema breaks the rules strict structured outputs and strict
    tools enforce: an object root, every object closed with all its properties
    required, no defaults, no allOf/oneOf, nothing beside a $ref, and no
    minItems above 1."""
    found = [] if schema.get("type") == "object" else ["$: root is not an object"]
    defs = schema.get("$defs", {})

    def walk(node: Any, path: str) -> None:
        if isinstance(node, list):
            for i, item in enumerate(node):
                walk(item, f"{path}[{i}]")
            return
        if not isinstance(node, dict):
            return
        if "$ref" in node:
            if len(node) > 1:
                found.append(f"{path}: keywords beside $ref")
            if node["$ref"].split("/")[-1] not in defs:
                found.append(f"{path}: unresolved $ref")
        found.extend(f"{path}: {k}" for k in ("default", "allOf", "oneOf") if k in node)
        if node.get("minItems", 0) > 1:
            found.append(f"{path}: minItems above 1")
        if node.get("type") == "object" or "properties" in node:
            if "properties" not in node:
                found.append(f"{path}: open object")
            elif node.get("additionalProperties") is not False:
                found.append(f"{path}: additionalProperties not false")
            elif sorted(node.get("required", [])) != sorted(node["properties"]):
                found.append(f"{path}: not every property required")
        for key, value in node.items():
            if key in ("properties", "$defs"):
                for name, sub in value.items():
                    walk(sub, f"{path}.{name}")
            else:
                walk(value, f"{path}.{key}")

    walk(schema, "$")
    return found


class StrictSchemaTest(AdapterTestCase):
    """Every schema the app sends goes out strict, and a schema strict mode
    rejects fails the call outright. For evidence compaction that would
    quietly degrade the answer to truncated evidence."""

    def test_every_structured_output_schema_is_sent_strict(self):
        from app.helpers.discover import DecomposeResponse
        from app.llm.chart_operations.extraction import point_extraction_schema
        from app.llm.citation_recovery import CITATION_EXTRACTION_SCHEMA
        from app.llm.conversation_operations import DataTableSchemaProposal
        from app.llm.evidence_operations import KEYWORD_EXTRACTION_SCHEMA
        from app.schemas.chart import ChartPlanCandidates, ChartScope
        from app.schemas.message import EvidenceSummaryResponse
        from app.schemas.responses import AudioOverviewForLLM

        schemas = {
            "audio overview": AudioOverviewForLLM,
            "data table proposal": DataTableSchemaProposal.model_json_schema(),
            "citation extraction": CITATION_EXTRACTION_SCHEMA,
            "keyword extraction": KEYWORD_EXTRACTION_SCHEMA,
            "evidence compaction": EvidenceSummaryResponse,
            "chart scope": ChartScope.model_json_schema(),
            "chart plans": ChartPlanCandidates.model_json_schema(),
            "chart points": point_extraction_schema(["x", "y"]),
            "discover decomposition": DecomposeResponse.model_json_schema(),
        }
        api = FakeAPI(*[response(message("{}"))] * len(schemas))
        client = llm_client(OPENAI, openai=openai_provider(api))

        for schema in schemas.values():
            client.generate_content("q", schema=schema)

        for name, sent in zip(schemas, api.requests):
            with self.subTest(schema=name):
                fmt = sent["text"]["format"]
                self.assertEqual((fmt["type"], fmt["strict"]), ("json_schema", True))
                self.assertEqual(strict_violations(fmt["schema"]), [])

    def test_every_tool_is_sent_strict(self):
        from app.llm.chart_agent import create_chart_function
        from app.llm.citation_agent import find_citation_function
        from app.llm.tools import file_tools, web_tools

        tools = [
            file_tools.read_file_function,
            file_tools.search_file_function,
            file_tools.view_file_function,
            file_tools.read_abstract_function,
            file_tools.search_all_files_function,
            file_tools.view_pages_function,
            web_tools.web_search_function,
            web_tools.web_fetch_function,
            find_citation_function,
            create_chart_function,
        ]
        api = FakeAPI(response(message("ok")))

        openai_provider(api).generate_content("m", "q", function_declarations=tools)

        for tool in api.requests[0]["tools"]:
            with self.subTest(tool=tool["name"]):
                self.assertTrue(tool["strict"])
                self.assertEqual(strict_violations(tool["parameters"]), [])


if __name__ == "__main__":
    unittest.main()
