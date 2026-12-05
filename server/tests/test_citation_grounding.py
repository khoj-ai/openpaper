"""From the answer a model streams to the citations the client deep-links.

An answer ends in an evidence block: a marker per citation, then the passage
it quotes. The block is split from the prose as it streams and parsed into
references.
"""

import unittest

from app.llm.citation_handler import AnswerStream, CitationHandler

PAPER_A = "0b5c7a52-6f0e-4b53-9a43-1f0c2a6f6f01"
PAPER_B = "7d0e9f1c-93a4-4c1e-8f57-52d0f9b1a902"

PROSE = "Accuracy rises with model size [^1], while cost grows faster [^2].\n\n"
BLOCK = (
    f"\n@cite[1|{PAPER_A}]\n"
    '"We found that accuracy rises\nwith model size."\n'
    f"@cite[2|{PAPER_B}]\n"
    '"Training cost grew superlinearly."\n'
)
CITATIONS = [
    {
        "key": 1,
        "paper_id": PAPER_A,
        "reference": '"We found that accuracy rises with model size."',
    },
    {
        "key": 2,
        "paper_id": PAPER_B,
        "reference": '"Training cost grew superlinearly."',
    },
]


def stream(text: str, chunk_size: int) -> tuple[str, list[list[dict]]]:
    """The prose and the reference lists an answer yields when it arrives in
    chunks of the given size."""
    answer = AnswerStream(CitationHandler.parse_multi_paper_evidence_block)
    events = []
    for start in range(0, len(text), chunk_size):
        events += answer.feed(text[start : start + chunk_size])
    events += answer.finish()
    return (
        "".join(e["content"] for e in events if e["type"] == "content"),
        [e["content"]["citations"] for e in events if e["type"] == "references"],
    )


class EvidenceBlockTest(unittest.TestCase):
    def test_each_citation_names_its_paper_and_keeps_its_quote_whole(self):
        self.assertEqual(
            CitationHandler.parse_multi_paper_evidence_block(BLOCK), CITATIONS
        )

    def test_a_marker_naming_no_paper_drops_only_its_own_citation(self):
        # It cannot be linked to a passage, and must not run its text into the
        # citation before it.
        block = BLOCK + '@cite[3]\n"A quote from who knows where."\n'

        self.assertEqual(
            CitationHandler.parse_multi_paper_evidence_block(block), CITATIONS
        )

    def test_a_line_of_punctuation_inside_a_quote_is_part_of_it(self):
        block = f'@cite[1|{PAPER_A}]\n"Accuracy rose\n-\nmost at small sizes."\n'

        (citation,) = CitationHandler.parse_multi_paper_evidence_block(block)

        self.assertEqual(
            citation["reference"], '"Accuracy rose - most at small sizes."'
        )


class AnswerStreamTest(unittest.TestCase):
    def test_the_block_is_split_out_wherever_the_chunks_fall(self):
        answer = f"{PROSE}---EVIDENCE---{BLOCK}---END-EVIDENCE---"

        # From a delimiter cut at every point to the whole answer in a chunk.
        for chunk_size in range(1, len(answer) + 1):
            with self.subTest(chunk_size=chunk_size):
                self.assertEqual(stream(answer, chunk_size), (PROSE, [CITATIONS]))

    def test_prose_after_the_block_is_streamed_once(self):
        closing = "\n\nBoth papers call for larger replications before this is settled."
        answer = f"{PROSE}---EVIDENCE---{BLOCK}---END-EVIDENCE---{closing}"

        for chunk_size in (7, 40, len(answer)):
            with self.subTest(chunk_size=chunk_size):
                self.assertEqual(
                    stream(answer, chunk_size), (PROSE + closing, [CITATIONS])
                )

    def test_a_block_the_stream_ends_inside_keeps_what_arrived(self):
        # Cut mid-quote, and again partway through the closing delimiter.
        mid_quote = f"{PROSE}---EVIDENCE---{BLOCK}".removesuffix(' superlinearly."\n')
        mid_delimiter = f"{PROSE}---EVIDENCE---{BLOCK}---END-EVID"

        prose, (cut,) = stream(mid_quote, 16)
        self.assertEqual(prose, PROSE)
        self.assertEqual(cut[0], CITATIONS[0])
        self.assertEqual(cut[1]["reference"], '"Training cost grew')
        self.assertEqual(stream(mid_delimiter, 16), (PROSE, [CITATIONS]))

    def test_an_answer_streamed_again_starts_clean(self):
        answer = AnswerStream(CitationHandler.parse_multi_paper_evidence_block)
        answer.feed(f"An abandoned attempt [^1].\n---EVIDENCE---\n@cite[1|{PAPER_B}]")
        answer.reset()

        events = answer.feed(f"{PROSE}---EVIDENCE---{BLOCK}---END-EVIDENCE---")
        events += answer.finish()

        self.assertEqual(
            events,
            [
                {"type": "content", "content": PROSE},
                {"type": "references", "content": {"citations": CITATIONS}},
            ],
        )


if __name__ == "__main__":
    unittest.main()
