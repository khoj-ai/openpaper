"""A paper's PDF page by page: the text on each page, and pages as images a
model can read figures, plots, blots, equations and table layouts from."""

import zlib
from typing import Dict, List, Sequence

import pymupdf

# A page renders with its longer side this many pixels: enough to read a
# figure's axis labels or a table's small print, and within every provider's
# image limits.
PAGE_IMAGE_PIXELS = 1600
PAGE_IMAGE_QUALITY = 85


def page_texts(pdf: bytes) -> List[str]:
    """The text layer of each page, in order."""
    with pymupdf.open(stream=pdf, filetype="pdf") as doc:
        return [page.get_text("text") for page in doc]


# How much information a PDF's text layer must hold, measured as its
# zlib-compressed size, to stand in for the PDF. A scan's text layer is empty,
# or per-page boilerplate such as a repeated watermark, which compresses to a
# few hundred bytes however many pages carry it; a paper's prose does not.
MIN_TEXT_INFORMATION_BYTES = 600


def has_text(texts: Sequence[str]) -> bool:
    """Whether the pages' text is the paper's, rather than a scan's."""
    compressed = zlib.compress("".join(texts).encode("utf-8", errors="replace"))
    return len(compressed) >= MIN_TEXT_INFORMATION_BYTES


def render_pages(pdf: bytes, pages: Sequence[int]) -> Dict[int, bytes]:
    """JPEGs of the given 1-based pages, skipping any the PDF does not have."""
    images = {}
    with pymupdf.open(stream=pdf, filetype="pdf") as doc:
        for number in pages:
            if not 1 <= number <= doc.page_count:
                continue
            page = doc[number - 1]
            scale = PAGE_IMAGE_PIXELS / max(page.rect.width, page.rect.height)
            pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale))
            images[number] = pixmap.tobytes("jpeg", jpg_quality=PAGE_IMAGE_QUALITY)
    return images


def pages_showing(texts: Sequence[str], find: str) -> List[int]:
    """The 1-based pages whose text holds `find`, ignoring case and spacing:
    first those with a line that starts with it, as a figure or table's own
    caption does, then those that only mention it."""
    needle = " ".join(find.lower().split())
    if not needle:
        return []
    captions, mentions = [], []
    for number, text in enumerate(texts, 1):
        lines = (" ".join(line.lower().split()) for line in text.splitlines())
        if any(line.startswith(needle) for line in lines):
            captions.append(number)
        elif needle in " ".join(text.lower().split()):
            mentions.append(number)
    return captions + mentions
