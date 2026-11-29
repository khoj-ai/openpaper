"""Text matching between LLM-emitted citations and raw PDF text.

Shared by the single-paper benchmark (`run_benchmark.py`) and the multi-paper
CorpusQA benchmark: both need to ask "does this quoted citation actually appear
in the paper?", and both are matching model output against PDF-extracted text,
which disagree on whitespace, ligatures, quote glyphs, and line-break
hyphenation.
"""

import difflib
import re
import unicodedata

SIMILARITY_THRESHOLD = 0.5  # for citation matching
# The fewest compacted characters a substring match may rest on, so a
# fragment like "the model" cannot match a passage or a paper by chance.
MIN_MATCH_CHARS = 20


def fuzzy_match(text_a: str, text_b: str) -> float:
    """Return similarity ratio between two strings."""
    return difflib.SequenceMatcher(None, text_a.lower(), text_b.lower()).ratio()


_WHITESPACE_RE = re.compile(r"\s+")
# Straight + smart quote chars that LLMs wrap citations in but PDFs don't contain
# around the same passage; stripped from citation edges before substring matching.
_CITATION_EDGE_CHARS = "\"'“”‘’ \t.,;:"

# Unicode chars that LLMs and PDFs disagree on mid-string. NFKD handles ligatures
# (ﬁ → fi) and many compatibility forms automatically; this table covers the
# punctuation NFKD leaves alone.
_UNICODE_FOLD = str.maketrans(
    {
        "‘": "'",
        "’": "'",
        "‚": "'",
        "‛": "'",  # single quotes
        "“": '"',
        "”": '"',
        "„": '"',
        "‟": '"',  # double quotes
        "–": "-",
        "—": "-",
        "−": "-",  # en/em/minus
        " ": " ",  # non-breaking space
    }
)


def normalize_text(s: str) -> str:
    """Lowercase, fold unicode punctuation/ligatures, and collapse whitespace.

    PyPDF2 extracts text with newlines at the PDF's visual line endings, while
    LLM-emitted citations are continuous text. PDFs also contain ligatures
    (ﬁ, ﬂ) and straight quotes; LLMs emit decomposed letters and smart quotes.
    Without folding, literal substring matching misses nearly everything.
    """
    folded = unicodedata.normalize("NFKD", s).translate(_UNICODE_FOLD)
    return _WHITESPACE_RE.sub(" ", folded.lower()).strip()


def normalize_citation_ref(s: str) -> str:
    """Normalize a citation reference for substring matching against raw paper text.

    Strips wrapping quotes/punctuation that LLMs add when emitting citations
    but that don't appear in the source PDF text.
    """
    return normalize_text(s).strip(_CITATION_EDGE_CHARS)


def compact_text(s: str) -> str:
    """Remove every whitespace char and hyphen. Used as a last-resort
    substring fallback to absorb PyPDF2 artifacts:
      - stray mid-word spaces ('o ther' → 'other')
      - inner punctuation spacing ('(n= 3297)' vs '(n = 3297)')
      - line-end hyphens ('dis-\\ntance', 'sentence-\\npair')

    A hyphen at a line end is either hyphenation or a compound split there,
    and extracted text cannot tell which. So hyphens go from both the text
    and the quote, and 'distance' and 'sentence-pair' both match.
    """
    return _WHITESPACE_RE.sub("", s).replace("-", "")


def citation_appears_in(ref_norm: str, raw_norm: str, raw_no_ws: str) -> bool:
    """Best-effort substring check: full string, then 80-char prefix, then
    no-whitespace fallback for both. The model often appends context past
    what's verbatim in the paper, so prefix matching is intentional."""
    if not ref_norm:
        return False
    if ref_norm in raw_norm:
        return True
    prefix = ref_norm[:80]
    if len(prefix) >= MIN_MATCH_CHARS and prefix in raw_norm:
        return True
    # Compacted fallback. Use a longer prefix here because once you remove
    # spaces, 80 chars covers more meaningful tokens.
    ref_no_ws = compact_text(ref_norm)
    if len(ref_no_ws) >= MIN_MATCH_CHARS and ref_no_ws in raw_no_ws:
        return True
    prefix_no_ws = ref_no_ws[:120]
    if len(prefix_no_ws) >= MIN_MATCH_CHARS and prefix_no_ws in raw_no_ws:
        return True
    return False


def citation_matches(expected: str, cited: str) -> bool:
    """Does a cited quote cite this expected passage?

    It does when either contains the other, since a concise quote of the
    passage's key sentence and a quote that carries context past its ends
    both cite it, and otherwise when the two are similar overall. Similarity
    alone fails both: a quote a third the passage's length tops out at a
    ratio of 0.5, however exact.
    """
    a = compact_text(normalize_citation_ref(expected))
    b = compact_text(normalize_citation_ref(cited))
    if min(len(a), len(b)) >= MIN_MATCH_CHARS and (b in a or a in b):
        return True
    return fuzzy_match(expected, cited) >= SIMILARITY_THRESHOLD


# ---------------------------------------------------------------------------
# Quote verification for dataset gold
# ---------------------------------------------------------------------------

# Numeric inline citations ("[16]", "[1, 2]", "[4–7]"). Models reliably drop
# these when asked to copy a span verbatim, which is the single biggest source
# of false "this quote is not in the paper" verdicts.
_BRACKET_CITATION_RE = re.compile(r"\[[0-9,;\s\-–]+\]")


def strip_reference_markers(s: str) -> str:
    """Remove numeric inline citation markers and re-collapse whitespace."""
    return _WHITESPACE_RE.sub(" ", _BRACKET_CITATION_RE.sub(" ", s)).strip()


# The shortest piece a split quote may match as, so pieces stay specific.
MIN_QUOTE_PIECE = 8


class SearchableText:
    """A paper's text pre-normalized for repeated quote lookups.

    Building the normalized forms is the expensive part, so callers that check
    many quotes against one paper build this once.
    """

    __slots__ = ("norm", "no_ws", "unmarked", "unmarked_no_ws")

    def __init__(self, raw: str) -> None:
        self.norm = normalize_text(raw)
        self.no_ws = compact_text(self.norm)
        self.unmarked = strip_reference_markers(self.norm)
        self.unmarked_no_ws = compact_text(self.unmarked)

    def contains(self, quote: str) -> bool:
        """Does this quote occur in the text, allowing for PDF/LLM drift?

        Stricter than `citation_appears_in` in intent — this backs dataset gold,
        not a scored metric — but it additionally tolerates dropped inline
        citation markers, which are not part of the quoted claim.
        """
        ref = normalize_citation_ref(quote)
        if not ref:
            return False
        if citation_appears_in(ref, self.norm, self.no_ws):
            return True
        return citation_appears_in(
            strip_reference_markers(ref), self.unmarked, self.unmarked_no_ws
        )

    def contains_across_breaks(
        self, quote: str, max_pieces: int = 3, max_gap: int = 80
    ) -> bool:
        """`contains`, also allowing the quote to be split in the text.

        Extraction interleaves a sentence with whatever the layout put inside
        it (a footnote line, a superscript footnote number, a page header).
        So the quote may match as up to ``max_pieces`` consecutive pieces, in
        order, each starting at most ``max_gap`` characters after the last,
        compared compacted (see `compact_text`). Every character of the quote
        is still matched.
        """
        if self.contains(quote):
            return True
        text = self.unmarked_no_ws
        ref = compact_text(strip_reference_markers(normalize_citation_ref(quote)))
        if len(ref) < MIN_MATCH_CHARS:
            return False

        def piece(start: int, lo: int, hi: int) -> int:
            """Length of the longest piece of ref[start:] starting in [lo, hi)."""
            short, long = 0, len(ref) - start
            while short < long:
                mid = (short + long + 1) // 2
                if text.find(ref[start : start + mid], lo, hi + mid) >= 0:
                    short = mid
                else:
                    long = mid - 1
            return short

        def matches(start: int, lo: int, hi: int, pieces: int) -> bool:
            if start == len(ref):
                return True
            if pieces == 0:
                return False
            length = piece(start, lo, hi)
            if length < min(MIN_QUOTE_PIECE, len(ref) - start):
                return False
            at = text.find(ref[start : start + length], lo, hi + length)
            while at >= 0:
                end = at + length
                if matches(start + length, end, end + max_gap, pieces - 1):
                    return True
                at = text.find(ref[start : start + length], at + 1, hi + length)
            return False

        return matches(0, 0, len(text), max_pieces)
