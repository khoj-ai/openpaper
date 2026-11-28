"""Guards for the CorpusQA multi-paper benchmark.

Three things are tested: the shipped dataset still satisfies the properties the
benchmark's conclusions rest on (per-type counts, gold that resolves to real
papers in the asking persona's library, quoted evidence wherever gold is
claimed, questions that do not give away what the system should find), the
tier-resolution and set-scoring logic, and the run statistics that decide
whether two runs differ.
"""

import json
import os
import tempfile
import unittest

from evals.corpus_qa import compare, grading, report
from evals.corpus_qa.harness import ChatResult
from evals.corpus_qa.paths import DATASET_PATH, MANIFEST_PATH, REVIEW_PATH, draft_path
from evals.corpus_qa.schema import (
    DEFAULT_TIER,
    EXPECTED_TYPE_COUNTS,
    Dataset,
    Manifest,
    Paper,
    Question,
    resolve_gold,
)
from evals.corpus_qa.verify_questions import (
    FIGURE_NUMBER,
    answer_matches_quote,
    apply_edit,
    names_any_paper,
    names_paper,
)
from evals.text_match import SearchableText

MANIFEST = Manifest.load(MANIFEST_PATH)
DATASET = Dataset.load(DATASET_PATH)
PAPERS_BY_KEY = MANIFEST.by_key()
PERSONAS = sorted({p.persona for p in MANIFEST.papers})


def _questions(**match: object) -> list[Question]:
    return [
        q
        for q in DATASET.questions
        if all(getattr(q, k) == v for k, v in match.items())
    ]


def _graded_units(q: Question) -> list[tuple[str, str, dict]]:
    """(label, answer kind, gold) for each graded answer: a conversation's
    turns, or the question itself."""
    if q.type == "conversation":
        return [
            (f"{q.question_id}-t{i}", t["answer_kind"], t)
            for i, t in enumerate(q.gold["turns"], start=1)
        ]
    return [(q.question_id, q.answer_kind, q.gold)]


def _paper(key: str, tier: int = 30, persona: str = "biology") -> Paper:
    return Paper(
        paper_key=key,
        persona=persona,
        tier=tier,
        role="cluster",
        clusters=["c"],
        title=f"Paper {key}",
        authors=[],
        year=2024,
        source="plos",
        source_url="https://example.org",
        pdf_url="https://example.org/pdf",
        license="CC BY 4.0",
    )


class TestCorpusManifest(unittest.TestCase):
    def test_thirty_papers_per_persona_at_tier_30(self) -> None:
        for persona in PERSONAS:
            self.assertEqual(len(MANIFEST.active(DEFAULT_TIER, persona)), 30, persona)

    def test_paper_keys_and_titles_are_unique_across_personas(self) -> None:
        keys = [p.paper_key for p in MANIFEST.papers]
        self.assertEqual(len(keys), len(set(keys)), "duplicate paper keys")
        titles = [p.title.lower() for p in MANIFEST.papers]
        self.assertEqual(len(titles), len(set(titles)), "a paper is in two libraries")

    def test_every_paper_is_refetchable_and_licensed(self) -> None:
        for paper in MANIFEST.papers:
            self.assertTrue(paper.source_url.startswith("http"), paper.paper_key)
            self.assertTrue(paper.pdf_url.startswith("http"), paper.paper_key)
            self.assertNotIn(paper.license, ("", "unknown"), paper.paper_key)
            self.assertTrue(paper.n_chars and paper.n_chars > 0, paper.paper_key)

    def test_each_persona_has_subtopics_and_near_miss_distractors(self) -> None:
        for persona in PERSONAS:
            papers = MANIFEST.active(DEFAULT_TIER, persona)
            sizes: dict[str, int] = {}
            for p in papers:
                for cluster in p.clusters:
                    sizes[cluster] = sizes.get(cluster, 0) + 1
            self.assertGreaterEqual(len(sizes), 3, f"{persona}: {sizes}")
            for cluster, size in sizes.items():
                self.assertGreaterEqual(size, 4, f"{persona}/{cluster}: {size}")
            distractors = sum(1 for p in papers if p.role == "distractor")
            self.assertGreaterEqual(distractors, 6, f"{persona}: {distractors}")


class TestQuestionDataset(unittest.TestCase):
    def test_per_persona_type_counts(self) -> None:
        for persona in PERSONAS:
            for qtype, expected in EXPECTED_TYPE_COUNTS.items():
                actual = len(_questions(persona=persona, type=qtype))
                self.assertEqual(actual, expected, f"{persona}/{qtype}")

    def test_question_ids_unique(self) -> None:
        ids = [q.question_id for q in DATASET.questions]
        self.assertEqual(len(ids), len(set(ids)))

    def test_every_referenced_paper_is_in_the_asking_persona_library(self) -> None:
        for q in DATASET.questions:
            keys = list(q.mentioned_paper_keys)
            for _, _, gold in _graded_units(q):
                for field in (
                    "paper_keys",
                    "acceptable_paper_keys",
                    "required_paper_keys",
                    "expected_paper_keys",
                ):
                    keys += gold.get(field, [])
                if gold.get("paper_key"):
                    keys.append(gold["paper_key"])
                keys += [
                    f["paper_key"]
                    for f in gold.get("key_facts", [])
                    if "paper_key" in f
                ]
            for key in keys:
                self.assertIn(key, PAPERS_BY_KEY, f"{q.question_id}: {key}")
                self.assertEqual(
                    PAPERS_BY_KEY[key].persona, q.persona, f"{q.question_id}: {key}"
                )

    def test_turns_and_mentions_belong_to_their_types(self) -> None:
        for q in DATASET.questions:
            self.assertFalse(q.context_turns, q.question_id)
            self.assertEqual(
                bool(q.mentioned_paper_keys), q.type == "scoped", q.question_id
            )
            for label, kind, _ in _graded_units(q):
                self.assertIn(kind, ("set", "facts", "rubric"), label)

    def test_every_gold_claim_carries_quoted_evidence(self) -> None:
        """Visual gold is checked against the page instead, below."""
        for q in DATASET.questions:
            if q.type == "visual":
                continue
            for label, kind, gold in _graded_units(q):
                if kind == "set":
                    quoted = {
                        e["paper_key"] for e in gold["evidence"] if e["quote"].strip()
                    }
                    self.assertLessEqual(
                        set(gold["paper_keys"]), quoted, f"{label}: core unquoted"
                    )
                elif kind == "facts":
                    self.assertTrue(gold["key_facts"], label)
                    if "quote" in gold:
                        self.assertTrue(gold["quote"].strip(), label)
                    else:
                        quoted = {
                            e["paper_key"] for e in gold["evidence"] if e["quote"]
                        }
                        for fact in gold["key_facts"]:
                            self.assertIn(fact["paper_key"], quoted, fact["id"])
                else:
                    for point in gold["rubric"]:
                        self.assertTrue(point["evidence"]["quote"].strip(), point["id"])

    def test_visual_gold_is_read_from_a_page_the_text_does_not_answer(self) -> None:
        for q in _questions(type="visual"):
            gold, paper = q.gold, PAPERS_BY_KEY[q.gold["paper_key"]]
            self.assertTrue(1 <= gold["page"] <= paper.n_pages, q.question_id)
            self.assertTrue(gold["key_facts"], q.question_id)
            self.assertTrue(q.verification["independent_read"], q.question_id)
            self.assertFalse(q.verification["answerable_from_text"], q.question_id)
            self.assertIsNone(FIGURE_NUMBER.search(q.question), q.question_id)
            named = names_paper(q.question, paper)
            self.assertEqual(named, gold["pattern"] == "interpretation", q.question_id)
        patterns = [q.gold["pattern"] for q in _questions(type="visual")]
        self.assertEqual(set(patterns), {"recall", "interpretation"})

    def test_conversations_lean_on_earlier_turns(self) -> None:
        for persona in PERSONAS:
            lengths = sorted(
                len(q.gold["turns"])
                for q in _questions(persona=persona, type="conversation")
            )
            self.assertLessEqual(lengths[0], 4, persona)
            self.assertGreaterEqual(lengths[-1], 10, persona)
        for q in _questions(type="conversation"):
            turns = q.gold["turns"]
            self.assertEqual(q.question, turns[0]["question"], q.question_id)
            later = turns[1:]
            leaning = [t for t in later if t["refers_to"]]
            self.assertGreaterEqual(2 * len(leaning), len(later), q.question_id)
            if len(turns) >= 5:
                self.assertGreaterEqual(
                    max(t["callback_distance"] for t in turns),
                    grading.CALLBACK_DISTANCE,
                    q.question_id,
                )
            for index, turn in enumerate(turns, start=1):
                self.assertTrue(all(1 <= r < index for r in turn["refers_to"]))
                if turn["refers_to"]:
                    papers = MANIFEST.active(DEFAULT_TIER, q.persona)
                    self.assertFalse(
                        names_any_paper(turn["question"], papers),
                        f"{q.question_id}-t{index} restates a title",
                    )

    def test_lookup_answers_state_what_their_quote_says(self) -> None:
        for q in DATASET.questions:
            if "quote" in q.gold:
                self.assertTrue(
                    answer_matches_quote(q.gold["answer"], q.gold["quote"]),
                    f"{q.question_id}: {q.gold['answer']!r} vs its quote",
                )

    def test_set_gold_core_and_acceptable_are_disjoint(self) -> None:
        for q in DATASET.questions:
            if q.answer_kind == "set":
                overlap = set(q.gold["paper_keys"]) & set(
                    q.gold["acceptable_paper_keys"]
                )
                self.assertFalse(overlap, q.question_id)

    def test_each_persona_has_an_empty_absence_probe(self) -> None:
        for persona in PERSONAS:
            probes = [
                q for q in _questions(persona=persona) if q.gold.get("absence_probe")
            ]
            self.assertEqual(len(probes), 1, persona)
            self.assertEqual(probes[0].gold["paper_keys"], [])
            self.assertEqual(probes[0].gold["acceptable_paper_keys"], [])

    def test_exhaustive_gold_sizes_span_small_to_large(self) -> None:
        for persona in PERSONAS:
            sizes = [
                len(q.gold["paper_keys"])
                for q in _questions(persona=persona, type="exhaustive")
                if not q.gold["absence_probe"]
            ]
            self.assertLessEqual(min(sizes), 3, f"{persona}: {sizes}")
            self.assertGreaterEqual(max(sizes), 5, f"{persona}: {sizes}")

    def test_questions_that_must_find_their_papers_do_not_name_them(self) -> None:
        for q in DATASET.questions:
            if q.type == "multi_hop" or (
                q.type == "needle" and not q.gold["names_paper"]
            ):
                papers = MANIFEST.active(DEFAULT_TIER, q.persona)
                self.assertFalse(names_any_paper(q.question, papers), q.question_id)

    def test_needles_reach_deep_into_the_paper(self) -> None:
        for persona in PERSONAS:
            deep = [
                q
                for q in _questions(persona=persona, type="needle")
                if q.gold["deep_source"]
            ]
            self.assertGreaterEqual(len(deep), 2, persona)

    def test_multi_hop_needs_at_least_two_papers(self) -> None:
        for q in _questions(type="multi_hop"):
            self.assertGreaterEqual(len(q.gold["required_paper_keys"]), 2)

    def test_scoped_gold_stays_inside_the_selection(self) -> None:
        for q in _questions(type="scoped"):
            in_scope = set(q.mentioned_paper_keys)
            for field in ("paper_keys", "acceptable_paper_keys", "required_paper_keys"):
                self.assertLessEqual(
                    set(q.gold.get(field, [])), in_scope, q.question_id
                )
            if q.answer_kind == "set":
                # Gold papers outside the selection are what expose a system
                # that ignores the scope.
                self.assertGreater(
                    q.verification["gold_papers_outside_the_selection"], 0
                )

    def test_review_decisions_point_at_drafted_candidates(self) -> None:
        """A review entry that matches nothing is silently not applied."""
        with open(REVIEW_PATH) as f:
            review = json.load(f)
        drafts = {}
        for persona in PERSONAS:
            with open(draft_path(persona)) as f:
                drafts[persona] = json.load(f)["pools"]
        for swap in review["swaps"]:
            texts = {c["question"] for c in drafts[swap["persona"]][swap["pool"]]}
            self.assertIn(swap["reject"], texts)
            self.assertIn(swap["use"], texts)
        for edit in review["edits"]:
            texts = {
                c["question"] for pool in drafts[edit["persona"]].values() for c in pool
            }
            self.assertIn(edit["question"], texts)

    def test_correcting_a_key_fact_has_to_restate_the_answer(self) -> None:
        """Gold reads twice, as facts and as prose; a fix must reach both."""
        question = Question(
            question_id="bio-vis-9",
            persona="biology",
            type="visual",
            question="What does the curve plateau at?",
            gold={
                "answer_kind": "facts",
                "answer": "It plateaus at about 5.",
                "key_facts": [
                    {"id": "bio-vis-9-f1", "fact": "It plateaus at about 5."}
                ],
            },
        )
        fix = {
            "key_facts": {"f1": "It plateaus at about 5.3."},
            "reason": "Read by eye.",
        }
        with self.assertRaises(ValueError):
            apply_edit(question, dict(fix))
        apply_edit(question, {**fix, "answer": "It plateaus at about 5.3."})
        self.assertEqual(question.gold["answer"], "It plateaus at about 5.3.")
        self.assertEqual(
            question.gold["key_facts"][0]["fact"], "It plateaus at about 5.3."
        )

    def test_synthesis_rubrics_are_five_to_eight_points(self) -> None:
        for q in _questions(type="synthesis"):
            self.assertTrue(5 <= len(q.gold["rubric"]) <= 8, q.question_id)


class TestTierResolution(unittest.TestCase):
    """Growing the corpus must be additive: tier-30 gold stays tier-30 gold."""

    def setUp(self) -> None:
        self.manifest = Manifest(
            version="test",
            personas={"biology": {}},
            papers=[_paper("bio-001"), _paper("bio-002"), _paper("bio-060", 60)],
        )

    def test_gold_added_for_a_later_tier_is_invisible_at_tier_30(self) -> None:
        question = Question(
            question_id="q",
            persona="biology",
            type="exhaustive",
            question="which papers?",
            gold={
                "paper_keys": ["bio-001", "bio-060"],
                "acceptable_paper_keys": ["bio-060"],
                "evidence": [
                    {"paper_key": "bio-001", "quote": "a"},
                    {"paper_key": "bio-060", "quote": "b"},
                ],
            },
        )
        at30 = resolve_gold(question, self.manifest, 30)
        self.assertEqual(at30["paper_keys"], ["bio-001"])
        self.assertEqual(at30["acceptable_paper_keys"], [])
        self.assertEqual([e["paper_key"] for e in at30["evidence"]], ["bio-001"])

        at60 = resolve_gold(question, self.manifest, 60)
        self.assertEqual(at60["paper_keys"], ["bio-001", "bio-060"])

    def test_rubric_points_supported_only_by_later_tiers_drop_out(self) -> None:
        question = Question(
            question_id="q",
            persona="biology",
            type="synthesis",
            question="what does my library say?",
            gold={
                "rubric": [
                    {"id": "p1", "point": "x", "supporting_paper_keys": ["bio-001"]},
                    {"id": "p2", "point": "y", "supporting_paper_keys": ["bio-060"]},
                ],
                "expected_paper_keys": ["bio-001", "bio-060"],
            },
        )
        at30 = resolve_gold(question, self.manifest, 30)
        self.assertEqual([p["id"] for p in at30["rubric"]], ["p1"])
        self.assertEqual(at30["expected_paper_keys"], ["bio-001"])

    def test_question_tier_validity_window(self) -> None:
        question = Question(
            question_id="q",
            persona="biology",
            type="needle",
            question="?",
            gold={},
            min_tier=30,
            max_tier=60,
        )
        self.assertFalse(question.valid_at(10))
        self.assertTrue(question.valid_at(30))
        self.assertTrue(question.valid_at(60))
        self.assertFalse(question.valid_at(120))


class TestGrading(unittest.TestCase):
    def test_title_mentioned_needs_a_real_run_of_title_words(self) -> None:
        title = "Gut microbiome diversity is associated with sleep physiology in humans"
        named = "Your library covers gut microbiome diversity is associated with sleep."
        self.assertTrue(
            grading.title_mentioned(title, " ".join(grading._tokens(named)))
        )
        loose = "One paper discusses the gut and another discusses sleep."
        self.assertFalse(
            grading.title_mentioned(title, " ".join(grading._tokens(loose)))
        )

    def test_a_quote_split_by_the_layout_still_matches_every_word(self) -> None:
        page = SearchableText(
            "knowledge to a comparable extent. Among the\n"
            "3Ratio of passages directly contain true answers.\n"
            "conflicting cases, the internal knowledge is correct\n"
            "on 47.4% of them. We outperform the domain-tuned Med-\n"
            "PaLM by +5.3% despite using fewer parameters."
        )
        quote = (
            "Among the conflicting cases, the internal knowledge is correct on "
            "47.4% of them."
        )
        self.assertFalse(page.contains(quote))
        self.assertTrue(page.contains_across_breaks(quote))
        self.assertTrue(
            page.contains_across_breaks("the domain-tuned Med-PaLM by +5.3%")
        )
        self.assertFalse(page.contains_across_breaks(quote.replace("47.4", "52.6")))

    def test_acceptable_papers_are_neither_hits_nor_false_positives(self) -> None:
        required, acceptable = {"a", "b"}, {"c"}
        self.assertEqual(
            grading.set_scores({"a", "b", "c"}, required, acceptable), (1.0, 1.0, 1.0)
        )
        precision, recall, _ = grading.set_scores({"a", "d"}, required, acceptable)
        self.assertEqual((precision, recall), (0.5, 0.5))
        # Returning only borderline papers is no answer at all.
        self.assertEqual(grading.set_scores({"c"}, required, acceptable)[2], 0.0)

    def test_errored_run_scores_zero_without_calling_the_judge(self) -> None:
        question = Question(
            question_id="q", persona="biology", type="needle", question="?", gold={}
        )
        result = ChatResult(
            answer="",
            citations=[],
            status_messages=[],
            trace=None,
            latency_seconds=1.0,
            conversation_id="c",
            error="boom",
        )
        graded = grading.grade(question, {}, result, [], {})
        self.assertEqual(graded.score, 0.0)
        self.assertEqual(graded.detail["error"], "boom")


def _rows(
    scores: dict[str, list[float]], qtype: str = "needle", **fields: object
) -> list[dict]:
    return [
        {
            "question_id": qid,
            "repeat": i + 1,
            "persona": "biology",
            "type": qtype,
            "question": qid,
            "latency_seconds": 1.0,
            "grade": {"score": s, "metrics": {}},
            **fields,
        }
        for qid, repeats in scores.items()
        for i, s in enumerate(repeats)
    ]


def _run_dir(root: str, name: str, rows: list[dict]) -> str:
    path = os.path.join(root, name)
    os.makedirs(path)
    meta = {"dataset_version": "2.0", "corpus_size": 30}
    with open(os.path.join(path, "report.json"), "w") as f:
        json.dump({"run": meta, "rows": rows}, f)
    return path


def _failed(error: str = "boom") -> ChatResult:
    return ChatResult(
        answer="",
        citations=[],
        status_messages=[],
        trace=None,
        latency_seconds=1.0,
        conversation_id="c",
        error=error,
    )


class TestConversations(unittest.TestCase):
    def test_turns_a_broken_thread_never_reached_score_zero(self) -> None:
        """Unreached turns count against the thread, not out of its mean."""
        turns = [
            {"question": f"turn {i}", "answer_kind": "facts", "key_facts": []}
            for i in (1, 2, 3, 4)
        ]
        question = Question(
            question_id="t",
            persona="biology",
            type="conversation",
            question="turn 1",
            gold={"answer_kind": "conversation", "turns": turns},
        )
        graded = grading.grade_conversation(
            question, question.gold, [_failed()], [], {}
        )
        self.assertEqual(graded.score, 0.0)
        self.assertEqual(graded.metrics["turns_reached"], 0.25)
        self.assertEqual(len(graded.detail["turns"]), 4)
        self.assertEqual(question.asked_turns(), [t["question"] for t in turns])

    def test_thread_depth_lines_up_each_turn_with_its_context_size(self) -> None:
        def row(scores: list[float], tokens: list[int]) -> dict:
            return {
                "type": "conversation",
                "grade": {"detail": {"turns": [{"score": s} for s in scores]}},
                "turns": [{"input_tokens": t} for t in tokens],
            }

        depth = report.thread_depth(
            [row([1.0, 0.5, 0.0], [100, 300, 900]), row([1.0, 1.0], [200, 500])]
        )
        self.assertEqual([d["count"] for d in depth], [2, 2, 1])
        self.assertEqual([d["score"] for d in depth], [1.0, 0.75, 0.0])
        self.assertEqual([d["input_tokens"] for d in depth], [150, 400, 900])


class TestRunStatistics(unittest.TestCase):
    def test_cells_average_repeats_per_question_before_questions(self) -> None:
        summary = report.aggregate(_rows({"q1": [1.0, 0.0], "q2": [1.0, 1.0]}))
        self.assertEqual(summary["overall"]["score"], 0.75)
        self.assertEqual(summary["overall"]["count"], 2)
        self.assertEqual(summary["overall"]["repeats"], 2)
        low, high = summary["overall"]["ci95"]
        self.assertTrue(0.5 <= low <= 0.75 <= high <= 1.0)
        self.assertAlmostEqual(summary["overall"]["repeat_sd"], 0.3536, places=3)

    def test_compare_flags_a_consistent_gain_and_not_noise(self) -> None:
        base = {f"q{i}": [0.5] for i in range(12)}
        better = {f"q{i}": [0.7] for i in range(12)}
        noisy = {f"q{i}": [0.5 + (0.2 if i % 2 else -0.2)] for i in range(12)}

        with tempfile.TemporaryDirectory() as root:
            a = _run_dir(root, "a", _rows(base))
            gain = compare.compare(a, _run_dir(root, "b", _rows(better)))["overall"]
            self.assertAlmostEqual(gain["delta"], 0.2)
            self.assertTrue(gain["significant"])
            wash = compare.compare(a, _run_dir(root, "c", _rows(noisy)))["overall"]
            self.assertAlmostEqual(wash["delta"], 0.0)
            self.assertFalse(wash["significant"])

    def test_cost_figures_count_only_what_an_answer_reported(self) -> None:
        """A cache miss reports zero cached tokens and counts as a miss. An
        answer the server reported no usage for, or one that errored, says
        nothing about cost and is left out rather than averaged in as zero."""
        reported = dict(llm_calls=4, ttfa_seconds=2.0, answer_model="gemini")
        rows = (
            _rows({"q1": [1.0]}, input_tokens=1000, cached_input_tokens=800, **reported)
            + _rows({"q2": [1.0]}, input_tokens=1000, cached_input_tokens=0, **reported)
            + _rows({"q3": [1.0]})
            + _rows({"q4": [0.0]}, error="boom", input_tokens=9000, llm_calls=30)
            + _rows(
                {"q5": [1.0]}, input_tokens=1000, cached_input_tokens=0, llm_calls=7
            )
            + _rows({"q6": [1.0]}, answer_model="gpt")
        )

        overall = report.aggregate(rows)["overall"]

        self.assertEqual(overall["avg_input_tokens"], 1000)
        self.assertAlmostEqual(overall["cache_hit_rate"], 0.267)
        self.assertEqual(overall["avg_llm_calls"], 5.0)
        self.assertEqual(overall["avg_ttfa_seconds"], 2.0)
        self.assertEqual(overall["answer_models"], {"gemini": 2, "gpt": 1})

    def test_compare_pairs_cost_per_question_like_the_score(self) -> None:
        """A candidate that reads less on every question is flagged, and a
        figure the baseline run never recorded is not compared at all."""
        scores = {f"q{i}": [0.5, 0.5] for i in range(12)}
        base = _rows(scores, input_tokens=1000)
        cand = _rows(scores, input_tokens=600, ttfa_seconds=3.0)

        with tempfile.TemporaryDirectory() as root:
            cost = compare.compare(
                _run_dir(root, "a", base), _run_dir(root, "b", cand)
            )["cost"]

        self.assertAlmostEqual(cost["input_tokens"]["delta"], -400)
        self.assertEqual(cost["input_tokens"]["count"], 12)
        self.assertTrue(cost["input_tokens"]["significant"])
        self.assertEqual(cost["ttfa_seconds"]["count"], 0)


if __name__ == "__main__":
    unittest.main()
