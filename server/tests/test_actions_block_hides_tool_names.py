"""The answering model gets a request that declares no tools.

`describe_actions()` is the one place the gathering loop's activity crosses
into that request, so it is the one place a tool name could reach it. A model
that reads a tool's name there can take it as an offer and answer with a
function call no tool is declared for, which the provider ends as a malformed
call: a blank turn for the user.
"""

import unittest

from app.llm.tools.file_tools import (
    read_abstract_function,
    read_file_function,
    search_all_files_function,
    search_file_function,
    view_file_function,
)
from app.schemas.message import EvidenceCollection
from app.schemas.responses import ToolCall

GATHERING_TOOL_NAMES = [
    tool["name"]
    for tool in (
        read_abstract_function,
        read_file_function,
        search_all_files_function,
        search_file_function,
        view_file_function,
    )
]


def _collection(*tool_names: str, evidence: bool = False) -> EvidenceCollection:
    collection = EvidenceCollection()
    for name in tool_names:
        collection.previous_tool_calls.append(ToolCall(name=name, args={"query": "q"}))
    if evidence:
        collection.add_evidence("paper-1", ["Section 4.2 describes the setup."])
    return collection


class ActionsBlockHidesToolNamesTest(unittest.TestCase):
    def test_no_tool_name_reaches_the_answering_model(self):
        for name in GATHERING_TOOL_NAMES:
            for has_evidence in (False, True):
                with self.subTest(tool=name, evidence=has_evidence):
                    actions = _collection(
                        name, evidence=has_evidence
                    ).describe_actions()
                    self.assertIsNotNone(actions)
                    self.assertNotIn(name, str(actions))


if __name__ == "__main__":
    unittest.main()
