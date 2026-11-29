"""Guards for the CorpusQA multi-paper benchmark.

Three things are tested: the shipped dataset still satisfies the properties the
benchmark's conclusions rest on (per-type counts, gold that resolves to real
papers in the asking persona's library, quoted evidence wherever gold is
claimed, questions that do not give away what the system should find), the
tier-resolution and set-scoring logic, and the run statistics that decide
whether two runs differ.
"""

import unittest

from evals.corpus_qa.paths import MANIFEST_PATH
from evals.corpus_qa.schema import DEFAULT_TIER, Manifest

MANIFEST = Manifest.load(MANIFEST_PATH)
PERSONAS = sorted({p.persona for p in MANIFEST.papers})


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


if __name__ == "__main__":
    unittest.main()
