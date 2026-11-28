"""Guards for the ResearchQA single-paper benchmark: an exact quote of part of
an expected passage cites it; words the PDF broke at a line-end hyphen are
found however the answer spells them; an adversarial answer is scored on
rejecting the false premise apart from how exactly it quotes the paper; and
chat reads a benchmark paper's PDF from the public bucket the benchmark keeps
them in.
"""

import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.helpers.s3 import s3_service
from evals.run_benchmark import (
    compute_citation_metrics,
    compute_summary,
    grade_results,
    s3_object_key,
    serve_benchmark_pdfs,
)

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


class TestAdversarialScoring(unittest.TestCase):
    PAPER = "The study only includes devices approved by the US FDA."

    def _row(self, row_id: str, **fields: object) -> dict:
        return {
            "row_id": row_id,
            "question_type": "adversarial",
            "question": "What share of the devices did the EMA approve?",
            "false_premise": "The study compares EMA and FDA approvals.",
            "expected_answer": "The study covers FDA approvals only.",
            "expected_references": [{"alternatives": [self.PAPER]}],
            "actual_answer": "The paper covers FDA approvals only.",
            "actual_citations": [
                {"reference": self.PAPER},
                {"reference": "Half of the devices were approved by the EMA."},
            ],
            "factual_accuracy": 5,
            "completeness": 5,
            "latency_seconds": 1.0,
            **fields,
        }

    def test_its_quotes_are_checked_like_any_other_answers(self) -> None:
        metrics = compute_citation_metrics(self._row("a"), self.PAPER)
        self.assertEqual(metrics, {"citation_accuracy": 0.5})

    def test_the_premise_verdict_is_judged_once_and_kept_apart(self) -> None:
        rows = [
            self._row("new"),
            self._row("done", premise_rejection=0.0),
            {**self._row("lookup"), "question_type": "lookup"},
        ]
        prompts = []

        def generate_content(contents, **_):
            prompts.append(contents[0].text)
            return SimpleNamespace(
                text=json.dumps({"reasoning": "says FDA only", "rejects_premise": True})
            )

        fake_judge = SimpleNamespace(generate_content=generate_content)
        with tempfile.TemporaryDirectory() as tmp, patch(
            "evals.run_benchmark.judge", return_value=fake_judge
        ):
            grade_results({"rows": rows}, os.path.join(tmp, "results.json"))

        self.assertEqual(len(prompts), 1)
        self.assertIn("compares EMA and FDA approvals", prompts[0])
        self.assertEqual([r.get("premise_rejection") for r in rows], [1.0, 0.0, None])
        self.assertEqual(rows[0]["factual_accuracy"], 5)
        summary = compute_summary(rows)["by_question_type"]["adversarial"]
        self.assertEqual(summary["premise_rejection"], 0.5)


class TestBenchmarkPdfs(unittest.TestCase):
    def test_chat_reads_a_benchmark_paper_from_the_public_bucket(self) -> None:
        url = "https://assets.openpaper.ai.s3.us-east-1.amazonaws.com/op-evals/benchmark/W1.pdf"
        key = s3_object_key(url)
        public = SimpleNamespace(content=b"public", raise_for_status=lambda: None)

        with patch.object(s3_service, "download_bytes", return_value=b"app"), patch(
            "requests.get", return_value=public
        ) as get:
            serve_benchmark_pdfs({"rows": [{"paper_s3_url": url}]})
            self.assertEqual(s3_service.download_bytes(key), b"public")
            self.assertEqual(s3_service.download_bytes("uploads/u/p.pdf"), b"app")

        self.assertEqual(key, "op-evals/benchmark/W1.pdf")
        get.assert_called_once_with(
            "https://s3.us-east-1.amazonaws.com/assets.openpaper.ai/op-evals/benchmark/W1.pdf",
            timeout=60,
        )


if __name__ == "__main__":
    unittest.main()
