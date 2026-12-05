import re
from typing import Callable, List, Optional, Sequence

from app.schemas.message import CitationIndex, OriginalSnippet
from app.schemas.responses import ResponseCitation

EVIDENCE_START = "---EVIDENCE---"
EVIDENCE_END = "---END-EVIDENCE---"

CITE_MARKER = re.compile(r"@cite\[(\d+)(?:\|([^\]]+))?\]")


class AnswerStream:
    """Splits an answer, as it streams, into the events a chat turn sends:
    the prose as `content`, and each evidence block as the `references` it
    parses to.

    A block the stream ends inside is parsed as far as it got, so the
    markers in the prose keep their passages when the answer is cut short.
    """

    def __init__(self, parse: Callable[[str], list[dict]]):
        self._parse = parse
        self.reset()

    def reset(self) -> None:
        """Forget an answer that is being streamed again from its start."""
        self._buffer = ""
        self._in_evidence = False

    def feed(self, text: str) -> list[dict]:
        self._buffer += text
        events = []
        while True:
            delimiter = EVIDENCE_END if self._in_evidence else EVIDENCE_START
            before, found, after = self._buffer.partition(delimiter)
            if not found:
                break
            events.append(self._event(before))
            self._buffer = after
            self._in_evidence = not self._in_evidence
        # The end of the prose is held back while it may be the start of a
        # delimiter split across chunks.
        if not self._in_evidence and len(self._buffer) > 2 * len(EVIDENCE_START):
            events.append(self._event(self._buffer[: -len(EVIDENCE_START)]))
            self._buffer = self._buffer[-len(EVIDENCE_START) :]
        return [event for event in events if event["content"]]

    def finish(self) -> list[dict]:
        text = self._buffer
        if self._in_evidence:
            # The stream may have ended partway through the closing delimiter.
            block, _, last_line = text.rstrip().rpartition("\n")
            last_line = last_line.strip()
            if len(last_line) > 1 and EVIDENCE_END.startswith(last_line):
                text = block
        event = self._event(text)
        has_content = (
            event["content"]["citations"]
            if self._in_evidence
            else event["content"].strip()
        )
        self.reset()
        return [event] if has_content else []

    def _event(self, text: str) -> dict:
        if self._in_evidence:
            return {"type": "references", "content": {"citations": self._parse(text)}}
        return {"type": "content", "content": text}


class CitationHandler:
    """Handles citation formatting and reference management"""

    @staticmethod
    def format_citations(citations: list[dict]) -> str:
        """Format citations into a structured string"""
        citation_format = f"{EVIDENCE_START}\n"
        formatted_citations = []

        for citation in citations:
            if "paper_id" in citation:
                # Multi-paper format: @cite[key|paper_id]
                cite_marker = f"@cite[{citation['key']}|{citation['paper_id']}]"
            else:
                # Single paper format: @cite[key]
                cite_marker = f"@cite[{citation['key']}]"

            formatted_citations.append(f"{cite_marker}\n{citation['reference']}")

        citation_format += "\n".join(formatted_citations)
        citation_format += f"\n{EVIDENCE_END}"
        return citation_format

    @staticmethod
    def convert_references_to_dict(references: Sequence[str]) -> dict:
        """Convert user references to structured citations. Currently only used for user citations."""
        citations = []
        for idx, ref in enumerate(references):
            citation = {
                "key": idx + 1,
                "reference": ref,
            }
            citations.append(citation)
        return {"citations": citations}

    @staticmethod
    def convert_references_to_citations(references: Optional[Sequence[str]]) -> str:
        """Convert user references to structured citations. Currently only used for user citations."""
        if not references:
            return ""
        return CitationHandler.format_citations(
            CitationHandler.convert_references_to_dict(references)["citations"]
        )

    @staticmethod
    def parse_evidence_block(evidence_text: str) -> list[dict]:
        """
        Parse the evidence block of a single-paper answer into citations.
        A citation's text may run over several lines.

        @cite[1]
        "First piece of evidence"
        @cite[2]
        "Second piece of evidence"
        """
        return CitationHandler._parse_evidence(evidence_text, with_paper_id=False)

    @staticmethod
    def parse_multi_paper_evidence_block(evidence_text: str) -> list[dict]:
        """
        Parse the evidence block of a multi-paper answer into citations, each
        naming its paper. A citation's text may run over several lines.

        @cite[1|paper_id]
        "First piece of evidence"
        @cite[2|paper_id]
        "Second piece of evidence"
        """
        return CitationHandler._parse_evidence(evidence_text, with_paper_id=True)

    @staticmethod
    def _parse_evidence(evidence_text: str, with_paper_id: bool) -> list[dict]:
        """A citation is kept when it has text and, where one is expected, a
        paper to find the text in. A marker that is malformed, or names no
        paper, drops its own text without touching its neighbours'."""
        citations: list[dict] = []
        current: Optional[dict] = None
        text_lines: list[str] = []

        def close() -> None:
            if current is not None and text_lines:
                current["reference"] = " ".join(text_lines)
                citations.append(current)

        for line in evidence_text.split("\n"):
            line = line.strip()
            if line.startswith("@cite["):
                close()
                current, text_lines = None, []
                match = CITE_MARKER.match(line)
                if match and with_paper_id and match.group(2):
                    current = {"key": int(match.group(1)), "paper_id": match.group(2)}
                elif match and not with_paper_id:
                    current = {"key": int(match.group(1))}
            elif line:
                text_lines.append(line)
        close()

        return citations

    @staticmethod
    def convert_response_citation_to_paper_citation(
        response_citations: List[ResponseCitation],
    ):
        """Convert ResponseCitation objects to structured citation dicts"""
        citations = []
        for resp_citation in response_citations:
            citation = {
                "key": resp_citation.index,
                "reference": resp_citation.text,
                "paper_id": resp_citation.paper_id,
            }
            citations.append(citation)
        return {"citations": citations}

    @staticmethod
    def resolve_compacted_citations(
        citations: list[dict],
        citation_index: CitationIndex,
    ) -> list[dict]:
        """
        Resolve LLM-generated citations from compacted summaries back to
        original snippets using the citation index.

        Strategy: For each citation, check if its reference text contains
        [@n] markers. If so, look up the original snippets and combine them.
        If no markers found, use fuzzy matching or keep the summary text.
        """
        resolved = []

        for citation in citations:
            paper_id = citation.get("paper_id")
            reference = citation.get("reference", "")

            # Find all [@n] markers in the LLM's citation text
            marker_matches = re.findall(r"\[@(\d+)\]", reference)

            if marker_matches and paper_id:
                # Look up all referenced original snippets
                original_texts = []
                for snippet_idx in marker_matches:
                    sidecar_key = f"{paper_id}:{snippet_idx}"
                    original = citation_index.index.get(sidecar_key)
                    if original and original.text not in original_texts:
                        original_texts.append(original.text)

                if original_texts:
                    # Combine all referenced snippets
                    resolved.append(
                        {
                            "key": citation["key"],
                            "reference": " [...] ".join(original_texts),
                            "paper_id": paper_id,
                        }
                    )
                    continue

            # Fallback: try to find best matching original snippet
            best_match = CitationHandler._find_best_match(
                reference, paper_id, citation_index
            )

            if best_match:
                resolved.append(
                    {
                        "key": citation["key"],
                        "reference": best_match.text,
                        "paper_id": paper_id,
                    }
                )
            else:
                # Last resort: keep the summary-derived citation
                resolved.append(citation)

        return resolved

    @staticmethod
    def _find_best_match(
        reference: str,
        paper_id: Optional[str],
        citation_index: "CitationIndex",
    ) -> Optional["OriginalSnippet"]:
        """
        Find the original snippet that best matches a summary-derived citation.
        Uses simple word overlap for speed (no semantic search).
        """
        if not paper_id:
            return None

        candidates = [
            snippet
            for key, snippet in citation_index.index.items()
            if snippet.paper_id == paper_id
        ]

        if not candidates:
            return None

        # Simple heuristic: find snippet with most word overlap
        ref_words = set(reference.lower().split())
        best_score = 0
        best_snippet = None

        for snippet in candidates:
            snippet_words = set(snippet.text.lower().split())
            overlap = len(ref_words & snippet_words)
            if overlap > best_score:
                best_score = overlap
                best_snippet = snippet

        # Only return if we have a reasonable match (at least 3 words overlap)
        return best_snippet if best_score >= 3 else None
