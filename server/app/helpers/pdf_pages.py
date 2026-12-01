"""A paper's PDF page by page: the text on each page, and pages as images a
model can read figures, plots, blots, equations and table layouts from.

pymupdf holds the GIL through each call into MuPDF, so a page that takes a
second to render on a thread stalls the event loop, and every response the
worker is streaming, for that second. The reading and rendering run in a
child process instead, which also keeps MuPDF's caches and the memory a large
PDF leaves behind out of the worker, and lets a PDF that hangs MuPDF be cut
off. Only the child imports pymupdf."""

import multiprocessing
import os
import signal
import threading
import time
import zlib
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from typing import Any, Callable, Dict, List, Optional, Sequence, TypeVar

T = TypeVar("T")

# A page renders with its longer side this many pixels: enough to read a
# figure's axis labels or a table's small print, and within every provider's
# image limits.
PAGE_IMAGE_PIXELS = 1600
PAGE_IMAGE_QUALITY = 85


# A worker's reading runs one at a time in one child, which a new one
# replaces every so many PDFs, returning what MuPDF and the allocator held on
# to. A call running longer than the limit ends its child.
PDF_TASKS_PER_PROCESS = 50
PDF_SECONDS = 30.0


class PdfReadError(RuntimeError):
    """The PDF could not be read: MuPDF refused it or crashed on it, or it
    took longer than PDF_SECONDS."""


_pool: Optional[ProcessPoolExecutor] = None
_pool_lock = threading.Lock()


def _exit_with(parent: int) -> None:
    """Ends the child once its worker is gone. A worker killed outright
    leaves its child behind, waiting on a queue nothing will write to."""

    def watch() -> None:
        while os.getppid() == parent:
            time.sleep(1)
        os._exit(0)

    threading.Thread(target=watch, daemon=True).start()


def _with_time_limit(seconds: float, work: Callable[..., T], *args: Any) -> T:
    # SIGALRM's default action ends the process, even inside a MuPDF call
    # that no Python code could interrupt.
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        return work(*args)
    except Exception as e:
        # As its own error, which the worker unpickles without pymupdf.
        raise PdfReadError(f"Could not read this PDF: {e}") from None
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)


def _in_child(work: Callable[..., T], *args: Any) -> T:
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = ProcessPoolExecutor(
                max_workers=1,
                mp_context=multiprocessing.get_context("spawn"),
                max_tasks_per_child=PDF_TASKS_PER_PROCESS,
                initializer=_exit_with,
                initargs=(os.getpid(),),
            )
        pool = _pool
    try:
        return pool.submit(_with_time_limit, PDF_SECONDS, work, *args).result()
    except BrokenProcessPool as e:
        # A child that dies takes its pool, and the calls queued on it, down
        # with it. The next call starts a new pool.
        with _pool_lock:
            if _pool is pool:
                _pool = None
        raise PdfReadError(
            f"Could not read this PDF: it crashed the reader or took over "
            f"{PDF_SECONDS:.0f} seconds"
        ) from e


def _page_texts(pdf: bytes) -> List[str]:
    import pymupdf

    with pymupdf.open(stream=pdf, filetype="pdf") as doc:
        return [page.get_text("text") for page in doc]


def page_texts(pdf: bytes) -> List[str]:
    """The text layer of each page, in order. Blocks until it is read."""
    return _in_child(_page_texts, pdf)


# How much information a PDF's text layer must hold, measured as its
# zlib-compressed size, to stand in for the PDF. A scan's text layer is empty,
# or per-page boilerplate such as a repeated watermark, which compresses to a
# few hundred bytes however many pages carry it; a paper's prose does not.
MIN_TEXT_INFORMATION_BYTES = 600


def has_text(texts: Sequence[str]) -> bool:
    """Whether the pages' text is the paper's, rather than a scan's."""
    compressed = zlib.compress("".join(texts).encode("utf-8", errors="replace"))
    return len(compressed) >= MIN_TEXT_INFORMATION_BYTES


def _render_pages(pdf: bytes, pages: List[int]) -> Dict[int, bytes]:
    import pymupdf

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


def render_pages(pdf: bytes, pages: Sequence[int]) -> Dict[int, bytes]:
    """JPEGs of the given 1-based pages, skipping any the PDF does not have.
    Blocks until they are rendered."""
    return _in_child(_render_pages, pdf, list(pages))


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
