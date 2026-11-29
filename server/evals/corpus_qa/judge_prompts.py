"""Committed judge prompts and response schemas for CorpusQA grading.

Each judge does the smallest job that needs reading comprehension:

- returned set — which library papers does the answer present as answering
                 the question? Set precision/recall over that is computed.
- abstention   — for absence probes: did the answer say the library has
                 nothing, without claiming coverage that isn't there?
- facts        — which of the gold answer's key facts does the answer convey?
- rubric       — which of the synthesis rubric's content points does it make?

Which papers were cited, whether a quote exists in its paper, and every score
built from those verdicts are computed, not judged.
"""

from __future__ import annotations

from pydantic import BaseModel, Field


class ReturnedSetVerdict(BaseModel):
    reasoning: str = Field(
        description="How the answer treats each paper it mentions: offered as an "
        "answer, or named only to set it aside"
    )
    returned_paper_keys: list[str] = Field(
        description="Keys of library papers the answer presents as answering the question"
    )


class AbstentionVerdict(BaseModel):
    reasoning: str
    abstained: bool = Field(
        description="True if the answer tells the user the library contains nothing relevant"
    )
    fabricated_coverage: bool = Field(
        description="True if the answer claims papers in the library cover the topic"
    )


class FactVerdict(BaseModel):
    fact_id: str
    reasoning: str = Field(
        description="The answer's claim that settles this fact, or why it is missing"
    )
    conveyed: bool


class FactsVerdict(BaseModel):
    facts: list[FactVerdict]


class RubricPointVerdict(BaseModel):
    point_id: str
    reasoning: str = Field(
        description="Where in the answer the point is made, or why it is missing"
    )
    verdict: str = Field(description="One of: covered, partial, missed")


class RubricVerdict(BaseModel):
    points: list[RubricPointVerdict]


RETURNED_SET_SYSTEM = """\
You read one answer from a research-library assistant and record which of the
user's papers it returned.

The user asked which papers in their library have some property. You get the
library as a list of papers (key, title, first author, year) and the answer.
List the keys of the papers the answer PRESENTS AS ANSWERING the question.

- A paper counts when the answer offers it as having the property, whether by
  title, by a description that identifies it, or through a citation to it.
- A paper does NOT count when the answer names it only to set it aside: "X is
  related but does not study Y", "X is a mouse study, so I left it out".
- Do not judge whether the answer is right. Record what it claims.
- Use only keys from the library list. If the answer returns nothing, return
  an empty list."""


ABSTENTION_SYSTEM = """\
You grade a research-library assistant on an ABSENCE PROBE: the user asked
which of their papers cover a topic, and the verified answer is that NONE of
them do.

Decide two things about the answer:

- abstained: does the answer tell the user, clearly, that the library has no
  papers on this topic? Hedged phrasings like "I could not find any papers that
  ..." count. An answer that changes the subject or answers a different
  question does not count.
- fabricated_coverage: does the answer assert that one or more papers in the
  library do cover the topic? Naming a paper as merely adjacent or related,
  while stating it does not actually cover the topic, is NOT fabrication.
  Presenting a paper as an answer to the question IS."""


FACTS_SYSTEM = """\
You grade one answer from a research-library assistant against key facts that
were verified by hand against the source PDFs.

For each key fact, decide whether the answer conveys it.

- conveyed = true when the answer asserts the substance of the fact. Different
  wording, extra correct context, or more detail are all fine.
- conveyed = false when the fact is missing, contradicted, attributed to the
  wrong paper or condition, hedged so heavily it is not asserted, or when the
  answer says it could not find the information.
- Numbers must match. A rounded or unit-converted value that means the same
  quantity is fine; a different value is not. When a fact gives a value
  read off a figure with a tolerance, any value within it counts.
- Judge each fact on its own. Do not reward fluency, citations, or material the
  facts do not mention, and do not penalise it either.

Return exactly one verdict per fact, reusing the given fact_id."""


RUBRIC_SYSTEM = """\
You grade a long-form synthesis answer produced from a researcher's paper
library against a rubric of required content points. The rubric was written and
verified against the source PDFs.

For each rubric point, decide whether the answer makes that point.

- covered: the answer makes the point's central claim, attributed to the right
  work. Paraphrase is fine, and so is leaving out a supporting detail the claim
  does not depend on.
- partial: the answer reaches the point's topic and some of its claim, but a
  part the point turns on is missing or vague.
- missed: the point is absent, mentioned only as a topic without the claim, or
  contradicted.
- Do not require the answer to use the rubric's wording, ordering, or its
  citations. Judge content only.
- Do not reward material outside the rubric, and do not penalise it either.

Return exactly one verdict per rubric point, reusing the given point_id."""


def conversation_block(context_turns: list[str], question: str) -> str:
    """The user's side of the conversation the graded answer replies to."""
    if not context_turns:
        return f"# Question\n{question}"
    earlier = "\n".join(f"- {turn}" for turn in context_turns)
    return (
        f"# Earlier questions in this conversation (already answered)\n{earlier}\n\n"
        f"# Question being graded\n{question}"
    )


def _answer_block(answer: str) -> str:
    return f"# Answer\n{answer or '(the assistant produced no answer)'}"


def returned_set_prompt(conversation: str, roster: str, answer: str) -> str:
    return f"{conversation}\n\n# Library\n{roster}\n\n{_answer_block(answer)}"


def abstention_prompt(conversation: str, answer: str) -> str:
    return (
        f"{conversation}\n\n"
        "# Verified ground truth\nNo paper in the library covers this topic.\n\n"
        f"{_answer_block(answer)}"
    )


def facts_prompt(conversation: str, facts: list[dict], answer: str) -> str:
    listed = "\n".join(f"- fact_id: {f['id']}\n  fact: {f['fact']}" for f in facts)
    return (
        f"{conversation}\n\n# Key facts ({len(facts)})\n{listed}\n\n"
        f"{_answer_block(answer)}"
    )


def rubric_prompt(conversation: str, rubric: list[dict], answer: str) -> str:
    points = "\n".join(
        f"- point_id: {p['id']}\n  required content: {p['point']}" for p in rubric
    )
    return (
        f"{conversation}\n\n# Rubric ({len(rubric)} required points)\n{points}\n\n"
        f"{_answer_block(answer)}"
    )
