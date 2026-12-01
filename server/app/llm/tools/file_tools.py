import re
import uuid
from logging import getLogger
from time import time
from typing import Any, Dict, List, Optional, Sequence, Union

from app.database.crud.paper_crud import paper_crud
from app.database.crud.projects.project_paper_crud import project_paper_crud
from app.database.models import Paper
from app.helpers.pdf_pages import page_texts, pages_showing, render_pages
from app.helpers.s3 import s3_service
from app.llm.agent_loop import AgentTool
from app.schemas.responses import FileContent, TextContent, ToolResult
from app.schemas.user import CurrentUser
from sqlalchemy.orm import Session

logger = getLogger(__name__)


def _ensure_paper_in_scope(
    paper_id: str, restrict_to_paper_ids: Optional[List[str]]
) -> None:
    """Hard-fence a per-paper tool call to the @-mention scope when one is set.

    The evidence loop already withholds out-of-scope papers from the model's
    available-papers list, but this is a defense-in-depth check so a tool can
    never operate on a paper outside the scoped set.
    """
    if restrict_to_paper_ids is not None and paper_id not in restrict_to_paper_ids:
        raise ValueError("Paper is not in the scoped set for this conversation")


def _load_paper(
    paper_id: str,
    current_user: CurrentUser,
    db: Session,
    project_id: Optional[str],
    restrict_to_paper_ids: Optional[List[str]],
) -> Paper:
    """The paper a tool call names, if the caller may read it."""
    _ensure_paper_in_scope(paper_id, restrict_to_paper_ids)
    paper: Optional[Paper] = None
    if project_id:
        paper = project_paper_crud.get_paper_by_project(
            db,
            paper_id=uuid.UUID(paper_id),
            project_id=uuid.UUID(project_id),
            user=current_user,
        )
    else:
        paper = paper_crud.get(db, id=paper_id, user=current_user)

    if not paper:
        raise ValueError("Paper not found or access denied")
    return paper


def _normalize_line_range(
    range_start: object, range_end: object, total_lines: int
) -> tuple[int, int]:
    """Coerce a model-supplied line range into a valid 1-based inclusive span.

    Every line number the model sees elsewhere is 1-based (search_file and
    search_all_files both number from one), so this range is read the same way
    rather than as a 0-based half-open slice.

    Ranges are clamped rather than rejected. The investigation prompts tell the
    model to keep reading while a results block continues, and it has no way to
    know where a paper ends, so overshooting the last line is expected traffic
    rather than a mistake. Refusing it costs a whole turn and teaches nothing;
    returning the lines that do exist answers what was actually being asked.
    """

    def as_int(value: object, fallback: int) -> int:
        try:
            return int(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return fallback

    start = as_int(range_start, 1)
    end = as_int(range_end, total_lines)
    if start > end:
        start, end = end, start
    return max(1, start), min(end, total_lines)


# --------------------------------------------------------------
# Function declarations for LLM tools related to file operations
# --------------------------------------------------------------

# NOTE: REMEMBER TO UPDATE THE EVIDENCE GATHERING SYSTEM PROMPT WHEN ADDING OR CHANGING FUNCTIONALITY FOR ANY OF THESE TOOLS

read_file_function = {
    "name": "read_file",
    "description": "Use this tool when you need to read the entire content of a single paper. It's best for when you need a complete overview of the paper's text. If you're looking for specific information, consider using 'search_file' first.",
    "parameters": {
        "type": "object",
        "properties": {
            "paper_id": {
                "type": "string",
                "description": "The ID of the paper whose file content to read.",
            },
        },
        "required": ["paper_id"],
    },
}

search_file_function = {
    "name": "search_file",
    "description": "Use this tool to find specific information within a single paper. You will use a regular expression for powerful searches. It returns the lines that match your query, along with their line numbers. This is useful for pinpointing exact details without reading the whole paper. Think carefully about how to dynamically search for the correct terms based on the user's question.",
    "parameters": {
        "type": "object",
        "properties": {
            "paper_id": {
                "type": "string",
                "description": "The ID of the paper to search in.",
            },
            "query": {
                "type": "string",
                "description": "The regex pattern to search for in the file content.",
            },
        },
        "required": ["paper_id", "query"],
    },
}

view_file_function = {
    "name": "view_file",
    "description": "Use this tool when you want to look at a specific part of a paper. You must specify a range of lines to view. This is helpful when you already have an idea of where the information is, for example, after using 'search_file' and getting a line number. It helps you see the context around a specific line or section. Use this to get a focused view of the content without being overwhelmed by the entire paper, especially to collect more details.",
    "parameters": {
        "type": "object",
        "properties": {
            "paper_id": {
                "type": "string",
                "description": "The ID of the paper whose file content to view.",
            },
            "range_start": {
                "type": "integer",
                "description": "The first line to show (1-based, inclusive). These are the same line numbers 'search_file' and 'search_all_files' report, so a search hit can be passed straight through.",
            },
            "range_end": {
                "type": "integer",
                "description": "The last line to show (1-based, inclusive). Overshooting the end of the paper is fine: the range is clamped to the lines the paper actually has, and the result tells you its total length.",
            },
        },
        "required": ["paper_id", "range_start", "range_end"],
    },
}

read_abstract_function = {
    "name": "read_abstract",
    "description": "Use this tool to get a quick summary of a paper. The abstract provides a concise overview of the paper's main points. It's a great starting point to understand what the paper is about before diving into the full text.",
    "parameters": {
        "type": "object",
        "properties": {
            "paper_id": {
                "type": "string",
                "description": "The ID of the paper whose abstract to read.",
            },
        },
        "required": ["paper_id"],
    },
}

# The most pages one call shows.
PAGES_PER_VIEW = 4

view_pages_function: Dict[str, Any] = {
    "name": "view_pages",
    "description": (
        "See pages of a paper as images, to read what its text leaves out: "
        "figures, plots, gels and blots, diagrams, equations, and tables whose "
        "layout carries their meaning. Name the pages, or what is on them, "
        f"such as a figure's label. Shows at most {PAGES_PER_VIEW} pages."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "paper_id": {
                "type": "string",
                "description": "The ID of the paper whose pages to see.",
            },
            "pages": {
                "type": "array",
                "items": {"type": "integer"},
                "description": "The page numbers to see, from 1.",
            },
            "find": {
                "type": "string",
                "description": (
                    "Text on the pages to see, when you don't know their numbers, "
                    "such as 'Figure 3' or 'Table 2'. Pages where it begins a line, "
                    "as a caption does, come first."
                ),
            },
        },
        "required": ["paper_id"],
    },
}

search_all_files_function = {
    "name": "search_all_files",
    "description": "Search for a specific query across all available papers using full-text search. This is useful for broad, exploratory searches when you're not sure which paper contains the information you need. It returns a list of matching lines with their corresponding paper IDs and line numbers. Think carefully about how to dynamically search for the correct terms based on the user's question. If you already know which paper to search in, `search_file` is a more targeted and efficient option.",
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "The search query to find in the file content of all papers. Use the '|' (pipe) character to separate alternative search terms (OR logic). Each term separated by '|' can be a single word OR a multi-word phrase that will be searched exactly as written. Examples: 'machine learning|neural network|deep learning' searches for any of these three phrases. 'quantum computing|qubit' searches for either the phrase 'quantum computing' or the word 'qubit'. Multi-word phrases preserve spaces and are matched as complete phrases. Hyphens are automatically converted to spaces, so use spaces in multi-word terms (e.g., 'red team' not 'red-team').",
            },
        },
        "required": ["query"],
    },
}


def read_file(
    paper_id: str,
    current_user: CurrentUser,
    db: Session,
    project_id: Optional[str] = None,
    restrict_to_paper_ids: Optional[List[str]] = None,
) -> str:
    """
    Read the content of a file associated with a paper.
    """
    paper = _load_paper(paper_id, current_user, db, project_id, restrict_to_paper_ids)

    file_content = paper.raw_content
    if not file_content:
        raise ValueError("File content not found")

    return str(file_content)


def search_file(
    paper_id: str,
    query: str,
    current_user: CurrentUser,
    db: Session,
    project_id: Optional[str] = None,
    restrict_to_paper_ids: Optional[List[str]] = None,
) -> list[str]:
    """
    Search for a specific query (as regex) in the file content of a paper.
    Returns matching lines with line numbers.
    """
    paper = _load_paper(paper_id, current_user, db, project_id, restrict_to_paper_ids)

    file_content = paper.raw_content
    if not file_content:
        raise ValueError("File content not found")

    # Regex search implementation with line numbers
    lines = file_content.splitlines()
    results = []

    try:
        pattern = re.compile(query, re.IGNORECASE)
        for line_num, line in enumerate(lines, 1):
            if pattern.search(line):
                results.append(f"{line_num}: {line}")
    except re.error as e:
        raise ValueError(f"Invalid regex pattern: {e}")

    return results


def search_all_files(
    query: str,
    current_user: CurrentUser,
    db: Session,
    project_id: Optional[str] = None,
    restrict_to_paper_ids: Optional[List[str]] = None,
) -> Dict[str, list[str]]:
    """
    Search for a specific query in the file content of all papers using full-text search.
    Returns a list of matching lines with paper IDs and line numbers.

    When restrict_to_paper_ids is provided (e.g. from @-mention scoping), the
    search space is hard-limited to those papers.
    """
    start_time = time()

    paper_ids: Optional[List[uuid.UUID]] = None
    if project_id:
        paper_ids = project_paper_crud.get_project_paper_ids_by_project_id(
            db, project_id=uuid.UUID(project_id), user=current_user
        )
        if not paper_ids:
            return {}

    if restrict_to_paper_ids is not None:
        restrict_uuids = [uuid.UUID(pid) for pid in restrict_to_paper_ids]
        if paper_ids is None:
            paper_ids = restrict_uuids
        else:
            allowed = set(restrict_uuids)
            paper_ids = [pid for pid in paper_ids if pid in allowed]
        if not paper_ids:
            return {}

    matching_lines_tuples = paper_crud.search_papers_and_get_matching_lines(
        db, user=current_user, query=query, paper_ids=paper_ids
    )

    end_time = time()
    elapsed_time = end_time - start_time
    logger.info(
        f"Database search for matching lines completed in {elapsed_time:.2f} seconds"
    )

    results: Dict[str, list[str]] = {}

    for paper_id, line_num, line in matching_lines_tuples:
        if paper_id not in results:
            results[paper_id] = []

        results[paper_id].append(f"{line_num}: {line}")

    return results


def view_file(
    paper_id: str,
    range_start: int,
    range_end: int,
    current_user: CurrentUser,
    db: Session,
    project_id: Optional[str] = None,
    restrict_to_paper_ids: Optional[List[str]] = None,
) -> str:
    """
    View a specific range of lines from the file content of a paper.
    """
    paper = _load_paper(paper_id, current_user, db, project_id, restrict_to_paper_ids)

    file_content = paper.raw_content
    if not file_content:
        raise ValueError("File content not found")

    lines = file_content.splitlines()
    total_lines = len(lines)
    start, end = _normalize_line_range(range_start, range_end, total_lines)

    if start > total_lines:
        return (
            f"This paper is {total_lines} lines long, so there is nothing at line "
            f"{start}. View a range within lines 1 to {total_lines}."
        )

    all_lines = lines[start - 1 : end]
    total_chunk = "\n".join(all_lines)
    # Naming the paper's length in the header is what stops a repeat overshoot:
    # after one view the model knows where the paper ends.
    total_chunk = (
        f"File content from lines {start} to {end} (of {total_lines} total):"
        f"\n\n{total_chunk}"
    )

    return total_chunk


def read_abstract(
    paper_id: str,
    current_user: CurrentUser,
    db: Session,
    project_id: Optional[str] = None,
    restrict_to_paper_ids: Optional[List[str]] = None,
) -> str:
    """
    Read the abstract of a paper.
    """
    paper = _load_paper(paper_id, current_user, db, project_id, restrict_to_paper_ids)

    abstract = paper.abstract
    if not abstract:
        return f"Abstract for {paper.title} not found"

    return f"Abstract:\n\n{abstract.strip()}\n\n"


def page_image_name(page: int) -> str:
    return f"page-{page}.jpg"


def page_images(
    pdf: bytes,
    paper_id: str,
    title: str,
    pages: Optional[Sequence[int]] = None,
    find: Optional[str] = None,
) -> ToolResult:
    """The pages asked for, each as an image after a label naming its paper
    and page, or a note of why there are none."""
    texts = page_texts(pdf)
    wanted = list(dict.fromkeys(pages or [])) or pages_showing(texts, find or "")
    images = render_pages(pdf, wanted[:PAGES_PER_VIEW])
    if not images:
        asked = f"pages {list(pages)}" if pages else f"a page showing {find!r}"
        return f'"{title}" has {len(texts)} pages, and none of them is {asked}.'
    parts: List[Union[TextContent, FileContent]] = []
    for number, image in images.items():
        parts.append(
            TextContent(
                text=f'Page {number} of {len(texts)} of "{title}" [{paper_id}]:'
            )
        )
        parts.append(
            FileContent(
                data=image,
                mime_type="image/jpeg",
                filename=page_image_name(number),
                detail="high",
            )
        )
    if len(wanted) > len(images):
        parts.append(
            TextContent(
                text=f"Showing {len(images)} of the {len(wanted)} pages; ask for the rest by number."
            )
        )
    return parts


def view_pages(
    paper_id: str,
    current_user: CurrentUser,
    db: Session,
    pages: Optional[List[int]] = None,
    find: Optional[str] = None,
    project_id: Optional[str] = None,
    restrict_to_paper_ids: Optional[List[str]] = None,
) -> ToolResult:
    """Pages of a paper as images (see page_images)."""
    paper = _load_paper(paper_id, current_user, db, project_id, restrict_to_paper_ids)
    if not paper.s3_object_key:
        raise ValueError("This paper's PDF is not available")
    pdf = s3_service.download_bytes(str(paper.s3_object_key))
    return page_images(pdf, paper_id, str(paper.title or "Untitled"), pages, find)


def view_pages_of(pdf: bytes, paper_id: str, title: str) -> AgentTool:
    """view_pages for a conversation about one paper, whose PDF is at hand."""
    parameters = view_pages_function["parameters"]
    declaration = {
        **view_pages_function,
        "parameters": {
            **parameters,
            "properties": {
                name: spec
                for name, spec in parameters["properties"].items()
                if name != "paper_id"
            },
            "required": [],
        },
    }
    return AgentTool(
        declaration,
        lambda pages=None, find=None: page_images(pdf, paper_id, title, pages, find),
    )


# How many matching lines a search shows an agent: from any one paper, and in
# all. A common term matches thousands of lines, which would crowd out the
# agent's context and the evidence an answer is written from.
SEARCH_LINES_PER_PAPER = 10
SEARCH_LINES_IN_ONE_PAPER = 40
SEARCH_LINES_SHOWN = 80


class SearchMatches:
    """The lines a search matched, as many of them as an agent is shown, and
    how many there were. The papers with the most matches come first."""

    def __init__(self, found: Dict[str, List[str]], per_paper: int, hint: str):
        ranked = sorted(
            ((paper_id, lines) for paper_id, lines in found.items() if lines),
            key=lambda item: len(item[1]),
            reverse=True,
        )
        self.counts = {paper_id: len(lines) for paper_id, lines in ranked}
        self.shown: Dict[str, List[str]] = {}
        room = SEARCH_LINES_SHOWN
        for paper_id, lines in ranked:
            if room <= 0:
                break
            self.shown[paper_id] = lines[: min(per_paper, room)]
            room -= len(self.shown[paper_id])
        self.hint = hint

    def __str__(self) -> str:
        total = sum(self.counts.values())
        if not total:
            return "No matching lines."
        shown = sum(len(lines) for lines in self.shown.values())
        summary = f"{total} matching line{'s' if total != 1 else ''} in {len(self.counts)} paper{'s' if len(self.counts) != 1 else ''}."
        if shown < total:
            summary += f" Showing {shown} of them: {self.hint}"
        return "\n\n".join(
            [
                summary,
                *(
                    f"[{paper_id}] {self.counts[paper_id]} matching line{'s' if self.counts[paper_id] != 1 else ''}:\n"
                    + "\n".join(lines)
                    for paper_id, lines in self.shown.items()
                ),
            ]
        )


def search_all_matches(query: str, **context) -> SearchMatches:
    return SearchMatches(
        search_all_files(query=query, **context),
        per_paper=SEARCH_LINES_PER_PAPER,
        hint="the first few from each paper with the most matches. "
        "search_file shows more of one paper's matches; a more specific "
        "query narrows them all.",
    )


def search_file_matches(paper_id: str, query: str, **context) -> SearchMatches:
    return SearchMatches(
        {paper_id: search_file(paper_id=paper_id, query=query, **context)},
        per_paper=SEARCH_LINES_IN_ONE_PAPER,
        hint="the first ones. A more specific pattern narrows them, and "
        "view_file reads around a match.",
    )


def paper_tools(
    current_user: CurrentUser,
    db: Session,
    project_id: Optional[str] = None,
    restrict_to_paper_ids: Optional[List[str]] = None,
) -> List[AgentTool]:
    """The tools that read papers, bound to the papers they may read."""
    return [
        AgentTool.bind(
            declaration,
            fn,
            current_user=current_user,
            db=db,
            project_id=project_id,
            restrict_to_paper_ids=restrict_to_paper_ids,
        )
        for declaration, fn in (
            (search_all_files_function, search_all_matches),
            (read_abstract_function, read_abstract),
            (search_file_function, search_file_matches),
            (view_file_function, view_file),
            (read_file_function, read_file),
        )
    ]
