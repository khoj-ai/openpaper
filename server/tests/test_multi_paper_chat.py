"""A multi-paper chat turn, gathering then answering, with the database reads
and the model provider faked.

A set of papers small enough to read whole reaches the answer whole, in its
system prompt where later turns read it from the cache, and gathering only
takes the actions the request asks for. A larger set is searched, and the
answer gets the passages found. Pages gathering views reach the answer as
images. The answer's citations each name the paper their passage is in.
"""

import json
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pymupdf
from app.llm import evidence_operations
from app.llm.evidence_operations import FULL_TEXT_CHARS
from app.llm.model_config import ModelEntry, ModelType
from app.llm.multi_paper_operations import MultiPaperOperations
from app.llm.provider import FileContent, LLMResponse, StreamChunk, SupplementaryContent
from app.schemas.message import EvidenceSummaryResponse
from app.schemas.responses import ToolCall


class RecordingProvider:
    """Makes the scripted tool calls, one turn each, then answers every call
    without one, and keeps what it was sent. Asked to compact evidence, it
    returns the summaries it was given."""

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

    def generate_content(self, model, contents, **kwargs):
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
    operations = MultiPaperOperations(models={})
    operations.models = {role: [ModelEntry("gemini", "m")] for role in ModelType}
    operations._providers = {"gemini": provider}  # type: ignore[dict-item]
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
            db=None,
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
                db=None,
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


if __name__ == "__main__":
    unittest.main()
