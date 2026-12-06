"""The tool loop agents run on, with only the providers' HTTP APIs faked.

Every request in a loop extends the one before it unchanged: the prefix a
provider caches, and the conversation a model's reasoning is bound to. Each
model gets its own turns back as it made them (Claude's signed thinking,
Gemini's thought signatures, the Responses API's encrypted reasoning) and
another model's rebuilt from their calls and results alone. Parallel calls are
answered together, a tool's images go back inside its result, and the loop
ends when the model replies, or is told its tool calls are used up.
"""

import unittest
from typing import Any, List

from app.database.models import Message
from app.llm.agent_loop import AgentLoop, AgentTool
from app.llm.model_config import ModelEntry
from app.llm.provider import FileContent, LLMProvider, TextContent
from app.schemas.responses import ToolCall, ToolTurn
from tests.fakes import (
    REASONING,
    SEARCH,
    FakeAPI,
    call,
    claude,
    claude_events,
    claude_provider,
    completed,
    delta,
    gemini,
    gemini_call,
    gemini_provider,
    llm_client,
    message,
    meta_provider,
    no_backoff,
    openai_provider,
    response,
    sse,
    thinking,
    tool_use,
)

CLAUDE = ModelEntry(LLMProvider.ANTHROPIC, "claude-haiku-5-5")
GEMINI = ModelEntry(LLMProvider.GEMINI, "gemini-3.8-flash")
OPENAI = ModelEntry(LLMProvider.OPENAI, "gpt-6.1-terra", "high")
META = ModelEntry("meta", "muse-ember-1.0")

PAGE = [
    TextContent(text="Page 3 of 9:"),
    FileContent(data=b"jpeg", mime_type="image/jpeg", detail="high"),
]


def search_loop(client: Any, search: Any = None, **options: Any) -> AgentLoop:
    return AgentLoop(
        client,
        system_prompt="Gather evidence.",
        message="How accurate and fast is it?",
        tools=[AgentTool(SEARCH, search or (lambda query: f"hits for {query}"))],
        **{"max_turns": 5, **options},
    )


class LoopTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        no_backoff(self)


class OwnTurnsTest(LoopTestCase):
    """A model's turns come back to it as it made them."""

    def test_claude_gets_its_signed_thinking_and_parallel_calls_verbatim(self):
        api = FakeAPI(
            claude(
                thinking("sig-1"),
                tool_use("toolu_a", "accuracy"),
                tool_use("toolu_b", "latency"),
            ),
            claude(thinking("sig-2"), tool_use("toolu_c", "memory")),
            claude({"type": "text", "text": "Found all three."}),
        )
        ran: List[str] = []
        loop = search_loop(
            llm_client(CLAUDE, anthropic=claude_provider(api)),
            lambda query: ran.append(query) or f"hits for {query}",
        )

        self.assertEqual(loop.run_to_completion(), "Found all three.")
        # A null is an optional argument the model left out.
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
        self.assertEqual(
            turn["content"],
            [
                thinking("sig-1"),
                tool_use("toolu_a", "accuracy"),
                tool_use("toolu_b", "latency"),
            ],
        )
        # Both parallel calls are answered in one user turn.
        self.assertEqual(
            [(r["tool_use_id"], r["content"]) for r in results["content"]],
            [("toolu_a", "hits for accuracy"), ("toolu_b", "hits for latency")],
        )

    def test_a_responses_model_gets_each_turns_encrypted_reasoning(self):
        api = FakeAPI(
            response(REASONING, call("a", "accuracy"), call("b", "latency")),
            response({**REASONING, "id": "rs_2"}, call("a", "memory")),
            response(message("All found.")),
        )
        loop = search_loop(
            llm_client(OPENAI, openai=openai_provider(api)), enable_thinking=True
        )

        self.assertEqual(loop.run_to_completion(), "All found.")
        self.assertEqual(loop.turns[0].calls[0].args, {"query": "accuracy"})
        sent = api.requests[2]
        # Nothing is stored with the provider, so the reasoning travels with
        # the request, at the model's configured effort.
        self.assertEqual(
            (sent["store"], sent["include"], sent["reasoning"]),
            (
                False,
                ["reasoning.encrypted_content"],
                {"effort": "high", "summary": "auto"},
            ),
        )
        # The system prompt, the question, then each turn: its reasoning, its
        # calls, their outputs. The model reused a call id; ids are made
        # unique across the request.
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
        self.assertEqual(
            items[: len(api.requests[1]["input"])], api.requests[1]["input"]
        )


class StreamedTurnTest(LoopTestCase):
    """An answer streamed to its reader can first call a tool: the stream ends
    on the call, and the next stream replays the turn and writes the answer."""

    async def answer(self, loop: AgentLoop) -> str:
        text = ""
        while not loop.done:
            text = "".join([chunk.text async for chunk in loop.stream()])
            if loop.calls:
                loop.record([loop.run(call) for call in loop.calls])
        return text

    async def test_on_gemini(self):
        api = FakeAPI(
            sse(
                gemini({"text": "I'll look."}, finish=None),
                gemini(gemini_call("figure 3", "c2lnLTE=")),
            ),
            sse(gemini({"text": "It rises."})),
        )
        loop = search_loop(llm_client(GEMINI, gemini=gemini_provider(api)))

        self.assertEqual(await self.answer(loop), "It rises.")
        self.assertEqual(
            api.paths, ["v1/models/gemini-3.8-flash:streamGenerateContent?alt=sse"] * 2
        )
        question, turn, results = api.requests[1]["contents"]
        self.assertEqual(
            turn,
            {
                "role": "model",
                "parts": [{"text": "I'll look."}, gemini_call("figure 3", "c2lnLTE=")],
            },
        )
        self.assertEqual(
            results["parts"][0]["functionResponse"],
            {"name": "search", "response": {"result": "hits for figure 3"}},
        )

    async def test_on_claude(self):
        turn = [
            thinking("sig-1"),
            {"type": "text", "text": "I'll look."},
            tool_use("toolu_a", "figure 3"),
        ]
        api = FakeAPI(
            sse(*claude_events(*turn)),
            sse(*claude_events({"type": "text", "text": "It rises."})),
        )
        loop = search_loop(llm_client(CLAUDE, anthropic=claude_provider(api)))

        self.assertEqual(await self.answer(loop), "It rises.")
        self.assertEqual(loop.turns[0].calls[0].args, {"query": "figure 3"})
        first, second = api.requests
        self.assertEqual((first["stream"], second["stream"]), (True, True))
        # The turn is rebuilt from its stream's deltas as Claude made it.
        self.assertEqual(second["messages"][1], {"role": "assistant", "content": turn})
        (result,) = second["messages"][2]["content"]
        self.assertEqual(
            (result["tool_use_id"], result["content"]),
            ("toolu_a", "hits for figure 3"),
        )

    async def test_on_the_responses_api(self):
        api = FakeAPI(
            sse(completed(REASONING, call("a", "figure 3"))),
            sse(delta("It rises."), completed(message("It rises."))),
        )
        loop = search_loop(llm_client(OPENAI, openai=openai_provider(api)))

        self.assertEqual(await self.answer(loop), "It rises.")
        self.assertEqual(
            [i.get("type") for i in api.requests[1]["input"][2:]],
            ["reasoning", "function_call", "function_call_output"],
        )
        self.assertEqual(
            api.requests[1]["input"][2]["encrypted_content"], "opaque-reasoning"
        )


class AnotherModelsTurnsTest(LoopTestCase):
    """A turn's replay state is readable only by the model that made it.
    Another model gets the turn rebuilt from its text, calls and results."""

    def test_claude_takes_over_a_loop_gemini_started(self):
        gemini_api = FakeAPI(
            gemini(gemini_call("accuracy", "c2lnLTE=")),
            gemini(gemini_call("latency", "c2lnLTI=")),
            503,
            503,
        )
        claude_api = FakeAPI(claude({"type": "text", "text": "Found both."}))
        loop = search_loop(
            llm_client(
                GEMINI,
                CLAUDE,
                gemini=gemini_provider(gemini_api),
                anthropic=claude_provider(claude_api),
            )
        )

        self.assertEqual(loop.run_to_completion(), "Found both.")
        # Gemini is left to decide whether to call a tool at all, and gets its
        # own turn back with its thought signature.
        second = gemini_api.requests[1]
        self.assertNotIn("toolConfig", second)
        turn, results = second["contents"][1:]
        self.assertEqual(turn["parts"], [gemini_call("accuracy", "c2lnLTE=")])
        self.assertEqual(
            results["parts"][0]["functionResponse"]["response"],
            {"result": "hits for accuracy"},
        )
        # Claude gets both turns without the signatures, under ids of its own
        # form.
        messages = claude_api.requests[0]["messages"]
        self.assertEqual(
            [m["content"] for m in messages[1::2][:2]],
            [
                [
                    {
                        "type": "tool_use",
                        "id": f"toolu_{n}",
                        "name": "search",
                        "input": {"query": query},
                    }
                ]
                for n, query in enumerate(["accuracy", "latency"])
            ],
        )
        self.assertEqual(messages[2]["content"][0]["tool_use_id"], "toolu_0")

    def test_openai_takes_over_a_loop_another_responses_model_started(self):
        meta_api = FakeAPI(response(REASONING, call("a", "accuracy")), 503, 503)
        openai_api = FakeAPI(response(message("answered")))
        loop = search_loop(
            llm_client(
                META,
                OPENAI,
                meta=meta_provider(meta_api),
                openai=openai_provider(openai_api),
            )
        )

        self.assertEqual(loop.run_to_completion(), "answered")
        self.assertEqual(meta_api.requests[1]["input"][1]["type"], "reasoning")
        # Meta's encrypted reasoning means nothing to OpenAI, which rejects it.
        self.assertEqual(
            [i["type"] for i in openai_api.requests[0]["input"][2:]],
            ["function_call", "function_call_output"],
        )
        # The loop's own copy is untouched, for when its model serves it again.
        self.assertEqual(loop.turns[0].replay[0]["id"], "rs_1")


class EarlierAnswersTurnsTest(LoopTestCase):
    """The tool turns behind an earlier answer are part of the conversation:
    they come back where they happened, ahead of the answer they led to."""

    HISTORY = [
        Message(role="user", content="What does figure 3 show?", references=None),
        ToolTurn(
            provider="gemini",
            model="gemini-3.8-flash",
            text="I'll look at it.",
            calls=[ToolCall(name="search", args={"query": "figure 3"})],
            results=[PAGE],
        ),
        Message(role="assistant", content="Accuracy by size.", references=None),
    ]

    def test_on_claude_with_the_history_still_cached_apart(self):
        api = FakeAPI(claude({"type": "text", "text": "It plateaus."}))
        client = llm_client(CLAUDE, anthropic=claude_provider(api))

        client.generate_content(
            "And at the largest size?",
            history=self.HISTORY,
            function_declarations=[SEARCH],
        )

        (sent,) = api.requests
        question, turn, result, answer, follow_up = sent["messages"]
        self.assertEqual(
            [m["role"] for m in sent["messages"]],
            ["user", "assistant", "user", "assistant", "user"],
        )
        self.assertEqual(
            turn["content"],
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
        self.assertIn("cache_control", answer["content"][-1])

    def test_on_the_responses_api_with_call_ids_carried_on(self):
        api = FakeAPI(response(call("a", "memory")), response(message("All found.")))
        loop = search_loop(
            llm_client(OPENAI, openai=openai_provider(api)), history=self.HISTORY
        )

        loop.run_to_completion()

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


class ImageResultTest(LoopTestCase):
    """A page a tool shows goes back to the model as an image inside the
    call's result, at the resolution it was asked to be read at."""

    def second_request(self, api: FakeAPI, entry: ModelEntry, provider: Any):
        client = llm_client(entry, **{entry.provider: provider})
        search_loop(client, lambda query: PAGE).run_to_completion()
        return api.requests[1]

    def test_on_claude_without_spending_a_cache_breakpoint(self):
        api = FakeAPI(
            claude(tool_use("toolu_a", "figure 3")),
            claude({"type": "text", "text": "It rises."}),
        )
        sent = self.second_request(api, CLAUDE, claude_provider(api))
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
        sent = self.second_request(api, GEMINI, gemini_provider(api))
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

    def test_on_the_responses_api_at_high_detail(self):
        api = FakeAPI(response(call("a", "figure 3")), response(message("It rises.")))
        sent = self.second_request(api, OPENAI, openai_provider(api))
        (output,) = [
            item for item in sent["input"] if item.get("type") == "function_call_output"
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


class LoopBoundsTest(LoopTestCase):
    def loop(self, api: FakeAPI, ran: List[str], **options: Any) -> AgentLoop:
        loop = search_loop(
            llm_client(CLAUDE, anthropic=claude_provider(api)),
            lambda query: ran.append(query) or "x" * 500,
            max_turns=2,
            **options,
        )
        loop.run_to_completion()
        return loop

    def test_a_long_result_is_cut_and_the_last_turn_can_only_reply(self):
        api = FakeAPI(
            claude(tool_use("toolu_a", "accuracy")),
            claude({"type": "text", "text": "Accuracy is 91%."}),
        )
        loop = self.loop(api, [], result_chars=100)

        first, last = api.requests
        (sent,) = last["messages"][2]["content"]
        # The model is shown the start of the result and told how much of it
        # that is.
        self.assertTrue(sent["content"].startswith("x" * 100 + "\n"))
        self.assertNotIn("x" * 101, sent["content"])
        self.assertIn("100 of 500", sent["content"])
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
        self.assertEqual(api.requests[1]["tool_choice"], {"type": "auto"})
        (result,) = api.requests[1]["messages"][2]["content"]
        self.assertEqual(result["content"], "x" * 500)


if __name__ == "__main__":
    unittest.main()
