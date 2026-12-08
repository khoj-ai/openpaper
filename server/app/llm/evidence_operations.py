import asyncio
import contextvars
import json
import logging
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any, AsyncGenerator, Dict, List, Mapping, Optional, Sequence, Union

from app.database.crud.message_crud import message_crud
from app.database.crud.paper_crud import paper_crud
from app.database.crud.projects.project_crud import project_crud
from app.database.crud.projects.project_paper_crud import project_paper_crud
from app.database.database import run_in_session
from app.database.models import Message, Paper
from app.database.telemetry import track_event
from app.llm.agent_loop import AgentLoop, AgentTool, is_content
from app.llm.base import BaseLLMClient
from app.llm.chart_agent import (
    ChartRequest,
    create_chart_function,
    run_create_chart_artifact,
)
from app.llm.citation_agent import find_citation_function, run_find_citation
from app.llm.json_parser import JSONParser
from app.llm.model_config import ModelType
from app.llm.prompts import (
    EVIDENCE_ACTIONS_MESSAGE,
    EVIDENCE_ACTIONS_SYSTEM_PROMPT,
    EVIDENCE_COMPACTION_PROMPT,
    EVIDENCE_GATHERING_MESSAGE,
    EVIDENCE_GATHERING_SYSTEM_PROMPT,
    KEYWORD_EXTRACTION_PROMPT,
    format_scope,
)
from app.llm.provider import TextContent
from app.llm.tools.file_tools import (
    SearchMatches,
    paper_tools,
    search_all_matches,
    view_pages,
    view_pages_function,
)
from app.schemas.citation import CitationResult
from app.schemas.message import (
    EvidenceCollection,
    EvidenceSummaryResponse,
    OriginalSnippet,
)
from app.schemas.responses import ToolCall
from app.schemas.user import CurrentUser
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

# Character limit for evidence in the chat response prompt (~75k tokens), past
# which the evidence is compacted.
CONTENT_LIMIT_CHAT_EVIDENCE = 300000
HEARTBEAT_INTERVAL_SECONDS = (
    15  # Keep streaming connections alive during long operations
)

# How much of a multi-paper conversation each turn sees: its last 20 turns.
MULTI_PAPER_HISTORY_MESSAGES = 40

# Papers whose full text adds up to no more than this (~50k tokens) are read
# whole by the answer, rather than searched.
FULL_TEXT_CHARS = 200_000

# The gathering loop's turns of tool calls, the most it reads of any one
# result, and the most it reads in all (~50k tokens). A multi-hop question
# takes a turn of calls per hop.
EVIDENCE_MAX_TURNS = 10
EVIDENCE_RESULT_CHARS = 50_000
EVIDENCE_BUDGET_CHARS = 200_000

_tool_executor = ThreadPoolExecutor(max_workers=4)

# How many papers the abstract fallback will read. Generous enough to cover a
# normal project whole, bounded so a large library cannot blow the answer
# model's context on a question that already failed to retrieve anything.
ABSTRACT_FALLBACK_PAPER_LIMIT = 30

# Structured-output schema for the fallback keyword extractor — provider
# constrains the response to this shape so we never have to scrape JSON out of
# a markdown fence again.
KEYWORD_EXTRACTION_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "keywords": {
            "type": "array",
            "items": {"type": "string"},
        },
    },
    "required": ["keywords"],
}


def in_roster_order(papers: Sequence[Paper]) -> List[Paper]:
    """Papers in the order a prompt lists them: the order they were added.
    Papers are part of a system prompt each turn of a conversation shares, so
    editing one must not reorder them, or the cached prompt is lost."""
    return sorted(papers, key=lambda paper: (paper.created_at, str(paper.id)))


def format_roster(papers: Sequence[Paper], line_counts: bool = False) -> str:
    """The papers in scope, one line each: id, title, first author and year,
    and for a model that reads papers by line number, how many lines each
    has, so it stops asking for ranges past the end."""
    lines = []
    for paper in in_roster_order(papers):
        authors = list(paper.authors or [])
        byline = (
            f"{authors[0]}{' et al.' if len(authors) > 1 else ''}" if authors else ""
        )
        year = paper.publish_date.year if paper.publish_date else None
        details = ", ".join(str(part) for part in (byline, year) if part)
        line = f"- [{paper.id}] {paper.title or 'Untitled'}"
        if details:
            line += f" ({details})"
        if line_counts:
            line += f" — {len((paper.raw_content or '').splitlines())} lines"
        lines.append(line)
    return "\n".join(lines)


def _summarize_citation(result: CitationResult) -> str:
    """A compact, text summary of a citation result for the answer model.

    The full structured data is delivered to the user separately, so the answer
    model should not re-paste a formatted citation.
    """
    d = result.data
    return (
        f"Resolved citation metadata for paper {result.paper_id} "
        f"(preferred style: {result.style_display}; method: {result.method}). "
        f"Title: {d.title}; Journal: {d.journal}; Publisher: {d.publisher}; "
        f"DOI: {d.doi}; Date: {d.publish_date}. "
        f"Still missing: {result.missing_fields or 'none'}. "
        "This citation is delivered to the user separately; do not write out a "
        "formatted citation string in your answer."
    )


# The tools whose text result is a passage of the paper they read.
TEXT_TOOLS = {"read_file", "view_file", "read_abstract"}


def _collecting(
    tool: AgentTool, collection: EvidenceCollection, roster: Mapping[str, Any]
) -> AgentTool:
    """The tool, recording what it finds in the turn's evidence. A citation
    and a queued chart are outcomes rather than evidence: they are kept aside
    for the user, and the model is told what happened. Pages it viewed go on
    to the answer as the images they are."""

    def run(**args: Any) -> Any:
        paper_id = args.get("paper_id")
        if paper_id and paper_id not in roster:
            raise ValueError(f"Paper ID {paper_id} not found")
        result = tool.run(**args)
        if isinstance(result, ChartRequest):
            if result.job:
                collection.add_chart_job(result.job)
            return result.summary
        if isinstance(result, CitationResult):
            collection.add_artifact(result)
            return _summarize_citation(result)
        if isinstance(result, SearchMatches):
            for found_in, lines in result.shown.items():
                collection.add_evidence(found_in, lines, preserve_line_numbers=True)
        elif is_content(result):
            collection.viewed_pages.extend(result)
        elif paper_id and isinstance(result, str) and tool.name in TEXT_TOOLS:
            collection.add_evidence(paper_id, result)
        return result

    return AgentTool(tool.declaration, run)


def _in_own_session(tool: AgentTool) -> AgentTool:
    """The tool, each call given a session of its own as `db`, closed when the
    call returns."""
    return AgentTool(tool.declaration, lambda **args: run_in_session(tool.run, **args))


async def _heartbeats(
    future: "asyncio.Future[Any]", status: str
) -> AsyncGenerator[Dict[str, str], None]:
    """Repeats a status until the future is done, so the stream stays alive
    through a slow tool."""
    while True:
        try:
            await asyncio.wait_for(
                asyncio.shield(future), timeout=HEARTBEAT_INTERVAL_SECONDS
            )
            return
        except asyncio.TimeoutError:
            yield {"type": "status", "content": status}


class EvidenceOperations(BaseLLMClient):
    """Operations related to evidence gathering and compaction from multiple papers."""

    async def gather_evidence(
        self,
        question: str,
        current_user: CurrentUser,
        conversation_id: Optional[str] = None,
        user_references: Optional[Sequence[str]] = None,
        project_id: Optional[str] = None,
        restrict_to_paper_ids: Optional[List[str]] = None,
    ) -> AsyncGenerator[
        Mapping[str, Union[str, Dict[str, List[str]], EvidenceCollection]], None
    ]:
        """
        Gather evidence from multiple papers based on the user's question.
        This function will interact with the LLM to gather relevant information
        and citations from the user's knowledge base.
        """

        def load(
            db: Session,
        ) -> tuple[List[Message], Optional[str], List[Paper]]:
            history = (
                message_crud.get_conversation_messages(
                    db,
                    conversation_id=uuid.UUID(conversation_id),
                    current_user=current_user,
                    page_size=MULTI_PAPER_HISTORY_MESSAGES,
                )
                if conversation_id
                else []
            )
            if not project_id:
                return (
                    history,
                    None,
                    paper_crud.get_all_available_papers(db, user=current_user),
                )
            project = project_crud.get(db, id=project_id, user=current_user)
            if not project:
                raise ValueError("Project not found.")
            return (
                history,
                str(project.title),
                project_paper_crud.get_all_papers_by_project_id(
                    db, project_id=uuid.UUID(project_id), user=current_user
                ),
            )

        conversation_history, project_title, all_papers = await asyncio.to_thread(
            run_in_session, load
        )

        # Initialize evidence collection
        evidence_collection = EvidenceCollection()

        # @-mention scoping: hard-limit the available papers to the mentioned
        # set. Withholding out-of-scope papers from the roster means the model
        # is never offered them, and the per-paper tools reject any id that
        # isn't listed here (see _collecting).
        if restrict_to_paper_ids is not None:
            allowed_ids = set(restrict_to_paper_ids)
            all_papers = [paper for paper in all_papers if str(paper.id) in allowed_ids]

        # Both models in this turn are told the same thing about what set they
        # hold, so the answer cannot describe a different container than the
        # search covered.
        scope = format_scope(
            n_papers=len(all_papers),
            project_title=project_title,
            is_mention_scoped=restrict_to_paper_ids is not None,
        )

        titles = {str(paper.id): str(paper.title or "Untitled") for paper in all_papers}

        # The tools read with a session of their own per call (see
        # _in_own_session), rather than one held through the model's turns.
        context: Dict[str, Any] = dict(
            current_user=current_user,
            project_id=project_id,
            restrict_to_paper_ids=restrict_to_paper_ids,
        )
        # A set of papers small enough to read whole goes to the answer as it
        # is, so nothing a search could miss is missing, which matters most
        # for a question about the set as a whole. Gathering then only takes
        # the actions the request asks for.
        full_text = sum(len(paper.raw_content or "") for paper in all_papers)
        papers_in_context = 0 < full_text <= FULL_TEXT_CHARS
        tools = [
            AgentTool.bind(view_pages_function, view_pages, **context),
            AgentTool.bind(find_citation_function, run_find_citation, **context),
        ]
        if not papers_in_context:
            tools = [*paper_tools(**context), *tools]
        # Charts are offered only inside a project, because a generation job is
        # a row against one. Withholding the declaration rather than refusing
        # the call keeps a library-wide thread from spending a turn on a tool
        # that could never have worked. The roster and the thread are bound
        # here rather than passed with the other tool arguments: they are
        # context, not something the model chooses.
        if project_id:
            tools.append(
                AgentTool.bind(
                    create_chart_function,
                    run_create_chart_artifact,
                    conversation_id=conversation_id,
                    roster=list(titles.items()),
                    **context,
                )
            )

        system_prompt, message = (
            (EVIDENCE_ACTIONS_SYSTEM_PROMPT, EVIDENCE_ACTIONS_MESSAGE)
            if papers_in_context
            else (EVIDENCE_GATHERING_SYSTEM_PROMPT, EVIDENCE_GATHERING_MESSAGE)
        )
        loop = AgentLoop(
            self,
            system_prompt=system_prompt.format(
                scope=scope,
                available_papers=format_roster(
                    all_papers, line_counts=not papers_in_context
                ),
            ),
            message=[TextContent(text=message.format(question=question))],
            tools=[
                _collecting(_in_own_session(tool), evidence_collection, titles)
                for tool in tools
            ],
            history=conversation_history,
            model_type=ModelType.LITE,
            enable_thinking=True,
            max_turns=EVIDENCE_MAX_TURNS,
            wants_reply=False,
            result_chars=EVIDENCE_RESULT_CHARS,
            budget_chars=EVIDENCE_BUDGET_CHARS,
        )
        corpus_name = project_title or "your library"

        def describe(call: ToolCall) -> str:
            if call.name == "create_chart_artifact":
                return f"Initiated chart creation for - {corpus_name}"
            paper_id = call.args.get("paper_id")
            target = titles.get(str(paper_id), corpus_name) if paper_id else corpus_name
            query = call.args.get("query")
            display_query = f" '{query}'" if query else ""
            return f"{call.name.replace('_', ' ').title()} - {target}{display_query}"

        while not loop.done:
            yield {
                "type": "status",
                "content": (
                    "Reading the papers in scope..."
                    if papers_in_context
                    else "Reviewing collected evidence "
                    f"(iteration {len(loop.turns) + 1}/{EVIDENCE_MAX_TURNS})..."
                ),
            }
            calls = await asyncio.to_thread(loop.next)
            results = []
            for call in calls:
                start_time = time.time()
                status = describe(call)
                yield {"type": "status", "content": status}
                # Run the tool in a thread, in this context, so LLM calls it
                # makes count towards the turn's usage meter, and keep the
                # stream alive while it works.
                future = asyncio.get_running_loop().run_in_executor(
                    _tool_executor, contextvars.copy_context().run, loop.run, call
                )
                async for heartbeat in _heartbeats(future, status):
                    yield heartbeat
                results.append(future.result())
                evidence_collection.add_tool_call(call)
                track_event(
                    "function_call",
                    {
                        "function_name": call.name,
                        "duration_ms": (time.time() - start_time) * 1000,
                        "project_type": project_id is not None,
                    },
                    user_id=str(current_user.id),
                )
            if calls:
                loop.record(results)

        if papers_in_context:
            for paper in all_papers:
                if paper.raw_content:
                    evidence_collection.add_evidence(
                        str(paper.id), str(paper.raw_content)
                    )
            evidence_collection.papers_in_context = True

        # Fallback: if no evidence was gathered AND no artifacts (e.g. a pure
        # citation request that produced a card but no excerpt), try keyword-
        # based search. Artifacts count as a real outcome — don't waste a call.
        if (
            not evidence_collection.has_evidence()
            and not evidence_collection.get_artifacts()
        ):
            logger.info(
                "No evidence gathered through normal flow. "
                "Attempting fallback keyword search."
            )
            yield {
                "type": "status",
                "content": "Searching for relevant information...",
            }

            try:
                keywords = await self._extract_search_keywords(question)

                if keywords:
                    logger.info(f"Fallback search with keywords: {keywords}")

                    for keyword in keywords:
                        search_results = await asyncio.to_thread(
                            run_in_session,
                            search_all_matches,
                            query=keyword,
                            current_user=current_user,
                            project_id=project_id,
                            restrict_to_paper_ids=restrict_to_paper_ids,
                        )
                        for paper_id, lines in search_results.shown.items():
                            evidence_collection.add_evidence(
                                paper_id, lines, preserve_line_numbers=True
                            )

                    if evidence_collection.has_evidence():
                        logger.info(
                            f"Fallback search found evidence from "
                            f"{len(evidence_collection.evidence)} papers"
                        )
                        track_event(
                            "fallback_search_success",
                            {
                                "keywords": keywords,
                                "papers_found": len(evidence_collection.evidence),
                            },
                            user_id=str(current_user.id),
                        )
                    else:
                        logger.info("Fallback search found no relevant evidence")
                        track_event(
                            "fallback_search_no_results",
                            {"keywords": keywords},
                            user_id=str(current_user.id),
                        )
            except Exception as e:
                logger.warning(f"Fallback search failed: {e}")
                track_event(
                    "fallback_search_error",
                    {"error": str(e)},
                    user_id=str(current_user.id),
                )

        # Last resort: the papers themselves.
        #
        # Everything above is retrieval — it finds passages by matching terms
        # against them. That is the wrong shape for the question this whole
        # feature exists to answer. "What are the key takeaways across these
        # papers", "how do they differ" — there is no term to match, the search
        # returns nothing, and the turn ends by telling the user their project
        # has no relevant papers while their papers sit right there.
        #
        # So when search comes up empty on a question scoped to a known set of
        # papers, hand over what the papers say about themselves. Abstracts are
        # the papers' own text, not a summary this model invented, which keeps
        # the answer grounded in the same way a retrieved passage is.
        if (
            not evidence_collection.has_evidence()
            and not evidence_collection.get_artifacts()
            and not evidence_collection.get_chart_jobs()
            and all_papers
        ):
            logger.info(
                "Search found nothing for %d in-scope paper(s); falling back to "
                "their abstracts.",
                len(all_papers),
            )
            yield {
                "type": "status",
                "content": "Reading the papers in scope...",
            }

            for paper in all_papers[:ABSTRACT_FALLBACK_PAPER_LIMIT]:
                abstract = str(paper.abstract).strip() if paper.abstract else ""
                if not abstract:
                    continue
                evidence_collection.add_evidence(
                    str(paper.id),
                    f"Abstract of '{paper.title}':\n\n{abstract}",
                )

            track_event(
                "abstract_fallback",
                {
                    "papers_in_scope": len(all_papers),
                    "papers_with_abstracts": len(evidence_collection.evidence),
                    "project_type": project_id is not None,
                },
                user_id=str(current_user.id),
            )

        # Compact evidence if it exceeds the limit for chat response
        evidence_size = evidence_collection.get_evidence_size()
        if evidence_size > CONTENT_LIMIT_CHAT_EVIDENCE:
            yield {
                "type": "status",
                "content": "Compacting gathered evidence...",
            }
            logger.info(
                f"Evidence size ({evidence_size} chars) exceeds limit "
                f"({CONTENT_LIMIT_CHAT_EVIDENCE} chars). Compacting."
            )
            async for status in self.compact_evidence(
                evidence_collection,
                question,
                current_user,
            ):
                yield status

        yield {
            "type": "evidence_gathered",
            "content": evidence_collection,  # Full object preserves is_compacted and citation_index
        }

    async def compact_evidence(
        self,
        evidence_collection: EvidenceCollection,
        original_question: str,
        current_user: CurrentUser,
    ) -> AsyncGenerator[Dict[str, Union[str, Dict[str, List[str]]]], None]:
        """
        Compact evidence to reduce context size for chat response.
        Modifies the evidence_collection in place.

        Single-pass compaction: summarizes all evidence per paper in one LLM call.
        """
        start_time = time.time()
        original_size = evidence_collection.get_evidence_size()
        evidence_dict = evidence_collection.get_evidence_dict()
        original_count = sum(len(snippets) for snippets in evidence_dict.values())

        yield {
            "type": "status",
            "content": "Compacting evidence...",
        }

        # Format evidence for compaction with strict size limits
        # Sort papers by snippet count (most evidence first) and limit total size

        MAX_TOTAL_CHARS = 80000  # Total input limit for fast compaction
        MAX_PER_PAPER = 5000  # Per-paper limit
        MAX_SNIPPET_CHARS = 2000  # Per-snippet limit for indexed format

        papers_by_evidence = sorted(
            evidence_dict.items(), key=lambda x: len(x[1]), reverse=True
        )

        # Store original snippets in citation_index sidecar BEFORE compaction
        for paper_id, snippets in papers_by_evidence:
            evidence_obj = evidence_collection.evidence.get(paper_id)
            line_numbers = evidence_obj.get_line_numbers() if evidence_obj else []

            for i, snippet in enumerate(snippets):
                key = f"{paper_id}:{i}"
                evidence_collection.citation_index.index[key] = OriginalSnippet(
                    paper_id=paper_id,
                    text=snippet,  # Full original text preserved
                    line_number=line_numbers[i] if i < len(line_numbers) else None,
                )

        # Format evidence with indexed snippets for LLM
        evidence_for_compaction: List[Dict[str, Any]] = []
        total_chars = 0
        for paper_id, snippets in papers_by_evidence:
            # Build indexed snippets for this paper
            indexed_snippets = []
            paper_chars = 0
            for i, snippet in enumerate(snippets):
                truncated = snippet[:MAX_SNIPPET_CHARS]
                if paper_chars + len(truncated) > MAX_PER_PAPER:
                    break
                indexed_snippets.append({"index": i, "text": truncated})
                paper_chars += len(truncated)

            if total_chars + paper_chars > MAX_TOTAL_CHARS:
                break

            evidence_for_compaction.append(
                {
                    "paper_id": paper_id,
                    "snippets": indexed_snippets,
                }
            )
            total_chars += paper_chars

        logger.info(
            f"Compacting {len(evidence_for_compaction)}/{len(evidence_dict)} papers ({total_chars} chars)"
        )

        formatted_prompt = EVIDENCE_COMPACTION_PROMPT.format(
            question=original_question,
            evidence=json.dumps(evidence_for_compaction, indent=2),
        )

        message_content = [TextContent(text=formatted_prompt)]

        all_compacted: Dict[str, List[str]] = {}

        # Compaction is an optimization: if the model call itself fails, the
        # truncated fallback below stands in rather than the turn dying here.
        try:
            llm_response = await asyncio.to_thread(
                self.generate_content,
                system_prompt="You are a research assistant that summarizes evidence snippets from research papers.",
                contents=message_content,
                model_type=ModelType.LITE,
                schema=EvidenceSummaryResponse,
            )

            if llm_response and llm_response.text:
                response_json = JSONParser.validate_and_extract_json(llm_response.text)
                compaction_response = EvidenceSummaryResponse.model_validate(
                    response_json
                )

                for paper_summary in compaction_response.papers:
                    if paper_summary.summary:
                        all_compacted[paper_summary.paper_id] = [paper_summary.summary]
            else:
                logger.warning("Empty response from LLM during evidence compaction.")

            # Add truncated fallback for papers not sent to LLM (due to size limits)
            for paper_id, snippets in evidence_dict.items():
                if paper_id not in all_compacted:
                    all_compacted[paper_id] = [
                        f"(summarized) {' '.join(snippets)[:500]}..."
                    ]
        except Exception as e:
            logger.warning(
                f"Evidence compaction failed: {e}. Using truncated fallback."
            )
            for paper_id, snippets in evidence_dict.items():
                all_compacted[paper_id] = [
                    f"(summarized) {' '.join(snippets)[:500]}..."
                ]

        evidence_collection.apply_compacted_evidence(all_compacted)
        evidence_collection.is_compacted = True

        new_size = evidence_collection.get_evidence_size()
        new_count = sum(len(snippets) for snippets in all_compacted.values())

        logger.info(
            f"Evidence compaction complete. "
            f"Original: {original_count} snippets ({original_size} chars), "
            f"Compacted: {new_count} summaries ({new_size} chars)"
        )

        track_event(
            "evidence_compacted",
            {
                "duration_ms": (time.time() - start_time) * 1000,
                "original_count": original_count,
                "original_size": original_size,
                "compacted_count": new_count,
                "compacted_size": new_size,
            },
            user_id=str(current_user.id),
        )

    async def _extract_search_keywords(
        self,
        question: str,
    ) -> List[str]:
        """Extract search keywords from a question using LLM."""
        formatted_prompt = KEYWORD_EXTRACTION_PROMPT.format(question=question)

        message_content = [TextContent(text=formatted_prompt)]

        llm_response = await asyncio.to_thread(
            self.generate_content,
            system_prompt=(
                "You extract search keywords. Respond only with the JSON object "
                "matching the schema."
            ),
            contents=message_content,
            model_type=ModelType.LITE,
            schema=KEYWORD_EXTRACTION_SCHEMA,
            reasoning_effort="low",
        )

        if llm_response and llm_response.text:
            try:
                parsed = json.loads(llm_response.text)
                keywords = (
                    parsed.get("keywords", []) if isinstance(parsed, dict) else []
                )
                return [str(k) for k in keywords if k][:5]
            except (json.JSONDecodeError, AttributeError):
                logger.warning(
                    f"Failed to parse keyword schema response: {llm_response.text}"
                )

        logger.warning("Failed to extract keywords from question")
        return []
