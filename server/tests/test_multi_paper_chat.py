"""A multi-paper chat turn, gathering then answering, with the database reads
and the model provider faked.

A set of papers small enough to read whole reaches the answer whole, in its
system prompt where later turns read it from the cache, and gathering only
takes the actions the request asks for. A larger set is searched, and the
answer gets the passages found. Pages gathering views reach the answer as
images. The answer's citations each name the paper their passage is in.

Through the route, with the database real, no connection is held while the
models run, and the turn is saved once it has been answered.
"""

import asyncio
import json
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import httpx
import pymupdf
from app.auth.dependencies import SESSION_COOKIE_NAME
from app.database.crud.paper_crud import paper_crud
from app.database.crud.user_crud import user as user_crud
from app.database.database import engine
from app.database.models import ConversableType, Conversation, Message, Paper
from app.llm import evidence_operations
from app.llm.evidence_operations import FULL_TEXT_CHARS
from app.llm.model_config import ModelEntry, ModelType
from app.llm.multi_paper_operations import MultiPaperOperations
from app.llm.operations import operations as app_operations
from app.llm.provider import FileContent, LLMResponse, StreamChunk, SupplementaryContent
from app.main import app
from app.schemas.message import EvidenceSummaryResponse
from app.schemas.responses import ToolCall
from tests.db import DatabaseTestCase
from tests.fakes import llm_client


class RecordingProvider:
    """Makes the scripted tool calls, one turn each, then answers every call
    without one, and keeps what it was sent, and how many of the pool's
    connections were out at each call. Asked to compact evidence, it returns
    the summaries it was given."""

    def __init__(
        self,
        *turns: list[ToolCall],
        answer: str = "The papers agree.",
        summaries: dict[str, str] | None = None,
    ):
        self.turns = list(turns)
        self.answer = answer
        self.summaries = summaries or {}
        self.generated: list[dict] = []
        self.streamed: list[dict] = []
        self.connections_out: list[int] = []

    def generate_content(self, model, contents, **kwargs):
        self.connections_out.append(engine.pool.checkedout())
        self.generated.append(kwargs)
        if kwargs.get("schema") is EvidenceSummaryResponse:
            papers = [
                {"paper_id": paper_id, "summary": summary, "citations": []}
                for paper_id, summary in self.summaries.items()
            ]
            return LLMResponse(
                text=json.dumps({"papers": papers}), model=model, provider="gemini"
            )
        calls = self.turns.pop(0) if self.turns else []
        return LLMResponse(
            text="DONE", model=model, provider="gemini", tool_calls=calls
        )

    async def send_message_stream(
        self, model, message, history, system_prompt, file=None, **kwargs
    ):
        self.connections_out.append(engine.pool.checkedout())
        self.streamed.append({"message": message, "system_prompt": system_prompt})
        for line in self.answer.splitlines(keepends=True):
            yield StreamChunk(text=line, model=model, provider="gemini")


def paper(
    title: str, text: str, added: int, abstract: str | None = None
) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid4(),
        title=title,
        raw_content=text,
        authors=["A. Author"],
        publish_date=None,
        created_at=datetime(2026, 1, added),
        abstract=abstract,
        tags=[],
    )


async def chat_turn(
    papers: list, provider: RecordingProvider | None = None
) -> tuple[RecordingProvider, list[dict]]:
    """Run a turn, for what the provider was sent and what the turn yielded."""
    provider = provider or RecordingProvider()
    operations = llm_client(
        ModelEntry("gemini", "m"), cls=MultiPaperOperations, gemini=provider
    )
    user = SimpleNamespace(id="user-1")
    conversation_id = str(uuid4())
    with patch(
        "app.llm.evidence_operations.paper_crud.get_all_available_papers",
        return_value=papers,
    ), patch(
        "app.llm.evidence_operations.message_crud.get_conversation_messages",
        return_value=[],
    ), patch(
        "app.llm.multi_paper_operations.message_crud.get_conversation_messages",
        return_value=[],
    ), patch(
        "app.llm.base.track_event"
    ), patch(
        "app.llm.evidence_operations.track_event"
    ):
        async for chunk in operations.gather_evidence(
            question="What do they agree on?",
            current_user=user,
            conversation_id=conversation_id,
        ):
            if chunk["type"] == "evidence_gathered":
                evidence = chunk["content"]
        answered = [
            chunk
            async for chunk in operations.chat_with_papers(
                conversation_id=conversation_id,
                question="What do they agree on?",
                current_user=user,
                all_papers=papers,
                evidence_gathered=evidence,
            )
        ]
    return provider, answered


def offered_tools(provider: RecordingProvider) -> list[str]:
    return [tool["name"] for tool in provider.generated[0]["function_declarations"]]


def evidence_blocks(provider: RecordingProvider) -> list[str]:
    return [
        part.label
        for part in provider.streamed[0]["message"]
        if isinstance(part, SupplementaryContent)
    ]


class FullTextTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_small_set_of_papers_is_read_whole(self):
        later = paper("Later study", "We find the effect holds.", added=2)
        earlier = paper("Earlier study", "We first report the effect.", added=1)

        provider, _ = await chat_turn([later, earlier])

        self.assertEqual(offered_tools(provider), ["view_pages", "find_citation"])
        system_prompt = provider.streamed[0]["system_prompt"]
        # Both papers whole, in the order they were added.
        self.assertLess(
            system_prompt.index("We first report the effect."),
            system_prompt.index("We find the effect holds."),
        )
        self.assertNotIn("collected_evidence", evidence_blocks(provider))

    async def test_a_larger_set_is_searched(self):
        papers = [
            paper(f"Study {n}", "x" * (FULL_TEXT_CHARS // 2), added=n)
            for n in (1, 2, 3)
        ]

        provider, _ = await chat_turn(papers)

        self.assertIn("search_all_files", offered_tools(provider))
        self.assertNotIn("x" * 100, provider.streamed[0]["system_prompt"])
        self.assertIn("collected_evidence", evidence_blocks(provider))


class CitedAnswerTest(unittest.IsolatedAsyncioTestCase):
    async def test_each_citation_names_the_paper_its_passage_is_in(self):
        first = paper("Earlier study", "We first report the effect.", added=1)
        second = paper("Later study", "We find the effect holds.", added=2)
        answer = (
            "The effect was reported [^1] and later confirmed [^2].\n"
            "---EVIDENCE---\n"
            f'@cite[1|{first.id}]\n"We first report the effect."\n'
            f'@cite[2|{second.id}]\n"We find the effect holds."\n'
            "---END-EVIDENCE---"
        )

        _, chunks = await chat_turn([first, second], RecordingProvider(answer=answer))

        self.assertEqual(
            "".join(c["content"] for c in chunks if c["type"] == "content"),
            "The effect was reported [^1] and later confirmed [^2].\n",
        )
        (references,) = [c["content"] for c in chunks if c["type"] == "references"]
        self.assertEqual(
            references["citations"],
            [
                {
                    "key": 1,
                    "paper_id": str(first.id),
                    "reference": '"We first report the effect."',
                },
                {
                    "key": 2,
                    "paper_id": str(second.id),
                    "reference": '"We find the effect holds."',
                },
            ],
        )

    async def test_a_citation_of_compacted_evidence_carries_the_papers_own_words(self):
        # Too much to read whole and nothing a search finds, so the abstracts
        # are the evidence; too much evidence for the answer, so it is
        # summarized, and the answer can only quote the summary.
        abstract = "We measure accuracy across seven model sizes."
        papers = [
            paper(
                f"Study {n}", "x" * (FULL_TEXT_CHARS // 2), added=n, abstract=abstract
            )
            for n in (1, 2, 3)
        ]
        cited = str(papers[0].id)
        provider = RecordingProvider(
            summaries={cited: "Accuracy was measured at seven sizes [@0]."},
            answer=(
                "Accuracy was tracked across sizes [^1].\n"
                f"---EVIDENCE---\n@cite[1|{cited}]\n"
                '"Accuracy was measured at seven sizes [@0]."\n---END-EVIDENCE---'
            ),
        )

        with patch.object(evidence_operations, "CONTENT_LIMIT_CHAT_EVIDENCE", 100):
            _, chunks = await chat_turn(papers, provider)

        (references,) = [c["content"] for c in chunks if c["type"] == "references"]
        self.assertEqual(
            references["citations"],
            [
                {
                    "key": 1,
                    "paper_id": cited,
                    "reference": f"Abstract of 'Study 1':\n\n{abstract}",
                }
            ],
        )


def pdf(*pages: str) -> bytes:
    with pymupdf.open() as doc:
        for text in pages:
            doc.new_page().insert_text((72, 72), text)
        return doc.tobytes()


class ViewedPagesTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_page_gathering_views_reaches_the_answer(self):
        study = paper("Scaling study", "Accuracy rises with scale.", added=1)
        study.s3_object_key = "papers/scaling.pdf"
        provider = RecordingProvider(
            [
                ToolCall(
                    name="view_pages",
                    args={"paper_id": str(study.id), "find": "Figure 2"},
                )
            ]
        )
        with patch(
            "app.llm.tools.file_tools.paper_crud.get", return_value=study
        ), patch(
            "app.llm.tools.file_tools.s3_service.download_bytes",
            return_value=pdf(
                "Methods", "As Figure 2 shows,", "Figure 2: Accuracy by size"
            ),
        ):
            await chat_turn([study], provider)

        message = provider.streamed[0]["message"]
        images = [part for part in message if isinstance(part, FileContent)]
        labels = [message[message.index(image) - 1].text for image in images]
        # The caption's own page first, then the page that only mentions it.
        self.assertEqual(
            [label.split(" of ")[0] for label in labels], ["Page 3", "Page 2"]
        )
        self.assertIn('Page 3 of 3 of "Scaling study"', labels[0])
        self.assertEqual(
            {(image.mime_type, image.detail) for image in images},
            {("image/jpeg", "high")},
        )


class ChatRouteTest(DatabaseTestCase):
    def test_the_models_run_with_no_connection_held(self):
        user = self.make_user()
        token = str(user_crud.create_session(self.db, user_id=user.id).token)
        # Too long to read whole, so gathering searches them.
        for n in (1, 2):
            text = "\n".join(
                f"Trial {line} of study {n}: accuracy rose with model size."
                for line in range(FULL_TEXT_CHARS // 80)
            )
            paper = Paper(
                user_id=user.id,
                title=f"Study {n}",
                file_url=f"https://example.com/{n}.pdf",
                raw_content=text,
            )
            self.db.add(paper)
            self.db.flush()
            paper_crud.index_paper_passages(
                self.db, paper_id=paper.id, raw_content=text
            )
        conversation = Conversation(
            user_id=user.id, conversable_type=ConversableType.EVERYTHING
        )
        self.db.add(conversation)
        self.db.commit()
        conversation_id = conversation.id
        # Nor does the test's own session hold one.
        self.db.close()
        provider = RecordingProvider(
            [ToolCall(name="search_all_files", args={"query": "accuracy"})],
            answer="Both studies saw accuracy rise with size.",
        )

        async def post() -> httpx.Response:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test",
                cookies={SESSION_COOKIE_NAME: token},
            ) as client:
                return await client.post(
                    "/api/message/chat/everything",
                    json={
                        "conversation_id": str(conversation_id),
                        "user_query": "How does accuracy change with size?",
                    },
                )

        with patch.object(
            app_operations,
            "models",
            {tier: [ModelEntry("gemini", "m")] for tier in ModelType},
        ), patch.object(app_operations, "_providers", {"gemini": provider}):
            response = asyncio.run(post())

        self.assertEqual(response.status_code, 200)
        # Searching, then answering, then naming the conversation.
        self.assertEqual(provider.connections_out, [0, 0, 0, 0])
        (evidence,) = [
            part.content
            for part in provider.streamed[0]["message"]
            if isinstance(part, SupplementaryContent)
            and part.label == "collected_evidence"
        ]
        self.assertIn("accuracy rose with model size", evidence)
        saved = (
            self.db.query(Message)
            .filter_by(conversation_id=conversation_id)
            .order_by(Message.sequence)
            .all()
        )
        self.assertEqual(
            [(m.role, m.content) for m in saved],
            [
                ("user", "How does accuracy change with size?"),
                ("assistant", "Both studies saw accuracy rise with size."),
            ],
        )
        self.assertEqual(self.db.get(Conversation, conversation_id).title, "DONE")


if __name__ == "__main__":
    unittest.main()
