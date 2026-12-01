import asyncio
import json
import logging
import uuid
from contextlib import suppress
from typing import AsyncGenerator, List, Literal, Optional, Sequence, Union

from app.database.crud.message_crud import message_crud
from app.database.crud.paper_crud import paper_crud
from app.database.crud.projects.project_crud import project_crud
from app.database.crud.projects.project_paper_crud import project_paper_crud
from app.database.database import get_db
from app.database.models import Paper
from app.llm.citation_handler import CitationHandler
from app.llm.evidence_operations import (
    MULTI_PAPER_HISTORY_MESSAGES,
    EvidenceOperations,
    format_roster,
    in_roster_order,
)
from app.llm.json_parser import JSONParser
from app.llm.model_config import ModelType
from app.llm.prompts import (
    ANSWER_EVIDENCE_BASED_QUESTION_MESSAGE,
    ANSWER_EVIDENCE_BASED_QUESTION_SYSTEM_PROMPT,
    EVIDENCE_FROM_FULL_TEXT,
    EVIDENCE_FROM_SEARCH,
    GENERATE_MULTI_PAPER_NARRATIVE_SUMMARY,
    format_scope,
)
from app.llm.provider import (
    MessageContent,
    StreamChunk,
    SupplementaryContent,
    TextContent,
)
from app.schemas.artifact import CitationArtifactPayload
from app.schemas.message import EvidenceCollection
from app.schemas.responses import AudioOverviewForLLM
from app.schemas.user import CurrentUser
from fastapi import Depends
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)


class MultiPaperOperations(EvidenceOperations):
    """Operations related to multi-paper analysis and chat functionality.

    Inherits evidence gathering and compaction methods from EvidenceOperations.
    """

    async def chat_with_papers(
        self,
        conversation_id: str,
        question: str,
        current_user: CurrentUser,
        all_papers: List[Paper],
        evidence_gathered: EvidenceCollection,
        user_references: Optional[Sequence[str]] = None,
        mentioned_highlights: Optional[List[dict]] = None,
        project_title: Optional[str] = None,
        is_mention_scoped: bool = False,
        db: Session = Depends(get_db),
    ) -> AsyncGenerator[Union[str, dict], None]:
        """
        Chat with everything in the user's knowledge base using the specified model

        `project_title` and `is_mention_scoped` describe the set of papers this
        answer is being written about. They are the same inputs the gathering
        loop was given, so the answer names the container the search actually
        covered — a project by its title rather than "the library".
        """
        user_citations = (
            CitationHandler.convert_references_to_citations(user_references)
            if user_references
            else None
        )

        casted_conversation_id = uuid.UUID(conversation_id)

        conversation_history = message_crud.get_conversation_messages(
            db,
            conversation_id=casted_conversation_id,
            current_user=current_user,
            page_size=MULTI_PAPER_HISTORY_MESSAGES,
        )

        logger.debug(f"Evidence gathered: {evidence_gathered.get_evidence_dict()}")

        papers_in_context = evidence_gathered.papers_in_context
        formatted_system_prompt = ANSWER_EVIDENCE_BASED_QUESTION_SYSTEM_PROMPT.format(
            scope=format_scope(
                n_papers=len(all_papers),
                project_title=project_title,
                is_mention_scoped=is_mention_scoped,
            ),
            available_papers=format_roster(all_papers),
            evidence_source=(
                EVIDENCE_FROM_FULL_TEXT if papers_in_context else EVIDENCE_FROM_SEARCH
            ),
        )
        # Papers read whole go in the system prompt, ahead of the history, so
        # every later turn of the conversation reads them from the cache.
        if papers_in_context:
            texts = evidence_gathered.get_evidence_dict()
            formatted_system_prompt += "".join(
                f'\n\n<paper id="{paper.id}" title="{paper.title}">\n'
                f"{''.join(texts[str(paper.id)])}\n</paper>"
                for paper in in_roster_order(all_papers)
                if str(paper.id) in texts
            )

        formatted_prompt = ANSWER_EVIDENCE_BASED_QUESTION_MESSAGE.format(
            question=f"{question}\n\n{user_citations}" if user_citations else question,
        )

        evidence_buffer: list[str] = []
        text_buffer: str = ""
        in_evidence_section = False

        START_DELIMITER = "---EVIDENCE---"
        END_DELIMITER = "---END-EVIDENCE---"

        # What the answer reads besides the history, ahead of the question.
        message_content: List[MessageContent] = []

        # @-mentioned highlights are exact passages the user attached to ground
        # this question. Inject them directly so the answer model always sees
        # them, regardless of what evidence gathering happened to retrieve.
        if mentioned_highlights:
            message_content.append(
                SupplementaryContent(
                    content=json.dumps(mentioned_highlights, indent=2),
                    label="mentioned_highlights",
                )
            )

        if not papers_in_context:
            message_content.append(
                SupplementaryContent(
                    content=json.dumps(evidence_gathered.get_evidence_dict(), indent=2),
                    label="collected_evidence",
                )
            )

        if evidence_gathered.viewed_pages:
            message_content.append(
                TextContent(text="Pages of the papers viewed for this question:")
            )
            message_content.extend(evidence_gathered.viewed_pages)

        # What the turn actually did. Gathering replays its tool results to
        # itself and they stop there, so anything whose outcome is not evidence
        # — a queued chart above all — reaches this model only if it is stated.
        actions = evidence_gathered.describe_actions()
        if actions:
            message_content.append(
                SupplementaryContent(
                    content=json.dumps(actions, indent=2),
                    label="actions_taken_this_turn",
                )
            )

        # Surface any citation artifacts produced during evidence gathering as
        # first-party cards, and give the answer model the resolved data so it
        # can reference (but not re-paste) them.
        citation_artifacts = evidence_gathered.get_artifacts()
        if citation_artifacts:
            artifact_payloads = [
                CitationArtifactPayload.from_result(artifact).model_dump()
                for artifact in citation_artifacts
            ]
            message_content.append(
                SupplementaryContent(
                    content=json.dumps(artifact_payloads, indent=2),
                    label="resolved_citations",
                )
            )
            for payload in artifact_payloads:
                yield {"type": "artifact", "content": payload}

        message_content.append(TextContent(text=formatted_prompt))

        queue = asyncio.Queue()

        async def pinger():
            """Shows the user the turn is still working until the answer
            starts, then is cancelled. Not what keeps the connection alive —
            the message api does that, for the whole turn rather than only up
            to the first chunk."""
            with suppress(asyncio.CancelledError):
                while True:
                    await queue.put(
                        {"type": "status", "content": "Finalizing thoughts..."}
                    )
                    await asyncio.sleep(5)

        async def stream_reader():
            """Reads from the LLM stream and puts chunks into the queue."""
            try:
                async for chunk in self.send_message_stream(
                    message=message_content,
                    system_prompt=formatted_system_prompt,
                    history=conversation_history,
                ):
                    await queue.put(chunk)
            finally:
                await queue.put(None)

        pinger_task = asyncio.create_task(pinger())
        stream_reader_task = asyncio.create_task(stream_reader())

        first_chunk_received = False

        try:
            while True:
                item = await queue.get()
                if item is None:  # Stream is done
                    break

                if isinstance(item, dict) and item.get("type") == "status":
                    yield item
                    continue

                if not first_chunk_received:
                    pinger_task.cancel()
                    first_chunk_received = True

                chunk: StreamChunk = item  # type: ignore

                if chunk.is_restart:
                    # The upstream connection dropped mid-answer and the request
                    # was re-sent. The partial answer is not resumable, so drop
                    # the parse state and tell the client to clear what it
                    # rendered.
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

                if not in_evidence_section and START_DELIMITER in text_buffer:
                    in_evidence_section = True
                    pre_evidence = text_buffer.split(START_DELIMITER)[0]
                    if pre_evidence:
                        yield {"type": "content", "content": pre_evidence}
                    evidence_buffer = [text_buffer.split(START_DELIMITER)[1]]
                    text_buffer = ""
                    continue

                reconstructed_buffer = "".join(evidence_buffer + [text_buffer]).strip()

                if in_evidence_section and END_DELIMITER in reconstructed_buffer:
                    delimiter_pos = reconstructed_buffer.find(END_DELIMITER)
                    evidence_part = reconstructed_buffer[:delimiter_pos]
                    remaining = reconstructed_buffer[
                        delimiter_pos + len(END_DELIMITER) :
                    ]

                    structured_evidence = (
                        CitationHandler.parse_multi_paper_evidence_block(evidence_part)
                    )

                    # Resolve compacted citations to original snippets if evidence was compacted
                    if evidence_gathered.is_compacted:
                        structured_evidence = (
                            CitationHandler.resolve_compacted_citations(
                                structured_evidence,
                                evidence_gathered.citation_index,
                            )
                        )

                    yield {
                        "type": "references",
                        "content": {
                            "citations": structured_evidence,
                        },
                    }

                    in_evidence_section = False
                    evidence_buffer = []
                    text_buffer = remaining

                    if remaining:
                        yield {"type": "content", "content": remaining}
                    continue

                if in_evidence_section:
                    evidence_buffer.append(text)
                    text_buffer = ""
                else:
                    if len(text_buffer) > len(START_DELIMITER) * 2:
                        to_yield = text_buffer[: -len(START_DELIMITER)]
                        yield {"type": "content", "content": to_yield}
                        text_buffer = text_buffer[-len(START_DELIMITER) :]
        finally:
            if not pinger_task.done():
                pinger_task.cancel()
            if not stream_reader_task.done():
                stream_reader_task.cancel()

        # Check if stream_reader_task raised an exception
        if stream_reader_task.done():
            exc = stream_reader_task.exception()
            if exc is not None:
                logger.error(f"Stream reader task failed with exception: {exc}")
                yield {
                    "type": "error",
                    "content": "Sorry, an error occurred while working on this response. Please try again or contact support (saba@openpaper.ai) if the issue persists.",
                }
                return

        # Handle case where stream ended while still in evidence section
        if in_evidence_section and evidence_buffer:
            reconstructed_buffer = "".join(evidence_buffer + [text_buffer]).strip()
            logger.warning(
                "Stream ended while in evidence section without END_DELIMITER"
            )

            if reconstructed_buffer:
                try:
                    structured_evidence = (
                        CitationHandler.parse_multi_paper_evidence_block(
                            reconstructed_buffer
                        )
                    )

                    # Resolve compacted citations to original snippets if evidence was compacted
                    if evidence_gathered.is_compacted:
                        structured_evidence = (
                            CitationHandler.resolve_compacted_citations(
                                structured_evidence,
                                evidence_gathered.citation_index,
                            )
                        )

                    yield {
                        "type": "references",
                        "content": {
                            "citations": structured_evidence,
                        },
                    }
                except Exception as e:
                    logger.error(f"Failed to parse incomplete evidence block: {e}")
                    yield {"type": "content", "content": reconstructed_buffer}

            text_buffer = ""

        # Yield any remaining text buffer content
        if text_buffer:
            yield {"type": "content", "content": text_buffer}

    async def create_multi_paper_narrative_summary(
        self,
        current_user: CurrentUser,
        additional_instructions: Optional[str] = None,
        length: Optional[Literal["short", "medium", "long"]] = "medium",
        project_id: Optional[str] = None,
        db: Session = Depends(get_db),
    ) -> AudioOverviewForLLM:
        """
        Create a narrative summary across multiple papers using evidence gathering
        """
        evidence_collection: Optional[EvidenceCollection] = None

        summary_request = (
            additional_instructions
            or "Provide a comprehensive narrative summary of the key findings, contributions, and insights from the papers in this collection. Synthesize the information to highlight overarching themes and significant advancements."
        )

        # Word count targets for audio durations at ~150 words/min
        # short: ~3 min, medium: ~7 min, long: ~14 min
        word_count_map = {
            "short": 450,
            "medium": 1000,
            "long": 2000,
        }

        # Use the existing evidence gathering system
        async for result in self.gather_evidence(
            question=f"{summary_request}",
            current_user=current_user,
            project_id=project_id,
            db=db,
        ):
            if result.get("type") == "evidence_gathered":
                evidence_collection = result.get("content")
                break

        if evidence_collection is None:
            evidence_collection = EvidenceCollection()

        # Get paper metadata for context
        if project_id:
            project = project_crud.get(db, id=project_id, user=current_user)
            if not project:
                raise ValueError("Project not found.")
            all_papers = project_paper_crud.get_all_papers_by_project_id(
                db, project_id=uuid.UUID(project_id), user=current_user
            )
        else:
            all_papers = paper_crud.get_all_available_papers(db, user=current_user)

        paper_metadata = {
            str(paper.id): {
                "title": paper.title,
                "authors": paper.authors,
                "published": paper.publish_date,
            }
            for paper in all_papers
        }

        formatted_prompt = GENERATE_MULTI_PAPER_NARRATIVE_SUMMARY.format(
            summary_request=summary_request,
            evidence_gathered=evidence_collection.get_evidence_dict(),
            length=word_count_map.get(str(length), word_count_map["medium"]),
            paper_metadata=paper_metadata,
            additional_instructions=additional_instructions or "",
        )

        message_content = [TextContent(text=formatted_prompt)]

        response = await asyncio.to_thread(
            self.generate_content,
            contents=message_content,
            model_type=ModelType.DEFAULT,
            schema=AudioOverviewForLLM,
        )

        try:
            if response and response.text:
                response_json = JSONParser.validate_and_extract_json(response.text)
                audio_overview = AudioOverviewForLLM.model_validate(response_json)
                return audio_overview
            else:
                raise ValueError("Empty response from LLM.")
        except ValueError as e:
            logger.error(f"Error parsing LLM response: {e}", exc_info=True)
            raise ValueError(f"Invalid response from LLM: {str(e)}")
