"""A multi-paper chat turn, gathering then answering, with the database reads
and the model provider faked.

A set of papers small enough to read whole reaches the answer whole, in its
system prompt where later turns read it from the cache, and gathering only
takes the actions the request asks for. A larger set is searched, and the
answer gets the passages found.
"""

import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from app.llm.evidence_operations import FULL_TEXT_CHARS
from app.llm.model_config import ModelEntry, ModelType
from app.llm.multi_paper_operations import MultiPaperOperations
from app.llm.provider import LLMResponse, StreamChunk, SupplementaryContent


class RecordingProvider:
    """Answers every call without calling a tool, and keeps what it was sent."""

    def __init__(self):
        self.generated: list[dict] = []
        self.streamed: list[dict] = []

    def generate_content(self, model, contents, **kwargs):
        self.generated.append(kwargs)
        return LLMResponse(text="done", model=model, provider="gemini")

    async def send_message_stream(
        self, model, message, history, system_prompt, file=None, **kwargs
    ):
        self.streamed.append({"message": message, "system_prompt": system_prompt})
        yield StreamChunk(text="The papers agree.", model=model, provider="gemini")


def paper(title: str, text: str, added: int) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid4(),
        title=title,
        raw_content=text,
        authors=["A. Author"],
        publish_date=None,
        created_at=datetime(2026, 1, added),
        abstract=None,
        tags=[],
    )


async def chat_turn(papers: list) -> RecordingProvider:
    provider = RecordingProvider()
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
        async for _ in operations.chat_with_papers(
            conversation_id=conversation_id,
            question="What do they agree on?",
            current_user=user,
            all_papers=papers,
            evidence_gathered=evidence,
            db=None,
        ):
            pass
    return provider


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

        provider = await chat_turn([later, earlier])

        self.assertEqual(offered_tools(provider), ["find_citation"])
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

        provider = await chat_turn(papers)

        self.assertIn("search_all_files", offered_tools(provider))
        self.assertNotIn("x" * 100, provider.streamed[0]["system_prompt"])
        self.assertIn("collected_evidence", evidence_blocks(provider))


if __name__ == "__main__":
    unittest.main()
