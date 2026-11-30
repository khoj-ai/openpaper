"""What metadata recovery writes back to a paper. Its findings come from a
model reading web pages, so a DOI must be one, and must be this paper's."""

import unittest
from types import SimpleNamespace

from app.database.models import Paper
from app.llm.citation_recovery import MetadataRecoveryAgent


class NoOpSession:
    def add(self, _):
        pass

    def commit(self):
        pass

    def refresh(self, _):
        pass


def recovered(paper: Paper, **findings) -> dict:
    agent = MetadataRecoveryAgent.__new__(MetadataRecoveryAgent)
    return agent._write_back(
        NoOpSession(),  # type: ignore[arg-type]
        paper,
        {"source_url": "https://example.com/paper", **findings},
        0.9,
        SimpleNamespace(id=paper.user_id),  # type: ignore[arg-type]
        [],
    )


class WriteBackTest(unittest.TestCase):
    def test_only_a_doi_is_written_as_one(self):
        paper = Paper(user_id="u1", title="A Study", field_provenance={})
        filled = recovered(paper, doi="not found", journal="Nature")
        self.assertEqual(filled, {"journal": "Nature"})

        paper = Paper(user_id="u1", title="A Study", field_provenance={})
        filled = recovered(paper, doi="https://doi.org/10.1038/S41586-021-1")
        self.assertEqual(filled, {"doi": "10.1038/S41586-021-1"})

    def test_findings_for_another_doi_are_not_this_papers(self):
        paper = Paper(
            user_id="u1", title="A Study", doi="10.1038/abc", field_provenance={}
        )
        filled = recovered(paper, doi="10.1126/xyz", journal="Science")
        self.assertEqual((filled, paper.journal), ({}, None))

        # The same DOI, however it is written, is this paper's.
        filled = recovered(paper, doi="https://doi.org/10.1038/ABC", journal="Nature")
        self.assertEqual(filled, {"journal": "Nature"})


if __name__ == "__main__":
    unittest.main()
