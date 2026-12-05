"""What the worker does with a PDF before, and instead of, asking a model to
read it. The PDFs are real, built and parsed here; the model and S3 are faked.

A scan has no text for the model to read, and its upload is refused before the
model is paid to find that out. A document too long for the model's window is
cut to what the model measures as fitting, or refused when the cut would leave
too little of it to describe.
"""

import random
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import pymupdf
from src import pdf_processor
from src.pdf_processor import (
    CONTENT_TOKEN_BUDGET,
    TOO_MUCH_TEXT_MESSAGE,
    UNMEASURED_CHAR_CEILING,
    ExcessivePDFTextError,
    fit_content_to_token_budget,
    process_pdf_file,
)
from src.s3_service import s3_service
from src.schemas import PaperMetadataExtraction, PDFProcessingResult

WATERMARK = (
    "Reproduced with permission of the copyright owner. "
    "Further reproduction prohibited without permission."
)


def prose(lines: int) -> list[str]:
    """Lines of varied words, as a page of a paper holds."""
    words = (
        "the model accuracy rose fell with size data loss scale trial dose "
        "measured across seven sites under three regimes compared baseline "
        "variance robust held-out error rate"
    ).split()
    rng = random.Random(7)
    return [" ".join(rng.choices(words, k=12)) for _ in range(lines)]


def pdf(pages: list[list[str]], scanned: bool = False) -> bytes:
    """A PDF with the given lines of text on each page, over a page-sized
    image when it is a scan."""
    with pymupdf.open() as doc:
        for lines in pages:
            page = doc.new_page()
            if scanned:
                image = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 200, 200))
                image.clear_with(180)
                page.insert_image(page.rect, pixmap=image)
            if lines:
                page.insert_text((54, 60), "\n".join(lines), fontsize=9)
        return doc.tobytes()


class Processed:
    """The result of processing a PDF, and what the model was asked."""

    def __init__(self, result: PDFProcessingResult, extract: AsyncMock):
        self.result = result
        self.model_calls = extract.await_count
        self.model_read = extract.await_args.args[0] if extract.await_args else None


async def process(pdf_bytes: bytes, **options) -> Processed:
    extract = AsyncMock(
        return_value=PaperMetadataExtraction(title="Scaling Laws for Accuracy")
    )
    with patch.object(
        pdf_processor.llm_client, "extract_paper_metadata", extract
    ), patch.object(
        pdf_processor.llm_client,
        "count_metadata_prompt_tokens",
        AsyncMock(return_value=None),
    ), patch.object(
        s3_service, "s3_client", MagicMock()
    ):
        result = await process_pdf_file(
            pdf_bytes, "uploads/paper.pdf", "job-1", lambda status: None, **options
        )
    return Processed(result, extract)


class BeforeTheModelTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_scan_is_refused_before_a_model_reads_it(self):
        scans = {
            "no text layer": pdf([[], [], []], scanned=True),
            "a few stray words": pdf([prose(5)], scanned=True),
            # Enough characters to pass for a short paper, none of them its.
            "a watermark on every page": pdf([[WATERMARK]] * 150, scanned=True),
        }
        for case, scan in scans.items():
            with self.subTest(case):
                processed = await process(scan)

                self.assertFalse(processed.result.success)
                self.assertTrue(processed.result.error)
                self.assertEqual(processed.model_calls, 0)

    async def test_a_paper_is_read_by_the_model_and_kept_whole(self):
        lines = prose(120)

        processed = await process(pdf([lines[:60], lines[60:]]))

        result = processed.result
        self.assertTrue(result.success, result.error)
        self.assertEqual(result.metadata.title, "Scaling Laws for Accuracy")
        self.assertEqual(processed.model_calls, 1)
        for text in (processed.model_read, result.raw_content):
            self.assertIn(lines[0], text)
            self.assertIn(lines[-1], text)
        # Each page's span of the text, for placing highlights on its page.
        self.assertEqual(sorted(result.page_offset_map), [1, 2])

    async def test_an_import_bringing_its_own_metadata_never_asks_the_model(self):
        # A Zotero import is kept whatever its text: the library already says
        # what the paper is.
        processed = await process(pdf([prose(5)]), skip_metadata_extraction=True)

        self.assertTrue(processed.result.success, processed.result.error)
        self.assertIsNone(processed.result.metadata)
        self.assertIn(prose(5)[0], processed.result.raw_content)
        self.assertEqual(processed.model_calls, 0)

    async def test_a_pdf_over_the_text_limit_is_refused_with_a_reason(self):
        with patch.object(pdf_processor, "MAX_PDF_TEXT_CHARS", 2000):
            processed = await process(pdf([prose(60)]))

        self.assertFalse(processed.result.success)
        self.assertEqual(processed.result.user_message, TOO_MUCH_TEXT_MESSAGE)
        self.assertEqual(processed.model_calls, 0)


class TokenBudgetTest(unittest.IsolatedAsyncioTestCase):
    """Fitting text to the model's window. The token count is the model's own,
    so the tests supply it as a density: characters per token."""

    async def fit(self, text: str, chars_per_token: float | None) -> str:
        def measure(content: str) -> int | None:
            self.measured += 1
            return int(len(content) / chars_per_token) if chars_per_token else None

        self.measured = 0
        with patch.object(
            pdf_processor.llm_client,
            "count_metadata_prompt_tokens",
            AsyncMock(side_effect=measure),
        ):
            return await fit_content_to_token_budget(text, "job-1")

    async def test_text_too_short_to_overflow_is_sent_whole_unmeasured(self):
        text = "x" * UNMEASURED_CHAR_CEILING

        self.assertEqual(await self.fit(text, chars_per_token=1.0), text)
        self.assertEqual(self.measured, 0)

    async def test_long_text_that_fits_is_sent_whole(self):
        text = "x" * (UNMEASURED_CHAR_CEILING + 100_000)

        self.assertEqual(await self.fit(text, chars_per_token=4.0), text)

    async def test_text_over_the_window_is_cut_to_what_measures_as_fitting(self):
        text = "".join(str(n % 10) for n in range(UNMEASURED_CHAR_CEILING + 50_000))

        fitted = await self.fit(text, chars_per_token=1.3)

        self.assertTrue(text.startswith(fitted))
        self.assertLessEqual(len(fitted) / 1.3, CONTENT_TOKEN_BUDGET)
        self.assertGreaterEqual(len(fitted), 0.8 * len(text))

    async def test_text_a_cut_would_gut_is_refused_with_a_reason(self):
        text = "x" * (UNMEASURED_CHAR_CEILING + 50_000)

        with self.assertRaises(ExcessivePDFTextError) as refused:
            await self.fit(text, chars_per_token=1.0)

        self.assertEqual(refused.exception.user_message, TOO_MUCH_TEXT_MESSAGE)

    async def test_with_no_model_to_measure_the_densest_text_is_assumed(self):
        text = "x" * (UNMEASURED_CHAR_CEILING + 100_000)

        fitted = await self.fit(text, chars_per_token=None)

        self.assertLessEqual(len(fitted), UNMEASURED_CHAR_CEILING)
        self.assertGreaterEqual(len(fitted), 0.8 * len(text))


if __name__ == "__main__":
    unittest.main()
