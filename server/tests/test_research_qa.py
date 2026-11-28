"""Guards for how the ResearchQA single-paper benchmark scores citations: an
exact quote of part of an expected passage cites it, and words the PDF broke
at a line-end hyphen are found however the answer spells them.
"""

import unittest

from evals.run_benchmark import compute_citation_metrics

PASSAGE = (
    "Despite it has been contributed several works reviewing the "
    "State-of-the-Art on DL, all of them only tackled one aspect of the DL, "
    "which leads to an overall lack of knowledge about it. Therefore, in this "
    "contribution, we propose using a more holistic approach in order to "
    "provide a more suitable starting point from which to develop a full "
    "understanding of DL."
)


def _row(*quotes: str, qtype: str = "lookup") -> dict:
    return {
        "question_type": qtype,
        "expected_references": [{"section_label": "Intro", "alternatives": [PASSAGE]}],
        "actual_citations": [{"key": i, "reference": q} for i, q in enumerate(quotes)],
    }


class TestCitationMatching(unittest.TestCase):
    def test_an_exact_quote_of_part_of_the_passage_cites_it(self) -> None:
        concise = (
            '"all of them only tackled one aspect of the DL, which leads to an '
            'overall lack of knowledge about it."'
        )
        metrics = compute_citation_metrics(_row(concise))
        self.assertEqual(metrics["section_coverage"], 1.0)
        self.assertEqual(metrics["citation_precision"], 1.0)

        # The passage quoted with context around it cites it too.
        metrics = compute_citation_metrics(_row(f"{PASSAGE} {PASSAGE[:200]}"))
        self.assertEqual(metrics["section_coverage"], 1.0)

    def test_a_fragment_or_another_sentence_does_not_cite_it(self) -> None:
        metrics = compute_citation_metrics(
            _row("of the DL", "We train a convolutional network on ImageNet.")
        )
        self.assertEqual(metrics["section_coverage"], 0.0)
        self.assertEqual(metrics["citation_precision"], 0.0)

    def test_words_the_pdf_broke_at_a_hyphen_are_found_however_quoted(
        self,
    ) -> None:
        paper = (
            "Although segmentation embeddings represent different sentences in "
            "BERT, they only apply to sentence-\npair inputs, while in "
            "summarization we must encode multi-sen-\ntential inputs."
        )
        quotes = [
            "they only apply to sentence-pair inputs",
            "we must encode multi-sentential inputs",
            "we must encode multisentential inputs",
            "they only apply to sentence-pair and triple inputs",
        ]
        metrics = compute_citation_metrics(_row(*quotes), paper_raw_content=paper)
        self.assertEqual(metrics["citation_accuracy"], 0.75)


if __name__ == "__main__":
    unittest.main()
