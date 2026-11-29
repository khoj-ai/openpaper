"""Verify drafted CorpusQA questions against fresh PDF evidence.

This is the pass that decides what ships. It never trusts the draft's own
assertions: every gold answer is re-derived here from the paper text, and every
supporting quote is checked, character-for-character (modulo PDF extraction
noise), against the PDF it claims to come from. Anything that fails is repaired
where repair is well-defined, and dropped otherwise.

What each kind has to survive:

- set       every paper in the library is judged against the question as
            asked: core (the asker clearly expects it), borderline (reasonable
            people would disagree), or no. Core and borderline need a quote
            that occurs in the paper; a core verdict without one is demoted to
            borderline unless a focused re-quote finds one. Core papers are
            the gold set, borderline papers are acceptable either way.
            Absence probes must have neither.
- facts     every key fact must be confirmed, with a quote, by the paper it is
            attributed to, and every required paper must carry at least one.
            Needles must also sit past the abstract, not be answerable from
            titles and abstracts, and be unique in the library; multi-hop
            questions must need every paper they use and must not name them.
- rubric    every synthesis rubric point must be backed by a verifiable quote
            from a paper it names; questions left with fewer than five points
            are dropped.
- thread    a conversation: every set turn is adjudicated with the turns
            before it as context, every facts turn's facts are confirmed by
            quote (which may be split by a footnote or line break in the
            text), and a facts turn must point at exactly the papers its facts
            come from, given only the thread so far. Every turn that leans on
            earlier ones must fail to resolve without them: read alone, as
            the first message of a new chat, it must not pin down what it
            asks. A turn that restates its context, is ambiguous even with the
            thread, or uses a stock transition gets one rewrite with the same
            meaning. If it is still ambiguous the thread is dropped; if it
            still resolves alone it counts as a standalone turn. Most later
            turns must then still lean on earlier ones, and a thread of five
            or more turns needs one that reaches back three or more.
- visual    gold comes from the rendered page, not from text: a second read of
            the page, given only the question, must reach the same key facts,
            and the question must NOT be answerable from either text of the
            paper (the eval's own extraction or the server's), caption
            included. No question points at a figure by number. A recall
            question names no paper, and its description must not fit a
            different paper better; an interpretation question names its
            paper.

Hand review comes last, from the committed ``review.json``: a swap puts a
spare candidate in a rejected candidate's place before verification, so the
rest of the set keeps its ids; an edit rewords a verified question, moves a
paper between core and acceptable, or narrows a key fact, each with its
reason. Re-running verification therefore reproduces the shipped dataset.

    cd server
    uv run --group evals python -m evals.corpus_qa.verify_questions
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
from functools import lru_cache
from typing import Any, Callable, Optional

from pydantic import BaseModel, Field

sys.path.insert(
    0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)

from evals.corpus_qa import llm_util, pages, pdf_store
from evals.corpus_qa.generate_questions import VOICE
from evals.corpus_qa.grading import CALLBACK_DISTANCE, title_mentioned
from evals.corpus_qa.judge_prompts import (
    FACTS_SYSTEM,
    FactsVerdict,
    conversation_block,
    facts_prompt,
)
from evals.corpus_qa.paths import (
    CACHE_DIR,
    DATASET_PATH,
    DRAFTS_DIR,
    MANIFEST_PATH,
    REVIEW_PATH,
    draft_path,
)
from evals.corpus_qa.schema import (
    DEFAULT_TIER,
    EXPECTED_TYPE_COUNTS,
    PERSONA_PREFIX,
    Dataset,
    Manifest,
    Paper,
    Question,
)
from evals.text_match import SearchableText

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logging.getLogger("pypdf._reader").setLevel(logging.ERROR)
logger = logging.getLogger(__name__)

# Text budget when several papers share one prompt. Single-paper checks get the
# whole paper: a fact that lives past the cut is a fact the verifier would
# wrongly call unsupported.
VERIFY_CHARS = 90000
FULL_PAPER_CHARS = 400000
ADJUDICATE_CHARS = 150000
ABSTRACT_CHARS = 1200
MIN_RUBRIC_POINTS = 5
MAX_RUBRIC_POINTS = 8
# Needles per persona that must come from a table, figure, or methods section.
MIN_DEEP_SOURCE_NEEDLES = 2
ADJUDICATION_DIR = os.path.join(CACHE_DIR, "adjudication")


# ---------------------------------------------------------------------------
# Verification schemas + prompts
# ---------------------------------------------------------------------------


class PaperVerdict(BaseModel):
    question_id: str
    reasoning: str = Field(
        description="What the paper itself does, weighed against what the asker wants"
    )
    verdict: str = Field(description="One of: core, borderline, no")
    quote: str = Field(
        default="", description="Verbatim span for core/borderline; empty for no"
    )


class PaperVerdicts(BaseModel):
    verdicts: list[PaperVerdict]


class FactCheck(BaseModel):
    reasoning: str
    supported: bool
    quote: str = Field(default="")
    corrected_answer: str = Field(
        default="", description="The accurate answer if the drafted one is wrong"
    )


class AnswerableCheck(BaseModel):
    reasoning: str
    answerable: bool


class PaperPointer(BaseModel):
    reasoning: str
    paper_key: str = Field(description="Key of the one paper meant, or '' if unclear")


class VisualRead(BaseModel):
    reasoning: str = Field(description="Where on the page the answer is read from")
    readable: bool = Field(
        description="False if the page does not let you answer with confidence"
    )
    answer: str = ""


class StandaloneCheck(BaseModel):
    reasoning: str
    resolves: bool = Field(
        description="True if the message alone pins down the meaning given"
    )


class ReworkedTurn(BaseModel):
    reasoning: str
    question: str


class ThreadReference(BaseModel):
    reasoning: str
    paper_keys: list[str] = Field(
        description="Keys of the papers this turn asks about, or [] if unclear"
    )


class ScopedRewrite(BaseModel):
    question: str


ADJUDICATE_SYSTEM = """\
You decide, for ONE paper in a researcher's library, whether it belongs in the
answer to each of several questions the researcher asked about their library.
Each question comes with its intent: which papers the asker expects back.

For each question give a verdict:
- core: the asker would clearly expect this paper back. The paper's own work
  (what it does, studies, proposes, or reports) is about what is asked.
- borderline: reasonable researchers would disagree. The paper engages with it
  substantively but not centrally, or fits a loose reading of the question but
  not its intent.
- no: the asker would not expect it. This includes papers that only cite the
  topic, mention it in related work or the introduction, or use it trivially.

Reason before you decide. For core and borderline, copy a verbatim span (at
most 250 characters) from the paper text showing the relevant content, letter
for letter. Prefer the paper's own statement of what it does (abstract,
introduction, methods, results). Never quote the reference list. Return exactly
one verdict per question, reusing its question_id."""

FACT_SYSTEM = """\
You verify a claimed answer to a question against the paper it was drawn from.

- supported = true only if the paper states it. Supply the verbatim span that
  states it, copied exactly from the text given.
- If the paper states something close but different (a different number, a
  different unit, a different subgroup), set supported = false, put the
  accurate answer in corrected_answer, and quote the span that states it.
- Do not use outside knowledge."""

ANSWERABLE_SYSTEM = """\
You decide whether a question can be answered from the material provided —
nothing else.

- answerable = true only if the material contains everything the question asks
  for. If the question has several parts and the material answers only some of
  them, it is not answerable. Being about the same topic is not enough.
- Do not use outside knowledge, and do not guess."""

PARTIAL_SUPPORT_SYSTEM = """\
You check one claim against ONE paper.

- supported = true if this paper states the claim, or the part of it that is
  attributed to this paper.
- The quote must be COPIED, not written: select a span of the text you were
  given and reproduce it character for character. A quote that is not literally
  present in the text above is treated as a failed verification.
- supported = false if this paper does not establish the claim."""

RUBRIC_POINT_SYSTEM = """\
You verify one required content point of a grading rubric against one paper.

- supported = true only if this paper actually establishes the point.
- The quote must be COPIED, not written. Select a span of the text you were
  given and reproduce it character for character — same words, same order, same
  spelling, same numerals. Do not summarise, join two distant sentences, tidy
  the wording, or expand an abbreviation. A quote that is not literally present
  in the text above is treated as a failed verification.
- If this paper only partially supports the point, answer false."""

VISUAL_READ_SYSTEM = """\
You see one page of a research paper. Answer the question from what the page
shows: read the figure, plot, diagram or table it points at.

- Answer only from the page. Do not use outside knowledge.
- Give values the way the figure allows: a label exactly, a value read off an
  axis as an approximate number.
- If the page does not let you answer with confidence (the figure is not on
  it, or the detail is too small or ambiguous to read), set readable = false."""

POINTER_SYSTEM = """\
A researcher asks about a figure they remember from one of the papers in their
library. Given the library (key, title, opening), return the key of the paper
the question describes, or an empty key if it could be more than one or you
cannot tell."""

THREAD_REFERENCE_SYSTEM = """\
A researcher is partway through a conversation with an assistant about their
paper library. You get the library (key, title, opening) and the researcher's
turns so far; the assistant's answers are not shown. Return the keys of the
papers the LAST turn asks about. If the turn could mean different papers, or
you cannot tell which, return an empty list."""

STANDALONE_SYSTEM = """\
A researcher sends one message to an assistant over their paper library, as
the first message of a new chat: there is no earlier conversation. You get the
library (key, title) and what the researcher actually meant.

Decide whether the assistant could tell, from this message and the library
alone, exactly what to answer: the same papers and the same constraints.

- resolves = true if the message alone pins down that meaning, because it
  names or describes everything it needs.
- resolves = false if it leans on context it does not contain: "those", "the
  other one", "there", a constraint or comparison set up earlier, or a
  description that fits several papers when only earlier turns say which."""

REWORD_SYSTEM = f"""\
You fix one message in a researcher's chat with an assistant over their paper
library, keeping its meaning exactly. You get the researcher's earlier turns
(the assistant's answers vary, so they are not shown), what the message means,
and what is wrong with it.

- Lean on what the earlier turns established instead of restating it: no paper
  titles, author names, method, model or dataset names, or other terms that let
  the message be understood on its own.
- Stay unambiguous given the earlier turns: a reader who saw them must know
  which papers and constraints it means.
- No stock transitions ("going back to", "quick detour").

{VOICE}"""

SCOPED_REWRITE_SYSTEM = f"""\
A researcher has selected a few papers in their library and asks which of THESE
have some property. Rewrite the given library-wide question as that scoped
question ("Which of these ...?", "Do any of these ...?"), keeping its meaning
exactly: same property, no broader, no narrower.

{VOICE}"""


def _paper_text(key: str, limit: int = VERIFY_CHARS) -> str:
    return (pdf_store.cached_text(key) or "")[:limit]


@lru_cache(maxsize=256)
def _searchable(paper_key: str) -> SearchableText:
    return SearchableText(pdf_store.cached_text(paper_key) or "")


def quote_present(quote: str, paper_key: str) -> bool:
    """Deterministic check that a quote really occurs in the paper's PDF text."""
    return bool(quote) and _searchable(paper_key).contains(quote)


def numbers_in(text: str) -> set[str]:
    return set(re.findall(r"\d+(?:\.\d+)?", text.replace(",", "")))


def answer_matches_quote(answer: str, quote: str) -> bool:
    """Every number in a lookup answer must occur in the quote that backs it.

    Catches a drafted answer that restates a value read elsewhere (a nearby
    table cell, another condition) under a quote that says something else.
    """
    return numbers_in(answer) <= numbers_in(quote)


def names_any_paper(question: str, papers: list[Paper]) -> bool:
    tokens = " ".join(re.findall(r"[a-z0-9]+", question.lower()))
    return any(title_mentioned(p.title, tokens) for p in papers) or bool(
        re.search(r"\b(bio|psy|rag)-\d{3}\b", question)
    )


def check_fact(
    claim: str, paper_key: str, title: str, system: str = PARTIAL_SUPPORT_SYSTEM
) -> Optional[str]:
    """The verified quote supporting ``claim`` in one paper, or None."""
    verdict, _ = llm_util.structured(
        f"# Claim\n{claim}\n\n# Paper: {title}\n\n"
        f"{_paper_text(paper_key, FULL_PAPER_CHARS)}",
        FactCheck,
        system=system,
    )
    if verdict.supported and quote_present(verdict.quote, paper_key):
        return verdict.quote.strip()
    return None


# ---------------------------------------------------------------------------
# Set questions: per-paper adjudication
# ---------------------------------------------------------------------------


def adjudicate(
    label: str, asks: list[dict[str, Any]], papers: list[Paper]
) -> dict[str, dict[str, dict[str, str]]]:
    """Judge every paper against every set question. ``{ask_id: {paper_key: v}}``.

    One call per paper covers all of the persona's set questions: the model
    reads the paper once and answers each, which is both cheaper and more
    consistent than re-reading it per question. The full table is written to
    the cache for hand review.
    """

    if not asks:
        return {}

    def describe(ask: dict[str, Any]) -> str:
        earlier = ask.get("context_turns") or []
        lines = [f"- question_id: {ask['ask_id']}"]
        if earlier:
            lines.append(f"  earlier in the conversation: {' / '.join(earlier)}")
        lines += [f"  question: {ask['question']}", f"  intent: {ask['intent']}"]
        return "\n".join(lines)

    listed = "\n".join(describe(a) for a in asks)

    def judge(paper: Paper) -> dict[str, dict[str, str]]:
        parsed, _ = llm_util.structured(
            f"# Questions\n{listed}\n\n# Paper {paper.paper_key}: {paper.title}\n\n"
            f"{_paper_text(paper.paper_key, ADJUDICATE_CHARS)}",
            PaperVerdicts,
            system=ADJUDICATE_SYSTEM,
        )
        out = {}
        for v in parsed.verdicts:
            verdict = v.verdict.strip().lower()
            if verdict not in ("core", "borderline"):
                verdict = "no"
            quote = v.quote.strip() if quote_present(v.quote, paper.paper_key) else ""
            if verdict == "core" and not quote:
                # Long verdict lists drift from the text when quoting; one
                # focused call recovers most of them before falling back.
                quote = check_fact(v.reasoning, paper.paper_key, paper.title) or ""
                if not quote:
                    verdict = "borderline"
            out[v.question_id] = {
                "verdict": verdict,
                "reasoning": v.reasoning,
                "quote": quote,
            }
        return out

    per_paper = llm_util.map_concurrent(judge, papers)
    table: dict[str, dict[str, dict[str, str]]] = {a["ask_id"]: {} for a in asks}
    for paper, verdicts in zip(papers, per_paper):
        for ask_id in table:
            table[ask_id][paper.paper_key] = verdicts.get(
                ask_id,
                {"verdict": "no", "reasoning": "no verdict returned", "quote": ""},
            )

    os.makedirs(ADJUDICATION_DIR, exist_ok=True)
    with open(os.path.join(ADJUDICATION_DIR, f"{label}.json"), "w") as f:
        json.dump({"asks": asks, "verdicts": table}, f, indent=2, ensure_ascii=False)
    return table


def set_gold(
    draft: dict[str, Any], verdicts: dict[str, dict[str, str]], absence: bool
) -> dict[str, Any]:
    core = sorted(k for k, v in verdicts.items() if v["verdict"] == "core")
    borderline = sorted(k for k, v in verdicts.items() if v["verdict"] == "borderline")
    return {
        "intent": draft["intent"],
        "absence_probe": absence,
        "paper_keys": core,
        "acceptable_paper_keys": borderline,
        "evidence": [
            {
                "paper_key": k,
                "verdict": verdicts[k]["verdict"],
                "quote": verdicts[k]["quote"],
                "reasoning": verdicts[k]["reasoning"],
            }
            for k in core + borderline
        ],
    }


def verify_set(
    draft: dict[str, Any],
    persona: str,
    papers: list[Paper],
    verdicts: dict[str, dict[str, str]],
    qtype: str = "exhaustive",
) -> Optional[Question]:
    absence = bool(draft.get("absence"))
    gold = set_gold(draft, verdicts, absence)
    if absence:
        touched = gold["paper_keys"] + gold["acceptable_paper_keys"]
        if touched:
            logger.info(f"    absence candidate touches {touched}, rejecting")
            return None
    elif not gold["paper_keys"]:
        logger.warning("    no paper is a core match, dropping")
        return None

    return Question(
        question_id="",
        persona=persona,
        type=qtype,
        question=draft["question"],
        context_turns=list(draft.get("context_turns", [])),
        gold=gold,
        verification={
            "method": "every library paper judged against the question as asked",
            "papers_judged": len(papers),
            "core": len(gold["paper_keys"]),
            "borderline": len(gold["acceptable_paper_keys"]),
        },
    )


def scoped_set_candidates(
    exhaustive: list[Question], papers: list[Paper]
) -> list[dict[str, Any]]:
    """ "Which of these ..." over two gold papers and one that is not.

    Only built from questions with gold papers left outside the selection, so a
    system that ignores the @-mention scope returns them and loses precision.
    """
    out = []
    for q in exhaustive:
        core = q.gold["paper_keys"]
        excluded = set(core) | set(q.gold["acceptable_paper_keys"])
        others = [p.paper_key for p in papers if p.paper_key not in excluded]
        if len(core) < 3 or not others:
            continue
        rewrite, _ = llm_util.structured(
            f"# Library-wide question\n{q.question}\n\n# Intent\n{q.gold['intent']}",
            ScopedRewrite,
            system=SCOPED_REWRITE_SYSTEM,
        )
        out.append(
            {
                "pattern": "set",
                "question": rewrite.question,
                "mentioned_paper_keys": [core[0], others[len(others) // 2], core[-1]],
                "source_question": q,
            }
        )
    return out


def verify_scoped_set(draft: dict[str, Any], persona: str) -> Optional[Question]:
    source: Question = draft["source_question"]
    mentioned = draft["mentioned_paper_keys"]
    in_scope = set(mentioned)
    return Question(
        question_id="",
        persona=persona,
        type="scoped",
        question=draft["question"],
        mentioned_paper_keys=mentioned,
        gold={
            "answer_kind": "set",
            "intent": source.gold["intent"],
            "absence_probe": False,
            "paper_keys": [k for k in source.gold["paper_keys"] if k in in_scope],
            "acceptable_paper_keys": [
                k for k in source.gold["acceptable_paper_keys"] if k in in_scope
            ],
            "evidence": [
                e for e in source.gold["evidence"] if e["paper_key"] in in_scope
            ],
        },
        verification={
            "method": "library-wide gold restricted to the selection",
            "gold_papers_outside_the_selection": len(
                set(source.gold["paper_keys"]) - in_scope
            ),
        },
    )


# ---------------------------------------------------------------------------
# Facts questions
# ---------------------------------------------------------------------------

_STOP = set(
    "the and for with that this from what which were was did how many much does "
    "their study paper papers using used have has are any all".split()
)


def _salient_terms(text: str) -> set[str]:
    return {
        t for t in re.findall(r"[a-z0-9][a-z0-9\-]{3,}", text.lower()) if t not in _STOP
    }


def verify_lookup(
    draft: dict[str, Any],
    papers: list[Paper],
    *,
    require_deep: bool,
    require_unique: bool,
) -> Optional[dict[str, Any]]:
    """Checks shared by every single-paper fact: needle and scoped."""
    source_key = draft["paper_key"]

    if not quote_present(draft["quote"], source_key):
        logger.warning(f"    drafted quote is not in {source_key}, dropping")
        return None
    front_matter = SearchableText(_paper_text(source_key, ABSTRACT_CHARS))
    if require_deep and front_matter.contains(draft["quote"]):
        logger.warning("    quote is in the paper's own front matter, dropping")
        return None

    fact, _ = llm_util.structured(
        f"# Question\n{draft['question']}\n\n# Claimed answer\n{draft['answer']}\n\n"
        f"# Paper text\n{_paper_text(source_key, FULL_PAPER_CHARS)}",
        FactCheck,
        system=FACT_SYSTEM,
    )
    answer, quote = draft["answer"], draft["quote"]
    if not fact.supported:
        if not fact.corrected_answer or not quote_present(fact.quote, source_key):
            logger.warning(f"    answer not supported by {source_key}, dropping")
            return None
        logger.info("    answer corrected during verification")
        answer, quote = fact.corrected_answer, fact.quote.strip()
    if not answer_matches_quote(answer, quote):
        logger.warning(f"    answer {answer!r} states numbers its quote does not")
        return None

    checked: list[str] = []
    if require_unique:
        surface = "\n\n".join(
            f"## {p.paper_key}: {p.title}\n{_paper_text(p.paper_key, ABSTRACT_CHARS)}"
            for p in papers
        )
        shallow, _ = llm_util.structured(
            f"# Question\n{draft['question']}\n\n"
            f"# Material (titles and opening pages only)\n{surface}",
            AnswerableCheck,
            system=ANSWERABLE_SYSTEM,
        )
        if shallow.answerable:
            logger.warning("    answerable from titles/abstracts alone, dropping")
            return None

        # Only papers sharing several salient terms are worth an LLM check.
        terms = _salient_terms(draft["question"] + " " + answer)
        threshold = max(3, len(terms) // 3)
        others = [
            p
            for p in papers
            if p.paper_key != source_key
            and sum(
                1
                for t in terms
                if t in (pdf_store.cached_text(p.paper_key) or "").lower()
            )
            >= threshold
        ]
        checked = [p.paper_key for p in others]

        def answerable_from(paper: Paper) -> bool:
            verdict, _ = llm_util.structured(
                f"# Question\n{draft['question']}\n\n# Material\n## {paper.title}\n"
                f"{_paper_text(paper.paper_key, FULL_PAPER_CHARS)}",
                AnswerableCheck,
                system=ANSWERABLE_SYSTEM,
            )
            return verdict.answerable

        if any(llm_util.map_concurrent(answerable_from, others)):
            logger.warning("    also answerable from another paper, dropping")
            return None

    return {
        "answer": answer,
        "key_facts": [{"id": "f1", "fact": answer}],
        "paper_key": source_key,
        "quote": quote,
        "location": draft.get("location", ""),
        "uniqueness_checked_against": checked,
    }


def is_deep_source(draft: dict[str, Any]) -> bool:
    """Does this needle come from a table, figure, or the methods section?"""
    location = str(draft.get("location", "")).lower()
    return bool(draft.get("from_table_or_figure")) or any(
        marker in location for marker in ("table", "figure", " fig", "method")
    )


def verify_needle(
    draft: dict[str, Any], persona: str, papers: list[Paper]
) -> Optional[Question]:
    if not draft.get("names_paper") and names_any_paper(draft["question"], papers):
        logger.warning("    unnamed needle names a paper, dropping")
        return None
    gold = verify_lookup(draft, papers, require_deep=True, require_unique=True)
    if gold is None:
        return None
    checked = gold.pop("uniqueness_checked_against")
    gold.update(
        {
            "names_paper": bool(draft.get("names_paper")),
            "from_table_or_figure": bool(draft.get("from_table_or_figure")),
            "deep_source": is_deep_source(draft),
        }
    )
    return Question(
        question_id="",
        persona=persona,
        type="needle",
        question=draft["question"],
        gold=gold,
        verification={
            "quote_verified_in_pdf": True,
            "answer_reverified": True,
            "not_answerable_from_abstracts": True,
            "uniqueness_checked_against": checked,
        },
    )


def verify_scoped_single(
    draft: dict[str, Any], persona: str, papers: list[Paper]
) -> Optional[Question]:
    gold = verify_lookup(draft, papers, require_deep=False, require_unique=False)
    if gold is None:
        return None
    gold.pop("uniqueness_checked_against")
    gold["answer_kind"] = "facts"
    return Question(
        question_id="",
        persona=persona,
        type="scoped",
        question=draft["question"],
        mentioned_paper_keys=list(draft["mentioned_paper_keys"]),
        gold=gold,
        verification={"quote_verified_in_pdf": True, "answer_reverified": True},
    )


def verify_key_facts(
    draft: dict[str, Any], by_key: dict[str, Paper]
) -> Optional[tuple[list[dict[str, Any]], list[dict[str, Any]]]]:
    """Confirm each key fact in its own paper. Returns (facts, evidence)."""
    required = [k for k in draft["required_paper_keys"] if k in by_key]

    def confirm(fact: dict[str, Any]) -> Optional[str]:
        key = fact["paper_key"]
        return (
            check_fact(fact["fact"], key, by_key[key].title) if key in by_key else None
        )

    quotes = llm_util.map_concurrent(confirm, draft["key_facts"])
    facts: list[dict[str, Any]] = []
    evidence: list[dict[str, Any]] = []
    for fact, quote in zip(draft["key_facts"], quotes):
        if quote is None:
            logger.info(f"    unconfirmed in {fact['paper_key']}: {fact['fact'][:80]}")
            continue
        facts.append(
            {
                "id": f"f{len(facts) + 1}",
                "fact": fact["fact"],
                "paper_key": fact["paper_key"],
            }
        )
        evidence.append({"paper_key": fact["paper_key"], "quote": quote})
    carried = {f["paper_key"] for f in facts}
    if len(facts) < 2 or not set(required) <= carried:
        logger.warning(
            f"    {len(facts)} key facts confirmed, covering {sorted(carried)} "
            f"of {required}; dropping"
        )
        return None
    return facts, evidence


def verify_multi_hop(
    draft: dict[str, Any], persona: str, papers: list[Paper]
) -> Optional[Question]:
    by_key = {p.paper_key: p for p in papers}
    if names_any_paper(draft["question"], papers):
        logger.warning("    names a paper the system should have to find, dropping")
        return None
    required = [k for k in draft["required_paper_keys"] if k in by_key]

    def needed(key: str) -> bool:
        rest = [k for k in required if k != key]
        material = "\n\n".join(
            f"## {by_key[k].title}\n{_paper_text(k, VERIFY_CHARS // max(1, len(rest)))}"
            for k in rest
        )
        verdict, _ = llm_util.structured(
            f"# Question\n{draft['question']}\n\n# Material\n{material}",
            AnswerableCheck,
            system=ANSWERABLE_SYSTEM,
        )
        return not verdict.answerable

    if len(required) < 2 or not all(llm_util.map_concurrent(needed, required)):
        logger.warning("    answerable without one of its papers, dropping")
        return None
    confirmed = verify_key_facts(draft, by_key)
    if confirmed is None:
        return None
    facts, evidence = confirmed
    return Question(
        question_id="",
        persona=persona,
        type="multi_hop",
        question=draft["question"],
        gold={
            "answer": draft["answer"],
            "key_facts": facts,
            "required_paper_keys": required,
            "evidence": evidence,
        },
        verification={
            "minimality_checked": True,
            "names_no_paper": True,
            "key_facts_confirmed": len(facts),
        },
    )


def verify_scoped_compare(
    draft: dict[str, Any], persona: str, papers: list[Paper]
) -> Optional[Question]:
    confirmed = verify_key_facts(draft, {p.paper_key: p for p in papers})
    if confirmed is None:
        return None
    facts, evidence = confirmed
    return Question(
        question_id="",
        persona=persona,
        type="scoped",
        question=draft["question"],
        mentioned_paper_keys=list(draft["mentioned_paper_keys"]),
        gold={
            "answer_kind": "facts",
            "answer": draft["answer"],
            "key_facts": facts,
            "required_paper_keys": list(draft["mentioned_paper_keys"]),
            "evidence": evidence,
        },
        verification={"key_facts_confirmed": len(facts)},
    )


def verify_synthesis(
    draft: dict[str, Any], persona: str, papers: list[Paper]
) -> Optional[Question]:
    by_key = {p.paper_key: p for p in papers}

    def support(point: dict[str, Any]) -> Optional[dict[str, Any]]:
        candidates = [k for k in point["supporting_paper_keys"] if k in by_key]
        for key in candidates[:4]:
            quote = check_fact(
                point["point"], key, by_key[key].title, RUBRIC_POINT_SYSTEM
            )
            if quote:
                return {
                    "point": point["point"],
                    "supporting_paper_keys": candidates,
                    "evidence": {"paper_key": key, "quote": quote},
                }
        return None

    kept = [
        p
        for p in llm_util.map_concurrent(support, draft["rubric"][:MAX_RUBRIC_POINTS])
        if p
    ]
    if len(kept) < MIN_RUBRIC_POINTS:
        logger.warning(f"    only {len(kept)} rubric points verified, dropping")
        return None
    for index, point in enumerate(kept, start=1):
        point["id"] = f"p{index}"
    return Question(
        question_id="",
        persona=persona,
        type="synthesis",
        question=draft["question"],
        gold={
            "rubric": kept,
            "expected_paper_keys": sorted(
                {k for p in kept for k in p["supporting_paper_keys"]}
            ),
        },
        verification={
            "rubric_points_drafted": len(draft["rubric"]),
            "rubric_points_verified": len(kept),
        },
    )


# ---------------------------------------------------------------------------
# Hand review
# ---------------------------------------------------------------------------


def load_review(path: str = REVIEW_PATH) -> dict[str, list[dict[str, Any]]]:
    if not os.path.exists(path):
        return {"swaps": [], "edits": []}
    with open(path) as f:
        return json.load(f)


def apply_swaps(
    persona: str, pools: dict[str, Any], swaps: list[dict[str, Any]]
) -> dict[str, str]:
    """Put each swap's spare in its rejected candidate's place.

    Returns the swapped-in questions mapped to the reason for the swap.
    """
    reasons = {}
    for swap in swaps:
        if swap["persona"] != persona:
            continue
        pool = pools[swap["pool"]]
        texts = [c["question"] for c in pool]
        if swap["reject"] not in texts or swap["use"] not in texts:
            logger.warning(
                f"  stale review swap in {swap['pool']}: {swap['reject'][:70]}"
            )
            continue
        replacement = pool.pop(texts.index(swap["use"]))
        pool[[c["question"] for c in pool].index(swap["reject"])] = replacement
        reasons[swap["use"]] = swap["reason"]
    return reasons


def _note(question: Question, text: str) -> None:
    question.notes = f"{question.notes} {text}" if question.notes else text


def apply_edit(question: Question, edit: dict[str, Any]) -> None:
    gold = question.gold
    for promotion in edit.get("promote", []):
        key, quote = promotion["paper_key"], promotion["quote"]
        if not quote_present(quote, key):
            raise ValueError(f"{question.question_id}: review quote not in {key}")
        gold["acceptable_paper_keys"] = [
            k for k in gold["acceptable_paper_keys"] if k != key
        ]
        gold["paper_keys"] = sorted(set(gold["paper_keys"]) | {key})
        for item in gold["evidence"]:
            if item["paper_key"] == key:
                item.update(verdict="core", quote=quote)
    for key in edit.get("acceptable", []):
        gold["paper_keys"] = [k for k in gold["paper_keys"] if k != key]
        gold["acceptable_paper_keys"] = sorted(
            set(gold["acceptable_paper_keys"]) | {key}
        )
        evidence = [e for e in gold["evidence"] if e["paper_key"] == key]
        if evidence:
            evidence[0]["verdict"] = "borderline"
        else:
            gold["evidence"].append(
                {
                    "paper_key": key,
                    "verdict": "borderline",
                    "quote": "",
                    "reasoning": edit["reason"],
                }
            )
    for suffix, text in edit.get("key_facts", {}).items():
        fact = next(f for f in gold["key_facts"] if f["id"].endswith(f"-{suffix}"))
        fact["fact"] = text
    # The answer is the same gold in prose, so a correction has to reach both
    # or the dataset ships a sentence its own key facts contradict.
    if edit.get("key_facts") and "answer" in gold and "answer" not in edit:
        raise ValueError(
            f"{question.question_id}: review edits a key fact but not the answer"
        )
    if "answer" in edit:
        gold["answer"] = edit["answer"]
    if "reword" in edit:
        question.question = edit["reword"]
    _note(question, f"Edited in review: {edit['reason']}")


PAPER_KEY = re.compile(r"\b(?:bio|psy|rag)-\d{3}\b")


def _key_facts(gold: dict[str, Any]) -> list[dict[str, Any]]:
    """Key facts of a question, or of every turn of a conversation."""
    turns = gold.get("turns", [gold])
    return [fact for turn in turns for fact in turn.get("key_facts", [])]


def name_papers(question: Question, papers: list[Paper]) -> None:
    """Replace paper keys in rubric points and key facts with short titles.

    Judges read these against answers that never show a paper key.
    """
    titles = {p.paper_key: p.title.split() for p in papers}

    def short(match: re.Match[str]) -> str:
        words = titles.get(match.group(0))
        if not words:
            return match.group(0)
        return "“" + " ".join(words[:6]) + ("…”" if len(words) > 6 else "”")

    for item in question.gold.get("rubric", []):
        item["point"] = PAPER_KEY.sub(short, item["point"])
    for item in _key_facts(question.gold):
        item["fact"] = PAPER_KEY.sub(short, item["fact"])


# ---------------------------------------------------------------------------
# Assembly
# ---------------------------------------------------------------------------


FIGURE_NUMBER = re.compile(
    r"\b(?:fig(?:ure)?s?\.?|tables?|panels?)\s*S?\d", re.IGNORECASE
)


def names_paper(question: str, paper: Paper) -> bool:
    """Does the question name this paper, by title words or first author?"""
    surname = (paper.authors or [""])[0].split()[-1:] or [""]
    return names_any_paper(question, [paper]) or bool(
        surname[0] and re.search(rf"\b{re.escape(surname[0])}\b", question)
    )


def verify_visual_pattern(
    draft: dict[str, Any], paper: Paper, papers: list[Paper]
) -> bool:
    """A recall question finds its figure from memory; an interpretation
    question names its paper. Neither points at a figure by number."""
    question = draft["question"]
    if FIGURE_NUMBER.search(question):
        logger.warning("    points at a figure by number, dropping")
        return False
    if draft["pattern"] == "interpretation":
        if not names_paper(question, paper):
            logger.warning("    interpretation question does not name its paper")
            return False
        return True
    if any(names_paper(question, p) for p in papers):
        logger.warning("    recall question names a paper, dropping")
        return False
    roster = "\n".join(
        f"- {p.paper_key}: {p.title}\n    {_paper_text(p.paper_key, 400).strip()}"
        for p in papers
    )
    pointer, _ = llm_util.structured(
        f"# Library\n{roster}\n\n# Question\n{question}",
        PaperPointer,
        system=POINTER_SYSTEM,
    )
    if pointer.paper_key not in ("", paper.paper_key):
        logger.warning(f"    description fits {pointer.paper_key} better, dropping")
        return False
    return True


def verify_visual(
    draft: dict[str, Any], persona: str, papers: list[Paper]
) -> Optional[Question]:
    key, page = draft["paper_key"], draft["page"]
    paper = next(p for p in papers if p.paper_key == key)
    if not verify_visual_pattern(draft, paper, papers):
        return None
    facts = [
        {"id": f"f{i}", "fact": fact, "paper_key": key}
        for i, fact in enumerate(draft["key_facts"][:3], start=1)
    ]
    if not facts:
        logger.warning("    no key facts drafted, dropping")
        return None

    read, _ = llm_util.structured(
        f"# Paper: {paper.title}\n\n# Question\n{draft['question']}",
        VisualRead,
        system=VISUAL_READ_SYSTEM,
        images=[pages.render(key, page)],
    )
    if not read.readable:
        logger.warning(f"    second read cannot answer from page {page}, dropping")
        return None
    agreement, _ = llm_util.structured(
        facts_prompt(conversation_block([], draft["question"]), facts, read.answer),
        FactsVerdict,
        system=FACTS_SYSTEM,
        model=llm_util.JUDGE_MODEL,
    )
    agreed = {v.fact_id for v in agreement.facts if v.conveyed}
    if agreed != {f["id"] for f in facts}:
        logger.warning(f"    second read disagrees: {read.answer[:100]}")
        return None

    texts = [
        f"## {label}\n{text[:FULL_PAPER_CHARS]}"
        for label, text in (
            ("Extracted text", pdf_store.cached_text(key)),
            ("Text the library ingested", pdf_store.ingested_text(key)),
        )
        if text
    ]
    in_text, _ = llm_util.structured(
        f"# Question\n{draft['question']}\n\n# Material: {paper.title}\n\n"
        + "\n\n".join(texts),
        AnswerableCheck,
        system=ANSWERABLE_SYSTEM,
    )
    if in_text.answerable:
        logger.warning("    answerable from the paper's text, dropping")
        return None

    return Question(
        question_id="",
        persona=persona,
        type="visual",
        question=draft["question"],
        gold={
            "answer": draft["answer"],
            "key_facts": facts,
            "paper_key": key,
            "page": page,
            "figure_label": draft["figure_label"],
            "visual_kind": draft["visual_kind"],
            "what_to_read": draft["what_to_read"],
            "pattern": draft["pattern"],
        },
        verification={
            "independent_read": read.answer,
            "answerable_from_text": False,
            "texts_checked": len(texts),
            "render_dpi": pages.RENDER_DPI,
        },
    )


MIN_THREAD_TURNS = 3
# A thread of this many turns or more must have a callback.
CALLBACK_THREAD_TURNS = 5

STOCK_TRANSITION = re.compile(
    r"quick detour|going back to|switching gears|on another note|circling back",
    re.IGNORECASE,
)


def callback_distance(index: int, refers_to: list[int]) -> int:
    """How many turns back the furthest turn this one leans on is (1-based)."""
    earlier = [r for r in refers_to if 1 <= r < index]
    return index - min(earlier) if earlier else 0


def thread_shape_problem(turns: list[dict[str, Any]]) -> str:
    """Why a thread is too shallow to test chat history, or '' if it is not."""
    if len(turns) < MIN_THREAD_TURNS:
        return f"fewer than {MIN_THREAD_TURNS} turns"
    reach = max(
        (callback_distance(i, t["refers_to"]) for i, t in enumerate(turns, 1)),
        default=0,
    )
    # Long threads must test carrying context across turns, so some turn has
    # to be a callback.
    if len(turns) >= CALLBACK_THREAD_TURNS and reach < CALLBACK_DISTANCE:
        return f"no turn reaches back {CALLBACK_DISTANCE} turns"
    dependent = sum(1 for t in turns[1:] if t["refers_to"])
    if dependent * 2 < len(turns) - 1:
        return "fewer than half its later turns lean on earlier ones"
    return ""


def thread_asks(pool: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every set turn of every drafted thread, as adjudication asks."""
    asks = []
    for draft in sorted(pool, key=lambda d: d["position"]):
        c, turns = draft["position"], draft["turns"]
        for t, turn in enumerate(turns, start=1):
            if turn["kind"] == "set":
                asks.append(
                    {
                        "ask_id": f"c{c}t{t}",
                        "question": turn["question"],
                        "intent": turn["intent"],
                        "context_turns": [x["question"] for x in turns[: t - 1]],
                    }
                )
    return asks


def confirm_thread_facts(
    turn: dict[str, Any], index: int, papers: list[Paper]
) -> Optional[dict[str, Any]]:
    """Gold for one facts turn from its confirmed facts, or None if none hold."""
    by_key = {p.paper_key: p for p in papers}
    facts, evidence = [], []
    for fact in turn["key_facts"]:
        key = fact["paper_key"]
        if key not in by_key:
            continue
        # A thread cannot swap in another candidate for one turn the way a
        # needle pool can, so its quotes may also match across a break.
        found = _searchable(key).contains_across_breaks(fact["quote"])
        quote = fact["quote"] if found else None
        quote = quote or check_fact(fact["fact"], key, by_key[key].title)
        if quote and answer_matches_quote(fact["fact"], quote):
            facts.append(
                {
                    "id": f"t{index}f{len(facts) + 1}",
                    "fact": fact["fact"],
                    "paper_key": key,
                }
            )
            evidence.append({"paper_key": key, "quote": quote})
    if not facts:
        logger.warning(f"    turn {index}: no key fact confirmed")
        return None

    required = sorted({f["paper_key"] for f in facts})
    return {
        "answer_kind": "facts",
        "key_facts": facts,
        "required_paper_keys": required,
        "evidence": evidence,
    }


def points_at(
    turns: list[dict[str, Any]], index: int, papers: list[Paper]
) -> list[str]:
    """The papers a turn asks about, judged from the user's turns so far."""
    roster = "\n".join(
        f"- {p.paper_key}: {p.title}\n    {_paper_text(p.paper_key, 400).strip()}"
        for p in papers
    )
    asked = "\n".join(f"{i}. {t['question']}" for i, t in enumerate(turns[:index], 1))
    ref, _ = llm_util.structured(
        f"# Library\n{roster}\n\n# The researcher's turns\n{asked}",
        ThreadReference,
        system=THREAD_REFERENCE_SYSTEM,
    )
    return sorted(set(ref.paper_keys))


def intended_meaning(gold: dict[str, Any], papers: list[Paper]) -> str:
    if gold["answer_kind"] == "set":
        return f"Papers wanted: {gold['intent']}"
    by_key = {p.paper_key: p for p in papers}
    sources = "; ".join(by_key[k].title for k in gold["required_paper_keys"])
    facts = "; ".join(f["fact"] for f in gold["key_facts"])
    return f"Answer from: {sources}\nFacts wanted: {facts}"


def needs_history(
    turn: dict[str, Any], gold: dict[str, Any], papers: list[Paper]
) -> bool:
    """Does a turn that leans on earlier ones fail to resolve without them?"""
    if names_any_paper(turn["question"], papers):
        return False
    roster = "\n".join(f"- {p.paper_key}: {p.title}" for p in papers)
    check, _ = llm_util.structured(
        f"# Library\n{roster}\n\n# Message\n{turn['question']}\n\n"
        f"# What the researcher meant\n{intended_meaning(gold, papers)}",
        StandaloneCheck,
        system=STANDALONE_SYSTEM,
    )
    return not check.resolves


RESTATES = (
    "It restates what the earlier turns established, so it can be understood "
    "without them."
)


def turn_problem(
    turns: list[dict[str, Any]],
    index: int,
    gold: dict[str, Any],
    papers: list[Paper],
    dependent: bool,
) -> str:
    """Why a turn does not hold in its thread, or '' if it does."""
    turn = turns[index - 1]
    if STOCK_TRANSITION.search(turn["question"]):
        return "It uses a stock transition."
    if gold["answer_kind"] == "facts":
        meant = points_at(turns, index, papers)
        if meant != gold["required_paper_keys"]:
            return (
                "Even with the earlier turns it is not clear which paper it means "
                f"(a reader took it as {meant or 'none in particular'})."
            )
    if dependent and not needs_history(turn, gold, papers):
        return RESTATES
    return ""


def reword_turn(
    turns: list[dict[str, Any]],
    index: int,
    gold: dict[str, Any],
    problem: str,
    papers: list[Paper],
) -> str:
    asked = "\n".join(f"{i}. {t['question']}" for i, t in enumerate(turns[:index], 1))
    reworded, _ = llm_util.structured(
        f"# The researcher's turns so far (the last is the one to fix)\n{asked}\n\n"
        f"# What the last turn means\n{intended_meaning(gold, papers)}\n\n"
        f"# Problem\n{problem}",
        ReworkedTurn,
        system=REWORD_SYSTEM,
    )
    return reworded.question.strip()


def turn_rewords(
    draft: dict[str, Any], edits: list[dict[str, Any]]
) -> dict[int, dict[str, Any]]:
    """Review rewrites of this thread's turns, by turn number."""
    return {
        edit["turn"]: edit
        for edit in edits
        if "turn" in edit and edit["question"] == draft["turns"][0]["question"]
    }


def verify_conversation(
    draft: dict[str, Any],
    persona: str,
    papers: list[Paper],
    verdicts: dict[str, dict[str, dict[str, str]]],
    position: int,
    edits: Optional[list[dict[str, Any]]] = None,
) -> Optional[Question]:
    # A copy: rewording a turn must not change the draft it came from.
    turns = [dict(t) for t in draft["turns"]]
    if thread_shape_problem(turns):
        logger.warning(f"    {thread_shape_problem(turns)}")
        return None
    # Applied before the checks below, so a hand-written turn has to hold up
    # the same way a drafted one does.
    by_hand = turn_rewords(draft, edits or [])
    for index, edit in by_hand.items():
        turns[index - 1]["question"] = edit["reword"]

    gold_turns, reworded, notes = [], [], []
    for index, turn in enumerate(turns, start=1):
        dependent = index > 1 and bool(turn["refers_to"])
        if turn["kind"] == "set":
            gold = set_gold(turn, verdicts[f"c{position}t{index}"], absence=False)
            if not gold["paper_keys"]:
                logger.warning(f"    turn {index}: no paper is a core match")
                return None
            gold["answer_kind"] = "set"
        else:
            gold = confirm_thread_facts(turn, index, papers)
            if gold is None:
                return None
        problem = turn_problem(turns, index, gold, papers, dependent)
        if problem and index in by_hand:
            # A review rewrite is a decision, not a draft: it is not rewritten
            # again, so a thread it breaks fails loudly.
            logger.warning(f"    turn {index} fails as reworded in review: {problem}")
            return None
        if index in by_hand:
            notes.append(f"Turn {index} reworded in review: {by_hand[index]['reason']}")
        if problem:
            # One rewrite with the same meaning, which must then hold too: a
            # single bad turn should not sink a long thread.
            drafted = turn["question"]
            turn["question"] = reword_turn(turns, index, gold, problem, papers)
            retry = turn_problem(turns, index, gold, papers, dependent)
            if retry == RESTATES:
                # Still clear on its own, so it does not count as leaning on
                # history; the thread must hold up without it.
                if problem == RESTATES:
                    turn["question"] = drafted
                turn["refers_to"] = []
            elif retry:
                logger.warning(f"    turn {index} still fails after rewording: {retry}")
                return None
            if turn["question"] != drafted:
                reworded.append(index)
        gold_turns.append(
            {
                "question": turn["question"],
                "refers_to": turn["refers_to"],
                "callback_distance": callback_distance(index, turn["refers_to"]),
                **gold,
            }
        )

    if thread_shape_problem(turns):
        logger.warning(
            f"    once standalone turns are marked: {thread_shape_problem(turns)}"
        )
        return None
    question = Question(
        question_id="",
        persona=persona,
        type="conversation",
        question=turns[0]["question"],
        gold={"answer_kind": "conversation", "turns": gold_turns},
        verification={
            "turns": len(gold_turns),
            "turns_that_need_history": sum(1 for t in turns[1:] if t["refers_to"]),
            "turns_reworded": reworded,
            "longest_callback": max(t["callback_distance"] for t in gold_turns),
            "set_turns_adjudicated": sum(1 for t in turns if t["kind"] == "set"),
            "turns_reworded_in_review": sorted(by_hand),
        },
    )
    for note in notes:
        _note(question, note)
    return question


QUESTION_ID_ABBREV = {
    "exhaustive": "exh",
    "synthesis": "syn",
    "needle": "ndl",
    "multi_hop": "mhp",
    "scoped": "scp",
    "visual": "vis",
    "conversation": "cnv",
}


def fill(
    pool: list[dict[str, Any]],
    verifier: Callable[[dict[str, Any]], Optional[Question]],
    target: int,
    label: str,
) -> list[Question]:
    """Verify candidates in order until ``target`` survive."""
    kept: list[Question] = []
    for candidate in pool:
        if len(kept) >= target:
            break
        logger.info(
            f"  [{label} {len(kept) + 1}/{target}] {candidate['question'][:90]}"
        )
        try:
            question = verifier(candidate)
        except llm_util.LlmCallFailed as e:
            logger.warning(f"    verification call failed ({e}), skipping candidate")
            continue
        if question is not None:
            candidate["verified"] = True
            kept.append(question)
    if len(kept) < target:
        logger.warning(f"  {label}: only {len(kept)}/{target} survived of {len(pool)}")
    return kept


def verify_persona(
    persona: str,
    pools: dict[str, Any],
    papers: list[Paper],
    review: Optional[dict[str, list[dict[str, Any]]]] = None,
) -> list[Question]:
    logger.info(f"[{persona}] verifying against {len(papers)} papers")
    review = review or {"swaps": [], "edits": []}
    # Threads are numbered and adjudicated as drafted, before any swap
    # reorders or drops one, so the batch, and with it every thread's gold,
    # does not depend on review.
    drafted_threads = list(pools.get("conversation", []))
    for position, draft in enumerate(drafted_threads, start=1):
        draft["position"] = position
    swapped_in = apply_swaps(persona, pools, review["swaps"])

    absence_pool = [{**a, "absence": True} for a in pools["absence"]]
    set_drafts = pools["exhaustive"] + absence_pool
    for index, draft in enumerate(set_drafts, start=1):
        draft["ask_id"] = f"q{index}"
    table = adjudicate(persona, set_drafts, papers)

    def set_verifier(qtype: str) -> Callable[[dict[str, Any]], Optional[Question]]:
        return lambda d: verify_set(d, persona, papers, table[d["ask_id"]], qtype)

    absence = fill(absence_pool, set_verifier("exhaustive"), 1, "absence")
    exhaustive = fill(
        pools["exhaustive"],
        set_verifier("exhaustive"),
        EXPECTED_TYPE_COUNTS["exhaustive"] - len(absence),
        "exhaustive",
    )

    def needle(d: dict[str, Any]) -> Optional[Question]:
        return verify_needle(d, persona, papers)

    deep = [d for d in pools["needle"] if is_deep_source(d)]
    needles = fill(deep, needle, MIN_DEEP_SOURCE_NEEDLES, "needle/deep")
    needles += fill(
        # Deep candidates that failed fail again from cache, at no cost.
        [d for d in pools["needle"] if not d.get("verified")],
        needle,
        EXPECTED_TYPE_COUNTS["needle"] - len(needles),
        "needle",
    )

    synthesis = fill(
        pools["synthesis"],
        lambda d: verify_synthesis(d, persona, papers),
        EXPECTED_TYPE_COUNTS["synthesis"],
        "synthesis",
    )
    multi_hop = fill(
        pools["multi_hop"],
        lambda d: verify_multi_hop(d, persona, papers),
        EXPECTED_TYPE_COUNTS["multi_hop"],
        "multi_hop",
    )

    # A lookup already asked as a needle is not asked again in another form.
    looked_up = {q.gold["paper_key"] for q in needles}
    scoped_pools: list[tuple[str, list[dict[str, Any]], Callable[..., Any]]] = [
        (
            "set",
            scoped_set_candidates(exhaustive, papers),
            lambda d: verify_scoped_set(d, persona),
        ),
        (
            "compare",
            [d for d in pools["scoped"] if d["pattern"] == "compare"],
            lambda d: verify_scoped_compare(d, persona, papers),
        ),
        (
            "single",
            [
                d
                for d in pools["scoped"]
                if d["pattern"] == "single" and d["paper_key"] not in looked_up
            ],
            lambda d: verify_scoped_single(d, persona, papers),
        ),
    ]
    scoped = [
        q
        for pattern, pool, verifier in scoped_pools
        for q in fill(pool, verifier, 1, f"scoped/{pattern}")
    ]

    def visual_pool(pattern: str) -> list[dict[str, Any]]:
        return [d for d in pools.get("visual", []) if d["pattern"] == pattern]

    def visual_verifier(d: dict[str, Any]) -> Optional[Question]:
        return verify_visual(d, persona, papers)

    # Half recall, as far as the pool allows; interpretation fills the rest.
    visual = fill(
        visual_pool("recall"),
        visual_verifier,
        EXPECTED_TYPE_COUNTS["visual"] // 2,
        "visual/recall",
    )
    visual += fill(
        visual_pool("interpretation"),
        visual_verifier,
        EXPECTED_TYPE_COUNTS["visual"] - len(visual),
        "visual/interpretation",
    )

    thread_pool = pools.get("conversation", [])
    thread_edits = [
        e for e in review["edits"] if e["persona"] == persona and "turn" in e
    ]
    # Its own adjudication batch: adding thread turns to the one above would
    # change every prompt there and re-decide the gold of every set question.
    thread_table = adjudicate(
        f"{persona}-threads", thread_asks(drafted_threads), papers
    )
    # One thread per drafted length, so the slice keeps its mix of short and
    # long threads.
    conversation = [
        q
        for length in sorted({d["length"] for d in thread_pool})
        for q in fill(
            [d for d in thread_pool if d["length"] == length],
            lambda d: verify_conversation(
                d, persona, papers, thread_table, d["position"], thread_edits
            ),
            1,
            f"conversation/{length} turns",
        )
    ]

    questions = (
        exhaustive
        + absence
        + synthesis
        + needles
        + multi_hop
        + scoped
        + visual
        + conversation
    )
    prefix = PERSONA_PREFIX[persona]
    counters: dict[str, int] = {}
    for question in questions:
        abbrev = QUESTION_ID_ABBREV[question.type]
        counters[abbrev] = counters.get(abbrev, 0) + 1
        question.question_id = f"{prefix}-{abbrev}-{counters[abbrev]}"
        for item in question.gold.get("rubric", []) + _key_facts(question.gold):
            item["id"] = f"{question.question_id}-{item['id']}"
        name_papers(question, papers)
        reason = swapped_in.get(question.question)
        if reason:
            _note(question, f"Swapped in for a candidate rejected in review. {reason}")

    edits = [e for e in review["edits"] if e["persona"] == persona and "turn" not in e]
    by_text = {q.question: q for q in questions}
    for edit in edits:
        if edit["question"] not in by_text:
            logger.warning(f"  stale review edit: {edit['question'][:70]}")
            continue
        apply_edit(by_text[edit["question"]], edit)
    return questions


def main() -> None:
    parser = argparse.ArgumentParser(description="Verify drafted CorpusQA questions")
    parser.add_argument("--manifest", default=MANIFEST_PATH)
    parser.add_argument("--review", default=REVIEW_PATH)
    parser.add_argument("--out", default=DATASET_PATH)
    parser.add_argument("--persona", action="append")
    parser.add_argument("--tier", type=int, default=DEFAULT_TIER)
    parser.add_argument("--version", default="1.0")
    args = parser.parse_args()

    manifest = Manifest.load(args.manifest)
    review = load_review(args.review)
    personas = args.persona or sorted(
        name[: -len(".json")]
        for name in os.listdir(DRAFTS_DIR)
        if name.endswith(".json")
    )
    kept: list[Question] = []
    if os.path.exists(args.out):
        kept = [
            q for q in Dataset.load(args.out).questions if q.persona not in personas
        ]

    for persona in personas:
        with open(draft_path(persona)) as f:
            pools = json.load(f)["pools"]
        questions = verify_persona(
            persona, pools, manifest.active(args.tier, persona), review
        )
        for question in questions:
            question.min_tier = args.tier
        kept += questions

    dataset = Dataset(
        version=args.version,
        questions=sorted(kept, key=lambda q: (q.persona, q.type, q.question_id)),
    )
    dataset.save(args.out)

    logger.info(f"Wrote {args.out}: {len(dataset.questions)} questions")
    for persona in sorted({q.persona for q in dataset.questions}):
        counts: dict[str, int] = {}
        for q in dataset.questions:
            if q.persona == persona:
                counts[q.type] = counts.get(q.type, 0) + 1
        short = {
            t: n - counts.get(t, 0)
            for t, n in EXPECTED_TYPE_COUNTS.items()
            if counts.get(t, 0) < n
        }
        logger.info(f"  {persona}: {counts}" + (f"  SHORT: {short}" if short else ""))


if __name__ == "__main__":
    main()
