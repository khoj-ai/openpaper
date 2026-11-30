import logging
import uuid
from typing import Any, Optional, Union

from app.database.crud.conversation_crud import ConversationUpdate, conversation_crud
from app.database.crud.message_crud import message_crud
from app.database.database import get_db
from app.database.models import Conversation
from app.llm.agent_loop import AgentLoop, AgentTool
from app.llm.base import BaseLLMClient
from app.llm.model_config import ModelType
from app.llm.prompts import (
    NAME_DATA_TABLE_SYSTEM_PROMPT,
    NAME_DATA_TABLE_USER_MESSAGE,
    PROPOSE_DATA_TABLE_INVESTIGATION_SYSTEM_PROMPT,
    PROPOSE_DATA_TABLE_INVESTIGATION_USER_MESSAGE,
    PROPOSE_DATA_TABLE_SCHEMA_FINAL_SYSTEM_PROMPT,
    PROPOSE_DATA_TABLE_SCHEMA_FINAL_USER_MESSAGE,
    RENAME_CONVERSATION_SYSTEM_PROMPT,
    RENAME_CONVERSATION_USER_MESSAGE,
)
from app.llm.provider import TextContent
from app.llm.tools.file_tools import paper_tools
from app.schemas.user import CurrentUser
from fastapi import Depends
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)


class ProposedColumn(BaseModel):
    # Strict structured output (OpenAI) requires additionalProperties=false
    # and all fields required — hence no defaults.
    model_config = ConfigDict(extra="forbid")

    label: str = Field(description="Column label")
    kind: str = Field(
        description="'primitive' if the value is a single value stated in papers and extracted verbatim; 'list' if it is a collection of stated values (one entry per instance in the paper, e.g. one score per evaluated model); 'computed' if it must be computed from other columns"
    )
    spec: str = Field(
        description="For computed columns: a precise natural-language description of the computation over the input columns, e.g. 'Cohen's d between the treatment and control arms using their means, SDs, and sample sizes'. Empty string for other columns."
    )
    inputs: list[str] = Field(
        description="For computed columns: the exact labels of the proposed columns the computation reads. Empty list for other columns."
    )
    evidence: str = Field(
        description="Where the papers ground this column: which papers/tables/sections report it and roughly how widely. Empty string for computed columns (their grounding is their inputs)."
    )


class DataTableSchemaProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    columns: list[ProposedColumn] = Field(
        description="Proposed columns for the data table"
    )


class FieldInvestigation(BaseModel):
    """The reusable, evidence-preserving output of a field investigation."""

    findings: str
    evidence: dict[str, list[str]] = Field(default_factory=dict)
    trace: dict[str, Any] = Field(default_factory=dict)


class ConversationOperations(BaseLLMClient):
    """Operations related to conversations"""

    def rename_conversation(
        self,
        conversation_id: str,
        user: CurrentUser,
        db: Session = Depends(get_db),
    ) -> Union[str, None]:
        """
        Rename a conversation based on its chat history
        """
        casted_uuid = uuid.UUID(conversation_id)
        conversation: Optional[Conversation] = conversation_crud.get_conversation_by_id(
            db, conversation_id=casted_uuid, user_id=user.id
        )

        if not conversation:
            raise ValueError(f"Conversation with ID {conversation_id} not found.")

        chat_history = message_crud.get_conversation_messages(
            db, conversation_id=casted_uuid, current_user=user
        )

        if not chat_history:
            logger.warning(
                f"Conversation with ID {conversation_id} has no messages. Cannot rename."
            )
            return

        # Format the chat history for the LLM, restrict to the last 4 messages
        formatted_chat_history = "\n".join(
            [f"{msg.role}: {msg.content}" for msg in chat_history[-4:]]
        )

        formatted_prompt = RENAME_CONVERSATION_USER_MESSAGE.format(
            chat_history=formatted_chat_history
        )

        message_content = [
            TextContent(text=formatted_prompt),
        ]

        # Generate a new title using the LLM
        response = self.generate_content(
            contents=message_content,
            system_prompt=RENAME_CONVERSATION_SYSTEM_PROMPT,
            model_type=ModelType.FAST,
            reasoning_effort="low",
        )

        if response and response.text:
            new_title = response.text.strip()
            new_conversation = ConversationUpdate(
                title=new_title,
            )
            conversation_crud.update(
                db,
                db_obj=conversation,
                obj_in=new_conversation,
                user=user,
            )
            return response.text.strip()
        else:
            logger.error(
                f"Failed to generate a new title for conversation {conversation_id}."
            )
            return None


class DataTableOperations(BaseLLMClient):
    """Operations related to data tables"""

    def name_data_table(
        self,
        paper_titles: list[str],
        column_labels: list[str],
    ) -> str | None:
        """
        Generate a concise title for a data table based on paper titles and column labels.

        Args:
            paper_titles: List of paper titles included in the data table
            column_labels: List of column labels in the data table

        Returns:
            A title of 10 words or less, or None if generation fails
        """
        formatted_papers = "\n".join([f"- {title}" for title in paper_titles])
        formatted_columns = ", ".join(column_labels)

        formatted_prompt = NAME_DATA_TABLE_USER_MESSAGE.format(
            paper_titles=formatted_papers,
            column_labels=formatted_columns,
        )

        message_content = [
            TextContent(text=formatted_prompt),
        ]

        response = self.generate_content(
            contents=message_content,
            system_prompt=NAME_DATA_TABLE_SYSTEM_PROMPT,
            model_type=ModelType.FAST,
            reasoning_effort="low",
        )

        if response and response.text:
            return response.text.strip()
        else:
            logger.error("Failed to generate a title for the data table.")
            return None

    # The investigator's model calls, and how much it reads of any one result
    # and in all, so a broad search over a large corpus can't blow the context.
    PROPOSE_MAX_TURNS = 6
    PROPOSE_TOOL_RESULT_CHARS = 30_000
    PROPOSE_TOOL_BUDGET_CHARS = 120_000

    def investigate_fields(
        self,
        *,
        prompt: str,
        papers: list[tuple[str, str]],
        current_user: CurrentUser,
        db: Session,
        project_id: str,
        system_prompt: str,
        user_message: str,
    ) -> FieldInvestigation:
        """Run the Data Table's bounded, tool-using shape-finding harness.

        Besides the investigator report, retain the source passages by paper so
        downstream artifact builders can validate exact quotes instead of
        receiving only a prose hand-off.
        """
        paper_titles = dict(papers)
        evidence: dict[str, list[str]] = {}
        # What the agent actually did, in order. Generic phase labels ("Collected
        # source passages") tell a reader nothing about why a paper is missing;
        # the search terms and hit counts do.
        steps: list[str] = []

        def title_of(paper_id: str) -> str:
            return paper_titles.get(str(paper_id), str(paper_id))

        def tracing(tool: AgentTool) -> AgentTool:
            def run(**args: Any) -> Any:
                try:
                    raw = tool.run(**args)
                except Exception as exc:
                    steps.append(f"{tool.name} failed: {exc}")
                    raise
                if tool.name == "search_all_files" and isinstance(raw, dict):
                    hits = 0
                    for paper_id, lines in raw.items():
                        evidence.setdefault(str(paper_id), []).extend(map(str, lines))
                        hits += len(lines)
                    steps.append(
                        f'Searched every paper for "{args.get("query", "")}" — '
                        f"{hits} matching line{'s' if hits != 1 else ''} in {len(raw)} paper{'s' if len(raw) != 1 else ''}"
                    )
                elif args.get("paper_id") and isinstance(raw, (str, list)):
                    lines = [raw] if isinstance(raw, str) else [str(x) for x in raw]
                    evidence.setdefault(str(args["paper_id"]), []).extend(lines)
                    target = title_of(args["paper_id"])
                    if tool.name == "search_file":
                        steps.append(
                            f'Searched "{target}" for "{args.get("query", "")}" — '
                            f"{len(lines)} matching line{'s' if len(lines) != 1 else ''}"
                        )
                    elif tool.name == "view_file":
                        steps.append(
                            f'Read "{target}" lines {args.get("range_start")}–{args.get("range_end")}'
                        )
                    else:
                        steps.append(f'Read the abstract of "{target}"')
                return raw

            return AgentTool(tool.declaration, run)

        loop = AgentLoop(
            self,
            system_prompt=system_prompt,
            message=[TextContent(text=user_message)],
            tools=[
                tracing(tool)
                for tool in paper_tools(
                    current_user=current_user,
                    db=db,
                    project_id=project_id,
                    restrict_to_paper_ids=list(paper_titles),
                )
            ],
            model_type=ModelType.FAST,
            max_turns=self.PROPOSE_MAX_TURNS,
            result_chars=self.PROPOSE_TOOL_RESULT_CHARS,
            budget_chars=self.PROPOSE_TOOL_BUDGET_CHARS,
        )
        investigation_report = loop.run_to_completion()

        calls = [
            (call, result)
            for turn in loop.turns
            for call, result in zip(turn.calls, turn.results)
        ]
        gathered = "\n\n".join(
            f"[{call.name}({call.args})]\n{result}" for call, result in calls
        )
        findings = "\n\n".join(
            part
            for part in (
                (
                    f"Investigator's report:\n{investigation_report}"
                    if investigation_report
                    else ""
                ),
                f"Raw tool results:\n\n{gathered}" if gathered else "",
            )
            if part
        )
        covered = sum(1 for lines in evidence.values() if lines)
        status_messages = [
            f"Searching {len(papers)} selected paper{'s' if len(papers) != 1 else ''}",
            *steps,
            f"Gathered passages from {covered} of {len(papers)} paper{'s' if len(papers) != 1 else ''}",
        ]
        if investigation_report:
            # Display only. The report goes on whole in `findings`, which is
            # what the planner reads; this is a one-line trace entry and a
            # thousand-word paragraph in it would bury every other step.
            summary = " ".join(investigation_report.split())
            status_messages.append(
                f"Investigator's read: {summary[:400]}{'…' if len(summary) > 400 else ''}"
            )
        return FieldInvestigation(
            findings=findings,
            evidence=evidence,
            trace={
                "status_messages": status_messages,
                "tool_calls": [
                    {"name": call.name, "args": call.args} for call, _ in calls
                ],
            },
        )

    def propose_data_table_schema(
        self,
        prompt: str,
        papers: list[tuple[str, str]],
        current_user: CurrentUser,
        db: Session,
        project_id: str,
    ) -> list[ProposedColumn] | None:
        """
        Propose data table columns from a natural language description, in two
        phases with distinct responsibilities: an investigator agent gathers
        grounding from the project's papers (search/read tools, closing with a
        findings report), then a separate schema-constrained synthesis call —
        the only place columns are authored — turns those findings into the
        proposal.

        The deliverable is fixed either way: the structured ProposedColumn
        contract with per-column evidence. This flow proposes columns only —
        values always come from the extraction pass.

        Args:
            prompt: The user's description of what they want to extract or compare
            papers: (paper_id, title) pairs for the project's papers
            current_user: Owner of the papers, for tool access checks
            db: Database session for the tools
            project_id: Project scope for the tools

        Returns:
            A list of proposed columns, or None if generation fails
        """
        paper_roster = "\n".join(f"- [{pid}] {title}" for pid, title in papers)
        investigation = self.investigate_fields(
            prompt=prompt,
            papers=papers,
            current_user=current_user,
            db=db,
            project_id=project_id,
            system_prompt=PROPOSE_DATA_TABLE_INVESTIGATION_SYSTEM_PROMPT,
            user_message=PROPOSE_DATA_TABLE_INVESTIGATION_USER_MESSAGE.format(
                paper_roster=paper_roster,
                prompt=prompt,
            ),
        )

        # Synthesis: the only place columns are authored. Strict schema output,
        # grounded in the investigator's report plus the raw tool results.
        final_prompt = PROPOSE_DATA_TABLE_SCHEMA_FINAL_USER_MESSAGE.format(
            paper_roster=paper_roster,
            prompt=prompt,
            findings=investigation.findings or "(no investigation results)",
        )
        response = self.generate_content(
            contents=[TextContent(text=final_prompt)],
            system_prompt=PROPOSE_DATA_TABLE_SCHEMA_FINAL_SYSTEM_PROMPT,
            model_type=ModelType.FAST,
            schema=DataTableSchemaProposal.model_json_schema(),
        )

        if response and response.text:
            try:
                proposal = DataTableSchemaProposal.model_validate_json(response.text)
                columns = self._sanitize_proposal(proposal.columns)
                if columns:
                    return columns
            except ValidationError:
                logger.warning(
                    f"Failed to parse data table schema proposal: {response.text}"
                )

        logger.error("Failed to propose a schema for the data table.")
        return None

    @staticmethod
    def _sanitize_proposal(columns: list[ProposedColumn]) -> list[ProposedColumn]:
        """Drop empty labels and demote malformed computed columns.

        A computed column is only usable if it has a spec and EVERY input
        resolves to a proposed EXTRACTED column (the create API rejects
        computed-on-computed, so the same rule applies here); anything else
        is demoted to primitive so the table still works.
        """
        extracted_labels = {
            c.label.strip() for c in columns if c.label.strip() and c.kind != "computed"
        }
        sanitized: list[ProposedColumn] = []

        for col in columns:
            label = col.label.strip()
            if not label:
                continue

            kind = (
                col.kind
                if col.kind in ("primitive", "list", "computed")
                else "primitive"
            )
            spec = col.spec.strip()
            inputs = [i.strip() for i in col.inputs if i.strip()]

            if kind == "computed" and (
                not spec
                or not inputs
                # Any unresolvable input makes the computation ungrounded —
                # demote rather than ship a dead column.
                or any(i not in extracted_labels for i in inputs)
            ):
                logger.warning(
                    f"Demoting malformed computed column proposal to primitive: {label}"
                )
                kind = "primitive"

            if kind != "computed":
                spec = ""
                inputs = []

            sanitized.append(
                ProposedColumn(
                    label=label,
                    kind=kind,
                    spec=spec,
                    inputs=inputs,
                    evidence=col.evidence.strip(),
                )
            )

        return sanitized
