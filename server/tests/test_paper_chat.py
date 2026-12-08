"""Chat with a single paper, with the database reads, the paper's download and
the model provider faked.

The model reads the paper's text, page by page, from its system prompt, and
views a page when the question needs it seen, the answer going on once it has.
A scan, whose PDF holds no text, is read as the PDF, as is a PDF the reader
fails on or can't finish in time.

Through the route, with the database real, a turn holds no connection while
the model answers, and saves the turn once it has.
"""

import asyncio
import json
import random
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import httpx
import pymupdf
from app.auth.dependencies import SESSION_COOKIE_NAME
from app.database.crud.user_crud import user as user_crud
from app.database.database import engine
from app.database.models import ConversableType, Conversation, Message, Paper
from app.helpers import pdf_pages
from app.helpers.s3 import s3_service
from app.llm import paper_operations
from app.llm.model_config import ModelEntry, ModelType
from app.llm.operations import operations as app_operations
from app.llm.paper_operations import PaperOperations
from app.llm.provider import FileContent, StreamChunk
from app.main import app
from app.schemas.responses import ToolCall
from tests.db import DatabaseTestCase
from tests.fakes import llm_client
from tests.zotero_fake import FakeS3

ANSWER = (
    "Accuracy rises with model size [^1].\n"
    '---EVIDENCE---\n@cite[1]\n"Figure 2: Accuracy by model size"\n'
    "---END-EVIDENCE---"
)


class ScriptedProvider:
    """Streams each turn as scripted, its text a line at a time and then the
    calls it ends on, and keeps what each stream was sent, and how many of
    the pool's connections were out as it began."""

    def __init__(self, *turns: tuple[str, list[ToolCall]]):
        self.turns = list(turns)
        self.streams: list[dict] = []

    async def send_message_stream(
        self, model, message, history, system_prompt, file=None, **kwargs
    ):
        self.streams.append(
            {
                "history": history,
                "system_prompt": system_prompt,
                "file": file,
                "connections_out": engine.pool.checkedout(),
                **kwargs,
            }
        )
        text, calls = self.turns.pop(0)
        for line in text.splitlines(keepends=True):
            yield StreamChunk(text=line, model=model, provider="gemini")
        yield StreamChunk(
            text="", model=model, provider="gemini", is_done=True, tool_calls=calls
        )


def pdf(*pages: str) -> bytes:
    with pymupdf.open() as doc:
        for text in pages:
            doc.new_page().insert_text((72, 72), text)
        return doc.tobytes()


def prose(seed: int) -> str:
    """Lines of varied words, as a page of a paper holds."""
    words = random.Random(seed).choices(
        "the model accuracy rose fell with size data loss scale trial dose "
        "measured across seven sites under three regimes compared baseline "
        "variance robust held-out error rate".split(),
        k=300,
    )
    return "\n".join(" ".join(words[i : i + 10]) for i in range(0, 300, 10))


def answer(chunks: list[dict]) -> str:
    return "".join(c["content"] for c in chunks if c["type"] == "content")


async def chat(
    provider: ScriptedProvider, paper_pdf: bytes, history: list[Message] = []
) -> list[dict]:
    operations = llm_client(
        ModelEntry("gemini", "m"), cls=PaperOperations, gemini=provider
    )
    paper = SimpleNamespace(
        id=uuid4(), title="Scaling study", s3_object_key="papers/s.pdf", raw_content=""
    )
    with patch("app.llm.paper_operations.paper_crud.get", return_value=paper), patch(
        "app.llm.paper_operations.message_crud.get_conversation_messages",
        return_value=history,
    ), patch(
        "app.llm.paper_operations.s3_service.download_bytes", return_value=paper_pdf
    ), patch(
        "app.llm.base.track_event"
    ):
        return [
            chunk
            async for chunk in operations.chat_with_paper(
                paper_id=str(paper.id),
                conversation_id=str(uuid4()),
                question="How does accuracy change with size?",
                current_user=SimpleNamespace(id="user-1"),
            )
        ]


class TextFirstTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_text_is_read_and_a_page_viewed_when_needed(self):
        provider = ScriptedProvider(
            ("", [ToolCall(name="view_pages", args={"pages": [2]})]),
            (ANSWER, []),
        )
        chunks = await chat(
            provider,
            pdf(prose(1), "Figure 2: Accuracy by model size", prose(2)),
        )

        first, then = provider.streams
        self.assertIsNone(first["file"])
        self.assertIn(
            '<page number="2">\nFigure 2: Accuracy by model size\n</page>',
            first["system_prompt"],
        )
        (tool,) = first["function_declarations"]
        self.assertEqual(
            (tool["name"], tool["parameters"]["required"]), ("view_pages", [])
        )
        # The page went back as an image inside the call's result.
        (turn,) = then["tool_turns"]
        label, image = turn.results[0]
        self.assertIn('Page 2 of 3 of "Scaling study"', label.text)
        self.assertEqual(image.mime_type, "image/jpeg")
        # The answer streams, with its citations, after a status for the view.
        self.assertEqual(
            [(c["type"], c["content"]) for c in chunks if c["type"] == "status"],
            [("status", "Viewing page 2")],
        )
        *_, references, trace = [c for c in chunks if c["type"] != "content"]
        self.assertEqual(
            [c["type"] for c in chunks if c["type"] != "content"],
            ["status", "references", "trace"],
        )
        self.assertEqual(
            references["content"]["citations"][0]["reference"],
            '"Figure 2: Accuracy by model size"',
        )

    async def test_an_answer_cut_off_inside_its_evidence_keeps_its_citations(self):
        cut_off = ANSWER.removesuffix(' size"\n---END-EVIDENCE---')

        chunks = await chat(ScriptedProvider((cut_off, [])), pdf(prose(1)))

        self.assertEqual(answer(chunks), ANSWER.split("---")[0])
        (references,) = [c["content"] for c in chunks if c["type"] == "references"]
        self.assertEqual(
            references["citations"],
            [{"key": 1, "reference": '"Figure 2: Accuracy by model'}],
        )

    async def test_what_is_said_before_viewing_a_page_is_its_status(self):
        view = [ToolCall(name="view_pages", args={"pages": [1]})]
        paper = pdf(prose(1), prose(2))

        brief = await chat(
            ScriptedProvider(("I'll check the figure.\n", view), (ANSWER, [])), paper
        )
        # Said at length, it has streamed by the time the call comes, and is
        # taken back.
        lengthy = await chat(ScriptedProvider((prose(3), view), (ANSWER, [])), paper)

        self.assertEqual(
            [c["content"] for c in brief if c["type"] == "status"],
            ["I'll check the figure."],
        )
        self.assertEqual(answer(brief), ANSWER.split("---")[0])
        reset = lengthy.index({"type": "reset", "content": ""})
        self.assertIn(prose(3)[:20], answer(lengthy[:reset]))
        self.assertEqual(answer(lengthy[reset:]), ANSWER.split("---")[0])

    async def test_the_next_turn_remembers_the_pages_this_one_viewed(self):
        paper = pdf(prose(1), "Figure 2: Accuracy by model size", prose(2))
        view = ToolCall(name="view_pages", args={"pages": [1, 2]})
        first = ScriptedProvider(("I'll check the figure.", [view]), (ANSWER, []))
        chunks = await chat(first, paper)
        (trace,) = [c["content"] for c in chunks if c["type"] == "trace"]
        history = [
            Message(role="user", content="How does accuracy change with size?"),
            Message(role="assistant", content=answer(chunks), trace=trace),
        ]

        then = ScriptedProvider((ANSWER, []))
        with patch.object(paper_operations, "HISTORY_PAGE_IMAGES", 1):
            await chat(then, paper, history)

        # The trace keeps the pages by number, not their images.
        self.assertNotIn("data", json.dumps(trace))
        question, turn, reply = then.streams[0]["history"]
        self.assertEqual((question, reply), tuple(history))
        self.assertEqual((turn.text, turn.calls), ("I'll check the figure.", [view]))
        # Past the budget, the earlier page is a note; the later one is the
        # image the model saw, rendered again.
        (viewed,) = first.streams[1]["tool_turns"]
        note, kept = turn.results[0][1], turn.results[0][3]
        self.assertIn("page 1 is no longer attached", note.text)
        self.assertEqual(kept.data, viewed.results[0][3].data)
        self.assertEqual(turn.results[0][2], viewed.results[0][2])

    async def test_a_scan_is_read_as_its_pdf(self):
        provider = ScriptedProvider((ANSWER, []))
        scan = pdf("", "")

        await chat(provider, scan)

        (stream,) = provider.streams
        self.assertIsInstance(stream["file"], FileContent)
        self.assertEqual(stream["file"].data, scan)
        self.assertIsNone(stream.get("function_declarations"))

    async def test_a_pdf_its_text_cannot_be_read_from_is_read_as_its_pdf(self):
        paper = pdf(prose(1), prose(2))
        broken = ScriptedProvider((ANSWER, []))
        slow = ScriptedProvider((ANSWER, []))

        await chat(broken, b"%PDF-1.7 truncated")
        with patch.object(pdf_pages, "PDF_SECONDS", 1e-6):
            await chat(slow, paper)
        # The reader that ran out of time is gone; the next chat gets another.
        then = ScriptedProvider((ANSWER, []))
        await chat(then, paper)

        self.assertEqual(broken.streams[0]["file"].data, b"%PDF-1.7 truncated")
        self.assertEqual(slow.streams[0]["file"].data, paper)
        self.assertIsNone(then.streams[0]["file"])
        self.assertIn(prose(2).splitlines()[0], then.streams[0]["system_prompt"])


class ChatRouteTest(DatabaseTestCase):
    def test_the_model_answers_with_no_connection_held(self):
        user = self.make_user()
        token = str(user_crud.create_session(self.db, user_id=user.id).token)
        paper = Paper(
            user_id=user.id,
            title="Scaling study",
            file_url="https://example.com/s.pdf",
            s3_object_key="papers/s.pdf",
        )
        self.db.add(paper)
        self.db.flush()
        conversation = Conversation(
            user_id=user.id,
            conversable_id=paper.id,
            conversable_type=ConversableType.PAPER,
        )
        self.db.add(conversation)
        self.db.commit()
        paper_id, conversation_id = str(paper.id), conversation.id
        # Nor does the test's own session hold one.
        self.db.close()

        s3 = FakeS3()
        s3.objects["papers/s.pdf"] = pdf(
            prose(1), "Figure 2: Accuracy by model size", prose(2)
        )
        provider = ScriptedProvider(
            ("", [ToolCall(name="view_pages", args={"pages": [2]})]),
            (ANSWER, []),
        )

        async def post() -> httpx.Response:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test",
                cookies={SESSION_COOKIE_NAME: token},
            ) as client:
                return await client.post(
                    "/api/message/chat/paper",
                    json={
                        "paper_id": paper_id,
                        "conversation_id": str(conversation_id),
                        "user_query": "How does accuracy change with size?",
                    },
                )

        with patch.object(s3_service, "s3_client", s3), patch.object(
            app_operations,
            "models",
            {tier: [ModelEntry("gemini", "m")] for tier in ModelType},
        ), patch.object(app_operations, "_providers", {"gemini": provider}):
            response = asyncio.run(post())

        self.assertEqual(response.status_code, 200)
        self.assertEqual([s["connections_out"] for s in provider.streams], [0, 0])
        saved = (
            self.db.query(Message)
            .filter_by(conversation_id=conversation_id)
            .order_by(Message.sequence)
            .all()
        )
        self.assertEqual([m.role for m in saved], ["user", "assistant"])
        self.assertEqual(saved[1].content, ANSWER.split("---")[0])


if __name__ == "__main__":
    unittest.main()
