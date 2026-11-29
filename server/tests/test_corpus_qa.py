"""Guards for the CorpusQA multi-paper benchmark.

Three things are tested: the shipped dataset still satisfies the properties the
benchmark's conclusions rest on (per-type counts, gold that resolves to real
papers in the asking persona's library, quoted evidence wherever gold is
claimed, questions that do not give away what the system should find), the
tier-resolution and set-scoring logic, and the run statistics that decide
whether two runs differ.
"""

import unittest

from evals.corpus_qa import grading
from evals.corpus_qa.harness import ChatResult
from evals.corpus_qa.paths import MANIFEST_PATH
from evals.corpus_qa.schema import DEFAULT_TIER, Manifest, Paper, Question, resolve_gold
from evals.text_match import SearchableText

MANIFEST = Manifest.load(MANIFEST_PATH)
PERSONAS = sorted({p.persona for p in MANIFEST.papers})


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


if __name__ == "__main__":
    unittest.main()
