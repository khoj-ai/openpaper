"""Compaction is an optimization, not a step the turn depends on.

Evidence compaction degrades to truncated evidence when the model's reply
cannot be used. The model call itself sits inside the same guard as its
parsing, so a provider outage at that one moment does not fail the whole turn
after all the evidence has already been gathered.
"""

import unittest
from types import SimpleNamespace

from app.llm.evidence_operations import EvidenceOperations
from app.schemas.message import EvidenceCollection
from google.genai import errors as genai_errors


def overloaded(**kwargs):
    raise genai_errors.ServerError(
        503, {"error": {"code": 503, "status": "UNAVAILABLE", "message": "busy"}}
    )


class CompactionDegradesTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.operations = EvidenceOperations.__new__(EvidenceOperations)
        self.operations.generate_content = overloaded
        self.user = SimpleNamespace(id="user-1")

    async def test_evidence_is_truncated_when_the_compaction_model_is_down(self):
        collection = EvidenceCollection()
        collection.add_evidence("p1", ["a long passage " * 100])

        async for _ in self.operations.compact_evidence(collection, "q", self.user):
            pass

        self.assertTrue(collection.is_compacted)
        (summary,) = collection.get_evidence_dict()["p1"]
        self.assertTrue(summary.startswith("(summarized)"))


if __name__ == "__main__":
    unittest.main()
