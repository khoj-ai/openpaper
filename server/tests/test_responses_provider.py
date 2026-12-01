"""The Responses API provider, with only the network faked: each test answers
the real SDK's HTTP requests and reads back what it sent.

They hold that a reasoning model's tool loop replays its encrypted reasoning
ahead of the calls it made, that a model's replay state never reaches another
model, that PDFs go at the detail env sets unless asked otherwise, that a
streamed answer the provider fails partway is re-sent, that OpenAI requests
mark the prefix the next turn shares for its prompt cache, that a model's
reasoning keeps its stream alive, that a malformed tool call is drawn again and
then handed on, that a request the provider refuses goes to the role's next
model, and that every schema the app
sends is accepted in strict mode.
"""

import asyncio
import json
import os
import unittest
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import AsyncMock, patch

import httpx
import openai
from app.database.models import Message
from app.llm import utils
from app.llm.agent_loop import AgentLoop, AgentTool
from app.llm.base import BaseLLMClient
from app.llm.model_config import ModelEntry, ModelType
from app.llm.provider import (
    FileContent,
    LLMProvider,
    OpenAIProvider,
    ResponsesProvider,
    TextContent,
)
from app.schemas.responses import ToolCall, ToolTurn

TOOLS = [
    {
        "name": "web_search",
        "description": "Search the web",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "num_results": {"type": "integer"},
            },
            "required": ["query"],
        },
    }
]

REASONING = {
    "id": "rs_1",
    "type": "reasoning",
    "summary": [{"type": "summary_text", "text": "Search both terms."}],
    "encrypted_content": "opaque-reasoning",
}

USAGE = {
    "input_tokens": 1000,
    "input_tokens_details": {"cached_tokens": 600, "cache_write_tokens": 0},
    "output_tokens": 200,
    "output_tokens_details": {"reasoning_tokens": 120},
    "total_tokens": 1200,
}


def response(*output: Dict[str, Any], **fields: Any) -> Dict[str, Any]:
    return {
        "id": "resp_1",
        "object": "response",
        "created_at": 0,
        "model": "m",
        "status": "completed",
        "output": list(output),
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [],
        **fields,
    }


def call(call_id: str, query: str) -> Dict[str, Any]:
    return {
        "type": "function_call",
        "id": f"fc_{call_id}",
        "call_id": call_id,
        "name": "web_search",
        # Strict mode makes the optional argument nullable.
        "arguments": json.dumps({"query": query, "num_results": None}),
        "status": "completed",
    }


def message(text: str) -> Dict[str, Any]:
    return {
        "type": "message",
        "id": "msg_1",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }


def delta(text: str) -> Dict[str, Any]:
    return {
        "type": "response.output_text.delta",
        "delta": text,
        "sequence_number": 1,
        "item_id": "msg_1",
        "output_index": 0,
        "content_index": 0,
        "logprobs": [],
    }


def sse(*events: Dict[str, Any]) -> bytes:
    return b"".join(
        f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode() for e in events
    )


class FakeResponsesAPI:
    """Answers /responses with the scripted replies in order (a JSON body, an
    event stream, or a ready response) and keeps every request body sent."""

    def __init__(self, *replies: Any):
        self.replies = list(replies)
        self.requests: List[Dict[str, Any]] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(json.loads(request.content))
        reply = self.replies.pop(0)
        if isinstance(reply, httpx.Response):
            return reply
        if isinstance(reply, bytes):
            return httpx.Response(
                200, content=reply, headers={"content-type": "text/event-stream"}
            )
        return httpx.Response(200, json=reply)

    def attach(self, provider: ResponsesProvider) -> ResponsesProvider:
        transport = httpx.MockTransport(self.handle)
        provider._client = openai.OpenAI(
            api_key="k", http_client=httpx.Client(transport=transport), max_retries=0
        )
        provider._async_client = openai.AsyncOpenAI(
            api_key="k",
            http_client=httpx.AsyncClient(transport=transport),
            max_retries=0,
        )
        return provider


def openai_provider(api: FakeResponsesAPI) -> ResponsesProvider:
    return api.attach(OpenAIProvider(api_key="k"))


def meta_provider(api: FakeResponsesAPI) -> ResponsesProvider:
    return api.attach(ResponsesProvider("meta", "k", "https://api.meta.ai/v1"))


def client_on(*chain: ModelEntry, **providers: ResponsesProvider) -> BaseLLMClient:
    client = BaseLLMClient(models={})
    client.models = {role: list(chain) for role in ModelType}
    client._providers = dict(providers)
    return client


def search_loop(client: BaseLLMClient, **options: Any) -> AgentLoop:
    return AgentLoop(
        client,
        system_prompt="Gather evidence.",
        message=[TextContent(text="How accurate, fast and small is it?")],
        tools=[AgentTool(TOOLS[0], lambda query: f"hits for {query}")],
        max_turns=5,
        **options,
    )


class ToolLoopTest(unittest.TestCase):
    def test_each_turn_is_replayed_with_its_own_reasoning(self):
        api = FakeResponsesAPI(
            response(REASONING, call("a", "accuracy"), call("b", "latency")),
            response({**REASONING, "id": "rs_2"}, call("a", "memory")),
            response(message("All found.")),
        )
        client = client_on(
            ModelEntry(LLMProvider.OPENAI, "gpt-6.1-terra", "high"),
            openai=openai_provider(api),
        )
        loop = search_loop(client, enable_thinking=True)
        with patch("app.llm.base.track_event"):
            loop.run_to_completion()

        self.assertEqual(loop.reply, "All found.")
        # A null is an optional argument the model left out.
        self.assertEqual(loop.turns[0].calls[0].args, {"query": "accuracy"})
        sent = api.requests[2]
        # Reasoning runs at the requested effort alongside the tools.
        self.assertEqual(
            (sent["store"], sent["include"], sent["reasoning"]["effort"]),
            (False, ["reasoning.encrypted_content"], "high"),
        )
        tool = sent["tools"][0]
        self.assertEqual(
            (tool["strict"], tool["parameters"]["required"]),
            (True, ["query", "num_results"]),
        )
        # The system prompt, the question, then each turn: its reasoning, its
        # calls, their outputs. Call ids are made unique across turns.
        items = sent["input"]
        self.assertEqual([i["role"] for i in items[:2]], ["developer", "user"])
        self.assertEqual(
            [(i["type"], i.get("id") or i["call_id"]) for i in items[2:]],
            [
                ("reasoning", "rs_1"),
                ("function_call", "call_0"),
                ("function_call", "call_1"),
                ("function_call_output", "call_0"),
                ("function_call_output", "call_1"),
                ("reasoning", "rs_2"),
                ("function_call", "call_2"),
                ("function_call_output", "call_2"),
            ],
        )
        self.assertEqual(items[2]["encrypted_content"], "opaque-reasoning")
        self.assertEqual(items[6]["output"], "hits for latency")
        # Each request extends the one before it unchanged.
        self.assertEqual(
            items[: len(api.requests[1]["input"])], api.requests[1]["input"]
        )

    def test_an_answers_tool_turns_come_back_ahead_of_it(self):
        api = FakeResponsesAPI(
            response(call("a", "memory")), response(message("All found."))
        )
        client = client_on(
            ModelEntry(LLMProvider.OPENAI, "gpt-6.2-sol"),
            openai=openai_provider(api),
        )
        history = [
            Message(role="user", content="How accurate is it?", references=None),
            ToolTurn(
                provider="anthropic",
                model="claude-haiku-5-5",
                text="I'll search.",
                calls=[ToolCall(name="search", args={"query": "accuracy"})],
                results=["91%"],
            ),
            Message(role="assistant", content="It is 91%.", references=None),
        ]
        with patch("app.llm.base.track_event"):
            search_loop(client, history=history).run_to_completion()

        # The earlier answer's turn comes back before it, and this loop's
        # call ids carry on from its.
        self.assertEqual(
            [
                (i.get("type", "message"), i.get("role") or i["call_id"])
                for i in api.requests[1]["input"][1:]
            ],
            [
                ("message", "user"),
                ("message", "assistant"),
                ("function_call", "call_0"),
                ("function_call_output", "call_0"),
                ("message", "assistant"),
                ("message", "user"),
                ("function_call", "call_1"),
                ("function_call_output", "call_1"),
            ],
        )

    def test_replay_state_only_reaches_the_model_that_made_it(self):
        """The loop started on Meta, which went down mid-loop. Its encrypted
        reasoning means nothing to OpenAI, which rejects it, but the calls and
        their results still carry the loop forward."""
        meta_api = FakeResponsesAPI(
            response(REASONING, call("a", "accuracy")),
            httpx.Response(503),
            httpx.Response(503),
        )
        openai_api = FakeResponsesAPI(response(message("answered")))
        client = client_on(
            ModelEntry("meta", "muse-ember-1.0"),
            ModelEntry(LLMProvider.OPENAI, "gpt-6.1-terra"),
            meta=meta_provider(meta_api),
            openai=openai_provider(openai_api),
        )
        loop = search_loop(client)
        with patch("app.llm.base.track_event"), patch("time.sleep"):
            loop.run_to_completion()

        self.assertEqual(loop.reply, "answered")
        self.assertEqual(meta_api.requests[1]["input"][1]["type"], "reasoning")
        self.assertEqual(
            [i["type"] for i in openai_api.requests[0]["input"][2:]],
            ["function_call", "function_call_output"],
        )
        # The loop's own copy is untouched, for when its model serves it again.
        self.assertEqual(loop.turns[0].replay[0]["id"], "rs_1")


class ImageResultTest(unittest.TestCase):
    def test_a_tools_images_go_back_inside_its_output(self):
        api = FakeResponsesAPI(
            response(call("a", "figure 3")), response(message("It rises."))
        )
        client = client_on(
            ModelEntry(LLMProvider.OPENAI, "gpt-6.2-sol"), openai=openai_provider(api)
        )
        page = [
            TextContent(text="Page 3 of 9:"),
            FileContent(data=b"jpeg", mime_type="image/jpeg", detail="high"),
        ]
        loop = search_loop(client)
        loop.tools["web_search"] = AgentTool(TOOLS[0], lambda query: page)
        with patch("app.llm.base.track_event"):
            loop.run_to_completion()

        (output,) = [
            item
            for item in api.requests[1]["input"]
            if item.get("type") == "function_call_output"
        ]
        self.assertEqual(
            output["output"],
            [
                {"type": "input_text", "text": "Page 3 of 9:"},
                {
                    "type": "input_image",
                    "image_url": "data:image/jpeg;base64,anBlZw==",
                    "detail": "high",
                },
            ],
        )


class MalformedCallTest(unittest.TestCase):
    """Arguments that are not JSON make a malformed call, which a fresh draw
    usually clears and another model may answer, as Gemini's do."""

    BAD = {**call("a", "accuracy"), "arguments": '{"query": "accur'}

    def chain(self, first: FakeResponsesAPI, second: FakeResponsesAPI):
        return client_on(
            ModelEntry("meta", "muse-ember-1.0"),
            ModelEntry(LLMProvider.OPENAI, "gpt-6-luna"),
            meta=meta_provider(first),
            openai=openai_provider(second),
        )

    def generate(self, client: BaseLLMClient):
        with patch("app.llm.base.track_event"), patch("app.llm.base.time.sleep"):
            return client.generate_content("q", function_declarations=TOOLS)

    def test_it_is_drawn_again_then_handed_on(self):
        first = FakeResponsesAPI(response(self.BAD), response(call("b", "latency")))
        reply = self.generate(self.chain(first, FakeResponsesAPI()))
        self.assertEqual(
            (reply.provider, [c.args for c in reply.tool_calls]),
            ("meta", [{"query": "latency"}]),
        )

        first = FakeResponsesAPI(response(self.BAD), response(self.BAD))
        second = FakeResponsesAPI(response(call("c", "memory")))
        reply = self.generate(self.chain(first, second))
        self.assertEqual(
            (reply.provider, [c.args for c in reply.tool_calls]),
            (LLMProvider.OPENAI, [{"query": "memory"}]),
        )
        self.assertEqual(len(first.requests), 2)


class RequestShapeTest(unittest.TestCase):
    def test_pdfs_go_at_the_configured_detail_unless_the_caller_needs_more(self):
        api = FakeResponsesAPI(*[response(message("ok"))] * 3)
        pdf = FileContent(data=b"%PDF-1.7", mime_type="application/pdf")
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

        for p, file in ((provider, pdf), (provider, chart_pdf), (high_provider, pdf)):
            p.generate_content("m", [file, TextContent(text="q")])

        parts = [r["input"][0]["content"][0] for r in api.requests]
        self.assertEqual(
            [(p["type"], p["detail"]) for p in parts],
            [("input_file", "low"), ("input_file", "high"), ("input_file", "high")],
        )
        self.assertTrue(parts[0]["file_data"].startswith("data:application/pdf;"))


class ResponsesStreamTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_stream_the_provider_fails_partway_is_sent_again(self):
        api = FakeResponsesAPI(
            sse(
                delta("half"),
                {
                    "type": "response.failed",
                    "sequence_number": 2,
                    "response": response(
                        status="failed",
                        error={"code": "server_error", "message": "boom"},
                    ),
                },
            ),
            sse(
                delta("whole"),
                {
                    "type": "response.completed",
                    "sequence_number": 2,
                    "response": response(message("whole"), usage=USAGE),
                },
            ),
        )
        provider = openai_provider(api)

        with patch("asyncio.sleep", AsyncMock()):
            chunks = [
                c
                async for c in provider.send_message_stream(
                    "m", "q", [], "s", reasoning_effort="high"
                )
            ]

        self.assertEqual(
            [(c.text, c.is_restart) for c in chunks if not c.is_done],
            [("half", False), ("", True), ("whole", False)],
        )
        self.assertEqual(chunks[-1].usage.cached_input_tokens, 600)
        sent = api.requests[0]
        self.assertEqual(
            (sent["stream"], sent["input"][0]["content"][0]["text"], sent["reasoning"]),
            (True, "s", {"effort": "high"}),
        )

    async def test_a_streamed_turn_can_end_on_tool_calls(self):
        """A streamed answer that first views a page ends its turn on the call,
        and the next stream replays the call, its reasoning and its output,
        then writes the answer."""
        api = FakeResponsesAPI(
            sse(
                {
                    "type": "response.completed",
                    "sequence_number": 1,
                    "response": response(REASONING, call("a", "figure 3")),
                }
            ),
            sse(
                delta("It rises."),
                {
                    "type": "response.completed",
                    "sequence_number": 2,
                    "response": response(message("It rises.")),
                },
            ),
        )
        client = client_on(
            ModelEntry(LLMProvider.OPENAI, "gpt-6.2-sol"), openai=openai_provider(api)
        )
        loop = search_loop(client)
        with patch("app.llm.base.track_event"):
            while not loop.done:
                text = "".join([chunk.text async for chunk in loop.stream()])
                if loop.calls:
                    loop.record([loop.run(call) for call in loop.calls])

        self.assertEqual((text, loop.reply), ("It rises.", "It rises."))
        self.assertEqual(
            [i.get("type") for i in api.requests[1]["input"][2:]],
            ["reasoning", "function_call", "function_call_output"],
        )
        self.assertEqual(
            api.requests[1]["input"][2]["encrypted_content"], "opaque-reasoning"
        )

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
        pdf = FileContent(data=b"%PDF-1.7", mime_type="application/pdf")
        done = sse(
            delta("ok"),
            {
                "type": "response.completed",
                "sequence_number": 2,
                "response": response(message("ok"), usage=USAGE),
            },
        )
        sent = {}
        for name, make in (("openai", openai_provider), ("meta", meta_provider)):
            api = FakeResponsesAPI(done)
            async for _ in make(api).send_message_stream(
                "m", "q3", history, "system", file=pdf
            ):
                pass
            sent[name] = api.requests[0]

        breakpoint = {"mode": "explicit"}
        items = sent["openai"]["input"]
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
                for i in items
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


def paced(*events: Dict[str, Any], every: float) -> httpx.Response:
    """An event stream that sends one event every `every` seconds."""

    async def body():
        for event in events:
            await asyncio.sleep(every)
            yield sse(event)

    return httpx.Response(
        200, content=body(), headers={"content-type": "text/event-stream"}
    )


class ReasoningStreamTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_model_reasoning_past_the_idle_timeout_is_not_cut_off(self):
        """Before its first token a reasoning model streams only its reasoning
        items, often for longer than the idle timeout. They keep it alive."""
        item = {"output_index": 0, "item": REASONING}
        thinking = [
            {"type": f"response.output_item.{kind}", "sequence_number": i, **item}
            for i, kind in enumerate(["added", "done"] * 4)
        ]
        api = FakeResponsesAPI(
            paced(
                *thinking,
                delta("answer"),
                {
                    "type": "response.completed",
                    "sequence_number": 10,
                    "response": response(message("answer"), usage=USAGE),
                },
                every=0.03,
            )
        )
        real = utils.stream_with_retry

        def short_timeout(open_stream, **kwargs):
            return real(open_stream, **{**kwargs, "idle_timeout": 0.1})

        with patch("app.llm.provider.stream_with_retry", short_timeout):
            chunks = [
                c
                async for c in openai_provider(api).send_message_stream(
                    "m", "q", [], "s"
                )
            ]

        self.assertEqual([c.text for c in chunks if not c.is_done], ["answer"])
        self.assertEqual(len(api.requests), 1)


def refused(status: int, code: str) -> httpx.Response:
    error = {"code": code, "message": "refused", "param": None, "type": "error"}
    return httpx.Response(status, json={"error": error})


class RefusedRequestTest(unittest.IsolatedAsyncioTestCase):
    """A request refused by moderation or by a block on the account is a
    block, not a broken request: another provider may take it."""

    def chain(self, refusing: FakeResponsesAPI, fallback: FakeResponsesAPI):
        return client_on(
            ModelEntry("meta", "muse-ember-1.0"),
            ModelEntry(LLMProvider.OPENAI, "gpt-6-luna"),
            meta=meta_provider(refusing),
            openai=openai_provider(fallback),
        )

    async def test_it_goes_straight_to_the_next_model(self):
        for status, code in ((400, "content_policy_violation"), (403, "user_blocked")):
            with self.subTest(code=code):
                refusing = FakeResponsesAPI(
                    refused(status, code), refused(status, code)
                )
                fallback = FakeResponsesAPI(
                    sse(
                        delta("streamed"),
                        {
                            "type": "response.completed",
                            "sequence_number": 2,
                            "response": response(message("streamed"), usage=USAGE),
                        },
                    ),
                    response(message("generated")),
                )
                client = self.chain(refusing, fallback)

                with patch("app.llm.base.track_event"):
                    chunks = [
                        c.text
                        async for c in client.send_message_stream(
                            message="q", history=[], system_prompt="s"
                        )
                    ]
                    reply = client.generate_content("q")

                self.assertEqual([t for t in chunks if t], ["streamed"])
                self.assertEqual(reply.text, "generated")
                # One request each: a second draw would be refused the same way.
                self.assertEqual(len(refusing.requests), 2)

    def test_any_other_rejected_request_is_raised(self):
        fallback = FakeResponsesAPI()
        client = self.chain(FakeResponsesAPI(refused(400, "invalid_value")), fallback)

        with patch("app.llm.base.track_event"):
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


class StrictSchemaTest(unittest.TestCase):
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
        api = FakeResponsesAPI(*[response(message("{}"))] * len(schemas))
        client = client_on(
            ModelEntry(LLMProvider.OPENAI, "m"), openai=openai_provider(api)
        )

        with patch("app.llm.base.track_event"):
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
        api = FakeResponsesAPI(response(message("ok")))

        openai_provider(api).generate_content("m", "q", function_declarations=tools)

        for tool in api.requests[0]["tools"]:
            with self.subTest(tool=tool["name"]):
                self.assertTrue(tool["strict"])
                self.assertEqual(strict_violations(tool["parameters"]), [])


if __name__ == "__main__":
    unittest.main()
