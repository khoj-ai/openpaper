"""Open-access paper sources for the CorpusQA corpus.

Every persona library is built from stable, redistributable, open-access
repositories with a public search API and a direct PDF URL:

| source   | used for            | search API                  |
|----------|---------------------|-----------------------------|
| arxiv    | computer science    | export.arxiv.org Atom API   |
| plos     | biology, psychology | api.plos.org (Solr)         |
| elife    | biology             | api.elifesciences.org       |
| psyarxiv | psychology          | api.osf.io preprints        |

Only metadata + a PDF URL come from here; the PDF bytes themselves are fetched
by :mod:`evals.corpus_qa.fetch_corpus` and never committed.

All requests go through :func:`_get`, which enforces a per-host minimum
interval so we stay inside each provider's rate limits.
"""

from __future__ import annotations

import logging
import re
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from html import unescape
from typing import Any, Optional
from urllib.parse import quote, urlparse

import requests

logger = logging.getLogger(__name__)

USER_AGENT = "openpaper-corpusqa/1.0 (+https://openpaper.ai; eval@openpaper.ai)"

# Minimum seconds between requests to the same host. arXiv asks for one request
# every three seconds; the rest are courtesy limits.
HOST_MIN_INTERVAL = {
    "export.arxiv.org": 3.0,
    "arxiv.org": 3.0,
    "api.plos.org": 1.0,
    "journals.plos.org": 1.0,
    "api.elifesciences.org": 1.0,
    "cdn.elifesciences.org": 1.0,
    "api.osf.io": 1.0,
    "osf.io": 1.0,
}
DEFAULT_MIN_INTERVAL = 1.0

_last_request_at: dict[str, float] = {}
_throttle_lock = threading.Lock()


def _throttle(url: str) -> None:
    host = urlparse(url).netloc
    interval = HOST_MIN_INTERVAL.get(host, DEFAULT_MIN_INTERVAL)
    with _throttle_lock:
        last = _last_request_at.get(host)
        now = time.monotonic()
        if last is not None and now - last < interval:
            time.sleep(interval - (now - last))
        _last_request_at[host] = time.monotonic()


def _get(url: str, *, timeout: int = 60, retries: int = 4, **kwargs: Any):
    """Rate-limited GET with backoff on 429/5xx."""
    last_exc: Optional[Exception] = None
    for attempt in range(retries):
        _throttle(url)
        try:
            resp = requests.get(
                url, headers={"User-Agent": USER_AGENT}, timeout=timeout, **kwargs
            )
            if resp.status_code in (429, 500, 502, 503, 504):
                raise requests.HTTPError(f"HTTP {resp.status_code} for {url}")
            resp.raise_for_status()
            return resp
        except Exception as e:  # noqa: BLE001 - retry any transport failure
            last_exc = e
            sleep_for = 2 ** (attempt + 1)
            logger.warning(
                f"GET failed ({e}); retry {attempt + 1}/{retries} in {sleep_for}s"
            )
            time.sleep(sleep_for)
    raise RuntimeError(f"GET {url} failed after {retries} attempts: {last_exc}")


def fetch_pdf(url: str) -> bytes:
    """Download a PDF, following redirects."""
    resp = _get(url, timeout=120, allow_redirects=True)
    return resp.content


@dataclass
class Candidate:
    """A search hit, before PDF validation."""

    source: str
    external_id: str
    title: str
    authors: list[str]
    year: Optional[int]
    abstract: str
    source_url: str
    pdf_url: str
    license: str
    doi: Optional[str] = None
    extra: dict[str, Any] = field(default_factory=dict)


_TAG_RE = re.compile(r"<[^>]+>")


def _clean(text: str) -> str:
    """Collapse whitespace and strip the inline markup PLOS puts in titles."""
    return re.sub(r"\s+", " ", unescape(_TAG_RE.sub("", text or ""))).strip()


# ---------------------------------------------------------------------------
# arXiv
# ---------------------------------------------------------------------------

_ATOM_NS = {
    "a": "http://www.w3.org/2005/Atom",
    "arxiv": "http://arxiv.org/schemas/atom",
}
_OAI_NS = {
    "oai": "http://www.openarchives.org/OAI/2.0/",
    "ax": "http://arxiv.org/OAI/arXiv/",
}

# arXiv's default terms when an author has not chosen a Creative Commons licence.
ARXIV_DEFAULT_LICENSE = "arXiv.org perpetual non-exclusive license"

_LICENSE_URL_NAMES = {
    "creativecommons.org/licenses/by/4.0": "CC BY 4.0",
    "creativecommons.org/licenses/by-sa/4.0": "CC BY-SA 4.0",
    "creativecommons.org/licenses/by-nc-sa/4.0": "CC BY-NC-SA 4.0",
    "creativecommons.org/licenses/by-nc-nd/4.0": "CC BY-NC-ND 4.0",
    "creativecommons.org/licenses/by/3.0": "CC BY 3.0",
    "creativecommons.org/licenses/by-nc-sa/3.0": "CC BY-NC-SA 3.0",
    "creativecommons.org/licenses/by-nc-nd/3.0": "CC BY-NC-ND 3.0",
    "creativecommons.org/publicdomain/zero/1.0": "CC0 1.0",
    "arxiv.org/licenses/nonexclusive-distrib": ARXIV_DEFAULT_LICENSE,
}


def normalize_license(value: str) -> str:
    """Turn a licence URL into the short human name used in the manifest."""
    if not value:
        return "unknown"
    stripped = value.strip().rstrip("/").replace("https://", "").replace("http://", "")
    for prefix, name in _LICENSE_URL_NAMES.items():
        if stripped.startswith(prefix):
            return name
    return value.strip()


def search_arxiv(
    query: str, limit: int = 25, *, categories: str = "", raw: bool = False
) -> list[Candidate]:
    """Search arXiv by abstract phrase, or by a raw search_query when ``raw``."""
    search = query if raw else f'abs:"{query}"'
    if categories:
        cats = " OR ".join(f"cat:{c}" for c in categories.split(","))
        search = f"({search}) AND ({cats})"
    url = (
        "https://export.arxiv.org/api/query?"
        f"search_query={quote(search)}"
        f"&start=0&max_results={limit}&sortBy=relevance&sortOrder=descending"
    )
    root = ET.fromstring(_get(url).content)

    out: list[Candidate] = []
    for entry in root.findall("a:entry", _ATOM_NS):
        raw_id = (entry.findtext("a:id", "", _ATOM_NS) or "").strip()
        m = re.search(r"abs/([^v]+)(v\d+)?$", raw_id)
        if not m:
            continue
        arxiv_id = m.group(1)
        published = entry.findtext("a:published", "", _ATOM_NS) or ""
        out.append(
            Candidate(
                source="arxiv",
                external_id=arxiv_id,
                title=_clean(entry.findtext("a:title", "", _ATOM_NS)),
                authors=[
                    _clean(a.findtext("a:name", "", _ATOM_NS))
                    for a in entry.findall("a:author", _ATOM_NS)
                ],
                year=int(published[:4]) if published[:4].isdigit() else None,
                abstract=_clean(entry.findtext("a:summary", "", _ATOM_NS)),
                source_url=f"https://arxiv.org/abs/{arxiv_id}",
                pdf_url=f"https://arxiv.org/pdf/{arxiv_id}",
                license=ARXIV_DEFAULT_LICENSE,
                doi=entry.findtext("arxiv:doi", None, _ATOM_NS),
            )
        )
    return out


def arxiv_license(arxiv_id: str) -> str:
    """Resolve an arXiv paper's licence via OAI-PMH (the Atom API omits it)."""
    url = (
        "https://export.arxiv.org/oai2?verb=GetRecord"
        f"&identifier=oai:arXiv.org:{arxiv_id}&metadataPrefix=arXiv"
    )
    try:
        root = ET.fromstring(_get(url).content)
        node = root.find(".//ax:license", _OAI_NS)
        if node is not None and node.text:
            return normalize_license(node.text)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Could not resolve arXiv licence for {arxiv_id}: {e}")
    return ARXIV_DEFAULT_LICENSE


# ---------------------------------------------------------------------------
# PLOS
# ---------------------------------------------------------------------------

# journals.plos.org serves the print PDF for any PLOS DOI regardless of which
# journal slug is in the path, so one URL template covers the whole family.
PLOS_PDF_TEMPLATE = (
    "https://journals.plos.org/plosone/article/file?id={doi}&type=printable"
)


def search_plos(
    query: str, limit: int = 25, *, journals: str = "", raw: bool = False
) -> list[Candidate]:
    """Search PLOS. ``query`` is an abstract phrase, or raw Solr when ``raw``."""
    filters = ['doc_type:"full"', 'article_type:"Research Article"']
    if journals:
        or_clause = " OR ".join(f'"{j}"' for j in journals.split("|"))
        filters.append(f"journal:({or_clause})")
    solr = query if raw else f'abstract:"{query}"'
    url = (
        "https://api.plos.org/search?"
        f"q={quote(solr)}"
        + "".join(f"&fq={quote(f)}" for f in filters)
        + "&fl=id,title_display,author_display,publication_date,journal,abstract"
        f"&rows={limit}&wt=json"
    )
    docs = _get(url).json()["response"]["docs"]

    out: list[Candidate] = []
    for d in docs:
        doi = d.get("id", "")
        if not doi.startswith("10.1371/"):
            continue
        pub = d.get("publication_date", "")
        abstract = d.get("abstract")
        out.append(
            Candidate(
                source="plos",
                external_id=doi,
                title=_clean(d.get("title_display", "")),
                authors=[_clean(a) for a in d.get("author_display", [])],
                year=int(pub[:4]) if pub[:4].isdigit() else None,
                abstract=_clean(
                    abstract[0] if isinstance(abstract, list) else abstract or ""
                ),
                source_url=f"https://doi.org/{doi}",
                pdf_url=PLOS_PDF_TEMPLATE.format(doi=doi),
                license="CC BY 4.0",
                doi=doi,
                extra={"journal": d.get("journal")},
            )
        )
    return out


# ---------------------------------------------------------------------------
# eLife
# ---------------------------------------------------------------------------


def search_elife(query: str, limit: int = 25, **_: Any) -> list[Candidate]:
    url = (
        "https://api.elifesciences.org/search?"
        f"for={quote(query)}&per-page={min(limit, 100)}"
        "&type[]=research-article&sort=relevance"
    )
    items = _get(url).json().get("items", [])

    out: list[Candidate] = []
    for it in items:
        pdf = it.get("pdf")
        if not pdf:
            continue
        abstract_blocks = (it.get("abstract") or {}).get("content", [])
        abstract = " ".join(b.get("text", "") for b in abstract_blocks)
        out.append(
            Candidate(
                source="elife",
                external_id=str(it["id"]),
                title=_clean(it.get("title", "")),
                authors=[
                    _clean(a)
                    for a in (it.get("authorLine") or "").split(",")
                    if a.strip()
                ],
                year=int(str(it.get("published", ""))[:4] or 0) or None,
                abstract=_clean(abstract),
                source_url=f"https://elifesciences.org/articles/{it['id']}",
                pdf_url=pdf,
                license="CC BY 4.0",
                doi=it.get("doi"),
            )
        )
    return out


# ---------------------------------------------------------------------------
# PsyArXiv (OSF preprints)
# ---------------------------------------------------------------------------

OSF_PREPRINTS_URL = "https://api.osf.io/v2/preprints/"


def _osf_contributors(preprint_id: str) -> list[str]:
    url = f"{OSF_PREPRINTS_URL}{preprint_id}/bibliographic_contributors/?embed=users"
    try:
        data = _get(url).json().get("data", [])
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Could not resolve OSF contributors for {preprint_id}: {e}")
        return []
    names = []
    for c in data:
        user = (c.get("embeds", {}).get("users", {}) or {}).get("data", {})
        name = (user.get("attributes", {}) or {}).get("full_name")
        if name:
            names.append(name)
    return names


def search_psyarxiv(query: str, limit: int = 25, **_: Any) -> list[Candidate]:
    """Search PsyArXiv by title substring (OSF has no full-text search API)."""
    url = (
        f"{OSF_PREPRINTS_URL}?filter%5Bprovider%5D=psyarxiv"
        f"&filter%5Btitle%5D%5Bicontains%5D={quote(query)}"
        f"&page%5Bsize%5D={min(limit, 100)}&embed=license"
    )
    data = _get(url).json().get("data", [])

    out: list[Candidate] = []
    for p in data:
        attrs = p.get("attributes", {})
        if attrs.get("is_withdrawn"):
            continue
        preprint_id = p["id"]
        guid = preprint_id.split("_v")[0]
        published = attrs.get("date_published") or ""
        license_name = (
            ((p.get("embeds", {}).get("license", {}) or {}).get("data", {}) or {})
            .get("attributes", {})
            .get("name")
        )
        out.append(
            Candidate(
                source="psyarxiv",
                external_id=preprint_id,
                title=_clean(attrs.get("title", "")),
                authors=[],  # filled lazily via _osf_contributors for selected papers
                year=int(published[:4]) if published[:4].isdigit() else None,
                abstract=_clean(attrs.get("description", "")),
                source_url=f"https://osf.io/preprints/psyarxiv/{preprint_id}/",
                pdf_url=f"https://osf.io/download/{guid}/",
                license=(
                    normalize_license(license_name)
                    if license_name
                    else "see preprint page"
                ),
                doi=(attrs.get("doi") or f"10.31234/osf.io/{guid}"),
            )
        )
    return out


def hydrate_authors(candidate: Candidate) -> Candidate:
    """Fill in author names that the search response omitted."""
    if candidate.authors:
        return candidate
    if candidate.source == "psyarxiv":
        candidate.authors = _osf_contributors(candidate.external_id)
    return candidate


SEARCHERS = {
    "arxiv": search_arxiv,
    "plos": search_plos,
    "elife": search_elife,
    "psyarxiv": search_psyarxiv,
}
