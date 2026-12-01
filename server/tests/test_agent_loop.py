"""The tool loop agents run on, with only the providers' HTTP faked.

They hold that every request in a loop extends the one before it unchanged —
the prefix a provider caches, and the conversation Claude's thinking is bound
to — with each model's own turns replayed as it made them and another model's
rebuilt from their calls, parallel calls answered together, and the loop ending
when the model replies. A result too long to read whole is cut, and the model
is told so, and told when its tool calls are used up. A tool's images go back
inside its result. Claude, which caches only where it is told to, caches a
loop's every request and a conversation's history.
"""

import json
import unittest
from typing import Any, Dict, List
from unittest.mock import patch

import anthropic
import httpx2
from app.database.models import Message
from app.llm.agent_loop import AgentLoop, AgentTool
from app.llm.base import BaseLLMClient
from app.llm.model_config import ModelEntry, ModelType
from app.llm.provider import (
    AnthropicProvider,
    FileContent,
    GeminiProvider,
    LLMProvider,
    TextContent,
)
from app.schemas.responses import ToolCall, ToolTurn
from google import genai
from google.genai.types import HttpOptions

SEARCH = {
    "name": "search",
    "description": "Search the papers",
    "parameters": {
        "type": "object",
        "properties": {"query": {"type": "string"}},
        "required": ["query"],
    },
}


class FakeAPI:
    """Answers each request with the next scripted reply (a JSON body or a
    status code) and keeps every request body sent."""

    def __init__(self, *replies: Any):
        self.replies = list(replies)
        self.requests: List[Dict[str, Any]] = []

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(json.loads(request.content))
        reply = self.replies.pop(0)
        if isinstance(reply, int):
            return httpx2.Response(reply, json={"error": {"code": reply}})
        return httpx2.Response(200, json=reply)

    def http_client(self) -> httpx2.Client:
        return httpx2.Client(transport=httpx2.MockTransport(self.handle))


def claude(*content: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-haiku-5-5",
        "content": list(content),
        "stop_reason": (
            "tool_use" if any(b["type"] == "tool_use" for b in content) else "end_turn"
        ),
        "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 5},
    }


def thinking(signature: str) -> Dict[str, Any]:
    return {"type": "thinking", "thinking": "Search both.", "signature": signature}


def tool_use(id: str, query: str) -> Dict[str, Any]:
    return {"type": "tool_use", "id": id, "name": "search", "input": {"query": query}}


def gemini(*parts: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "candidates": [
            {"content": {"role": "model", "parts": list(parts)}, "finishReason": "STOP"}
        ],
        "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5},
    }


def claude_provider(api: FakeAPI) -> AnthropicProvider:
    provider = AnthropicProvider(api_key="k")
    provider._client = anthropic.Anthropic(
        api_key="k", http_client=api.http_client(), max_retries=0
    )
    return provider


def gemini_provider(api: FakeAPI) -> GeminiProvider:
    with patch.dict("os.environ", {"GEMINI_API_KEY": "k"}):
        provider = GeminiProvider()
    provider._client = genai.Client(
        api_key="k", http_options=HttpOptions(httpx_client=api.http_client())
    )
    return provider


def client_on(*chain: ModelEntry, **providers: Any) -> BaseLLMClient:
    client = BaseLLMClient(models={})
    client.models = {role: list(chain) for role in ModelType}
    client._providers = dict(providers)
    return client


def run_loop(client: BaseLLMClient, ran: List[str], **options: Any) -> AgentLoop:
    def search(query: str) -> str:
        ran.append(query)
        return f"hits for {query}"

    loop = AgentLoop(
        client,
        system_prompt="Gather evidence.",
        message="How accurate and fast is it?",
        tools=[AgentTool(SEARCH, search)],
        **{"max_turns": 5, **options},
    )
    with patch("app.llm.base.track_event"), patch("time.sleep"):
        loop.run_to_completion()
    return loop


class ClaudeLoopTest(unittest.TestCase):
    def test_its_turns_come_back_verbatim_after_the_question(self):
        api = FakeAPI(
            claude(
                thinking("sig-1"),
                tool_use("toolu_a", "accuracy"),
                tool_use("toolu_b", "latency"),
            ),
            claude(thinking("sig-2"), tool_use("toolu_c", "memory")),
            claude({"type": "text", "text": "Found all three."}),
        )
        client = client_on(
            ModelEntry(LLMProvider.ANTHROPIC, "claude-haiku-5-5"),
            anthropic=claude_provider(api),
        )
        ran: List[str] = []
        loop = run_loop(client, ran)

        self.assertEqual(loop.reply, "Found all three.")
        self.assertEqual(ran, ["accuracy", "latency", "memory"])
        first, second, last = api.requests
        self.assertEqual(first["cache_control"], {"type": "ephemeral"})
        # Each request is the one before it plus a turn: the system prompt
        # and everything already sent stay as they were.
        self.assertEqual(first["system"], last["system"])
        self.assertEqual(
            last["messages"][: len(second["messages"])], second["messages"]
        )
        self.assertEqual(
            second["messages"][: len(first["messages"])], first["messages"]
        )
        question, turn, results = second["messages"]
        self.assertEqual(question["role"], "user")
        # The turn as Claude made it, signed thinking included, and both
        # parallel calls answered in one user turn.
        self.assertEqual(
            turn["content"],
            [
                thinking("sig-1"),
                tool_use("toolu_a", "accuracy"),
                tool_use("toolu_b", "latency"),
            ],
        )
        self.assertEqual(
            [(r["tool_use_id"], r["content"]) for r in results["content"]],
            [("toolu_a", "hits for accuracy"), ("toolu_b", "hits for latency")],
        )


def breakpoints(node: Any) -> int:
    if isinstance(node, dict):
        return ("cache_control" in node) + sum(map(breakpoints, node.values()))
    if isinstance(node, list):
        return sum(map(breakpoints, node))
    return 0


class ClaudeCacheTest(unittest.TestCase):
    def test_a_conversations_history_is_cached_apart_from_its_new_message(self):
        api = FakeAPI(claude({"type": "text", "text": "It is 91%."}))
        history = [
            Message(role="user", content="What does it measure?", references=None),
            Message(role="assistant", content="Accuracy.", references=None),
        ]
        client = client_on(
            ModelEntry(LLMProvider.ANTHROPIC, "claude-haiku-5-5"),
            anthropic=claude_provider(api),
        )
        with patch("app.llm.base.track_event"):
            client.generate_content(
                [
                    FileContent(data=b"%PDF-1.7", mime_type="application/pdf"),
                    TextContent(text="And how accurate is it?"),
                ],
                system_prompt="Answer from the paper.",
                history=history,
                function_declarations=[SEARCH],
            )

        (sent,) = api.requests
        *earlier, last_answer, question = sent["messages"]
        self.assertIn("cache_control", last_answer["content"][-1])
        self.assertEqual(breakpoints(question["content"][-1]), 0)
        # The system prompt, the paper, the history and the whole request:
        # within the four breakpoints Claude allows.
        self.assertEqual(breakpoints(sent), 4)

    def test_an_answers_tool_turns_come_back_ahead_of_it(self):
        """An earlier answer viewed a page, under another model. Claude gets
        that turn rebuilt where it happened, before the answer it led to."""
        api = FakeAPI(claude({"type": "text", "text": "It plateaus."}))
        history = [
            Message(role="user", content="What does figure 3 show?", references=None),
            ToolTurn(
                provider="gemini",
                model="gemini-3.8-flash",
                text="I'll look at it.",
                calls=[ToolCall(name="search", args={"query": "figure 3"})],
                results=[[TextContent(text="Page 3 of 9:"), *ImageResultTest.PAGE[1:]]],
            ),
            Message(role="assistant", content="Accuracy by size.", references=None),
        ]
        client = client_on(
            ModelEntry(LLMProvider.ANTHROPIC, "claude-haiku-5-5"),
            anthropic=claude_provider(api),
        )
        with patch("app.llm.base.track_event"):
            client.generate_content(
                "And at the largest size?",
                history=history,
                function_declarations=[SEARCH],
            )

        (sent,) = api.requests
        question, call, result, answer, follow_up = sent["messages"]
        self.assertEqual(
            [m["role"] for m in sent["messages"]],
            ["user", "assistant", "user", "assistant", "user"],
        )
        self.assertEqual(
            call["content"],
            [
                {"type": "text", "text": "I'll look at it."},
                {
                    "type": "tool_use",
                    "id": "toolu_0",
                    "name": "search",
                    "input": {"query": "figure 3"},
                },
            ],
        )
        (page,) = result["content"]
        self.assertEqual(
            (page["tool_use_id"], [part["type"] for part in page["content"]]),
            ("toolu_0", ["text", "image"]),
        )
        # The history, the answer last, is still cached apart.
        self.assertIn("cache_control", answer["content"][-1])


def gemini_call(query: str, signature: str) -> Dict[str, Any]:
    return {
        "functionCall": {"name": "search", "args": {"query": query}},
        "thoughtSignature": signature,
    }


class FallbackLoopTest(unittest.TestCase):
    def test_another_models_turns_reach_it_without_their_state(self):
        """Gemini went down mid-loop. Its own turn went back to it with its
        thought signature; Claude gets the calls and results alone, under ids
        of its own form, and finishes the loop."""
        gemini_api = FakeAPI(
            gemini(gemini_call("accuracy", "c2lnLTE=")),
            gemini(gemini_call("latency", "c2lnLTI=")),
            503,
            503,
        )
        claude_api = FakeAPI(claude({"type": "text", "text": "Found both."}))
        client = client_on(
            ModelEntry(LLMProvider.GEMINI, "gemini-3.8-flash"),
            ModelEntry(LLMProvider.ANTHROPIC, "claude-haiku-5-5"),
            gemini=gemini_provider(gemini_api),
            anthropic=claude_provider(claude_api),
        )
        ran: List[str] = []
        loop = run_loop(client, ran)

        self.assertEqual((loop.reply, ran), ("Found both.", ["accuracy", "latency"]))
        # Gemini is left to decide whether to call a tool at all, and gets its
        # own turn back as it made it.
        second = gemini_api.requests[1]
        self.assertNotIn("toolConfig", second)
        turn, results = second["contents"][1:]
        self.assertEqual(turn["parts"], [gemini_call("accuracy", "c2lnLTE=")])
        self.assertEqual(
            results["parts"][0]["functionResponse"]["response"],
            {"result": "hits for accuracy"},
        )
        # Claude gets both of Gemini's turns rebuilt, without the signatures.
        messages = claude_api.requests[0]["messages"]
        self.assertEqual(
            [m["content"] for m in messages[1::2][:2]],
            [
                [
                    {
                        "type": "tool_use",
                        "id": "toolu_0",
                        "name": "search",
                        "input": {"query": "accuracy"},
                    }
                ],
                [
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "search",
                        "input": {"query": "latency"},
                    }
                ],
            ],
        )
        self.assertEqual(messages[2]["content"][0]["tool_use_id"], "toolu_0")


class ImageResultTest(unittest.TestCase):
    """A page a tool shows goes back to the model as an image inside the
    call's result, at the resolution it was asked to be read at."""

    PAGE = [
        TextContent(text="Page 3 of 9:"),
        FileContent(data=b"jpeg", mime_type="image/jpeg", detail="high"),
    ]

    def second_request(self, api: FakeAPI, provider: Any, entry: ModelEntry):
        client = client_on(entry, **{entry.provider: provider})
        run_loop_with(client, lambda query: self.PAGE)
        return api.requests[1]

    def test_on_claude_without_spending_a_cache_breakpoint(self):
        api = FakeAPI(
            claude(tool_use("toolu_a", "figure 3")),
            claude({"type": "text", "text": "It rises."}),
        )
        sent = self.second_request(
            api,
            claude_provider(api),
            ModelEntry(LLMProvider.ANTHROPIC, "claude-haiku-5-5"),
        )
        (result,) = sent["messages"][2]["content"]
        self.assertEqual(
            result["content"],
            [
                {"type": "text", "text": "Page 3 of 9:"},
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": "image/jpeg",
                        "data": "anBlZw==",
                    },
                },
            ],
        )

    def test_on_gemini_at_high_resolution(self):
        api = FakeAPI(
            gemini(gemini_call("figure 3", "c2ln")), gemini({"text": "It rises."})
        )
        sent = self.second_request(
            api,
            gemini_provider(api),
            ModelEntry(LLMProvider.GEMINI, "gemini-3.8-flash"),
        )
        response = sent["contents"][2]["parts"][0]["functionResponse"]
        self.assertEqual(response["response"], {"result": "Page 3 of 9:"})
        self.assertEqual(
            response["parts"],
            [
                {
                    "inline_data": {"mime_type": "image/jpeg", "data": "anBlZw=="},
                    "media_resolution": {"level": "MEDIA_RESOLUTION_HIGH"},
                }
            ],
        )


def run_loop_with(client: BaseLLMClient, search: Any) -> AgentLoop:
    loop = AgentLoop(
        client,
        system_prompt="Answer from the figures.",
        message="What does figure 3 show?",
        tools=[AgentTool(SEARCH, search)],
        max_turns=5,
    )
    with patch("app.llm.base.track_event"):
        loop.run_to_completion()
    return loop


class LoopBoundsTest(unittest.TestCase):
    def loop(self, api: FakeAPI, ran: List[str], **options: Any) -> AgentLoop:
        client = client_on(
            ModelEntry(LLMProvider.ANTHROPIC, "claude-haiku-5-5"),
            anthropic=claude_provider(api),
        )
        loop = AgentLoop(
            client,
            system_prompt="Gather evidence.",
            message="q",
            tools=[AgentTool(SEARCH, lambda query: ran.append(query) or "x" * 500)],
            max_turns=2,
            **options,
        )
        with patch("app.llm.base.track_event"):
            loop.run_to_completion()
        return loop

    def test_a_long_result_is_cut_and_the_last_turn_can_only_reply(self):
        api = FakeAPI(
            claude(tool_use("toolu_a", "accuracy")),
            claude({"type": "text", "text": "Accuracy is 91%."}),
        )
        ran: List[str] = []
        loop = self.loop(api, ran, result_chars=100)

        first, last = api.requests
        self.assertIn("You have 2 turns in all", first["system"][0]["text"])
        (sent,) = last["messages"][2]["content"]
        self.assertTrue(sent["content"].startswith("x" * 100 + "\n\n[Truncated"))
        self.assertIn("first 100 of 500 characters", sent["content"])
        self.assertIn("last turn of tool calls", sent["content"])
        # The last call still declares the tools, so the cached prefix holds,
        # but the model may only reply.
        self.assertEqual(
            (first["tool_choice"], last["tool_choice"], last["tools"]),
            ({"type": "auto"}, {"type": "none"}, first["tools"]),
        )
        self.assertEqual(loop.reply, "Accuracy is 91%.")

    def test_a_loop_whose_reply_goes_unread_spends_every_turn_on_tools(self):
        api = FakeAPI(
            claude(tool_use("toolu_a", "accuracy")),
            claude(tool_use("toolu_b", "latency")),
        )
        ran: List[str] = []
        self.loop(api, ran, wants_reply=False)

        self.assertEqual((ran, len(api.requests)), (["accuracy", "latency"], 2))
        self.assertNotIn("last turn", json.dumps(api.requests[1]))
        self.assertEqual(api.requests[1]["tool_choice"], {"type": "auto"})


if __name__ == "__main__":
    unittest.main()
