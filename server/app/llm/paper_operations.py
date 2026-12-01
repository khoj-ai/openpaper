import asyncio
import itertools
import logging
import re
import uuid
from typing import Any, AsyncGenerator, Dict, List, Literal, Optional, Sequence, Union

from app.database.crud.paper_crud import paper_crud
from app.database.models import Message, Paper
from app.helpers.pdf_pages import PdfReadError, has_text, page_texts, render_pages
from app.llm.agent_loop import AgentLoop
from app.llm.base import BaseLLMClient
from app.llm.citation_handler import CitationHandler
from app.llm.json_parser import JSONParser
from app.llm.model_config import ModelType
from app.llm.prompts import (
    ANSWER_PAPER_QUESTION_SYSTEM_PROMPT,
    ANSWER_PAPER_QUESTION_USER_MESSAGE,
    CONCISE_MODE_INSTRUCTIONS,
    DETAILED_MODE_INSTRUCTIONS,
    GENERATE_NARRATIVE_SUMMARY,
    NORMAL_MODE_INSTRUCTIONS,
    PAPER_TEXT_PROMPT,
)
from app.llm.provider import ChatHistory, FileContent, StreamChunk, TextContent
from app.llm.tools.file_tools import page_image_name, view_pages_of
from app.schemas.message import ResponseStyle
from app.schemas.responses import AudioOverviewForLLM, ToolCall, ToolTurn
from app.schemas.user import CurrentUser
from fastapi import Depends
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

from app.database.crud.message_crud import message_crud
from app.database.database import get_db
from app.helpers.s3 import s3_service

# Model calls single-paper chat makes for one answer: up to three turns that
# view pages, then the answer.
PAPER_CHAT_MAX_TURNS = 4
# Longer than the line a model says before a tool call, if it says one.
NARRATION_CHARS = 200
# Page images from earlier answers that go back to the model with the
# conversation, the latest kept: enough to talk on about the pages it viewed
# last, without a long conversation resending every page it ever viewed.
HISTORY_PAGE_IMAGES = 4


def record_tool_turn(turn: ToolTurn) -> Dict[str, Any]:
    """A tool turn as its answer's trace keeps it: each page image by its
    page number, not its bytes, and without the provider's replay state."""
    return {
        "provider": turn.provider,
        "model": turn.model,
        "text": turn.text,
        "calls": [{"name": call.name, "args": call.args} for call in turn.calls],
        "results": [
            (
                result
                if isinstance(result, str)
                else [
                    (
                        {"page": int(re.sub(r"\D", "", part.filename or ""))}
                        if isinstance(part, FileContent)
                        else {"text": part.text}
                    )
                    for part in result
                ]
            )
            for result in turn.results
        ],
    }


async def with_tool_turns(history: List[Message], pdf: bytes) -> ChatHistory:
    """The conversation with the tool turns each answer took ahead of it,
    rebuilt from their records. The last HISTORY_PAGE_IMAGES page images are
    rendered again, the same bytes as before; an earlier one is a note that
    the page was viewed."""
    recorded = [
        (message, (message.trace or {}).get("tool_turns") or []) for message in history
    ]
    pages = [
        part["page"]
        for _, turns in recorded
        for turn in turns
        for result in turn["results"]
        if not isinstance(result, str)
        for part in result
        if "page" in part
    ]
    first_shown = max(len(pages) - HISTORY_PAGE_IMAGES, 0)
    images: Dict[int, bytes] = {}
    if pages[first_shown:]:
        try:
            images = await asyncio.to_thread(
                render_pages, pdf, sorted(set(pages[first_shown:]))
            )
        except PdfReadError:
            pass

    shown = itertools.count()

    def part(record: Dict[str, Any]) -> Union[TextContent, FileContent]:
        if "text" in record:
            return TextContent(text=record["text"])
        page = record["page"]
        image = images.get(page) if next(shown) >= first_shown else None
        if image is None:
            return TextContent(
                text=f"(The image of page {page} is no longer attached. "
                "View the page again to see it.)"
            )
        return FileContent(
            data=image,
            mime_type="image/jpeg",
            filename=page_image_name(page),
            detail="high",
        )

    transcript: List[Union[Message, ToolTurn]] = []
    for message, turns in recorded:
        transcript.extend(
            ToolTurn(
                provider=turn["provider"],
                model=turn["model"],
                text=turn["text"],
                calls=[ToolCall(**call) for call in turn["calls"]],
                results=[
                    (
                        result
                        if isinstance(result, str)
                        else [part(record) for record in result]
                    )
                    for result in turn["results"]
                ],
            )
            for turn in turns
        )
        transcript.append(message)
    return transcript


class PaperNotFoundError(ValueError):
    """The paper asked about doesn't exist, or doesn't belong to the user."""


class PaperOperations(BaseLLMClient):
    """Operations related to paper analysis and chat functionality"""

    def create_narrative_summary(
        self,
        paper_id: str,
        user: CurrentUser,
        length: Optional[Literal["short", "medium", "long"]] = "medium",
        additional_instructions: Optional[str] = None,
        db: Session = Depends(get_db),
    ) -> AudioOverviewForLLM:
        """
        Create a narrative summary of the paper using the specified model
        """
        paper = paper_crud.get(db, id=paper_id, user=user)

        if not paper:
            raise ValueError(f"Paper with ID {paper_id} not found.")

        # Word count targets for audio durations at ~150 words/min
        # short: ~3 min, medium: ~7 min, long: ~14 min
        word_count_map = {
            "short": 450,
            "medium": 1000,
            "long": 2000,
        }

        formatted_prompt = GENERATE_NARRATIVE_SUMMARY.format(
            additional_instructions=additional_instructions,
            length=word_count_map.get(str(length), word_count_map["medium"]),
        )

        pdf_bytes = s3_service.download_bytes(str(paper.s3_object_key))

        message_content = [
            FileContent(
                data=pdf_bytes,
                mime_type="application/pdf",
                filename=f"{paper.title or 'paper'}.pdf",
                text_fallback=str(paper.raw_content) if paper.raw_content else None,
            ),
            TextContent(text=formatted_prompt),
        ]

        # Generate narrative summary using the LLM
        response = self.generate_content(
            contents=message_content,
            schema=AudioOverviewForLLM,
        )

        try:
            if response and response.text:
                # Parse the response text as JSON
                response_json = JSONParser.validate_and_extract_json(response.text)
                # Validate against the AudioOverview schema
                audio_overview = AudioOverviewForLLM.model_validate(response_json)
                return audio_overview
            else:
                raise ValueError("Empty response from LLM.")
        except ValueError as e:
            logger.error(f"Error parsing LLM response: {e}", exc_info=True)
            raise ValueError(f"Invalid response from LLM: {str(e)}")

    async def chat_with_paper(
        self,
        paper_id: str,
        conversation_id: str,
        question: str,
        current_user: CurrentUser,
        user_references: Optional[Sequence[str]] = None,
        response_style: Optional[str] = "normal",
        model_type: ModelType = ModelType.PAPER,
        db: Session = Depends(get_db),
    ) -> AsyncGenerator[Union[str, dict], None]:
        """
        Chat with the paper using the specified model
        """

        user_citations = (
            CitationHandler.convert_references_to_citations(user_references)
            if user_references
            else None
        )

        paper: Paper = paper_crud.get(db, id=paper_id, user=current_user)

        if not paper:
            raise PaperNotFoundError(f"Paper with ID {paper_id} not found.")

        casted_conversation_id = uuid.UUID(conversation_id)

        conversation_history = message_crud.get_conversation_messages(
            db, conversation_id=casted_conversation_id, current_user=current_user
        )

        additional_instructions = ""

        if response_style == ResponseStyle.DETAILED:
            additional_instructions = DETAILED_MODE_INSTRUCTIONS
        elif response_style == ResponseStyle.CONCISE:
            additional_instructions = CONCISE_MODE_INSTRUCTIONS
        else:
            additional_instructions = NORMAL_MODE_INSTRUCTIONS

        # The response style rides with the question, so changing it leaves
        # the system prompt, and the paper it holds, cached.
        system_prompt = ANSWER_PAPER_QUESTION_SYSTEM_PROMPT.format()
        formatted_prompt = ANSWER_PAPER_QUESTION_USER_MESSAGE.format(
            question=f"{question}\n\n{user_citations}" if user_citations else question,
            additional_instructions=additional_instructions,
        )

        evidence_buffer: list[str] = []
        text_buffer: str = ""
        in_evidence_section = False

        START_DELIMITER = "---EVIDENCE---"
        END_DELIMITER = "---END-EVIDENCE---"

        # This runs inside an async generator, so the blocking download goes to
        # a thread: run inline, a multi-megabyte PDF stalls the whole worker's
        # event loop, including every other user's in-flight LLM stream.
        pdf_bytes = await asyncio.to_thread(
            s3_service.download_bytes, str(paper.s3_object_key)
        )
        try:
            texts = await asyncio.to_thread(page_texts, pdf_bytes)
        except PdfReadError:
            texts = []

        message_content = [
            TextContent(text=formatted_prompt),
        ]

        # Text first: the paper's text, with the pages to view on demand. A
        # scan has no text to read, nor a PDF its text can't be read from, so
        # the model reads the PDF itself.
        chunks = (
            self._answer_from_text(
                paper,
                pdf_bytes,
                texts,
                system_prompt,
                message_content,
                conversation_history,
                model_type,
            )
            if has_text(texts)
            else self.send_message_stream(
                message=message_content,
                file=FileContent(
                    data=pdf_bytes,
                    mime_type="application/pdf",
                    filename=f"{paper.title or 'paper'}.pdf",
                    text_fallback=str(paper.raw_content) if paper.raw_content else None,
                ),
                system_prompt=system_prompt,
                history=conversation_history,
                model_type=model_type,
            )
        )

        async for chunk in chunks:
            if isinstance(chunk, dict):
                yield chunk
                continue

            if chunk.is_restart:
                # The upstream connection dropped mid-answer and the request was
                # re-sent. The partial answer is not resumable, so drop the
                # parse state and tell the client to clear what it rendered.
                evidence_buffer = []
                text_buffer = ""
                in_evidence_section = False
                yield {"type": "reset", "content": ""}
                continue

            text = chunk.text

            logger.debug(f"Received chunk: {text}")

            if not text:
                continue

            text_buffer += text

            # Check for start delimiter
            if not in_evidence_section and START_DELIMITER in text_buffer:
                in_evidence_section = True
                # Split at delimiter and yield any content that came before
                pre_evidence = text_buffer.split(START_DELIMITER)[0]
                if pre_evidence:
                    yield {"type": "content", "content": pre_evidence}
                # Start the evidence buffer
                evidence_buffer = [text_buffer.split(START_DELIMITER)[1]]
                # Clear the text buffer
                text_buffer = ""
                continue

            reconstructed_buffer = "".join(evidence_buffer + [text_buffer]).strip()

            if in_evidence_section and END_DELIMITER in reconstructed_buffer:
                # Find the position of the delimiter in the reconstructed buffer
                delimiter_pos = reconstructed_buffer.find(END_DELIMITER)
                evidence_part = reconstructed_buffer[:delimiter_pos]
                remaining = reconstructed_buffer[delimiter_pos + len(END_DELIMITER) :]

                # Parse the complete evidence block
                structured_evidence = CitationHandler.parse_evidence_block(
                    evidence_part
                )

                # Yield both raw and structured evidence
                yield {
                    "type": "references",
                    "content": {
                        "citations": structured_evidence,
                    },
                }

                # Reset buffers and state
                in_evidence_section = False
                evidence_buffer = []
                text_buffer = remaining

                # Yield any remaining content after evidence section
                if remaining:
                    yield {"type": "content", "content": remaining}
                continue

            # Handle normal streaming
            if in_evidence_section:
                evidence_buffer.append(text)
                text_buffer = ""
            else:
                # Keep a reasonable buffer size for detecting delimiters
                if len(text_buffer) > len(START_DELIMITER) * 2:
                    to_yield = text_buffer[: -len(START_DELIMITER)]
                    yield {"type": "content", "content": to_yield}
                    text_buffer = text_buffer[-len(START_DELIMITER) :]

        if text_buffer:
            yield {"type": "content", "content": text_buffer}

    async def _answer_from_text(
        self,
        paper: Paper,
        pdf: bytes,
        texts: List[str],
        system_prompt: str,
        message: List[TextContent],
        history: List[Message],
        model_type: ModelType,
    ) -> AsyncGenerator[Union[StreamChunk, dict], None]:
        """Stream an answer from the paper's text, which sits in the system
        prompt, page by page, where every turn of the conversation reads it
        from the cache. When the question needs a page seen, the model views
        it, and the answer goes on once it has. The pages earlier answers
        viewed come back with the conversation (see with_tool_turns)."""
        title = str(paper.title or "Untitled")
        pages = "\n".join(
            f'<page number="{number}">\n{text.strip()}\n</page>'
            for number, text in enumerate(texts, 1)
        )
        loop = AgentLoop(
            self,
            system_prompt=system_prompt
            + PAPER_TEXT_PROMPT.format(title=title, pages=pages),
            message=message,
            tools=[view_pages_of(pdf, str(paper.id), title)],
            history=await with_tool_turns(history, pdf),
            model_type=model_type,
            max_turns=PAPER_CHAT_MAX_TURNS,
        )
        while not loop.done:
            # A turn may say a line, such as "I'll check the figure", before
            # it calls a tool. Its text is held until it ends, or grows past
            # what such a line runs to, so that line goes to the status and
            # never into the answer.
            held: Optional[List[StreamChunk]] = []
            async for chunk in loop.stream():
                if held is None:
                    yield chunk
                elif chunk.is_restart:
                    held.clear()
                else:
                    held.append(chunk)
                    if sum(len(c.text) for c in held) > NARRATION_CHARS:
                        for c in held:
                            yield c
                        held = None
            if not loop.calls:
                for c in held or []:
                    yield c
                continue
            if held is None:
                # It said more than such a line before calling a tool: take
                # back what streamed of it.
                yield StreamChunk(
                    text="", model=chunk.model, provider=chunk.provider, is_restart=True
                )
            narration = loop.response.text.strip() if loop.response else ""
            if narration:
                yield {"type": "status", "content": narration}
            results = []
            for call in loop.calls:
                viewing = call.args.get("pages")
                if not narration:
                    yield {
                        "type": "status",
                        "content": (
                            f"Viewing page{'s' if len(viewing) > 1 else ''} "
                            f"{', '.join(map(str, viewing))}"
                            if viewing
                            else f"Looking for {call.args.get('find')}"
                        ),
                    }
                results.append(await asyncio.to_thread(loop.run, call))
            loop.record(results)
        # Kept with the answer, so the next turn of the conversation sees what
        # this one viewed, and how.
        if loop.turns:
            yield {
                "type": "trace",
                "content": {
                    "tool_turns": [record_tool_turn(turn) for turn in loop.turns]
                },
            }
