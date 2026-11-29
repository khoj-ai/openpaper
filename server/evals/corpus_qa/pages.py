"""Rendered PDF pages, for questions about what a figure or table shows.

Visual gold is checked against the page a reader would look at, not against
extracted text, so the build passes need the page as an image. Rendering is
deterministic given the PDF bytes, whose SHA-256 the manifest records, so pages
are rendered on demand into the gitignored cache and never committed.

Rendering needs pymupdf, which is in the server's ``evals`` dependency group
because only dataset building uses it: ``uv run --group evals python -m ...``.
Running and grading the benchmark do not.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Any

from evals.corpus_qa import pdf_store
from evals.corpus_qa.paths import CACHE_DIR

PAGE_DIR = os.path.join(CACHE_DIR, "pages")

# Readable for small axis labels and table cells, and about a thousand image
# tokens per page.
RENDER_DPI = 130

# A page is a figure page when it carries a caption and enough graphics: a
# raster image over this share of the page, or this many vector drawing
# operations (plots and diagrams drawn as paths).
MIN_IMAGE_AREA_SHARE = 0.12
MIN_VECTOR_DRAWINGS = 150

_CAPTION = re.compile(
    r"^\s*(Fig(?:ure)?\.?|Table)\s*(S?\d+)\b", re.IGNORECASE | re.MULTILINE
)


@dataclass
class FigurePage:
    page: int  # 1-based, as a reader counts
    labels: list[str]  # e.g. ["Fig 3", "Table 2"], as captioned on the page
    raster: bool
    vector: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "page": self.page,
            "labels": self.labels,
            "raster": self.raster,
            "vector": self.vector,
        }


def _fitz() -> Any:
    try:
        import pymupdf
    except ImportError as e:
        raise RuntimeError(
            "Rendering PDF pages needs pymupdf: run with `uv run --group evals`"
        ) from e
    return pymupdf


def _open(paper_key: str) -> Any:
    pdf = pdf_store.cached_pdf(paper_key)
    if pdf is None:
        raise FileNotFoundError(f"{paper_key} is not in the PDF cache")
    return _fitz().open(stream=pdf, filetype="pdf")


def _caption_labels(text: str) -> list[str]:
    labels = []
    for kind, number in _CAPTION.findall(text):
        label = f"{'Table' if kind.lower() == 'table' else 'Fig'} {number}"
        if label not in labels:
            labels.append(label)
    return labels


def figure_pages(paper_key: str) -> list[FigurePage]:
    """Pages that caption a figure or table and draw it there."""
    out = []
    with _open(paper_key) as doc:
        for index, page in enumerate(doc):
            labels = _caption_labels(page.get_text())
            if not labels:
                continue
            area = page.rect.width * page.rect.height
            image_area = sum(
                r.width * r.height
                for info in page.get_images(full=True)
                for r in page.get_image_rects(info[0])
            )
            raster = image_area >= MIN_IMAGE_AREA_SHARE * area
            vector = len(page.get_drawings()) >= MIN_VECTOR_DRAWINGS
            if raster or vector:
                out.append(FigurePage(index + 1, labels, raster, vector))
    return out


def page_text(paper_key: str, page: int) -> str:
    with _open(paper_key) as doc:
        return doc[page - 1].get_text()


def render(paper_key: str, page: int) -> bytes:
    """One page as PNG, cached by paper and page."""
    path = os.path.join(PAGE_DIR, f"{paper_key}-p{page}.png")
    if os.path.exists(path):
        with open(path, "rb") as f:
            return f.read()
    with _open(paper_key) as doc:
        png = doc[page - 1].get_pixmap(dpi=RENDER_DPI).tobytes("png")
    os.makedirs(PAGE_DIR, exist_ok=True)
    with open(path, "wb") as f:
        f.write(png)
    return png
