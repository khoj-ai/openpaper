"""Data model for the CorpusQA multi-paper benchmark.

Two committed artifacts drive everything:

- ``corpus_manifest.json`` — the paper library: one entry per paper with the
  persona whose library it belongs to, the subtopic cluster(s) it sits in, its
  scale tier, and where to re-fetch it from.
- ``corpus_qa_dataset.json`` — the questions, each with type-specific gold.

Scale tiers are nested (30 ⊂ 60 ⊂ 120). Every paper records the *smallest* tier
that contains it, so the active library at ``--corpus-size N`` is simply every
paper with ``tier <= N``. Gold that names papers is filtered through the same
rule, which is what makes growing the corpus an additive data operation: append
tier-60 papers to the manifest, append the newly-matching paper keys to the
affected gold sets, and every tier-30 run keeps its original answers.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Iterable, Literal, Optional

TIERS = (30, 60, 120)
DEFAULT_TIER = 30

PERSONAS = ("biology", "psychology", "rag")
Persona = Literal["biology", "psychology", "rag"]
PERSONA_PREFIX = {
    "biology": "bio",
    "psychology": "psy",
    "rag": "rag",
}

QUESTION_TYPES = (
    "exhaustive",
    "synthesis",
    "needle",
    "multi_hop",
    "scoped",
    "visual",
    "conversation",
)
QuestionType = Literal[
    "exhaustive",
    "synthesis",
    "needle",
    "multi_hop",
    "scoped",
    "visual",
    "conversation",
]

# Per-persona question counts.
EXPECTED_TYPE_COUNTS = {
    "exhaustive": 6,
    "synthesis": 5,
    "needle": 4,
    "multi_hop": 4,
    "scoped": 3,
    "visual": 4,
    "conversation": 4,
}

# How a question's final answer is graded. "set" questions ask which papers
# have some property; "facts" questions ask for content, checked fact by fact.
# Scoped questions can be either, so their gold says which. A conversation
# grades every turn by its own kind.
ANSWER_KIND_BY_TYPE = {
    "exhaustive": "set",
    "needle": "facts",
    "multi_hop": "facts",
    "synthesis": "rubric",
    "visual": "facts",
    "conversation": "conversation",
}


@dataclass
class Paper:
    """One paper in a persona's library."""

    paper_key: str
    persona: str
    tier: int
    role: Literal["cluster", "distractor"]
    clusters: list[str]
    title: str
    authors: list[str]
    year: Optional[int]
    source: str
    source_url: str
    pdf_url: str
    license: str
    doi: Optional[str] = None
    n_pages: Optional[int] = None
    n_chars: Optional[int] = None
    sha256: Optional[str] = None

    @staticmethod
    def from_dict(d: dict[str, Any]) -> "Paper":
        return Paper(
            paper_key=d["paper_key"],
            persona=d["persona"],
            tier=int(d.get("tier", DEFAULT_TIER)),
            role=d.get("role", "cluster"),
            clusters=list(d.get("clusters", [])),
            title=d["title"],
            authors=list(d.get("authors", [])),
            year=d.get("year"),
            source=d["source"],
            source_url=d["source_url"],
            pdf_url=d["pdf_url"],
            license=d.get("license", "unknown"),
            doi=d.get("doi"),
            n_pages=d.get("n_pages"),
            n_chars=d.get("n_chars"),
            sha256=d.get("sha256"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "paper_key": self.paper_key,
            "persona": self.persona,
            "tier": self.tier,
            "role": self.role,
            "clusters": self.clusters,
            "title": self.title,
            "authors": self.authors,
            "year": self.year,
            "doi": self.doi,
            "source": self.source,
            "source_url": self.source_url,
            "pdf_url": self.pdf_url,
            "license": self.license,
            "n_pages": self.n_pages,
            "n_chars": self.n_chars,
            "sha256": self.sha256,
        }


@dataclass
class Manifest:
    version: str
    personas: dict[str, dict[str, Any]]
    papers: list[Paper]

    @staticmethod
    def load(path: str) -> "Manifest":
        with open(path) as f:
            raw = json.load(f)
        return Manifest(
            version=raw.get("version", "0"),
            personas=raw.get("personas", {}),
            papers=[Paper.from_dict(p) for p in raw.get("papers", [])],
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "personas": self.personas,
            "papers": [p.to_dict() for p in self.papers],
        }

    def save(self, path: str) -> None:
        with open(path, "w") as f:
            json.dump(self.to_dict(), f, indent=2, ensure_ascii=False)
            f.write("\n")

    def by_key(self) -> dict[str, Paper]:
        return {p.paper_key: p for p in self.papers}

    def active(self, corpus_size: int, persona: Optional[str] = None) -> list[Paper]:
        """Papers in the library at a given scale tier."""
        return [
            p
            for p in self.papers
            if p.tier <= corpus_size and (persona is None or p.persona == persona)
        ]

    def cluster_papers(self, persona: str, cluster: str, corpus_size: int) -> list[str]:
        return [
            p.paper_key
            for p in self.active(corpus_size, persona)
            if cluster in p.clusters
        ]


@dataclass
class Question:
    question_id: str
    persona: str
    type: str
    question: str
    gold: dict[str, Any]
    # Tier validity. ``min_tier`` is the smallest corpus in which the question
    # makes sense; ``max_tier`` is set when a later tier breaks the question
    # (e.g. a second paper starts reporting the same "needle" fact).
    min_tier: int = DEFAULT_TIER
    max_tier: Optional[int] = None
    # Earlier user turns of the same conversation, asked (and answered by the
    # system) before ``question``. Set on a conversation's turn when it is
    # graded; a conversation keeps every turn, each with its own gold, in
    # ``gold["turns"]``.
    context_turns: list[str] = field(default_factory=list)
    # Papers the user @-mentioned, which hard-scopes the chat to them. Only
    # scoped questions have them.
    mentioned_paper_keys: list[str] = field(default_factory=list)
    notes: Optional[str] = None
    verification: dict[str, Any] = field(default_factory=dict)

    @property
    def answer_kind(self) -> str:
        return ANSWER_KIND_BY_TYPE.get(self.type) or self.gold["answer_kind"]

    @staticmethod
    def from_dict(d: dict[str, Any]) -> "Question":
        return Question(
            question_id=d["question_id"],
            persona=d["persona"],
            type=d["type"],
            question=d["question"],
            gold=d.get("gold", {}),
            min_tier=int(d.get("min_tier", DEFAULT_TIER)),
            max_tier=d.get("max_tier"),
            context_turns=list(d.get("context_turns", [])),
            mentioned_paper_keys=list(d.get("mentioned_paper_keys", [])),
            notes=d.get("notes"),
            verification=d.get("verification", {}),
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "question_id": self.question_id,
            "persona": self.persona,
            "type": self.type,
            "question": self.question,
            "min_tier": self.min_tier,
            "max_tier": self.max_tier,
        }
        if self.context_turns:
            out["context_turns"] = self.context_turns
        if self.mentioned_paper_keys:
            out["mentioned_paper_keys"] = self.mentioned_paper_keys
        out["gold"] = self.gold
        if self.notes:
            out["notes"] = self.notes
        if self.verification:
            out["verification"] = self.verification
        return out

    def asked_turns(self) -> list[str]:
        """Every user turn of the thread, in the order they are asked."""
        if self.type == "conversation":
            return [turn["question"] for turn in self.gold["turns"]]
        return self.context_turns + [self.question]

    def valid_at(self, corpus_size: int) -> bool:
        if corpus_size < self.min_tier:
            return False
        return self.max_tier is None or corpus_size <= self.max_tier


@dataclass
class Dataset:
    version: str
    questions: list[Question]

    @staticmethod
    def load(path: str) -> "Dataset":
        with open(path) as f:
            raw = json.load(f)
        return Dataset(
            version=raw.get("version", "0"),
            questions=[Question.from_dict(q) for q in raw.get("questions", [])],
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "questions": [q.to_dict() for q in self.questions],
        }

    def save(self, path: str) -> None:
        with open(path, "w") as f:
            json.dump(self.to_dict(), f, indent=2, ensure_ascii=False)
            f.write("\n")


# ---------------------------------------------------------------------------
# Tier-relative gold resolution
# ---------------------------------------------------------------------------

# Gold fields that hold corpus paper keys and therefore need tier filtering.
PAPER_KEY_FIELDS = (
    "paper_keys",
    "acceptable_paper_keys",
    "required_paper_keys",
    "expected_paper_keys",
)


def _filter_keys(keys: Iterable[str], in_tier: set[str]) -> list[str]:
    return [k for k in keys if k in in_tier]


def resolve_gold(
    question: Question, manifest: Manifest, corpus_size: int
) -> dict[str, Any]:
    """Return the question's gold scoped to the active corpus tier.

    Any gold field naming corpus papers is intersected with the papers present
    at ``corpus_size``. Evidence quotes and rubric points that hang off dropped
    papers are dropped with them, so a tier-30 run never grades against a
    tier-60 paper it cannot see.
    """
    in_tier = {p.paper_key for p in manifest.active(corpus_size, question.persona)}
    return _resolve(json.loads(json.dumps(question.gold)), in_tier)


def _resolve(gold: dict[str, Any], in_tier: set[str]) -> dict[str, Any]:
    if "turns" in gold:
        gold["turns"] = [_resolve(turn, in_tier) for turn in gold["turns"]]

    for field_name in PAPER_KEY_FIELDS:
        if field_name in gold:
            gold[field_name] = _filter_keys(gold[field_name], in_tier)

    if "evidence" in gold:
        gold["evidence"] = [
            e for e in gold["evidence"] if e.get("paper_key") in in_tier
        ]

    if "rubric" in gold:
        for point in gold["rubric"]:
            if "supporting_paper_keys" in point:
                point["supporting_paper_keys"] = _filter_keys(
                    point["supporting_paper_keys"], in_tier
                )
        # A rubric point whose every supporting paper fell out of the tier is
        # not answerable from the active corpus.
        gold["rubric"] = [
            p
            for p in gold["rubric"]
            if p.get("supporting_paper_keys") is None or p["supporting_paper_keys"]
        ]

    return gold
