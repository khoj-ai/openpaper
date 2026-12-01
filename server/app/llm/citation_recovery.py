"""Agentic recovery of missing paper metadata.

A small LLM loop that runs `web_search` (Exa) + `web_fetch` (Firecrawl) over
a paper's bibliographic details, a structured-output extraction of what it
found, and a write-back of any null fields it can confidently fill (with
field_provenance). Reusable from any codepath that already has a Paper row
(chat, post-upload background, backfill).

This module deliberately does NOT depend on `app.helpers.metadata_hydration` so
the chain `metadata_hydration → citation_recovery` is a clean DAG (the
higher-level `app.llm.citation_agent` imports both).
"""

import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from app.database.crud.paper_crud import PaperUpdate, paper_crud
from app.database.models import Paper
from app.helpers.citations import CitationFields, bibliographic_gaps, fields_from_paper
from app.helpers.paper_search import extract_doi_from_url, normalize_doi
from app.helpers.parser import parse_publication_date
from app.llm.agent_loop import AgentLoop, AgentTool
from app.llm.base import BaseLLMClient
from app.llm.model_config import ModelType
from app.llm.tools.web_tools import (
    web_fetch,
    web_fetch_function,
    web_search,
    web_search_function,
)
from app.schemas.citation import CitationStep
from app.schemas.responses import TextContent
from app.schemas.user import CurrentUser
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

CONFIDENCE_THRESHOLD = 0.7
# Model calls in the web loop: up to three rounds of searching, then its reply.
MAX_WEB_TURNS = 4
# Kept small, since the extraction reads all of it.
WEB_RESULTS_BUDGET_CHARS = 40_000

# JSON schema for the extraction of what the web loop found. Strict mode (OpenAI)
# requires every property to be in `required` AND additionalProperties=false; we
# preserve the honest "couldn't find this" semantics by making the metadata
# fields nullable — the model must mention each key but can set it to null.
CITATION_EXTRACTION_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "journal": {"type": ["string", "null"]},
        "publisher": {"type": ["string", "null"]},
        "doi": {"type": ["string", "null"]},
        "publish_date": {"type": ["string", "null"]},
        "source_url": {"type": ["string", "null"]},
        "confidence": {"type": "number"},
    },
    "required": [
        "journal",
        "publisher",
        "doi",
        "publish_date",
        "source_url",
        "confidence",
    ],
}

RECOVERY_SYSTEM_PROMPT = (
    "You are a bibliographic research assistant. Your job is to find the "
    "missing publication metadata (journal/venue, publisher, DOI, publication "
    "date) for one specific academic paper so it can be cited correctly.\n\n"
    "Use web_search to locate authoritative sources, and web_fetch only when a "
    "search result snippet is not enough. Critically verify that a source "
    "describes THE SAME paper by matching its title and authors.\n\n"
    "Be decisive and efficient — you usually need only ONE or TWO searches. As "
    "soon as a result reveals the venue/publisher/DOI, stop searching and reply; "
    "do not keep searching for perfection. Reply with the fields you found, "
    "the URL each came from, and how sure you are that they belong to THIS "
    "paper, or say what you could not determine."
)


class MetadataRecoveryAgent(BaseLLMClient):
    """Web-search + extraction agent that fills missing paper metadata."""

    def recover_metadata(
        self,
        *,
        db: Session,
        paper: Paper,
        user: Optional[CurrentUser] = None,
        missing_hint: Optional[list[str]] = None,
        steps: Optional[list[CitationStep]] = None,
    ) -> tuple[Paper, dict[str, Any], Optional[float]]:
        """Agentic fallback that tries to fill the paper's missing metadata.

        Confidence-gated, null-only write-back with `field_provenance`. Pass
        `missing_hint` to focus the search on specific fields; otherwise we
        derive a style-agnostic list of bibliographic gaps from the paper.
        `steps` collects the trajectory when the caller wants to surface it.

        Returns: (paper, filled_fields, confidence). `filled_fields` is empty
        when nothing was written.
        """
        fields = fields_from_paper(paper)
        gaps = missing_hint if missing_hint is not None else bibliographic_gaps(fields)
        captured = steps if steps is not None else []
        if not gaps:
            return paper, {}, None

        findings = self._run_web_loop(fields, gaps, captured)
        if not findings:
            return paper, {}, None

        confidence = float(findings.get("confidence") or 0.0)
        if confidence < CONFIDENCE_THRESHOLD:
            captured.append(
                CitationStep(
                    kind="write_back",
                    detail=f"Findings below confidence threshold ({confidence}); not written back.",
                    data=findings,
                )
            )
            return paper, {}, confidence

        filled = self._write_back(db, paper, findings, confidence, user, captured)
        return paper, filled, confidence

    def _describe_task(self, fields: CitationFields, missing: list[str]) -> str:
        authors = ", ".join(fields.authors) if fields.authors else "unknown"
        return (
            "Find the missing publication metadata for this paper.\n\n"
            f"- Title: {fields.title or 'unknown'}\n"
            f"- Authors: {authors}\n"
            f"- DOI: {fields.doi or 'unknown'}\n"
            f"- Publication date: {fields.publish_date or 'unknown'}\n"
            f"- Journal/venue: {fields.journal or 'unknown'}\n"
            f"- Publisher: {fields.publisher or 'unknown'}\n\n"
            f"Specifically needed: {', '.join(missing)}.\n"
            "Search for the paper, verify the source matches its title and "
            "authors, then reply with what you found."
        )

    def _run_web_loop(
        self,
        fields: CitationFields,
        missing: list[str],
        steps: list[CitationStep],
    ) -> Optional[dict[str, Any]]:
        def traced(declaration: dict[str, Any], fn: Any) -> AgentTool:
            def run(**args: Any) -> Any:
                result = fn(**args)
                if declaration["name"] == "web_search":
                    steps.append(
                        CitationStep(
                            kind="web_search",
                            detail=f"Searched: {args.get('query', '')}",
                            data={"results": result},
                        )
                    )
                else:
                    steps.append(
                        CitationStep(
                            kind="web_fetch", detail=f"Fetched: {args.get('url', '')}"
                        )
                    )
                return result

            return AgentTool(declaration, run)

        loop = AgentLoop(
            self,
            system_prompt=RECOVERY_SYSTEM_PROMPT,
            message=[TextContent(text=self._describe_task(fields, missing))],
            tools=[
                traced(web_search_function, web_search),
                traced(web_fetch_function, web_fetch),
            ],
            model_type=ModelType.DEFAULT,
            enable_thinking=True,
            max_turns=MAX_WEB_TURNS,
            budget_chars=WEB_RESULTS_BUDGET_CHARS,
        )
        try:
            while not loop.done:
                calls = loop.next()
                if loop.response and loop.response.thinking:
                    steps.append(
                        CitationStep(
                            kind="thinking", detail=loop.response.thinking[:500]
                        )
                    )
                if calls:
                    loop.record([loop.run(call) for call in calls])
        except Exception:
            # What was gathered before the failure is still worth extracting.
            logger.exception("Citation web loop LLM call failed")

        return self._extract_findings(fields, missing, loop, steps)

    def _extract_findings(
        self,
        fields: CitationFields,
        missing: list[str],
        loop: AgentLoop,
        steps: list[CitationStep],
    ) -> Optional[dict[str, Any]]:
        """Structured extraction of the citation fields from the agent's reply
        and the sources it read."""
        notes = [
            f"[{call.name} {call.args}]\n{result}"
            for turn in loop.turns
            for call, result in zip(turn.calls, turn.results)
        ]
        if not notes:
            return None
        if loop.reply:
            notes.insert(0, f"[the researcher's conclusion]\n{loop.reply}")

        authors = ", ".join(fields.authors) if fields.authors else "unknown"
        prompt = (
            "Extract bibliographic metadata for this paper from the research "
            "notes below. Only return values you are confident belong to THIS "
            "exact paper (match the title and authors); use null otherwise. "
            "Give an honest overall confidence from 0.0 to 1.0.\n\n"
            f"Title: {fields.title or 'unknown'}\n"
            f"Authors: {authors}\n"
            f"Fields needed: {', '.join(missing)}.\n\n"
            "Research notes:\n" + "\n\n".join(notes)
        )
        try:
            resp = self.generate_content(
                system_prompt=(
                    "You extract structured bibliographic metadata. Respond only "
                    "with the JSON object matching the schema."
                ),
                contents=[TextContent(text=prompt)],
                schema=CITATION_EXTRACTION_SCHEMA,
                model_type=ModelType.DEFAULT,
                enable_thinking=False,
            )
            findings = json.loads(resp.text)
        except Exception:
            logger.exception("Citation extraction failed")
            return None

        # If nothing usable was found, return None rather than a low-signal dict.
        if not any(
            findings.get(f) for f in ("journal", "publisher", "doi", "publish_date")
        ):
            steps.append(
                CitationStep(
                    kind="submit",
                    detail="No matching metadata found in gathered sources.",
                )
            )
            return None

        steps.append(
            CitationStep(
                kind="submit",
                detail="Extracted citation fields from gathered sources.",
                data=findings,
            )
        )
        return findings

    def _write_back(
        self,
        db: Session,
        paper: Paper,
        findings: dict[str, Any],
        confidence: float,
        current_user: Optional[CurrentUser],
        steps: list[CitationStep],
    ) -> dict[str, Any]:
        source_url = findings.get("source_url")
        now_iso = datetime.now(timezone.utc).isoformat()

        # A model asked for a DOI may answer with a placeholder or a landing
        # page; only an actual DOI is kept.
        doi = extract_doi_from_url(findings.get("doi") or "")
        # A source naming another DOI than the paper's describes another
        # paper, so none of what it says is this one's.
        known = normalize_doi(paper.doi)  # type: ignore[arg-type]
        if known and doi and normalize_doi(doi) != known:
            steps.append(
                CitationStep(
                    kind="write_back",
                    detail=f"Findings are for DOI {doi}, not this paper's {paper.doi}; not written back.",
                    data=findings,
                )
            )
            return {}

        publish_date = findings.get("publish_date")
        if publish_date:
            parsed = parse_publication_date(publish_date)
            publish_date = parsed.isoformat() if parsed else None

        candidates = {
            "journal": findings.get("journal"),
            "publisher": findings.get("publisher"),
            "doi": doi,
            "publish_date": publish_date,
        }
        # Never clobber existing values — fill only currently-null fields.
        current = {
            "journal": paper.journal,
            "publisher": paper.publisher,
            "doi": paper.doi,
            "publish_date": paper.publish_date,
        }

        filled: dict[str, Any] = {}
        provenance: Dict[str, Any] = dict(paper.field_provenance or {})  # type: ignore
        for f, value in candidates.items():
            if value and not current.get(f):
                filled[f] = value
                provenance[f] = {
                    "source_url": source_url,
                    "filled_by": "find_citation",
                    "confidence": confidence,
                    "filled_at": now_iso,
                }

        if not filled:
            steps.append(
                CitationStep(
                    kind="write_back",
                    detail="Nothing new to write (fields already populated).",
                )
            )
            return {}

        paper_crud.update(
            db=db,
            db_obj=paper,
            obj_in=PaperUpdate(field_provenance=provenance, **filled),
            user=current_user,
        )
        steps.append(
            CitationStep(
                kind="write_back",
                detail=f"Wrote back {list(filled)} (confidence {confidence}).",
                data=filled,
            )
        )
        return filled


_recovery_agent: Optional[MetadataRecoveryAgent] = None


def get_recovery_agent() -> MetadataRecoveryAgent:
    """Lazy singleton — avoids constructing provider clients until first use."""
    global _recovery_agent
    if _recovery_agent is None:
        _recovery_agent = MetadataRecoveryAgent()
    return _recovery_agent
