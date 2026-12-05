"""Computed data-table columns: a model writes a script, the sandbox runs it
against a snapshot of the extracted table, and its output becomes cells.

The model provider and the sandbox service are the fakes. The scripts here
stand for what the model writes, and they run for real (see tests/sandbox.py),
so what the application reads back is what a script actually printed, wrote or
raised.
"""

import unittest
from unittest import mock

from app.helpers import compute_agent
from app.helpers.compute_agent import (
    OUTPUT_PATH,
    TABLE_PATH,
    ComputeAgentError,
    run_computed_columns,
    serialize_table,
)
from app.schemas.responses import (
    CellEntry,
    ComputedColumnSpec,
    DataTableCellValue,
    DataTableRow,
    ResponseCitation,
)
from tests.sandbox import local_sandbox, script_writer

COLUMN = "Accuracy fraction"


def writes(columns: str, warnings: str = "[]") -> str:
    """A script that writes this output, given as Python source."""
    return (
        "import json\n"
        f'json.dump({{"columns": {columns}, "warnings": {warnings}}}, '
        f'open("{OUTPUT_PATH}", "w"))'
    )


# Reads each paper's accuracy off the table and reports it as a fraction.
FRACTION = f"""import json, re

table = json.load(open("{TABLE_PATH}"))
column, warnings = {{}}, []
for row in table["rows"]:
    stated = re.search(r"[\\d.]+", row["cells"]["Accuracy"]["value"])
    column[row["paper_id"]] = float(stated.group()) / 100 if stated else None
    if not stated:
        warnings.append(row["paper_title"] + ": accuracy not reported")
print("computed", sum(v is not None for v in column.values()), "of", len(column))
json.dump(
    {{"columns": {{"{COLUMN}": column}}, "warnings": warnings}},
    open("{OUTPUT_PATH}", "w"),
)"""


def cell(value: str) -> DataTableCellValue:
    return DataTableCellValue(
        value=value, citations=[ResponseCitation(text=f"quote for {value}", index=1)]
    )


class TestSerializeTable(unittest.TestCase):
    def test_the_script_is_given_the_declared_inputs_and_not_their_citations(self):
        scores = [
            CellEntry(value="80.65", key="GPT-4", citations=[]),
            CellEntry(value="41.94", key="GPT-3.5", citations=[]),
        ]
        row = DataTableRow(
            paper_id="p1",
            values={
                "Accuracy": cell("56.9%"),
                "Year": cell("2021"),
                "Scores": DataTableCellValue(
                    value="80.65, 41.94", citations=[], entries=scores
                ),
            },
        )

        # F1 is a declared input this paper has no cell for.
        snapshot = serialize_table(
            [row], ["Accuracy", "F1", "Scores"], {"p1": "Paper One"}
        )

        self.assertEqual(
            snapshot,
            {
                "rows": [
                    {
                        "paper_id": "p1",
                        "paper_title": "Paper One",
                        "cells": {
                            "Accuracy": {"value": "56.9%"},
                            "Scores": {
                                "value": "80.65, 41.94",
                                "entries": [
                                    {"key": "GPT-4", "value": "80.65"},
                                    {"key": "GPT-3.5", "value": "41.94"},
                                ],
                            },
                        },
                    }
                ]
            },
        )


class TestRunComputedColumns(unittest.TestCase):
    def setUp(self):
        self.rows = [
            DataTableRow(paper_id="p1", values={"Accuracy": cell("56.9%")}),
            DataTableRow(paper_id="p2", values={"Accuracy": cell("not reported")}),
        ]
        self.specs = [
            ComputedColumnSpec(
                label=COLUMN, spec="accuracy as a fraction of 1", inputs=["Accuracy"]
            )
        ]

    def compute(self, *scripts: str):
        """Run the columns with the model writing these scripts in turn."""
        with local_sandbox() as sandboxes, script_writer(*scripts) as writer:
            try:
                provenance = run_computed_columns(
                    self.rows, self.specs, {"p1": "One", "p2": "Two"}
                )
            finally:
                self.assertEqual([sandbox.killed for sandbox in sandboxes], [True])
        return provenance, writer

    def computed(self) -> list[str]:
        return [row.values[COLUMN].value for row in self.rows]

    def test_the_script_computes_the_cells_from_the_table_snapshot(self):
        provenance, _ = self.compute(FRACTION)

        self.assertEqual(self.computed(), ["0.569", "N/A"])
        self.assertEqual(self.rows[0].values[COLUMN].citations, [])
        # Enough to review the computation, or run it again.
        self.assertEqual(
            provenance,
            {
                "version": 1,
                "specs": [spec.model_dump() for spec in self.specs],
                "inputs_snapshot": {
                    "rows": [
                        {
                            "paper_id": "p1",
                            "paper_title": "One",
                            "cells": {"Accuracy": {"value": "56.9%"}},
                        },
                        {
                            "paper_id": "p2",
                            "paper_title": "Two",
                            "cells": {"Accuracy": {"value": "not reported"}},
                        },
                    ]
                },
                "script": FRACTION,
                "stdout": "computed 1 of 2\n",
                "warnings": ["Two: accuracy not reported"],
                "attempts": 1,
            },
        )

    def test_a_value_is_shown_as_text_and_a_missing_one_as_not_available(self):
        self.compute(
            writes(f'{{"{COLUMN}": {{"p1": "see note", "p2": float("nan")}}}}')
        )

        self.assertEqual(self.computed(), ["see note", "N/A"])

    def test_a_script_that_fails_is_sent_back_with_what_went_wrong(self):
        crashes = f'import json\njson.load(open("{TABLE_PATH}"))["rows"][0]["Accuracy"]'
        mislabels = writes('{"Accuracy": {"p1": 0.569}}')

        provenance, writer = self.compute(crashes, mislabels, FRACTION)

        self.assertEqual((provenance["attempts"], provenance["script"]), (3, FRACTION))
        self.assertEqual(self.computed(), ["0.569", "N/A"])
        _, after_crash, after_mislabel = writer.asked
        self.assertIn(crashes, after_crash)
        self.assertIn("KeyError: 'Accuracy'", after_crash)
        self.assertIn(mislabels, after_mislabel)
        self.assertIn(f"missing requested column(s): {COLUMN}", after_mislabel)

    def test_output_an_earlier_script_left_does_not_pass_for_a_later_ones(self):
        writes_then_crashes = (
            writes(f'{{"{COLUMN}": {{"p1": 0.1}}}}') + '\nraise ValueError("late")'
        )
        writes_nothing = "print('done')"

        provenance, writer = self.compute(writes_then_crashes, writes_nothing, FRACTION)

        self.assertEqual((provenance["attempts"], provenance["script"]), (3, FRACTION))
        self.assertEqual(self.computed(), ["0.569", "N/A"])
        self.assertIn(f"wrote no {OUTPUT_PATH}", writer.asked[2])

    def test_no_usable_script_leaves_the_table_without_the_column(self):
        not_an_object = f'open("{OUTPUT_PATH}", "w").write("[1, 2]")'
        not_per_paper = writes(f'{{"{COLUMN}": 0.569}}')
        crashes = 'raise RuntimeError("no idea")'

        with self.assertRaisesRegex(ComputeAgentError, "3 attempt.*no idea"):
            self.compute(not_an_object, not_per_paper, crashes)

        self.assertNotIn(COLUMN, self.rows[0].values)

    def test_a_script_that_runs_too_long_is_stopped(self):
        hangs = "import time\ntime.sleep(60)"

        with mock.patch.object(compute_agent, "SCRIPT_TIMEOUT_SECONDS", 0.2):
            with self.assertRaisesRegex(ComputeAgentError, "did not finish within"):
                self.compute(hangs, hangs, hangs)

    def test_values_for_papers_not_in_the_table_are_ignored_with_a_warning(self):
        provenance, _ = self.compute(
            writes(f'{{"{COLUMN}": {{"p1": 0.569, "ghost": 1.0}}}}')
        )

        self.assertEqual(self.computed(), ["0.569", "N/A"])
        (warning,) = provenance["warnings"]
        self.assertIn("ghost", warning)

    def test_without_a_sandbox_key_nothing_is_run(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            with local_sandbox() as sandboxes:
                with self.assertRaises(ComputeAgentError):
                    run_computed_columns(self.rows, self.specs)

        self.assertEqual(sandboxes, [])


if __name__ == "__main__":
    unittest.main()
