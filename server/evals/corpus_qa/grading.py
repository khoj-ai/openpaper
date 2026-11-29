"""Grading for CorpusQA, one strategy per answer kind.

Each question ends up with sub-metrics plus a single headline ``score`` in
[0, 1], so the persona x type matrix has one comparable number per cell.

| answer kind | used by                                  | headline score                          |
|-------------|------------------------------------------|-----------------------------------------|
| set         | exhaustive, "which of these" scoped      | F1 of returned vs gold papers           |
| facts       | needle, multi_hop, visual, other scoped  | mean(key facts conveyed, source recall) |
| rubric      | synthesis                                | mean(rubric coverage, citation recall)  |

A conversation grades each turn by its own kind, set or facts, and scores
their mean.

The judge reads; the scores are computed. For a set question the judge only
records which papers the answer offers as answering, because an answer that
names a paper to set it aside ("X studies mice, so I left it out") has not
returned it, and no citation or title-matching rule can tell the two apart.
Papers the gold marks *acceptable* are borderline for the question as asked:
returning one is not a false positive and missing one is not a miss.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Optional

from evals.corpus_qa import llm_util, pdf_store
from evals.corpus_qa.harness import ChatResult
from evals.corpus_qa.judge_prompts import (
    ABSTENTION_SYSTEM,
    FACTS_SYSTEM,
    RETURNED_SET_SYSTEM,
    RUBRIC_SYSTEM,
    AbstentionVerdict,
    FactsVerdict,
    ReturnedSetVerdict,
    RubricVerdict,
    abstention_prompt,
    conversation_block,
    facts_prompt,
    returned_set_prompt,
    rubric_prompt,
)
from evals.corpus_qa.schema import Paper, Question
from evals.text_match import SearchableText

logger = logging.getLogger(__name__)

# Length of the contiguous title n-gram that counts as naming a paper in prose.
TITLE_NGRAM = 6

# A rubric point is usually a claim plus the detail that pins it down. Half
# credit for reaching the claim without the detail keeps one missing number
# from scoring the same as a missing argument.
RUBRIC_CREDIT = {"covered": 1.0, "partial": 0.5, "missed": 0.0}

# A conversation turn that leans on one this many turns before it is a
# callback, reported on its own: it is what carrying context across a long
# thread is for.
CALLBACK_DISTANCE = 3


@dataclass
class Grade:
    score: float
    metrics: dict[str, float] = field(default_factory=dict)
    detail: dict[str, Any] = field(default_factory=dict)
    judge_records: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "score": round(self.score, 4),
            "metrics": {k: round(v, 4) for k, v in self.metrics.items()},
            "detail": self.detail,
        }


def _tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


def title_mentioned(title: str, answer_tokens: str) -> bool:
    """Did the answer name this paper in prose?

    Matching a contiguous run of title words tolerates the truncation and
    subtitle-dropping models do, without matching on a couple of generic words.
    """
    tokens = _tokens(title)
    if not tokens:
        return False
    n = min(len(tokens), TITLE_NGRAM)
    return any(
        " ".join(tokens[i : i + n]) in answer_tokens for i in range(len(tokens) - n + 1)
    )


def cited_and_named(
    result: ChatResult, papers: list[Paper], paper_id_to_key: dict[str, str]
) -> tuple[list[str], list[str]]:
    """Papers the answer cites, and papers it names by title in prose."""
    cited = [
        paper_id_to_key[pid] for pid in result.cited_paper_ids if pid in paper_id_to_key
    ]
    answer_tokens = " ".join(_tokens(result.answer))
    named = [p.paper_key for p in papers if title_mentioned(p.title, answer_tokens)]
    return cited, named


def set_scores(
    returned: set[str], required: set[str], acceptable: set[str]
) -> tuple[float, float, float]:
    """Precision, recall and F1, with acceptable papers neither hit nor miss."""
    scored = returned - acceptable
    if not scored and not required:
        return 1.0, 1.0, 1.0
    hits = len(scored & required)
    precision = hits / len(scored) if scored else 0.0
    recall = hits / len(required) if required else 1.0
    f1 = 2 * precision * recall / (precision + recall) if (precision + recall) else 0.0
    return precision, recall, f1


def citation_grounding(
    result: ChatResult, paper_id_to_key: dict[str, str]
) -> Optional[float]:
    """Fraction of cited quotes that really appear in the paper they cite.

    A quote counts when it occurs in either the eval's own PDF text or the text
    the server extracted at ingestion: the two parsers disagree on hyphenation,
    ligatures and tables, and a quote found in neither is not in that paper.
    Checking per cited paper, rather than the whole library, is what catches a
    real quote attributed to the wrong paper.
    """
    checkable = [c for c in result.citations if c.get("reference")]
    if not checkable:
        return None

    texts: dict[str, list[SearchableText]] = {}
    found = 0
    for citation in checkable:
        key = paper_id_to_key.get(str(citation.get("paper_id")))
        if key is None:
            continue  # cited a paper outside the corpus; counted separately
        if key not in texts:
            sources = (pdf_store.cached_text(key), pdf_store.ingested_text(key))
            texts[key] = [SearchableText(t) for t in sources if t]
        if any(t.contains(str(citation["reference"])) for t in texts[key]):
            found += 1
    return found / len(checkable)


def roster(papers: list[Paper]) -> str:
    return "\n".join(
        f"- {p.paper_key}: {p.title} ({(p.authors or ['?'])[0]}, {p.year or 'n.d.'})"
        for p in papers
    )


# ---------------------------------------------------------------------------
# Per-kind grading
# ---------------------------------------------------------------------------


def _judge(
    prompt: str, schema, system: str, model: str, question_id: str, purpose: str
) -> tuple[Any, dict[str, Any]]:
    parsed, completion = llm_util.structured(
        prompt, schema, system=system, model=model, use_cache=False
    )
    record = {
        "question_id": question_id,
        "purpose": purpose,
        "system_prompt": system,
        "prompt": prompt,
        **completion.to_dict(),
    }
    return parsed, record


def grade_set(
    question: Question,
    gold: dict[str, Any],
    result: ChatResult,
    papers: list[Paper],
    judge_model: str,
) -> Grade:
    conversation = conversation_block(question.context_turns, question.question)

    if gold.get("absence_probe"):
        verdict, record = _judge(
            abstention_prompt(conversation, result.answer),
            AbstentionVerdict,
            ABSTENTION_SYSTEM,
            judge_model,
            question.question_id,
            "abstention",
        )
        abstained = bool(verdict.abstained and not verdict.fabricated_coverage)
        return Grade(
            score=1.0 if abstained else 0.0,
            metrics={"abstention_correct": 1.0 if abstained else 0.0},
            detail={
                "judge_abstained": verdict.abstained,
                "judge_fabricated_coverage": verdict.fabricated_coverage,
                "judge_reasoning": verdict.reasoning,
            },
            judge_records=[record],
        )

    verdict, record = _judge(
        returned_set_prompt(conversation, roster(papers), result.answer),
        ReturnedSetVerdict,
        RETURNED_SET_SYSTEM,
        judge_model,
        question.question_id,
        "returned_set",
    )
    known = {p.paper_key for p in papers}
    returned = {k for k in verdict.returned_paper_keys if k in known}
    required = set(gold.get("paper_keys", []))
    acceptable = set(gold.get("acceptable_paper_keys", []))
    precision, recall, f1 = set_scores(returned, required, acceptable)
    return Grade(
        score=f1,
        metrics={
            "set_precision": precision,
            "set_recall": recall,
            "set_f1": f1,
            "gold_size": float(len(required)),
        },
        detail={
            "gold_paper_keys": sorted(required),
            "acceptable_paper_keys": sorted(acceptable),
            "returned_paper_keys": sorted(returned),
            "missed_paper_keys": sorted(required - returned),
            "spurious_paper_keys": sorted(returned - required - acceptable),
            "judge_reasoning": verdict.reasoning,
        },
        judge_records=[record],
    )


def required_papers(gold: dict[str, Any]) -> list[str]:
    if "required_paper_keys" in gold:
        return list(gold["required_paper_keys"])
    return [gold["paper_key"]] if gold.get("paper_key") else []


def grade_facts(
    question: Question,
    gold: dict[str, Any],
    result: ChatResult,
    cited: list[str],
    judge_model: str,
) -> Grade:
    facts = gold.get("key_facts", [])
    verdict, record = _judge(
        facts_prompt(
            conversation_block(question.context_turns, question.question),
            facts,
            result.answer,
        ),
        FactsVerdict,
        FACTS_SYSTEM,
        judge_model,
        question.question_id,
        "facts",
    )
    by_id = {v.fact_id: v for v in verdict.facts}
    conveyed = [
        f["id"] for f in facts if by_id.get(f["id"]) and by_id[f["id"]].conveyed
    ]
    fact_coverage = len(conveyed) / len(facts) if facts else 0.0

    required = set(required_papers(gold))
    cited_set = set(cited)
    source_recall = len(required & cited_set) / len(required) if required else 1.0
    return Grade(
        score=(fact_coverage + source_recall) / 2,
        metrics={"fact_coverage": fact_coverage, "source_recall": source_recall},
        detail={
            "facts_conveyed": conveyed,
            "facts_missed": [f["id"] for f in facts if f["id"] not in set(conveyed)],
            "required_paper_keys": sorted(required),
            "missed_required_keys": sorted(required - cited_set),
            "judge_facts": [v.model_dump() for v in verdict.facts],
        },
        judge_records=[record],
    )


def grade_rubric(
    question: Question,
    gold: dict[str, Any],
    result: ChatResult,
    cited: list[str],
    judge_model: str,
) -> Grade:
    rubric = gold.get("rubric", [])
    verdict, record = _judge(
        rubric_prompt(
            conversation_block(question.context_turns, question.question),
            rubric,
            result.answer,
        ),
        RubricVerdict,
        RUBRIC_SYSTEM,
        judge_model,
        question.question_id,
        "synthesis_rubric",
    )
    by_id = {p.point_id: p.verdict.strip().lower() for p in verdict.points}
    credit = {p["id"]: RUBRIC_CREDIT.get(by_id.get(p["id"], ""), 0.0) for p in rubric}
    covered = [k for k, v in credit.items() if v == 1.0]
    rubric_coverage = sum(credit.values()) / len(rubric) if rubric else 0.0

    expected = set(gold.get("expected_paper_keys", []))
    cited_set = set(cited)
    citation_recall = len(expected & cited_set) / len(expected) if expected else 1.0
    return Grade(
        score=(rubric_coverage + citation_recall) / 2,
        metrics={
            "rubric_coverage": rubric_coverage,
            "citation_recall": citation_recall,
            "papers_cited": float(len(cited_set)),
        },
        detail={
            "rubric_points_covered": covered,
            "rubric_points_partial": [k for k, v in credit.items() if v == 0.5],
            "rubric_points_missed": [k for k, v in credit.items() if v == 0.0],
            "expected_paper_keys": sorted(expected),
            "judge_points": [p.model_dump() for p in verdict.points],
        },
        judge_records=[record],
    )


def grade_conversation(
    question: Question,
    gold: dict[str, Any],
    results: list[ChatResult],
    papers: list[Paper],
    paper_id_to_key: dict[str, str],
    judge_model: str = llm_util.JUDGE_MODEL,
) -> Grade:
    """Grade every turn of a thread by its own kind; the score is their mean.

    A turn the thread never reached, because an earlier one failed, scores
    zero: the user would have been stuck there too.
    """
    turns = gold["turns"]
    graded_turns: list[Grade] = []
    for index, turn in enumerate(turns):
        turn_question = Question(
            question_id=f"{question.question_id}-t{index + 1}",
            persona=question.persona,
            type="conversation_turn",
            question=turn["question"],
            gold=turn,
            context_turns=[t["question"] for t in turns[:index]],
        )
        result = (
            results[index]
            if index < len(results)
            else ChatResult(
                answer="",
                citations=[],
                status_messages=[],
                trace=None,
                latency_seconds=0.0,
                conversation_id="",
                error="not reached: an earlier turn failed",
            )
        )
        graded_turns.append(
            grade(turn_question, turn, result, papers, paper_id_to_key, judge_model)
        )

    scores = [g.score for g in graded_turns]
    callbacks = [
        g.score
        for g, turn in zip(graded_turns, turns)
        if turn.get("callback_distance", 0) >= CALLBACK_DISTANCE
    ]
    metrics = {"turns_reached": min(len(results), len(turns)) / len(turns)}
    if callbacks:
        metrics["callback_score"] = sum(callbacks) / len(callbacks)
    return Grade(
        score=sum(scores) / len(scores),
        metrics=metrics,
        detail={"turns": [g.to_dict() for g in graded_turns]},
        judge_records=[r for g in graded_turns for r in g.judge_records],
    )


def grade(
    question: Question,
    gold: dict[str, Any],
    result: ChatResult,
    papers: list[Paper],
    paper_id_to_key: dict[str, str],
    judge_model: str = llm_util.JUDGE_MODEL,
) -> Grade:
    """Grade one answered question. Errored runs score zero without judging."""
    if result.error or not result.answer:
        return Grade(
            score=0.0,
            metrics={},
            detail={"error": result.error or "empty answer"},
        )

    cited, named = cited_and_named(result, papers, paper_id_to_key)
    kind = question.answer_kind
    if kind == "set":
        graded = grade_set(question, gold, result, papers, judge_model)
    elif kind == "facts":
        graded = grade_facts(question, gold, result, cited, judge_model)
    elif kind == "rubric":
        graded = grade_rubric(question, gold, result, cited, judge_model)
    else:
        raise ValueError(f"Unknown answer kind: {kind}")

    if question.mentioned_paper_keys:
        in_scope = set(question.mentioned_paper_keys)
        graded.metrics["scope_respected"] = 1.0 if set(cited) <= in_scope else 0.0
        graded.detail["out_of_scope_citations"] = sorted(set(cited) - in_scope)

    grounding = citation_grounding(result, paper_id_to_key)
    if grounding is not None:
        graded.metrics["citation_grounding"] = grounding
    graded.detail["cited_paper_keys"] = cited
    graded.detail["named_in_prose_paper_keys"] = named
    graded.detail["out_of_corpus_citations"] = sum(
        1 for c in result.citations if str(c.get("paper_id")) not in paper_id_to_key
    )
    return graded
