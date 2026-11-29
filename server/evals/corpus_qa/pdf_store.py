"""Local PDF cache + parse validation for the CorpusQA corpus.

PDFs are never committed. This module is the reproducibility mechanism: given a
manifest entry it downloads the paper from its recorded source URL into a
gitignored cache and checks that the file actually parses to usable text, which
is a precondition for the paper being in the corpus at all.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
from dataclasses import dataclass
from io import BytesIO
from typing import Optional

from evals.corpus_qa import sources
from evals.corpus_qa.corpus_plan import MAX_PAGES, MIN_PAGES, MIN_TEXT_CHARS
from pypdf import PdfReader

logger = logging.getLogger(__name__)
logging.getLogger("pypdf._cmap").setLevel(logging.ERROR)

CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cache")
PDF_DIR = os.path.join(CACHE_DIR, "pdfs")
TEXT_DIR = os.path.join(CACHE_DIR, "text")
# What the server extracted at ingestion, which is what the system under test
# reads and quotes from. Kept beside our own extraction because the two parsers
# disagree on hyphenation, ligatures and tables.
INGESTED_DIR = os.path.join(CACHE_DIR, "ingested")


def pdf_path(paper_key: str) -> str:
    return os.path.join(PDF_DIR, f"{paper_key}.pdf")


def text_path(paper_key: str) -> str:
    return os.path.join(TEXT_DIR, f"{paper_key}.txt")


@dataclass
class ParsedPdf:
    n_pages: int
    text: str
    sha256: str

    @property
    def n_chars(self) -> int:
        return len(self.text)


class PdfRejected(Exception):
    """The PDF downloaded but is not usable as corpus material."""


def extract_text(pdf_bytes: bytes) -> tuple[int, str]:
    reader = PdfReader(BytesIO(pdf_bytes))
    pages = []
    for page in reader.pages:
        try:
            t = page.extract_text()
        except Exception:  # noqa: BLE001 - a single bad page shouldn't kill the doc
            t = ""
        if t:
            pages.append(t)
    return len(reader.pages), "\n".join(pages)


def _looks_like_prose(text: str) -> bool:
    """Reject scanned/garbled extractions that pass a naive length check."""
    sample = text[:20000]
    if not sample:
        return False
    letters = sum(c.isalpha() for c in sample)
    if letters / len(sample) < 0.55:
        return False
    words = re.findall(r"[A-Za-z]{2,}", sample)
    return len(words) >= 1500


def parse_and_validate(pdf_bytes: bytes) -> ParsedPdf:
    """Parse a PDF and enforce the corpus quality bar."""
    if not pdf_bytes.startswith(b"%PDF"):
        raise PdfRejected("not a PDF")
    n_pages, text = extract_text(pdf_bytes)
    if n_pages < MIN_PAGES:
        raise PdfRejected(f"too short ({n_pages} pages)")
    if n_pages > MAX_PAGES:
        raise PdfRejected(f"too long ({n_pages} pages)")
    if len(text) < MIN_TEXT_CHARS:
        raise PdfRejected(f"only {len(text)} chars of extractable text")
    if not _looks_like_prose(text):
        raise PdfRejected("extracted text does not look like prose (scanned?)")
    return ParsedPdf(
        n_pages=n_pages, text=text, sha256=hashlib.sha256(pdf_bytes).hexdigest()
    )


def store(paper_key: str, pdf_bytes: bytes, parsed: ParsedPdf) -> None:
    os.makedirs(PDF_DIR, exist_ok=True)
    os.makedirs(TEXT_DIR, exist_ok=True)
    with open(pdf_path(paper_key), "wb") as f:
        f.write(pdf_bytes)
    with open(text_path(paper_key), "w") as f:
        f.write(parsed.text)


def cached_text(paper_key: str) -> Optional[str]:
    path = text_path(paper_key)
    if not os.path.exists(path):
        return None
    with open(path) as f:
        return f.read()


def ingested_text(paper_key: str) -> Optional[str]:
    path = os.path.join(INGESTED_DIR, f"{paper_key}.txt")
    if not os.path.exists(path):
        return None
    with open(path) as f:
        return f.read()


def store_ingested(paper_key: str, text: str) -> None:
    os.makedirs(INGESTED_DIR, exist_ok=True)
    with open(os.path.join(INGESTED_DIR, f"{paper_key}.txt"), "w") as f:
        f.write(text)


def cached_pdf(paper_key: str) -> Optional[bytes]:
    path = pdf_path(paper_key)
    if not os.path.exists(path):
        return None
    with open(path, "rb") as f:
        return f.read()


def ensure_cached(paper_key: str, pdf_url: str, *, force: bool = False) -> ParsedPdf:
    """Download + validate a paper into the cache, or reuse what's already there."""
    if not force:
        pdf_bytes = cached_pdf(paper_key)
        text = cached_text(paper_key)
        if pdf_bytes and text:
            return ParsedPdf(
                n_pages=len(PdfReader(BytesIO(pdf_bytes)).pages),
                text=text,
                sha256=hashlib.sha256(pdf_bytes).hexdigest(),
            )

    pdf_bytes = sources.fetch_pdf(pdf_url)
    parsed = parse_and_validate(pdf_bytes)
    store(paper_key, pdf_bytes, parsed)
    return parsed
