"""Draft the CorpusQA question set from the curated libraries.

Drafting only. Nothing written here is trusted: every gold answer produced by
this pass is re-derived from fresh PDF evidence by
:mod:`evals.corpus_qa.verify_questions`, which drops or repairs whatever does
not hold up. The split is deliberate — a single pass that both invents a
question and asserts its own answer has no independent check on itself.

    cd server
    uv run python -m evals.corpus_qa.generate_questions --persona biology

Output: ``drafts/<persona>.json``, committed, consumed by the verifier. When
verification leaves a type short, ``--top-up`` drafts another round of
candidates for that pool and appends them, so the candidates that already
survived keep their place.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import random
import sys
from typing import Any, Callable, Optional

from pydantic import BaseModel, Field

sys.path.insert(
    0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)

from evals.corpus_qa import llm_util, pages, pdf_store
from evals.corpus_qa.corpus_plan import CORPUS_PLAN
from evals.corpus_qa.paths import MANIFEST_PATH, draft_path
from evals.corpus_qa.schema import DEFAULT_TIER, Manifest, Paper

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logging.getLogger("pypdf._reader").setLevel(logging.ERROR)
logger = logging.getLogger(__name__)

# Full text handed to the drafter for a single paper. Generous: needle questions
# must come from deep inside the paper (tables, methods), not the abstract.
DRAFT_PAPER_CHARS = 120000
DIGEST_ABSTRACT_CHARS = 900


# ---------------------------------------------------------------------------
# Response schemas
# ---------------------------------------------------------------------------


class SetQuestionDraft(BaseModel):
    question: str = Field(description="How this researcher would ask their own library")
    intent: str = Field(
        description="One sentence: which papers the person asking expects back"
    )


class SetQuestionDrafts(BaseModel):
    narrow: SetQuestionDraft
    absence: SetQuestionDraft


class EvidenceItem(BaseModel):
    paper_key: str
    quote: str = Field(description="Verbatim span, copied exactly from the text")
    location: str = ""


class NeedleDraft(BaseModel):
    question: str
    answer: str = Field(description="The specific fact, stated plainly")
    quote: str = Field(description="Verbatim span from the paper containing the fact")
    location: str = Field(
        description="Where in the paper, e.g. 'Table 2' or 'Methods, participants'"
    )
    from_table_or_figure: bool


class KeyFact(BaseModel):
    fact: str = Field(description="One atomic, checkable claim the answer must make")
    paper_key: str = Field(description="The paper that states it")


class FactsDraft(BaseModel):
    feasible: bool = Field(
        description="False if these papers support no question of the kind asked"
    )
    question: str = ""
    answer: str = ""
    key_facts: list[KeyFact] = Field(default_factory=list)
    evidence: list[EvidenceItem] = Field(default_factory=list)


class RubricPoint(BaseModel):
    point: str = Field(description="One required content point, as a claim")
    supporting_paper_keys: list[str]


class SynthesisDraft(BaseModel):
    question: str
    rubric: list[RubricPoint]
    expected_paper_keys: list[str]


class VisualDraft(BaseModel):
    feasible: bool = Field(
        description="False if nothing on the page can be asked that needs the figure"
    )
    figure_label: str = Field(
        default="", description="The figure or table, as captioned, e.g. 'Fig 3B'"
    )
    visual_kind: str = Field(
        default="",
        description="plot, chart, diagram, micrograph, heatmap, or image table",
    )
    what_to_read: str = Field(
        default="",
        description="What only the figure shows that the answer needs, and why "
        "the caption and body text do not state it",
    )
    question: str = ""
    answer: str = ""
    key_facts: list[str] = Field(
        default_factory=list,
        description="1 to 3 atomic claims the answer must make, about the "
        "content rather than the figure's appearance; a value read off an axis "
        "states its tolerance",
    )


class TurnFact(BaseModel):
    fact: str = Field(description="One atomic claim this turn's answer must make")
    paper_key: str = Field(description="The paper that states it")
    quote: str = Field(description="Verbatim span from that paper stating it")


class TurnDraft(BaseModel):
    question: str
    kind: str = Field(description="set (which papers) or facts (what they say)")
    intent: str = Field(
        default="",
        description="For a set turn: which papers the asker expects back",
    )
    refers_to: list[int] = Field(
        default_factory=list,
        description="Numbers of the earlier turns this turn only makes sense after",
    )
    key_facts: list[TurnFact] = Field(default_factory=list)


class ConversationDraft(BaseModel):
    feasible: bool
    turns: list[TurnDraft] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------

VOICE = """\
Write as this researcher would actually type into the chat box of their own
reference library: short (usually one sentence, under about 25 words), plain,
field-normal jargon. Never enumerate every sub-case of a definition ("X, Y, or
Z as a tool or object of study") — people do not talk like that. No
meta-language about "the corpus" or "the benchmark". Refer to the library in
the first person where it reads naturally ("my papers", "anything I have on
..."). Do not use internal paper keys like "bio-012"."""

SET_QUESTION_RULES = """\
Give an `intent` for every question: one sentence saying which papers the
person asking would expect back, written so someone reading a single paper can
tell whether it belongs. Each paper is later judged against the question and
this intent, so the intent must match what the question asks — no broader, no
narrower."""

CLUSTER_QUESTION_SYSTEM = f"""\
You write the question a researcher types to pull up the papers they have on
one of their subtopics. You are given the subtopic and the library's titles.

Ask the way people do: "what do I have on CRISPR screens?", "pull up my
single-cell papers". The question should cover the subtopic as the researcher
thinks of it, which is usually looser than any formal definition.

{SET_QUESTION_RULES}

{VOICE}"""

SET_QUESTION_SYSTEM = f"""\
You design "which of my papers ..." questions for a benchmark over a
researcher's own paper library. You get the library (titles and openings).
Produce two questions:

1. `narrow` — its answer is a SMALL subset of the library: two to four papers.
   Key it on a property that cuts across papers — an organism, a dataset or
   benchmark, a model family, a population, a measure, a method — that only a
   few of them have and that a reader can confirm from the paper's body. Do
   not key it on one paper's headline contribution: that is a title lookup,
   not a search. Do not restate a whole subtopic.

2. `absence` — plausible for this researcher, but NO paper in the library is
   about it. Make it a near miss: a combination of topics the library has
   separately but no paper combines, or a technique adjacent to ones the
   library uses. It must not be absurd or off-field; the point is to test
   whether the system admits the library has nothing, not whether it can spot
   nonsense.

{SET_QUESTION_RULES}

{VOICE}"""

NEEDLE_SYSTEM = f"""\
You design lookup questions for a benchmark over a researcher's paper library:
a specific fact whose answer lives in exactly one paper.

You are given ONE paper's full text. Produce a question whose answer:
- is a concrete, checkable specific: a number, a parameter, a sample size, a
  model name, a reagent, a duration, a threshold;
- appears in the body of the paper, NOT in the title or abstract. If the
  abstract answers it, the question is worthless.
- is stated in a verbatim span you quote back exactly as it appears in the text
  provided, character for character. Do not fix typos, expand abbreviations, or
  reflow the span. The `answer` must state the same value as the quote.

Refer to the authors as "they": the researcher did not write the paper.
Prefer facts a researcher would actually need to look up again — a dose, a
sample size, a hyperparameter, a key result — over trivia like catalogue
numbers. Prefer tables, figures, and methods when the paper has them, and say so
honestly in `from_table_or_figure`.

{VOICE}"""

NEEDLE_NAMED = """\
The researcher remembers which paper this is. Refer to it the way people do:
by first author and year ("Kweon et al. 2018") or a short form of its title
("the Dr.seq2 paper"), never by its full title."""

NEEDLE_UNNAMED = """\
The researcher does not remember which paper this was. The question must NOT
name the paper, its title, or its authors; it may say what kind of study it was
("in my sleep deprivation work"), but loosely enough that the system has to
search."""

MULTI_HOP_SYSTEM = f"""\
You design multi-hop questions for a benchmark over a researcher's paper
library: a question whose answer needs specific content from TWO OR THREE
distinct papers.

You are given the full text of candidate papers. Produce one question that:
- asks about a real connection: the same quantity on the same benchmark or
  population, a contradiction between findings on the same question, or a
  chain where one paper's result bears on the other's;
- cannot be answered from any single one of the papers;
- is phrased about the connection, not about each paper. The researcher may
  name the topic ("my RAG papers", "my sleep deprivation studies"), but must
  not identify each paper by its title, method name, or a paraphrase of its
  abstract: the system has to work out which papers hold the answer.
  Good: "Which of my sleep deprivation studies found the larger drop in
  working-memory capacity, and under what protocol?" Bad: "How does X differ
  between the study on input-neighbor overlap and the study on step-wise
  distillation?" — that hands the system both papers.
- is ONE question. Never staple two unrelated lookups together with "and".

Not every set of papers supports this. If these papers share no real
integration point, set feasible = false and leave the other fields empty — a
fabricated connection is caught downstream and wastes the slot either way.

Otherwise give the gold `answer`, 2 to 4 `key_facts` (atomic claims, each
attributed to the one paper that states it, plus at most one integrating claim
attributed to the paper it most depends on), and one verbatim quote per paper
in `evidence`, copied exactly from the text provided.

{VOICE}"""

SYNTHESIS_SYSTEM = f"""\
You design synthesis questions for a benchmark over a researcher's paper
library: the broad "what does my library say about X" ask that should produce
an organised, cited, long-form answer.

You are given the papers of one subtopic (titles, openings, key excerpts) inside
a larger library. Produce:

- one question about that subtopic, of the kind a researcher asks when writing
  a related-work section or preparing a talk. Phrase it the way that person
  would, not as a template: do not open with "What are the methodological
  disagreements" or "What does my library say about".
- a rubric of 5 to 8 required content points. Each point is a specific,
  checkable claim the answer must make: a named approach, a reported direction
  of effect, a disagreement between papers, a shared limitation. "Discusses the
  topic" is not a point. Attribute every point to the paper(s) that state it,
  so someone reading one of those papers can confirm it.
- `expected_paper_keys`: the papers any adequate answer must draw on.

Points must be supported by the excerpts given, not by background knowledge.

{VOICE}"""

SCOPED_COMPARE_SYSTEM = f"""\
You write a question a researcher asks about two specific papers they have
selected in their library (the chat is scoped to exactly these papers). You get
both papers' full text.

Ask one natural question comparing them on something they genuinely share —
evaluation data, sample, a design choice, a headline result on a common
measure — referring to them as "these two" or "these papers". If they share
nothing comparable, set feasible = false.

Otherwise give the gold `answer`, 2 to 4 `key_facts` (atomic claims, each
attributed to the paper that states it), and one verbatim quote per paper in
`evidence`, copied exactly from the text provided.

{VOICE}"""

SCOPED_SINGLE_SYSTEM = f"""\
You write a question a researcher asks about one paper they have selected in
their library (the chat is scoped to it). You get its full text.

Ask for one concrete specific — a number, a parameter, a sample size, a design
choice, a key result — that the researcher would plausibly want while reading
or citing it, referring to it as "this paper" or "they". Quote the span that
states it, character for character, and give its location. The `answer` must
state the same value as the quote.

{VOICE}"""


VISUAL_SYSTEM = f"""\
You design questions about what a figure or table SHOWS, for a benchmark over
a researcher's paper library. You get one rendered PDF page, the paper's
extracted text, and the figures captioned on that page.

Researchers ask about figures in two ways, and you are told which to write:

- recall: they remember a figure but not where it is, and ask from memory.
- interpretation: they name the paper and ask what a figure shows.

Either way, ask what someone who saw the figure would want to know: how
conditions or groups compare, which way a trend runs, where curves peak, cross
or diverge, what a diagram's process does at a given step, how a pattern in a
heatmap or gel differs between samples. Never a figure, panel or table number:
someone who has the figure number open is looking at it and would not ask. Never
a single bar's height or a single cell for its own sake.

Rules:
- The answer must need the figure. At least one key fact must be something the
  caption and the paper's text do not state (a magnitude, an ordering, where a
  curve turns, a step only the diagram shows); say which in `what_to_read`. If
  the text gives the whole answer, pick something else or set feasible = false.
- The answer must be unambiguous to a careful reader at this resolution. No fine
  colour distinctions or overlapping points. A value read off an axis states a
  tolerance in its key fact ("about 4, between 3.5 and 4.5").
- One question. Key facts are 1 to 3 atomic claims that together answer it,
  stated as what the paper shows, never as how the figure looks (colours, line
  positions, panels, "the figure shows"). An answer that gets it right in its
  own words must convey every fact.
- If the page has nothing that meets these rules, set feasible = false.

{VOICE}"""

VISUAL_RECALL = """\
recall: do not name the paper, its authors or the figure number. Describe the
figure loosely, the way memory keeps it: the topic and roughly what it plotted
or drew ("that schematic of how the replication projects run", "a plot in one
of my sleep papers comparing alertness and working memory"). The description
must pick out this one figure among everything in the library."""

VISUAL_INTERPRETATION = """\
interpretation: name the paper the way people do, by first author and year or a
short form of its title, but not the figure number, and ask how to read what a
figure shows: a comparison, a trend, a divergence, a process step."""

CONVERSATION_SYSTEM = f"""\
You write one realistic thread a researcher has with an assistant over their
own paper library, of exactly the length asked. You get the whole library
(titles and openings) and the full text of a few papers on one subtopic.

Each turn is one of two kinds:

- set: "which of my papers ..." — give `intent`: the papers the asker expects
  back, stated in full with every constraint the thread has built up, so a
  grader reading one paper can tell if it belongs. The intent is for graders;
  the user's message stays short.
- facts: a specific answer from one or two papers — give 1 to 3 `key_facts`,
  each attributed to the paper that states it with a verbatim quote copied
  character for character from the text provided. Every number in a fact must
  appear in its quote.

Write how people actually talk once a chat is going:

- They lean on what the chat has established instead of repeating it: "which of
  those used mice?", "how big was the effect there?", "does the other one
  agree?", "and in the older study?".
- Constraints accumulate: a later turn narrows what earlier turns built up
  without restating it.
- They compare or pull together papers the chat already covered, by the role
  the chat gave them ("the two imputation methods", "the mouse one") or not at
  all ("so which of them would you trust?").
- They wander to a neighbouring question and come back later, without
  announcing it. Never use stock transitions such as "quick detour", "going
  back to", "switching gears" or "on another note".

Rules:
- A turn that depends on earlier ones must not restate what it depends on: no
  paper titles, author names, method, model or dataset names, organisms or
  other distinctive terms that earlier turns or answers established. Read on
  its own, with the library but without the chat, it must not be clear what
  it asks.
- List in `refers_to` every earlier turn a turn needs. Most turns after the
  first depend on earlier ones. In a thread of five or more turns, at least one
  turn depends on one three or more turns before it.
- Point at papers by what the chat established about them, never by the
  assistant's own wording, order or numbering ("the second one you listed"):
  the assistant's answers vary, and a turn must mean the same whatever it
  said. A pointed-at paper must be unambiguous among the papers the thread
  has covered.
- Facts come only from the full texts provided; set turns may range over the
  whole library.
- If the papers cannot support a thread like this, set feasible = false.

{VOICE}"""

# ---------------------------------------------------------------------------
# Drafting
# ---------------------------------------------------------------------------

# Verification is strict and drops questions, so each type is drafted as an
# ordered candidate pool and the verifier keeps the first ones that survive.
POOL_SIZES = {
    "narrow": 4,
    "needle": 10,
    "multi_hop": 16,
    "synthesis": 8,
    "scoped_compare": 4,
    "scoped_single": 4,
    "visual": 12,
}

# Thread lengths, from a quick question and two turns after it to a long
# working session, each drafted twice so verification has a spare. Long
# threads are where early turns are most at risk of falling out of what the
# system sends its model.
CONVERSATION_LENGTHS = (3, 5, 8, 12)
CONVERSATION_DRAFTS_PER_LENGTH = 2
CONVERSATION_PAPER_CHARS = 25000
CONVERSATION_PAPERS = 5


def _text(paper: Paper, limit: int = DRAFT_PAPER_CHARS) -> str:
    return (pdf_store.cached_text(paper.paper_key) or "")[:limit]


def _cite_name(paper: Paper) -> str:
    first = (paper.authors or ["Unknown"])[0].split()[-1]
    return f"{first} et al. {paper.year or ''}".strip()


def library_digest(papers: list[Paper]) -> str:
    return "\n".join(
        f"- {p.paper_key}: {p.title} ({_cite_name(p)})\n"
        f"    opening: {_text(p, DIGEST_ABSTRACT_CHARS).strip()}"
        for p in papers
    )


def _persona_header(manifest: Manifest, persona: str) -> str:
    meta = manifest.personas.get(persona, {})
    clusters = "\n".join(
        f"  - {key}: {c['label']}" for key, c in meta.get("clusters", {}).items()
    )
    return (
        f"# Researcher\n{meta.get('display_name', persona)}. "
        f"{meta.get('description', '')}\n\n"
        f"# Subtopics in this library\n{clusters}\n"
    )


def _cluster_papers(persona: str, papers: list[Paper]) -> dict[str, list[Paper]]:
    return {
        key: [p for p in papers if key in p.clusters]
        for key in CORPUS_PLAN[persona]["clusters"]
    }


def draft_set_questions(
    manifest: Manifest, persona: str, papers: list[Paper]
) -> dict[str, Any]:
    """Subtopic questions, narrower ones, and a pool of absence probes."""
    header = _persona_header(manifest, persona)
    titles = "\n".join(f"- {p.title}" for p in papers)
    clusters = CORPUS_PLAN[persona]["clusters"]

    def cluster_question(key: str) -> dict[str, Any]:
        prompt = (
            f"{header}\n# Subtopic\n{clusters[key]['label']}: "
            f"{clusters[key]['criterion']}\n\n# Library titles\n{titles}"
        )
        drafted, _ = llm_util.structured(
            prompt, SetQuestionDraft, system=CLUSTER_QUESTION_SYSTEM
        )
        return {**drafted.model_dump(), "seed_cluster": key}

    candidates = llm_util.map_concurrent(cluster_question, list(clusters))

    digest = library_digest(papers)
    absence: list[dict[str, Any]] = []
    # Sequential: each draft is told what was already asked.
    for _ in range(POOL_SIZES["narrow"]):
        asked = "\n".join(f"- {c['question']}" for c in candidates + absence)
        prompt = (
            f"{header}\n# Library\n{digest}\n\n"
            f"# Questions already written — ask about something else\n{asked}"
        )
        drafted, _ = llm_util.structured(
            prompt, SetQuestionDrafts, system=SET_QUESTION_SYSTEM
        )
        candidates.append({**drafted.narrow.model_dump(), "seed_cluster": None})
        absence.append(drafted.absence.model_dump())

    return {"exhaustive": candidates, "absence": absence}


def _needle_papers(papers: list[Paper], rng: random.Random) -> list[Paper]:
    """Spread needles across the library so depth isn't only tested in clusters."""
    cluster_papers = [p for p in papers if p.role == "cluster"]
    distractors = [p for p in papers if p.role == "distractor"]
    picks = rng.sample(cluster_papers, min(6, len(cluster_papers)))
    picks += rng.sample(distractors, min(4, len(distractors)))
    remaining = [p for p in papers if p not in picks]
    rng.shuffle(remaining)
    return (picks + remaining)[: POOL_SIZES["needle"]]


def draft_needles(
    manifest: Manifest, persona: str, papers: list[Paper], rng: random.Random
) -> list[dict[str, Any]]:
    header = _persona_header(manifest, persona)

    def one(item: tuple[int, Paper]) -> dict[str, Any]:
        index, paper = item
        # Alternate: half the lookups name the paper, as people do when they
        # remember where they read something, and half make the system find it.
        names_paper = index % 2 == 0
        prompt = (
            f"{header}\n# How to refer to the paper\n"
            f"{NEEDLE_NAMED if names_paper else NEEDLE_UNNAMED}\n\n"
            f"# Paper {paper.paper_key}: {paper.title} ({_cite_name(paper)})\n\n"
            f"{_text(paper)}"
        )
        draft, _ = llm_util.structured(prompt, NeedleDraft, system=NEEDLE_SYSTEM)
        return {
            **draft.model_dump(),
            "type": "needle",
            "paper_key": paper.paper_key,
            "names_paper": names_paper,
        }

    return llm_util.map_concurrent(one, list(enumerate(_needle_papers(papers, rng))))


def _multi_hop_combos(
    persona: str, papers: list[Paper], rng: random.Random
) -> list[list[Paper]]:
    """Mostly within-subtopic pairs, which share matched quantities to compare."""
    by_cluster = _cluster_papers(persona, papers)
    clusters = list(by_cluster)
    combos: list[list[Paper]] = []
    for _ in range(4):
        for key in clusters:
            if len(by_cluster[key]) >= 2:
                combos.append(rng.sample(by_cluster[key], 2))
    for key in clusters:
        if len(by_cluster[key]) >= 3:
            combos.append(rng.sample(by_cluster[key], 3))
    for a in range(len(clusters)):
        for b in range(a + 1, len(clusters)):
            if by_cluster[clusters[a]] and by_cluster[clusters[b]]:
                combos.append(
                    [
                        rng.choice(by_cluster[clusters[a]]),
                        rng.choice(by_cluster[clusters[b]]),
                    ]
                )
    unique: list[list[Paper]] = []
    seen: set[frozenset[str]] = set()
    for combo in combos:
        key = frozenset(p.paper_key for p in combo)
        if len(key) == len(combo) and key not in seen:
            seen.add(key)
            unique.append(combo)
    return unique[: POOL_SIZES["multi_hop"]]


def _facts_draft(
    header: str, system: str, combo: list[Paper], kind: str, **extra: Any
) -> dict[str, Any] | None:
    blocks = [
        f"# Paper {p.paper_key}: {p.title} ({_cite_name(p)})\n\n"
        f"{_text(p, DRAFT_PAPER_CHARS // len(combo))}"
        for p in combo
    ]
    draft, _ = llm_util.structured(
        header + "\n" + "\n\n".join(blocks), FactsDraft, system=system
    )
    if not draft.feasible or not draft.question:
        logger.info(f"  {kind}: nothing to ask across {[p.paper_key for p in combo]}")
        return None
    in_combo = {p.paper_key for p in combo}
    return {
        "type": kind,
        "question": draft.question,
        "answer": draft.answer,
        "key_facts": [
            f.model_dump() for f in draft.key_facts if f.paper_key in in_combo
        ],
        "required_paper_keys": sorted(in_combo),
        "evidence": [e.model_dump() for e in draft.evidence if e.paper_key in in_combo],
        **extra,
    }


def draft_multi_hop(
    manifest: Manifest, persona: str, papers: list[Paper], rng: random.Random
) -> list[dict[str, Any]]:
    header = _persona_header(manifest, persona)
    drafts = llm_util.map_concurrent(
        lambda combo: _facts_draft(header, MULTI_HOP_SYSTEM, combo, "multi_hop"),
        _multi_hop_combos(persona, papers, rng),
    )
    return [d for d in drafts if d]


SYNTHESIS_ANGLES = (
    "Ask about the overall state of this subtopic across the library.",
    "Ask where the papers disagree, in the researcher's own words.",
    "Ask about evaluation practice: what is measured, on what, and how comparably.",
    "Ask about the limitations and open problems the papers themselves admit.",
)


def draft_synthesis(
    manifest: Manifest, persona: str, papers: list[Paper]
) -> list[dict[str, Any]]:
    by_cluster = _cluster_papers(persona, papers)
    clusters = sorted(by_cluster, key=lambda k: -len(by_cluster[k]))
    plan = [
        (clusters[i % len(clusters)], (i // len(clusters)) % len(SYNTHESIS_ANGLES))
        for i in range(POOL_SIZES["synthesis"])
    ]
    known = {p.paper_key for p in papers}
    header = _persona_header(manifest, persona)

    def one(item: tuple[str, int]) -> dict[str, Any] | None:
        cluster_key, angle = item
        pool = by_cluster[cluster_key]
        if not pool:
            return None
        blocks = [f"## {p.paper_key}: {p.title}\n{_text(p, 9000)}" for p in pool]
        prompt = (
            f"{header}\n# Subtopic\n{cluster_key}\n\n# Angle\n{SYNTHESIS_ANGLES[angle]}"
            "\n\n# Subtopic papers\n" + "\n\n".join(blocks)
        )
        draft, _ = llm_util.structured(prompt, SynthesisDraft, system=SYNTHESIS_SYSTEM)
        return {
            "type": "synthesis",
            "question": draft.question,
            "seed_cluster": cluster_key,
            "rubric": [
                {
                    "point": point.point,
                    "supporting_paper_keys": [
                        k for k in point.supporting_paper_keys if k in known
                    ],
                }
                for point in draft.rubric
            ],
            "expected_paper_keys": [k for k in draft.expected_paper_keys if k in known],
        }

    return [d for d in llm_util.map_concurrent(one, plan) if d]


def draft_scoped(
    manifest: Manifest, persona: str, papers: list[Paper], rng: random.Random
) -> list[dict[str, Any]]:
    """Questions about @-mentioned papers. Set-kind scoped questions are built
    from verified exhaustive gold by the verifier, not drafted here."""
    header = _persona_header(manifest, persona)
    by_cluster = _cluster_papers(persona, papers)
    pairs = [
        rng.sample(pool, 2)
        for _ in range(2)
        for pool in by_cluster.values()
        if len(pool) >= 2
    ][: POOL_SIZES["scoped_compare"]]
    singles = rng.sample(papers, POOL_SIZES["scoped_single"])

    def compare(pair: list[Paper]) -> dict[str, Any] | None:
        d = _facts_draft(
            header,
            SCOPED_COMPARE_SYSTEM,
            pair,
            "scoped",
            pattern="compare",
            answer_kind="facts",
        )
        if d:
            d["mentioned_paper_keys"] = [p.paper_key for p in pair]
        return d

    def single(paper: Paper) -> dict[str, Any]:
        prompt = f"{header}\n# Selected paper {paper.paper_key}: {paper.title}\n\n{_text(paper)}"
        d, _ = llm_util.structured(prompt, NeedleDraft, system=SCOPED_SINGLE_SYSTEM)
        return {
            **d.model_dump(),
            "type": "scoped",
            "pattern": "single",
            "answer_kind": "facts",
            "paper_key": paper.paper_key,
            "mentioned_paper_keys": [paper.paper_key],
        }

    compares = llm_util.map_concurrent(compare, pairs)
    return [d for d in compares if d] + llm_util.map_concurrent(single, singles)


def _visual_targets(
    papers: list[Paper],
    rng: random.Random,
    drafted: frozenset[tuple[str, int]] = frozenset(),
) -> list[tuple[Paper, pages.FigurePage]]:
    """One figure page each from as many papers as the pool holds.

    Spread across papers so the slice measures many figures, not one paper's:
    papers not yet drafted come first, then further pages of drafted ones. The
    title page is skipped: its figure is usually a logo or a graphical
    abstract the text restates.
    """
    order = list(papers)
    rng.shuffle(order)
    used = {key for key, _ in drafted}
    order.sort(key=lambda p: p.paper_key in used)
    targets = []
    for paper in order:
        found = [
            f
            for f in pages.figure_pages(paper.paper_key)
            if f.page > 1 and (paper.paper_key, f.page) not in drafted
        ]
        if found:
            targets.append((paper, rng.choice(found)))
        if len(targets) == POOL_SIZES["visual"]:
            break
    return targets


def draft_visual(
    manifest: Manifest,
    persona: str,
    papers: list[Paper],
    rng: random.Random,
    drafted: frozenset[tuple[str, int]] = frozenset(),
) -> list[dict[str, Any]]:
    header = _persona_header(manifest, persona)

    def one(item: tuple[int, tuple[Paper, pages.FigurePage]]) -> dict[str, Any]:
        index, (paper, figure) = item
        # Alternate: half recall a figure from memory, half interpret one in
        # a paper the researcher names.
        pattern = "recall" if index % 2 == 0 else "interpretation"
        prompt = (
            f"{header}\n# Pattern\n"
            f"{VISUAL_RECALL if pattern == 'recall' else VISUAL_INTERPRETATION}\n\n"
            f"# Paper {paper.paper_key}: {paper.title} ({_cite_name(paper)})\n"
            f"# The image is page {figure.page}, which captions "
            f"{', '.join(figure.labels)}\n\n"
            f"# Text of that page\n{pages.page_text(paper.paper_key, figure.page)}\n\n"
            f"# The paper's full text\n{_text(paper)}"
        )
        draft, _ = llm_util.structured(
            prompt,
            VisualDraft,
            system=VISUAL_SYSTEM,
            images=[pages.render(paper.paper_key, figure.page)],
        )
        return {
            **draft.model_dump(),
            "type": "visual",
            "paper_key": paper.paper_key,
            "page": figure.page,
            "pattern": pattern,
        }

    targets = _visual_targets(papers, rng, drafted)
    drafts = llm_util.map_concurrent(one, list(enumerate(targets)))
    return [d for d in drafts if d["feasible"] and d["question"]]


def draft_conversations(
    manifest: Manifest, persona: str, papers: list[Paper], rng: random.Random
) -> list[dict[str, Any]]:
    """Threads at each length, rotating through the persona's subtopics."""
    header = _persona_header(manifest, persona)
    digest = library_digest(papers)
    by_cluster = {k: v for k, v in _cluster_papers(persona, papers).items() if v}
    clusters = sorted(by_cluster)
    # Planned up front, in order, so the papers each thread draws on do not
    # depend on which drafting call finishes first.
    lengths = [
        length
        for length in CONVERSATION_LENGTHS
        for _ in range(CONVERSATION_DRAFTS_PER_LENGTH)
    ]
    plan = []
    for index, length in enumerate(lengths):
        cluster = clusters[index % len(clusters)]
        pool = by_cluster[cluster]
        plan.append(
            (length, cluster, rng.sample(pool, min(CONVERSATION_PAPERS, len(pool))))
        )

    def one(item: tuple[int, str, list[Paper]]) -> Optional[dict[str, Any]]:
        length, cluster, focus = item
        blocks = [
            f"## {p.paper_key}: {p.title} ({_cite_name(p)})\n"
            f"{_text(p, CONVERSATION_PAPER_CHARS)}"
            for p in focus
        ]
        prompt = (
            f"{header}\n# Thread length\n{length} turns\n\n"
            f"# Subtopic the thread starts from\n{cluster}\n\n"
            f"# Library\n{digest}\n\n# Full texts\n" + "\n\n".join(blocks)
        )
        draft, _ = llm_util.structured(
            prompt, ConversationDraft, system=CONVERSATION_SYSTEM
        )
        if not draft.feasible or len(draft.turns) != length:
            return None
        return {
            "type": "conversation",
            "question": draft.turns[0].question,
            "length": length,
            "seed_cluster": cluster,
            "focus_paper_keys": [p.paper_key for p in focus],
            "turns": [t.model_dump() for t in draft.turns],
        }

    return [d for d in llm_util.map_concurrent(one, plan) if d]


def top_up(
    manifest: Manifest,
    persona: str,
    papers: list[Paper],
    pools: dict[str, Any],
    pool: str,
    rng: random.Random,
) -> list[dict[str, Any]]:
    """Another round of candidates for ``pool``, skipping what it already has."""
    if pool == "needle":
        drafted = {d["paper_key"] for d in pools["needle"]}
        fresh = [p for p in papers if p.paper_key not in drafted]
        return draft_needles(manifest, persona, fresh, rng)
    if pool == "visual":
        # Infeasible pages leave no draft, so a top-up may revisit one; the
        # build cache makes that free and it yields nothing again.
        pages_drafted = frozenset((d["paper_key"], d["page"]) for d in pools["visual"])
        return draft_visual(manifest, persona, papers, rng, pages_drafted)
    if pool == "conversation":
        threads = {(d["length"], frozenset(d["focus_paper_keys"])) for d in pools[pool]}
        return [
            d
            for d in draft_conversations(manifest, persona, papers, rng)
            if (d["length"], frozenset(d["focus_paper_keys"])) not in threads
        ]
    drafted = {frozenset(d["required_paper_keys"]) for d in pools["multi_hop"]}
    return [
        d
        for d in draft_multi_hop(manifest, persona, papers, rng)
        if frozenset(d["required_paper_keys"]) not in drafted
    ]


def draft_pools(
    manifest: Manifest,
    persona: str,
    papers: list[Paper],
    names: list[str],
    rng_for: Callable[[str], random.Random],
) -> dict[str, list[dict[str, Any]]]:
    """Draft the named pools. ``exhaustive`` drafts the absence probes too."""
    drafters: dict[str, Callable[[], dict[str, list[dict[str, Any]]]]] = {
        "exhaustive": lambda: draft_set_questions(manifest, persona, papers),
        "synthesis": lambda: {"synthesis": draft_synthesis(manifest, persona, papers)},
        "needle": lambda: {
            "needle": draft_needles(manifest, persona, papers, rng_for("needle"))
        },
        "multi_hop": lambda: {
            "multi_hop": draft_multi_hop(
                manifest, persona, papers, rng_for("multi_hop")
            )
        },
        "scoped": lambda: {
            "scoped": draft_scoped(manifest, persona, papers, rng_for("scoped"))
        },
        "visual": lambda: {
            "visual": draft_visual(manifest, persona, papers, rng_for("visual"))
        },
        "conversation": lambda: {
            "conversation": draft_conversations(
                manifest, persona, papers, rng_for("conversation")
            )
        },
    }
    out: dict[str, list[dict[str, Any]]] = {}
    for name in names:
        out.update(drafters[name]())
    return out


DRAFTED_POOLS = (
    "exhaustive",
    "synthesis",
    "needle",
    "multi_hop",
    "scoped",
    "visual",
    "conversation",
)


def main() -> None:
    parser = argparse.ArgumentParser(description="Draft CorpusQA questions")
    parser.add_argument("--persona", action="append")
    parser.add_argument("--tier", type=int, default=DEFAULT_TIER)
    parser.add_argument("--manifest", default=MANIFEST_PATH)
    parser.add_argument("--seed", type=int, default=20261127)
    parser.add_argument(
        "--pool",
        action="append",
        choices=DRAFTED_POOLS,
        help="Draft only these pools into the existing drafts, leaving the rest",
    )
    parser.add_argument(
        "--top-up",
        choices=["needle", "multi_hop", "visual", "conversation"],
        help="Append another round of candidates to this pool instead of redrafting",
    )
    parser.add_argument(
        "--round", type=int, default=1, help="Top-up round, which seeds its draws"
    )
    args = parser.parse_args()

    manifest = Manifest.load(args.manifest)
    personas = args.persona or sorted({p.persona for p in manifest.papers})

    for persona in personas:
        papers = manifest.active(args.tier, persona)

        # Each type seeds its own generator, so changing one pool's size does
        # not reshuffle which papers the others are drawn from.
        def rng_for(kind: str) -> random.Random:
            return random.Random(f"{args.seed}:{persona}:{kind}")

        pools: dict[str, Any] = {}
        if args.top_up or args.pool:
            with open(draft_path(persona)) as f:
                pools = json.load(f)["pools"]

        if args.top_up:
            added = top_up(
                manifest,
                persona,
                papers,
                pools,
                args.top_up,
                rng_for(f"{args.top_up}:round{args.round}"),
            )
            pools[args.top_up] += added
            logger.info(f"[{persona}] {args.top_up}: {len(added)} more candidates")
        else:
            names = args.pool or list(DRAFTED_POOLS)
            logger.info(f"[{persona}] drafting {names} over {len(papers)} papers")
            drafted = draft_pools(manifest, persona, papers, names, rng_for)
            pools.update(drafted)
            logger.info(
                f"[{persona}] drafted candidate pools: "
                + ", ".join(f"{k}={len(v)}" for k, v in drafted.items())
            )

        os.makedirs(os.path.dirname(draft_path(persona)), exist_ok=True)
        with open(draft_path(persona), "w") as f:
            json.dump(
                {"tier": args.tier, "pools": pools}, f, indent=2, ensure_ascii=False
            )
            f.write("\n")
        logger.info(f"Wrote {draft_path(persona)}")


if __name__ == "__main__":
    main()
