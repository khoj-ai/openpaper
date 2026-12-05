"""Chart artifacts, from a request to cited points.

Tests are grouped by the property they guard: a paper's absence from a chart is
explained, the same evidence yields the same chart, each paper is read on its
own, and a paper reporting several entities contributes several points.

The model's replies are supplied by each test. Papers are served at the paper
lookup and the S3 download, except in the last class, which plans and gathers
evidence over a project's papers in Postgres. Code bound for the sandbox runs
locally (see tests/sandbox.py).
"""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import e2b
from app.database.crud.paper_crud import paper_crud
from app.database.models import Paper, Project, ProjectPaper, ProjectRole, ProjectRoles
from app.helpers.compute_agent import OUTPUT_PATH, TABLE_PATH
from app.helpers.s3 import s3_service
from app.helpers.unit_conversion import HARNESS, is_identity, shape_error
from app.llm.chart_operations import ChartOperations
from app.llm.chart_operations.quantities import parse_quantity
from app.llm.provider import LLMResponse
from app.schemas.chart import ChartCalculation, ChartField, ChartPlan
from app.schemas.responses import ToolCall
from app.schemas.user import CurrentUser
from tests.db import DatabaseTestCase
from tests.sandbox import LocalSandbox, local_sandbox, script_writer


def reply(text: str = "", tool_calls: list[ToolCall] | None = None) -> LLMResponse:
    return LLMResponse(text=text, model="m", provider="gemini", tool_calls=tool_calls)


class StubChartOperations(ChartOperations):
    """Chart operations with the model's replies supplied by the test: its
    structured output as JSON text, or a whole turn. The last reply repeats,
    so one extraction result answers every paper's call, and each call is kept.
    """

    def __init__(self, *replies: str | LLMResponse):
        self.replies = list(replies)
        self.calls: list[dict] = []

    def generate_content(self, **kwargs):
        self.calls.append(kwargs)
        answer = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        return answer if isinstance(answer, LLMResponse) else reply(answer)

    @property
    def last_prompt(self) -> str:
        return prompt_text(self.calls[-1])


def prompt_text(call: dict) -> str:
    """The text a call carried, ignoring the attached document."""
    return "".join(
        part.text for part in call["contents"] if getattr(part, "type", "") != "file"
    )


def documents(call: dict) -> list:
    return [part for part in call["contents"] if getattr(part, "type", "") == "file"]


def simple_plan(
    x_key: str = "benchmark",
    y_key: str = "score",
    calculation: ChartCalculation | None = None,
) -> ChartPlan:
    fields = [ChartField(key=x_key, label=x_key.replace("_", " ").title())]
    if not calculation:
        fields.append(ChartField(key=y_key, label=y_key.replace("_", " ").title()))
    return ChartPlan(
        title="Test chart",
        chart_type="bar",
        x=ChartField(key=x_key, label=x_key.replace("_", " ").title()),
        y=ChartField(key=y_key, label=y_key.replace("_", " ").title()),
        fields=fields,
        calculation=calculation,
    )


def mentioning(plan: ChartPlan, *paper_ids: str) -> dict[str, list[str]]:
    """Gathered text in which each of these papers names the plan's fields,
    which is what gets a paper read."""
    fields = [plan.x, plan.y, *([plan.series] if plan.series else []), *plan.fields]
    line = "4: " + ", ".join(dict.fromkeys(field.label for field in fields))
    return {paper_id: [line] for paper_id in paper_ids}


# Outside a project a paper is looked up by its id and its PDF downloaded from
# S3. Every paper has a stored PDF unless a test says otherwise.
DB = {"current_user": SimpleNamespace(), "db": SimpleNamespace(), "project_id": None}


def stored_paper(db, id, user=None):
    return SimpleNamespace(title=f"Paper {id}", s3_object_key=f"{id}.pdf")


_patches = [
    patch.object(paper_crud, "get", stored_paper),
    patch.object(s3_service, "download_bytes", return_value=b"%PDF-1.4"),
]


def setUpModule():
    for patcher in _patches:
        patcher.start()


def tearDownModule():
    for patcher in _patches:
        patcher.stop()


SCORE_BY_BENCHMARK = json.dumps(
    {
        "candidates": [
            {
                "title": "Score by benchmark",
                "chart_type": "bar",
                "x": {"key": "benchmark", "label": "Benchmark"},
                "y": {"key": "score", "label": "Score"},
                "fields": [],
            }
        ]
    }
)


def records_json(*records: dict) -> str:
    return json.dumps({"records": list(records)})


def record(paper_id: str, title: str, **values: tuple[str, ...]) -> dict:
    """One model-emitted record.

    Each value is (value, quote) and optionally the unit the paper stated, the
    conversion the extractor proposed, and its note, in that order.
    """
    return {
        "paper_id": paper_id,
        "paper_title": title,
        "values": {
            key: dict(
                zip(
                    ("value", "quote", "unit", "conversion", "conversion_note"),
                    stated,
                ),
            )
            for key, stated in values.items()
        },
    }


def point(paper_id: str, benchmark: str, score: str, quote: str) -> dict:
    """A record for the default plan: one benchmark's score, from one quote."""
    return record(paper_id, "?", benchmark=(benchmark, quote), score=(score, quote))


# Stands for the script the model writes for "hits / total": the sandbox runs
# it against the table of extracted inputs, one row per chart point.
RATIO = f"""import json

table = json.load(open("{TABLE_PATH}"))
ratios = {{
    row["paper_id"]: float(row["cells"]["hits"]["value"])
    / float(row["cells"]["total"]["value"])
    for row in table["rows"]
}}
json.dump(
    {{"columns": {{"hit_ratio": ratios}}, "warnings": ["totals are task counts"]}},
    open("{OUTPUT_PATH}", "w"),
)"""


class TestChartRecords(unittest.TestCase):
    """What the extractor returns becomes the chart; the pipeline decides
    which papers those records may speak for, and reports the rest."""

    def test_every_returned_record_is_plotted_and_the_rest_reported(self):
        artifact = StubChartOperations(
            records_json(
                point("one", "A", "91", "accuracy was 91%"),
                point("two", "B", "80", "invented sentence"),
            )
        ).build_chart_artifact(
            prompt="chart scores",
            plan=simple_plan(),
            evidence=mentioning(simple_plan(), "one", "two"),
            papers=[
                ("one", "Paper one"),
                ("two", "Paper two"),
                ("three", "Paper three"),
            ],
            **DB,
        )

        assert artifact is not None
        self.assertEqual(artifact.coverage.included_paper_ids, ["one", "two"])
        # Only the paper the extractor said nothing about is reported as a gap.
        self.assertEqual(set(artifact.coverage.excluded), {"three"})

    def test_one_paper_can_contribute_several_named_entities(self):
        artifact = StubChartOperations(
            records_json(
                point(
                    "paper-1",
                    "AssistantBench",
                    "33",
                    "AssistantBench contains 33 tasks",
                ),
                point(
                    "paper-1", "TAU-bench", "50", "TAU-bench Airline contains 50 tasks"
                ),
            )
        ).build_chart_artifact(
            prompt="Chart benchmark size",
            plan=simple_plan(),
            evidence=mentioning(simple_plan(), "paper-1"),
            papers=[("paper-1", "Chain of Thought")],
            **DB,
        )

        assert artifact is not None
        self.assertTrue(StubChartOperations.is_chart_ready(artifact))
        self.assertEqual(
            [r.values["score"].value for r in artifact.records], ["33", "50"]
        )


class TestValuesAreParsedOnce(unittest.TestCase):
    """The number a chart plots is parsed once, on the server, and stored
    beside the value as the paper printed it, so every surface that orders or
    draws a point reads the same number.
    """

    def test_the_leading_number_is_the_value_and_the_rest_is_annotation(self):
        for raw, expected in [
            ("56.5", (56.5, "")),
            ("1,234", (1234.0, "")),
            ("2.5e-3", (0.0025, "")),
            ("\u22120.42", (-0.42, "")),
            ("12%", (12.0, "%")),
            # A unit is read off the text only when it is punctuation stuck to
            # the digits. A word is left alone, because nothing here can tell
            # "ms" from "patients" and the extractor states the unit anyway.
            ("4900 ms", (4900.0, "")),
            ("4.9 seconds", (4.9, "")),
            # A confidence interval is annotation, not a unit.
            ("1.5 (95% CI 1.1\u20139.4)", (1.5, "")),
            ("1.5 \u00b1 0.2", (1.5, "")),
            # A noun the sentence carried along is not a unit either.
            ("33 patients", (33.0, "")),
            ("8.4 mg/dL", (8.4, "mg/dl")),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(tuple(parse_quantity(raw)), expected)

    def test_a_bound_is_not_a_value(self):
        """ "p < 0.001" is a bound. Drawing it as a bar of 0.001 states
        something the study never claimed."""
        for raw in ["p < 0.001", "\u2264 0.05", "> 100", "N/A", ""]:
            with self.subTest(raw=raw):
                self.assertIsNone(parse_quantity(raw).number)

    def test_the_parsed_number_is_stored_on_the_record(self):
        artifact = StubChartOperations(
            records_json(
                point("paper-1", "A", "2.5e-3", "a rate of 2.5e-3"),
            )
        ).build_chart_artifact(
            prompt="chart scores",
            plan=simple_plan(),
            evidence=mentioning(simple_plan(), "paper-1"),
            papers=[("paper-1", "Study")],
            **DB,
        )

        assert artifact is not None
        plotted = [r for r in artifact.records if not r.exclusion_reason]
        self.assertEqual(plotted[0].values["score"].number, 0.0025)
        self.assertEqual(plotted[0].values["score"].value, "2.5e-3")

    def test_an_unplottable_value_is_excluded_with_its_own_words(self):
        artifact = StubChartOperations(
            records_json(
                point("paper-1", "A", "p < 0.001", "significant at p < 0.001"),
            )
        ).build_chart_artifact(
            prompt="chart scores",
            plan=simple_plan(),
            evidence=mentioning(simple_plan(), "paper-1"),
            papers=[("paper-1", "Study")],
            **DB,
        )

        assert artifact is not None
        self.assertFalse([r for r in artifact.records if not r.exclusion_reason])
        reason = artifact.records[0].exclusion_reason or ""
        self.assertIn("p < 0.001", reason)
        self.assertIn("no plottable value", reason)


class TestAConversionIsShapeChecked(unittest.TestCase):
    """A conversion is model-authored code, so its shape is a contract.

    The sandbox is the security boundary; this is the check that keeps a
    conversion from being something other than one lambda of one number, which
    would break the harness for every value rather than for its own.
    """

    def test_a_lambda_of_one_argument_is_what_a_conversion_is(self):
        for conversion in [
            "lambda v: v",
            "lambda v: v / 1000",
            "lambda value: value * 9 / 5 + 32",
            "lambda v: math.log10(v)",
        ]:
            with self.subTest(conversion=conversion):
                self.assertEqual(shape_error(conversion), "")

    def test_anything_else_is_refused(self):
        for conversion in [
            "",
            "   ",
            "v / 1000",
            "divide by 1000",
            "import os",
            "lambda: 1",
            "lambda a, b: a / b",
            "lambda *v: v",
            "lambda v=2: v",
        ]:
            with self.subTest(conversion=conversion):
                self.assertNotEqual(shape_error(conversion), "")

    def test_returning_the_argument_untouched_is_recognised(self):
        """Most papers already report in the plan's unit, and the sandbox is
        not worth reaching for a chart with no conversion to do."""
        self.assertTrue(is_identity("lambda v: v"))
        self.assertTrue(is_identity("lambda value: value"))
        self.assertFalse(is_identity("lambda v: v / 1000"))
        self.assertFalse(is_identity("lambda v: 1"))
        self.assertFalse(is_identity("not a lambda"))


class TestValuesReachThePlansUnit(unittest.TestCase):
    """One field is one unit, and the plan is what names it.

    A study's 4.9 s and the next's 4900 ms are the same latency. The plan
    declares the unit the chart is drawn in; the extractor, holding the paper,
    proposes the arithmetic that gets that paper's number there; the sandbox
    runs it. No table of known conversions limits what a corpus may measure.

    The sandbox here runs the application's harness for real (see
    tests/sandbox.py), so each lambda is evaluated the way it is in production.
    """

    def _artifact(self, plan, *values, unreachable=None):
        """The chart of one study per stated value, and the sandboxes it took."""
        with local_sandbox(unreachable) as sandboxes:
            artifact = StubChartOperations(
                records_json(
                    *(
                        record(
                            f"paper-{n}",
                            f"Study {n}",
                            benchmark=(f"Run {n}", f"took {stated[0]}"),
                            score=stated,
                        )
                        for n, stated in enumerate(values)
                    )
                )
            ).build_chart_artifact(
                prompt="chart latency",
                plan=plan,
                evidence={
                    f"paper-{n}": ["4: benchmark run score"] for n in range(len(values))
                },
                papers=[(f"paper-{n}", f"Study {n}") for n in range(len(values))],
                **DB,
            )
        assert artifact is not None
        return artifact, sandboxes

    @staticmethod
    def _plan(label: str, unit: str) -> ChartPlan:
        plan = simple_plan()
        plan.y = ChartField(key="score", label=label, unit=unit)
        plan.fields = [plan.x, plan.y]
        return plan

    @staticmethod
    def _plotted(artifact) -> dict[str, float]:
        return {
            r.paper_title: r.values["score"].number
            for r in artifact.records
            if not r.exclusion_reason
        }

    def test_a_paper_in_another_unit_is_converted_to_the_plans(self):
        artifact, (sandbox,) = self._artifact(
            self._plan("Latency", "s"),
            ("4.9", "took 4.9 s", "s", "lambda v: v"),
            ("4900", "took 4900 ms", "ms", "lambda v: v / 1000"),
        )

        self.assertEqual(self._plotted(artifact), {"Study 0": 4.9, "Study 1": 4.9})
        # The quote has to keep matching what the paper printed, so the value
        # is the paper's and only the number moved.
        converted = artifact.records[1].values["score"]
        self.assertEqual((converted.value, converted.unit), ("4900", "ms"))
        self.assertIn("1 value converted from ms to s", artifact.warnings)
        self.assertTrue(sandbox.killed)

    def test_the_conversion_is_whatever_arithmetic_the_extractor_proposes(self):
        """An offset, or a function from `math`, works as a scale factor does."""
        artifact, _ = self._artifact(
            self._plan("Temperature", "°F"),
            ("100", "at 100 °C", "°C", "lambda v: v * 9 / 5 + 32"),
            ("50", "at 50 °F", "°F", "lambda v: v"),
            ("4", "at 10^4 °F", "log10 °F", "lambda v: math.pow(10, v)"),
        )

        self.assertEqual(
            self._plotted(artifact),
            {"Study 0": 212.0, "Study 1": 50.0, "Study 2": 10000.0},
        )

    def test_a_chart_with_nothing_to_convert_starts_no_sandbox(self):
        artifact, sandboxes = self._artifact(
            self._plan("Latency", "s"),
            ("4.9", "took 4.9 s", "s", "lambda v: v"),
            ("3.2", "took 3.2 s", "s", "lambda v: v"),
        )

        self.assertEqual(sandboxes, [])
        self.assertIsNone(artifact.conversions)
        self.assertEqual(self._plotted(artifact), {"Study 0": 4.9, "Study 1": 3.2})

    def test_a_withheld_conversion_excludes_the_point_in_the_extractors_words(self):
        """Withholding is how the extractor says a number cannot be expressed
        in the plan's unit, and its note is the reader's explanation."""
        artifact, _ = self._artifact(
            self._plan("Latency", "s"),
            ("4.9", "took 4.9 s", "s", "lambda v: v"),
            (
                "8.4",
                "8.4 mg/dL of it",
                "mg/dL",
                "",
                "A concentration is not a latency",
            ),
        )

        self.assertEqual(self._plotted(artifact), {"Study 0": 4.9})
        self.assertEqual(
            artifact.coverage.excluded["paper-1"], "A concentration is not a latency"
        )

    def test_a_conversion_that_cannot_be_applied_costs_its_own_point_only(self):
        artifact, _ = self._artifact(
            self._plan("Latency", "s"),
            ("4900", "took 4900 ms", "ms", "lambda v: v / 1000"),
            # Not a lambda, so it is never sent.
            ("4900", "took 4900 ms", "ms", "divide it by a thousand"),
            # Sent, and fails or misbehaves inside the harness.
            ("4900", "took 4900 ms", "ms", "lambda v: v / 0"),
            ("4900", "took 4900 ms", "ms", "lambda v: v * float('inf')"),
            ("4900", "took 4900 ms", "ms", "lambda v: open('/etc/hosts') and v"),
        )

        self.assertEqual(self._plotted(artifact), {"Study 0": 4.9})
        for paper_id in ("paper-1", "paper-2", "paper-3", "paper-4"):
            self.assertIn("ms", artifact.coverage.excluded[paper_id])
        self.assertEqual(
            [
                bool(result["error"])
                for result in artifact.conversions["results"].values()
            ],
            [False, True, True, True],
        )

    def test_an_unreachable_sandbox_excludes_the_points_that_needed_it(self):
        """A value left in milliseconds on an axis of seconds would be a bar
        a thousand times too long, so it is left off; the rest still chart."""
        artifact, _ = self._artifact(
            self._plan("Latency", "s"),
            ("4.9", "took 4.9 s", "s", "lambda v: v"),
            ("4900", "took 4900 ms", "ms", "lambda v: v / 1000"),
            unreachable=e2b.RateLimitException("too many sandboxes"),
        )

        self.assertEqual(self._plotted(artifact), {"Study 0": 4.9})
        self.assertIn("could not be run", artifact.coverage.excluded["paper-1"])
        (warning,) = artifact.warnings
        self.assertIn("too many sandboxes", warning)

    def test_a_sandbox_that_fails_to_shut_down_keeps_what_it_converted(self):
        def kill_then_fail(sandbox):
            shut_down(sandbox)
            raise e2b.TimeoutException("the sandbox was already gone")

        shut_down = LocalSandbox.kill
        with patch.object(LocalSandbox, "kill", kill_then_fail):
            artifact, _ = self._artifact(
                self._plan("Latency", "s"),
                ("4900", "took 4900 ms", "ms", "lambda v: v / 1000"),
            )

        self.assertEqual(self._plotted(artifact), {"Study 0": 4.9})

    def test_what_ran_is_kept_for_review(self):
        artifact, _ = self._artifact(
            self._plan("Latency", "s"),
            ("4900", "took 4900 ms", "ms", "lambda v: v / 1000"),
        )

        (key,) = artifact.conversions["results"]
        self.assertEqual(
            artifact.conversions,
            {
                "version": 1,
                "harness": HARNESS,
                "inputs": [
                    {"key": key, "number": 4900.0, "conversion": "lambda v: v / 1000"}
                ],
                "results": {key: {"number": 4.9, "error": ""}},
                "stdout": f"{key} 4900.0 -> 4.9 lambda v: v / 1000\n",
            },
        )


class TestAbsenceIsExplained(unittest.TestCase):
    """A chart implies completeness, so every gap needs a specific reason."""

    def test_read_and_empty_reads_differently_from_never_mentioned(self):
        artifact = StubChartOperations(records_json()).build_chart_artifact(
            prompt="chart scores",
            plan=simple_plan(),
            evidence={
                **mentioning(simple_plan(), "one"),
                "three": ["9: this paper is about something else entirely"],
            },
            papers=[("one", "Paper one"), ("two", "Paper two"), ("three", "Paper 3")],
            **DB,
        )

        assert artifact is not None
        self.assertEqual(artifact.coverage.searched_paper_ids, ["one", "two", "three"])
        self.assertEqual(artifact.coverage.included_paper_ids, [])
        self.assertIn("We read this paper", artifact.coverage.excluded["one"])
        self.assertIn("does not mention", artifact.coverage.excluded["two"])
        self.assertIn("does not mention", artifact.coverage.excluded["three"])

    def test_extraction_for_one_paper_cannot_speak_for_another(self):
        """Each call sees one paper. A record naming a different paper is not
        evidence about that paper — it is the model reusing its context."""
        artifact = StubChartOperations(
            records_json(
                point("two", "B", "80", "invented sentence"),
            )
        ).build_chart_artifact(
            prompt="chart scores",
            plan=simple_plan(),
            evidence=mentioning(simple_plan(), "one"),
            papers=[("one", "Paper one"), ("two", "Paper two")],
            **DB,
        )

        assert artifact is not None
        self.assertEqual(artifact.coverage.included_paper_ids, [])


class TestChartFailureReporting(unittest.TestCase):
    """A chart that cannot be built must say so, and say why."""

    def test_a_lone_grounded_point_is_still_a_chart(self):
        artifact = StubChartOperations(
            records_json(
                point("one", "A", "91", "accuracy was 91%"),
            )
        ).build_chart_artifact(
            prompt="chart scores",
            plan=simple_plan(),
            evidence=mentioning(simple_plan(), "one"),
            papers=[("one", "Paper one"), ("two", "Paper two")],
            **DB,
        )

        assert artifact is not None
        # One paper reporting the measure is a thin answer, not a failed one.
        self.assertTrue(StubChartOperations.is_chart_ready(artifact))
        self.assertEqual(artifact.coverage.included_paper_ids, ["one"])

    def test_no_grounded_points_is_not_a_chart(self):
        artifact = StubChartOperations(records_json()).build_chart_artifact(
            prompt="chart scores",
            plan=simple_plan(),
            evidence=mentioning(simple_plan(), "one"),
            papers=[("one", "Paper one"), ("two", "Paper two")],
            **DB,
        )

        assert artifact is not None
        self.assertFalse(StubChartOperations.is_chart_ready(artifact))
        message = StubChartOperations.chart_failure_message(artifact)
        self.assertIn("Score", message)
        self.assertIn("0 of 2 papers", message)

    def test_a_calculation_that_cannot_be_run_excludes_every_point_and_says_so(self):
        plan = simple_plan(
            y_key="ratio",
            calculation=ChartCalculation(
                label="ratio", spec="hits / total", inputs=["hits", "total"]
            ),
        )
        crashes = 'raise RuntimeError("cannot divide these")'
        with local_sandbox(), script_writer(crashes, crashes, crashes):
            artifact = StubChartOperations(
                records_json(
                    record(
                        "one",
                        "?",
                        benchmark=("A", "12 of 20 hits"),
                        hits=("12", "12 of 20 hits"),
                        total=("20", "12 of 20 hits"),
                    ),
                )
            ).build_chart_artifact(
                prompt="chart hit ratio",
                plan=plan,
                evidence=mentioning(plan, "one"),
                papers=[("one", "Paper one")],
                **DB,
            )

        assert artifact is not None
        self.assertEqual(artifact.coverage.included_paper_ids, [])
        self.assertFalse(StubChartOperations.is_chart_ready(artifact))
        (warning,) = artifact.warnings
        self.assertIn("cannot divide these", warning)


class TestChartPlanHygiene(unittest.TestCase):
    """The plan is the contract handed to the investigator and the extractor."""

    def test_series_survives_so_one_entity_can_be_measured_several_ways(self):
        """x=model, y=score, series=benchmark: without the series the same
        model appears once per benchmark with no way to tell them apart."""
        plan = (
            StubChartOperations(
                json.dumps(
                    {
                        "candidates": [
                            {
                                "title": "Score by model",
                                "chart_type": "bar",
                                "x": {"key": "model", "label": "Model"},
                                "y": {"key": "score", "label": "Score"},
                                "series": {"key": "benchmark", "label": "Benchmark"},
                                "fields": [],
                            }
                        ]
                    }
                )
            )
            .propose_chart_plan(
                "chart model scores per benchmark", [("one", "Paper one")]
            )
            .plan
        )

        assert plan is not None
        assert plan.series is not None
        self.assertEqual(plan.series.key, "benchmark")
        self.assertEqual({f.key for f in plan.fields}, {"model", "score", "benchmark"})

    def test_series_that_repeats_an_axis_is_dropped(self):
        plan = (
            StubChartOperations(
                json.dumps(
                    {
                        "candidates": [
                            {
                                "title": "Score by model",
                                "chart_type": "bar",
                                "x": {"key": "model", "label": "Model"},
                                "y": {"key": "score", "label": "Score"},
                                "series": {"key": "model", "label": "Model"},
                                "fields": [],
                            }
                        ]
                    }
                )
            )
            .propose_chart_plan("chart model scores", [("one", "Paper one")])
            .plan
        )

        assert plan is not None
        self.assertIsNone(plan.series)

    def test_derived_y_is_bound_to_the_y_field_key(self):
        plan = (
            StubChartOperations(
                json.dumps(
                    {
                        "candidates": [
                            {
                                "title": "Hit ratio",
                                "chart_type": "bar",
                                "x": {"key": "benchmark", "label": "Benchmark"},
                                "y": {"key": "hit_ratio", "label": "Hit ratio"},
                                "fields": [
                                    {"key": "hits", "label": "Hits"},
                                    {"key": "total", "label": "Total"},
                                ],
                                "calculation": {
                                    "label": "whatever",
                                    "spec": "hits / total",
                                    "inputs": ["hits", "total"],
                                },
                            }
                        ]
                    }
                )
            )
            .propose_chart_plan("chart hit ratio", [("one", "Paper one")])
            .plan
        )

        assert plan is not None
        assert plan.calculation is not None
        self.assertEqual(plan.calculation.label, plan.y.key)

    def test_unparseable_plan_returns_none(self):
        self.assertIsNone(
            StubChartOperations("not json at all")
            .propose_chart_plan("chart it", [("one", "P")])
            .plan
        )

    def test_a_planner_that_declines_says_why(self):
        """A request that pins to no axis is declined rather than given an
        invented one, and the planner's own words go back to the user."""
        proposal = StubChartOperations(
            json.dumps(
                {
                    "candidates": [],
                    "clarification": "Name the measure you want on the y axis.",
                }
            )
        ).propose_chart_plan("chart these papers", [("one", "P")])

        self.assertIsNone(proposal.plan)
        self.assertEqual(
            proposal.clarification, "Name the measure you want on the y axis."
        )

    def test_calculation_inputs_are_declared_as_extractable_fields(self):
        """The investigator is handed plan.fields as its search
        target. If a calculation reads primitives that never appear there, the
        investigator has no instruction to look for them, so whether they land
        in evidence depends on which synonyms the agent happened to try."""
        plan = (
            StubChartOperations(
                json.dumps(
                    {
                        "candidates": [
                            {
                                "title": "Effect size by sample size",
                                "chart_type": "scatter",
                                "x": {"key": "n_total", "label": "Sample size"},
                                "y": {"key": "cohens_d", "label": "Cohen's d"},
                                "fields": [{"key": "n_total", "label": "Sample size"}],
                                "calculation": {
                                    "label": "cohens_d",
                                    "spec": "standardised mean difference",
                                    "inputs": [
                                        "mean_t",
                                        "sd_t",
                                        "n_t",
                                        "mean_c",
                                        "sd_c",
                                        "n_c",
                                    ],
                                },
                            }
                        ]
                    }
                )
            )
            .propose_chart_plan("chart effect size against sample size", [("one", "P")])
            .plan
        )

        assert plan is not None
        assert plan.calculation is not None
        self.assertLessEqual(set(plan.calculation.inputs), {f.key for f in plan.fields})

    def test_the_planner_is_told_what_the_conversation_established(self):
        """'Chart this relationship' names nothing without the prior turn.

        The turns ride in as conversation history, the same way every other
        chat call passes them, rather than being flattened into the prompt."""
        turns = [
            SimpleNamespace(
                role="assistant", content="Six papers inspect maternal fever"
            )
        ]
        stub = StubChartOperations(SCORE_BY_BENCHMARK)
        with patch(
            "app.llm.chart_operations.planning.message_crud.get_conversation_messages",
            return_value=turns,
        ):
            stub.propose_chart_plan(
                "can you create a chart that illustrates this relationship quantitatively?",
                [("p1", "Paper 1")],
                conversation_id="11111111-1111-1111-1111-111111111111",
                current_user=SimpleNamespace(),
                db=SimpleNamespace(),
            )
        self.assertEqual(stub.calls[-1]["history"], turns)


class TestRecordIdentity(unittest.TestCase):
    """A chart point is one named entity, not one paper.

    A paper reporting three benchmarks yields three points sharing one
    paper_id, each with its own identity, position and derived value.
    """

    def test_a_paper_with_one_point_plotted_is_included_whatever_else_it_reported(
        self,
    ):
        artifact = StubChartOperations(
            records_json(
                point(
                    "paper-1",
                    "AssistantBench",
                    "33",
                    "AssistantBench contains 33 tasks",
                ),
                point("paper-1", "MMLU", "p < 0.001", "MMLU differs at p < 0.001"),
            )
        ).build_chart_artifact(
            prompt="chart benchmark size",
            plan=simple_plan(),
            evidence=mentioning(simple_plan(), "paper-1"),
            papers=[("paper-1", "Chain of Thought")],
            **DB,
        )

        assert artifact is not None
        self.assertEqual(artifact.coverage.included_paper_ids, ["paper-1"])
        self.assertEqual(artifact.coverage.excluded, {})
        self.assertEqual(
            [bool(r.exclusion_reason) for r in artifact.records], [False, True]
        )

    def test_the_same_entity_extracted_twice_yields_one_point(self):
        artifact = StubChartOperations(
            records_json(
                point(
                    "paper-1",
                    "AssistantBench",
                    "33",
                    "AssistantBench contains 33 tasks",
                ),
                point(
                    "paper-1",
                    "AssistantBench",
                    "33",
                    "AssistantBench contains 33 tasks",
                ),
            )
        ).build_chart_artifact(
            prompt="chart benchmark size",
            plan=simple_plan(),
            evidence=mentioning(simple_plan(), "paper-1"),
            papers=[("paper-1", "Chain of Thought")],
            **DB,
        )

        assert artifact is not None
        plotted = [r for r in artifact.records if not r.exclusion_reason]
        self.assertEqual(len(plotted), 1)

    def test_point_order_does_not_depend_on_model_emission_order(self):
        forward = point(
            "paper-1", "AssistantBench", "33", "AssistantBench contains 33 tasks"
        )
        backward = point(
            "paper-1", "TAU-bench", "50", "TAU-bench Airline contains 50 tasks"
        )

        def build(*emitted):
            artifact = StubChartOperations(records_json(*emitted)).build_chart_artifact(
                prompt="chart benchmark size",
                plan=simple_plan(),
                evidence=mentioning(simple_plan(), "paper-1"),
                papers=[("paper-1", "Chain of Thought")],
                **DB,
            )
            assert artifact is not None
            return [
                r.values["benchmark"].value
                for r in artifact.records
                if not r.exclusion_reason
            ]

        self.assertEqual(build(forward, backward), build(backward, forward))

    def test_a_typeset_minus_sign_still_sorts_as_negative(self):
        """PDFs write a minus as U+2212, not as a hyphen.

        The sort key looks for a sign before comparing, so a number still
        wearing the typeset form parses as positive and a negative value lands
        on the wrong side of zero."""
        artifact = StubChartOperations(
            records_json(
                point("paper-1", "3.1", "10", "a shift of 3.1"),
                point("paper-1", "\u22125.2", "20", "a shift of \u22125.2"),
            )
        ).build_chart_artifact(
            prompt="chart score against shift",
            plan=simple_plan(),
            evidence=mentioning(simple_plan(), "paper-1"),
            papers=[("paper-1", "Study")],
            **DB,
        )

        assert artifact is not None
        plotted = [r for r in artifact.records if not r.exclusion_reason]
        self.assertEqual(
            [r.values["benchmark"].value for r in plotted], ["\u22125.2", "3.1"]
        )

    def test_each_entity_from_one_paper_gets_its_own_derived_value(self):
        """The script's output maps a row to a value, so each point is a row
        of its own; rows keyed by paper would overwrite one another."""
        plan = simple_plan(
            y_key="hit_ratio",
            calculation=ChartCalculation(
                label="hit_ratio", spec="hits / total", inputs=["hits", "total"]
            ),
        )
        with local_sandbox(), script_writer(RATIO):
            artifact = StubChartOperations(
                records_json(
                    record(
                        "paper-1",
                        "CoT",
                        benchmark=("AssistantBench", "AssistantBench: 12 of 33"),
                        hits=("12", "AssistantBench: 12 of 33"),
                        total=("33", "AssistantBench: 12 of 33"),
                    ),
                    record(
                        "paper-1",
                        "CoT",
                        benchmark=("TAU-bench", "TAU-bench: 25 of 50"),
                        hits=("25", "TAU-bench: 25 of 50"),
                        total=("50", "TAU-bench: 25 of 50"),
                    ),
                )
            ).build_chart_artifact(
                prompt="chart hit ratio by benchmark",
                plan=plan,
                evidence=mentioning(plan, "paper-1"),
                papers=[("paper-1", "Chain of Thought")],
                **DB,
            )

        assert artifact is not None
        self.assertEqual(
            [
                (r.values["benchmark"].value, r.values["hit_ratio"].value)
                for r in artifact.records
            ],
            [("AssistantBench", "0.363636"), ("TAU-bench", "0.5")],
        )
        self.assertEqual(artifact.records[0].values["hit_ratio"].number, 0.363636)
        # What the script did and what it warned of are kept with the chart.
        self.assertEqual(artifact.computation["script"], RATIO)
        self.assertEqual(artifact.warnings, ["totals are task counts"])

    def test_a_derived_value_is_computed_from_inputs_in_the_plans_units(self):
        """Conversion comes first: a calculation over numbers still in each
        paper's own unit is arithmetic over incomparable inputs."""
        plan = ChartPlan(
            title="Throughput by benchmark",
            chart_type="bar",
            x=ChartField(key="benchmark", label="Benchmark"),
            y=ChartField(key="hit_ratio", label="Tasks per second"),
            fields=[
                ChartField(key="benchmark", label="Benchmark"),
                ChartField(key="hits", label="Tasks"),
                ChartField(key="total", label="Duration", unit="s"),
            ],
            calculation=ChartCalculation(
                label="hit_ratio", spec="hits / total", inputs=["hits", "total"]
            ),
        )
        with local_sandbox(), script_writer(RATIO):
            artifact = StubChartOperations(
                records_json(
                    record(
                        "paper-1",
                        "CoT",
                        benchmark=("AssistantBench", "33 tasks in 6600 ms"),
                        hits=("33", "33 tasks in 6600 ms"),
                        total=(
                            "6600",
                            "33 tasks in 6600 ms",
                            "ms",
                            "lambda v: v / 1000",
                        ),
                    ),
                )
            ).build_chart_artifact(
                prompt="chart throughput by benchmark",
                plan=plan,
                evidence=mentioning(plan, "paper-1"),
                papers=[("paper-1", "Chain of Thought")],
                **DB,
            )

        assert artifact is not None
        self.assertEqual(artifact.records[0].values["hit_ratio"].number, 5.0)


class TestExtractionIsPerPaper(unittest.TestCase):
    """Extraction runs one call per paper, over that paper alone, so a large
    corpus cannot crowd out its tail and one failed call costs one paper.
    """

    def _big_corpus(self, papers=12, lines=200):
        roster = [(f"paper-{i}", f"Paper {i}") for i in range(papers)]
        evidence = {
            paper_id: [
                f"{n}: benchmark B{n} reports a score of {n} on the held-out split it evaluates"
                for n in range(lines)
            ]
            for paper_id, _ in roster
        }
        return roster, evidence

    def test_one_papers_failure_does_not_lose_the_chart(self):
        good = records_json(
            point("one", "A", "91", "accuracy was 91%"),
            point("three", "C", "72", "accuracy was 72%"),
        )

        class FlakyExtractor(StubChartOperations):
            def generate_content(self, **kwargs):
                if 'paper_id": "two"' in prompt_text(kwargs):
                    raise RuntimeError("provider exploded")
                return super().generate_content(**kwargs)

        artifact = FlakyExtractor(good).build_chart_artifact(
            prompt="chart scores",
            plan=simple_plan(),
            evidence=mentioning(simple_plan(), "one", "two", "three"),
            papers=[
                ("one", "Paper one"),
                ("two", "Paper two"),
                ("three", "Paper three"),
            ],
            **DB,
        )

        assert artifact is not None
        self.assertEqual(artifact.coverage.included_paper_ids, ["one", "three"])
        self.assertIn("two", artifact.coverage.excluded)
        self.assertTrue(StubChartOperations.is_chart_ready(artifact))

    def test_each_paper_is_read_in_its_own_bounded_call(self):
        roster, evidence = self._big_corpus()
        stub = StubChartOperations(records_json())
        stub.build_chart_artifact(
            prompt="chart examples per benchmark",
            plan=simple_plan(),
            evidence=evidence,
            papers=roster,
            **DB,
        )
        self.assertEqual(len(stub.calls), len(roster))
        self.assertTrue(
            all(len(documents(call)) == 1 for call in stub.calls),
            "one call carries one paper, so a large corpus cannot crowd out its tail",
        )
        largest = max(len(prompt_text(call)) for call in stub.calls)
        self.assertLess(largest, 60_000, "extraction context must be bounded per call")


class TestTheScreenDecidesWhatIsOpened(unittest.TestCase):
    """Retrieval's job is to say which papers are worth opening.

    Opening a PDF costs real money and a library holds hundreds, so the shallow
    question text search is good at — does this paper talk about this measure
    and this kind of entity — is the only one it is asked. It is deliberately
    generous: rejecting a paper that mentions neither is safe, and everything
    past that is the reader's job.
    """

    def test_a_paper_mentioning_neither_field_is_never_opened(self):
        stub = StubChartOperations(records_json())
        stub.build_chart_artifact(
            prompt="chart scores",
            plan=simple_plan(),
            evidence={
                "one": ["4: benchmark A reports a score of 91"],
                "two": ["9: this paper is about something else entirely"],
            },
            papers=[("one", "Paper one"), ("two", "Paper two")],
            **DB,
        )

        self.assertEqual(len(stub.calls), 1)
        self.assertIn("one", prompt_text(stub.calls[0]))

    def test_a_field_label_with_punctuation_is_matched_literally(self):
        """Labels are prose — "Lat. (s)", "Accuracy (%)" — and a label read as
        a regex either explodes or matches the wrong thing."""
        plan = simple_plan()
        plan.y = ChartField(key="latency", label="Lat. (s)")
        plan.fields = [plan.x, plan.y]
        stub = StubChartOperations(records_json())
        stub.build_chart_artifact(
            prompt="chart latency",
            plan=plan,
            evidence={"one": ["4: benchmark A reports Lat. (s) of 4.9"]},
            papers=[("one", "Paper one")],
            **DB,
        )

        self.assertEqual(len(stub.calls), 1)

    def test_every_paper_the_screen_passes_is_read(self):
        """No ceiling on how many PDFs a chart opens: a cap would decide
        coverage by roster position among papers the screen scores alike."""
        roster = [(f"paper-{n}", f"Paper {n}") for n in range(60)]
        stub = StubChartOperations(records_json())
        stub.build_chart_artifact(
            prompt="chart scores",
            plan=simple_plan(),
            evidence={
                paper_id: ["4: benchmark A reports a score of 91"]
                for paper_id, _ in roster
            },
            papers=roster,
            **DB,
        )

        self.assertEqual(len(stub.calls), len(roster))


class TestAnUnindexedPaperIsReported(unittest.TestCase):
    """A shortlisted paper with no stored PDF is reported as such rather than
    read from its extracted text, where a table's numbers lose their headings.
    """

    def test_a_paper_with_no_stored_pdf_is_excluded_by_name(self):
        def never_stored(db, id, user=None):
            return SimpleNamespace(title="Paper one", s3_object_key=None)

        stub = StubChartOperations(records_json())
        with patch.object(paper_crud, "get", never_stored):
            artifact = stub.build_chart_artifact(
                prompt="chart scores",
                plan=simple_plan(),
                evidence=mentioning(simple_plan(), "one"),
                papers=[("one", "Paper one")],
                **DB,
            )

        assert artifact is not None
        self.assertEqual(stub.calls, [])
        self.assertIn("no indexed PDF", artifact.coverage.excluded["one"])
        self.assertTrue(
            any("no indexed PDF" in step for step in artifact.extraction_steps)
        )

    def test_one_unreadable_paper_does_not_stop_the_others(self):
        def download(key):
            if key == "two.pdf":
                raise RuntimeError("s3 exploded")
            return b"%PDF-1.4"

        with patch.object(s3_service, "download_bytes", download):
            artifact = StubChartOperations(
                records_json(point("one", "A", "91", "a score of 91"))
            ).build_chart_artifact(
                prompt="chart scores",
                plan=simple_plan(),
                evidence=mentioning(simple_plan(), "one", "two"),
                papers=[("one", "Paper one"), ("two", "Paper two")],
                **DB,
            )

        assert artifact is not None
        self.assertEqual(artifact.coverage.included_paper_ids, ["one"])
        self.assertIn("no indexed PDF", artifact.coverage.excluded["two"])


class TestThePaperIsWhatIsRead(unittest.TestCase):
    """Extraction reads the PDF, never the retrieved text.

    Text extraction flattens a results table into runs of labels and numbers,
    so no line pairs an entity with its value. Retrieval only decides which
    papers to open.
    """

    def test_the_extractor_receives_the_document_and_not_the_retrieved_lines(self):
        stub = StubChartOperations(records_json())
        stub.build_chart_artifact(
            prompt="chart odds ratios by trimester",
            plan=simple_plan(x_key="trimester", y_key="odds_ratio"),
            evidence={"p1": ["7: odds ratio by trimester of fever (OR = 0.80)"]},
            papers=[("p1", "Paper one")],
            **DB,
        )

        attached = documents(stub.calls[-1])
        self.assertEqual(len(attached), 1)
        self.assertEqual(attached[0].mime_type, "application/pdf")
        # A quote must come from the paper, so the retrieved lines are not
        # offered as something to copy from.
        self.assertNotIn("OR = 0.80", stub.last_prompt)


class TestSeriesIsExtracted(unittest.TestCase):
    """A second dimension is a quoted field like any other, and part of a
    point's identity — the same model on two benchmarks is two points."""

    PLAN = ChartPlan(
        title="Score by model and benchmark",
        chart_type="bar",
        x=ChartField(key="model", label="Model"),
        y=ChartField(key="score", label="Score"),
        series=ChartField(key="benchmark", label="Benchmark"),
        fields=[
            ChartField(key="model", label="Model"),
            ChartField(key="score", label="Score"),
            ChartField(key="benchmark", label="Benchmark"),
        ],
    )

    def test_one_model_measured_on_two_benchmarks_is_two_points(self):
        artifact = StubChartOperations(
            records_json(
                record(
                    "p1",
                    "?",
                    model=("GPT-4o", "GPT-4o scores 65% on WebVoyager"),
                    score=("65", "GPT-4o scores 65% on WebVoyager"),
                    benchmark=("WebVoyager", "GPT-4o scores 65% on WebVoyager"),
                ),
                record(
                    "p1",
                    "?",
                    model=("GPT-4o", "GPT-4o scores 47% on SWE-bench"),
                    score=("47", "GPT-4o scores 47% on SWE-bench"),
                    benchmark=("SWE-bench", "GPT-4o scores 47% on SWE-bench"),
                ),
            )
        ).build_chart_artifact(
            prompt="chart model scores per benchmark",
            plan=self.PLAN,
            evidence=mentioning(self.PLAN, "p1"),
            papers=[("p1", "Paper one")],
            **DB,
        )

        assert artifact is not None
        plotted = [r for r in artifact.records if not r.exclusion_reason]
        self.assertEqual(len(plotted), 2)
        self.assertEqual(len({r.record_id for r in plotted}), 2)
        self.assertEqual(
            sorted(r.values["benchmark"].value for r in plotted),
            ["SWE-bench", "WebVoyager"],
        )

    def test_a_record_missing_the_series_field_is_not_plotted(self):
        artifact = StubChartOperations(
            records_json(
                record(
                    "p1",
                    "?",
                    model=("GPT-4o", "GPT-4o scores 65% on WebVoyager"),
                    score=("65", "GPT-4o scores 65% on WebVoyager"),
                ),
            )
        ).build_chart_artifact(
            prompt="chart model scores per benchmark",
            plan=self.PLAN,
            evidence=mentioning(self.PLAN, "p1"),
            papers=[("p1", "Paper one")],
            **DB,
        )

        assert artifact is not None
        self.assertEqual(artifact.coverage.included_paper_ids, [])


class TestPaperCanBeTheSeries(unittest.TestCase):
    """Several papers reporting the same entity is the commonest shape a
    literature chart takes, and nothing quoted from the text separates those
    points — the study does. Without that encoding the plot draws repeated
    identical labels and the reader cannot tell which number came from where.
    """

    BENCH_PLAN = ChartPlan(
        title="Score by model and benchmark",
        chart_type="bar",
        x=ChartField(key="model", label="Model"),
        y=ChartField(key="score", label="Score"),
        series=ChartField(key="benchmark", label="Benchmark"),
        fields=[
            ChartField(key="model", label="Model"),
            ChartField(key="score", label="Score"),
            ChartField(key="benchmark", label="Benchmark"),
        ],
    )

    def test_two_papers_reporting_one_entity_makes_the_study_the_series(self):
        artifact = StubChartOperations(
            records_json(
                point("p1", "AssistantBench", "33", "AssistantBench accuracy was 33%")
            ),
            records_json(
                point("p2", "AssistantBench", "41", "we measured 41% on AssistantBench")
            ),
        ).build_chart_artifact(
            prompt="chart benchmark accuracy",
            plan=simple_plan(),
            evidence=mentioning(simple_plan(), "p1", "p2"),
            papers=[("p1", "Paper one"), ("p2", "Paper two")],
            **DB,
        )

        assert artifact is not None
        self.assertTrue(
            artifact.series_by_paper,
            "two papers share an x, so only the study tells the points apart",
        )

    def test_one_entity_per_paper_needs_no_study_series(self):
        artifact = StubChartOperations(
            records_json(
                point("p1", "AssistantBench", "33", "AssistantBench accuracy was 33%")
            ),
            records_json(
                point("p2", "WebVoyager", "41", "WebVoyager accuracy was 41%")
            ),
        ).build_chart_artifact(
            prompt="chart benchmark accuracy",
            plan=simple_plan(),
            evidence=mentioning(simple_plan(), "p1", "p2"),
            papers=[("p1", "Paper one"), ("p2", "Paper two")],
            **DB,
        )

        assert artifact is not None
        self.assertFalse(
            artifact.series_by_paper,
            "x already identifies every point, so the study would only add a "
            "legend that disambiguates nothing",
        )

    def test_a_quoted_series_that_already_separates_papers_wins(self):
        artifact = StubChartOperations(
            records_json(
                record(
                    "p1",
                    "?",
                    model=("GPT-4o", "GPT-4o scores 65% on WebVoyager"),
                    score=("65", "GPT-4o scores 65% on WebVoyager"),
                    benchmark=("WebVoyager", "GPT-4o scores 65% on WebVoyager"),
                )
            ),
            records_json(
                record(
                    "p2",
                    "?",
                    model=("GPT-4o", "GPT-4o scores 47% on SWE-bench"),
                    score=("47", "GPT-4o scores 47% on SWE-bench"),
                    benchmark=("SWE-bench", "GPT-4o scores 47% on SWE-bench"),
                )
            ),
        ).build_chart_artifact(
            prompt="chart model scores per benchmark",
            plan=self.BENCH_PLAN,
            evidence=mentioning(self.BENCH_PLAN, "p1", "p2"),
            papers=[("p1", "Paper one"), ("p2", "Paper two")],
            **DB,
        )

        assert artifact is not None
        self.assertFalse(
            artifact.series_by_paper,
            "the benchmark already tells these two points apart",
        )

    def test_one_paper_reporting_two_values_for_one_entity_keeps_both(self):
        artifact = StubChartOperations(
            records_json(
                point(
                    "p1", "AssistantBench", "33", "girls scored 33% on AssistantBench"
                ),
                point(
                    "p1", "AssistantBench", "41", "boys scored 41% on AssistantBench"
                ),
            )
        ).build_chart_artifact(
            prompt="chart benchmark accuracy",
            plan=simple_plan(),
            evidence=mentioning(simple_plan(), "p1"),
            papers=[("p1", "Paper one")],
            **DB,
        )

        assert artifact is not None
        plotted = [r for r in artifact.records if not r.exclusion_reason]
        self.assertEqual(
            sorted(r.values["score"].value for r in plotted),
            ["33", "41"],
            "two subgroups reported for one entity are two findings; keying "
            "identity on the x label alone silently discards one of them",
        )
        self.assertEqual(len({r.record_id for r in plotted}), 2)
        self.assertFalse(
            artifact.series_by_paper,
            "one paper cannot be told apart from itself",
        )

    def test_points_sharing_an_x_are_grouped_by_study(self):
        artifact = StubChartOperations(
            records_json(
                point("p1", "AssistantBench", "33", "33%"),
                point("p1", "WebVoyager", "51", "51%"),
            ),
            records_json(
                point("p2", "AssistantBench", "41", "41%"),
                point("p2", "WebVoyager", "62", "62%"),
            ),
        ).build_chart_artifact(
            prompt="chart benchmark accuracy",
            plan=simple_plan(),
            evidence=mentioning(simple_plan(), "p1", "p2"),
            papers=[("p1", "Alpha study"), ("p2", "Beta study")],
            **DB,
        )

        assert artifact is not None
        plotted = [r for r in artifact.records if not r.exclusion_reason]
        self.assertEqual(
            [(r.values["benchmark"].value, r.paper_title) for r in plotted],
            [
                ("AssistantBench", "Alpha study"),
                ("AssistantBench", "Beta study"),
                ("WebVoyager", "Alpha study"),
                ("WebVoyager", "Beta study"),
            ],
            "tied x values order by study, so a chart never interleaves two "
            "papers by their position in the roster",
        )


class TestTraceIsSpecific(unittest.TestCase):
    """The trace is how a reader audits an absence, so it has to say what was
    actually searched and found — not name the phases it went through."""

    def test_extraction_steps_report_points_per_paper(self):
        artifact = StubChartOperations(
            records_json(
                point("one", "A", "91", "accuracy was 91%"),
            )
        ).build_chart_artifact(
            prompt="chart scores",
            plan=simple_plan(),
            evidence=mentioning(simple_plan(), "one", "two"),
            papers=[("one", "Paper one"), ("two", "Paper two")],
            **DB,
        )

        assert artifact is not None
        steps = artifact.extraction_steps
        self.assertTrue(any("Read 2 PDFs in full" in step for step in steps))
        self.assertTrue(any('"Paper one" — 1 point' in step for step in steps))
        self.assertTrue(
            any("1 paper we read reported no usable value" in step for step in steps)
        )


class ScopeOperations(StubChartOperations):
    """Scope resolution with the model's answer supplied by the test."""

    def resolve(self, prompt: str, papers):
        return self.resolve_chart_scope(prompt, papers)


ROSTER = [
    ("paper-1", "WebCoach"),
    ("paper-2", "UpBench"),
    ("paper-3", "Predicting Poverty"),
]


class TestScopeIsDecidedBeforeAnythingIsPlanned(unittest.TestCase):
    """The roster is the only thing that can express "just this paper".

    Everything downstream widens to fill whatever roster it is handed — the
    sweep reads every paper, the screen admits every paper that mentions the
    measure — so a request about one paper has to be narrowed here or it comes
    back as a chart over the whole project.
    """

    def test_ids_are_ignored_when_the_request_was_called_corpus_wide(self):
        # `covers` is the decision and the ids only carry it out. Honouring
        # ids listed beside "all_papers" would narrow by the back door.
        scope = ScopeOperations(
            json.dumps({"covers": "all_papers", "paper_ids": ["paper-1"]})
        ).resolve("chart accuracy across these papers", ROSTER)
        self.assertEqual(scope.paper_ids, [])

    def test_an_invented_id_is_dropped_rather_than_charted(self):
        # A paper id that is not in the project would narrow the chart to
        # nothing, which reads exactly like a corpus reporting none of the
        # measure.
        scope = ScopeOperations(
            json.dumps(
                {"covers": "specific_papers", "paper_ids": ["paper-1", "made-up"]}
            )
        ).resolve("chart accuracy in WebCoach", ROSTER)
        self.assertEqual(scope.paper_ids, ["paper-1"])

    def test_an_unanswerable_reference_asks_instead_of_guessing(self):
        scope = ScopeOperations(
            json.dumps(
                {
                    "covers": "specific_papers",
                    "paper_ids": [],
                    "clarification": "Which paper did you mean — WebCoach or UpBench?",
                }
            )
        ).resolve("chart accuracy in that paper", ROSTER)
        self.assertEqual(scope.paper_ids, [])
        self.assertIn("WebCoach", scope.clarification or "")

    def test_an_unreadable_answer_falls_back_to_the_whole_project(self):
        # With no readable answer the request is treated as corpus-wide.
        scope = ScopeOperations("not json at all").resolve("chart accuracy", ROSTER)
        self.assertEqual(scope.paper_ids, [])
        self.assertIsNone(scope.clarification)


class TestChartsOverAProject(DatabaseTestCase):
    """Planning, evidence and the path from a request to a chart, over a
    project's papers in Postgres.

    Which papers a measure's phrase matches and what each paper's text holds
    are the database's to say, so the project, its papers and their indexed
    passages are real rows. The model and the S3 download are the fakes.
    """

    def setUp(self) -> None:
        super().setUp()
        owner = self.make_user()
        self.user = CurrentUser(id=owner.id, email=str(owner.email), name=owner.name)
        project = Project(title="Agents", admin_id=owner.id)
        self.db.add(project)
        self.db.flush()
        self.db.add(
            ProjectRole(
                project_id=project.id, user_id=owner.id, role=ProjectRoles.ADMIN
            )
        )
        self.db.commit()
        self.project_id = project.id
        self.addCleanup(self._delete_project)
        self.scope = {
            "current_user": self.user,
            "db": self.db,
            "project_id": str(project.id),
        }

    def _delete_project(self) -> None:
        self.db.rollback()
        self.db.query(Project).filter(Project.id == self.project_id).delete()
        self.db.commit()

    def paper(
        self, title: str, text: str, abstract: str | None = None
    ) -> tuple[str, str]:
        """Add a paper to the project, indexed for search, as its roster entry."""
        paper = Paper(
            user_id=self.user.id,
            title=title,
            raw_content=text,
            abstract=abstract,
            file_url="https://example.com/paper.pdf",
            s3_object_key=f"papers/{title}.pdf",
        )
        self.db.add(paper)
        self.db.flush()
        self.db.add(ProjectPaper(project_id=self.project_id, paper_id=paper.id))
        paper_crud.index_paper_passages(self.db, paper_id=paper.id, raw_content=text)
        self.db.commit()
        return str(paper.id), title

    def test_the_candidate_most_papers_can_fill_wins_over_the_first_offered(self):
        """Coverage is measured on a measure's whole phrase: "Robust Accuracy"
        searched word by word would match every paper that says accuracy. A
        paper counts when it names what was measured, too."""
        papers = [
            self.paper("Robustness", "We report the robust accuracy of each model."),
            self.paper("Survey", "Accuracy is reported inconsistently in this field."),
            *(
                self.paper(f"Study {n}", f"The accuracy of each model is in Table {n}.")
                for n in (1, 2, 3)
            ),
        ]
        narrow, broad = (
            ChartPlan(
                title=f"{label} by model",
                chart_type="bar",
                x=ChartField(key="model", label="Model"),
                y=ChartField(key=label.lower().replace(" ", "_"), label=label),
                fields=[],
            )
            for label in ("Robust Accuracy", "Accuracy")
        )
        candidates = json.dumps(
            {"candidates": [narrow.model_dump(), broad.model_dump()]}
        )

        coverage = [
            ChartOperations.measure_plan_coverage(plan, papers, **self.scope)
            for plan in (narrow, broad)
        ]
        proposal = StubChartOperations(candidates).propose_chart_plan(
            "chart models tested against their scores", papers, **self.scope
        )

        self.assertEqual(coverage, [1, 4])
        assert proposal.plan is not None
        self.assertEqual(proposal.plan.y.key, "accuracy")

    def test_a_computed_candidate_needs_every_input_in_the_same_paper(self):
        """A derived value can only be computed where all of its inputs are,
        so a paper stating some of them does not count toward the plan."""
        counts = [
            "exposed cases",
            "exposed non cases",
            "unexposed cases",
            "unexposed non cases",
        ]

        def stating(*stated: str) -> str:
            return "\n".join(f"Each outcome had 12 {count}." for count in stated)

        papers = [
            self.paper("All four counts", stating(*counts)),
            self.paper("Three of them", stating(*counts[:3])),
            self.paper("One of them", stating(counts[3])),
        ]
        inputs = [count.replace(" ", "_") for count in counts]
        computed = ChartPlan(
            title="Odds ratio by outcome",
            chart_type="bar",
            x=ChartField(key="outcome", label="Outcome"),
            y=ChartField(key="odds_ratio", label="Odds Ratio"),
            fields=[ChartField(key=key, label=key.replace("_", " ")) for key in inputs],
            calculation=ChartCalculation(
                label="odds_ratio",
                spec="(exposed cases / exposed non cases) / (unexposed cases / unexposed non cases)",
                inputs=inputs,
            ),
        )

        coverage = ChartOperations.measure_plan_coverage(computed, papers, **self.scope)

        self.assertEqual(coverage, 1)

    def test_the_sweep_reads_each_distinct_paper_once(self):
        """The same PDF imported twice is one study. Identity is the paper's
        text, so papers that only share a title are both read."""
        first = self.paper("System Card", "Benchmark A reports a score of 91.")
        copy = self.paper("System Card", "Benchmark A reports a score of 91.")
        namesake = self.paper("System Card", "Benchmark B reports a score of 72.")

        evidence, steps, duplicates = ChartOperations.sweep_plan_evidence(
            plan=simple_plan(),
            papers=[first, copy, namesake],
            evidence={},
            **self.scope,
        )

        self.assertEqual(duplicates, {copy[0]})
        self.assertEqual(
            evidence,
            {
                first[0]: ["1: Benchmark A reports a score of 91."],
                namesake[0]: ["1: Benchmark B reports a score of 72."],
            },
        )
        self.assertTrue(any("identical" in step for step in steps))

    def test_the_sweep_leaves_each_paper_with_evidence_of_the_search(self):
        """A paper matching nothing keeps its abstract, so its absence from
        the chart is backed by something quotable. A line the agent already
        found is not gathered twice."""
        silent = self.paper(
            "Retrieval", "Nothing relevant here.", abstract="We study retrieval."
        )
        found = self.paper("Benchmarks", "Benchmark A uses 100 examples")

        evidence, _, _ = ChartOperations.sweep_plan_evidence(
            plan=simple_plan(),
            papers=[silent, found],
            evidence={found[0]: ["1: Benchmark A uses 100 examples"]},
            **self.scope,
        )

        self.assertEqual(
            evidence,
            {
                found[0]: ["1: Benchmark A uses 100 examples"],
                silent[0]: ["Abstract:\n\nWe study retrieval.\n\n"],
            },
        )

    def test_an_investigation_keeps_its_passages_and_says_what_it_searched(self):
        found = self.paper(
            "Paper one", "Benchmark A uses 100 examples\nBenchmark B uses 200 of them"
        )
        other = self.paper("Paper two", "A survey of retrieval methods.")
        search = ToolCall(
            name="search_all_files", args={"query": "benchmark|examples"}, id="call-1"
        )

        investigation = StubChartOperations(
            reply(tool_calls=[search]), reply("Reported per benchmark.")
        ).investigate_fields(
            prompt="chart examples by benchmark",
            papers=[found, other],
            system_prompt="Investigate.",
            user_message="Investigate chart fields",
            **self.scope,
        )

        self.assertEqual(
            investigation.evidence,
            {
                found[0]: [
                    "1: Benchmark A uses 100 examples",
                    "2: Benchmark B uses 200 of them",
                ]
            },
        )
        self.assertIn("Reported per benchmark.", investigation.findings)
        steps = investigation.trace["status_messages"]
        self.assertIn(
            'Searched every paper for "benchmark|examples" — '
            "2 matching lines in 1 paper",
            steps,
        )
        self.assertTrue(
            any("Gathered passages from 1 of 2 papers" in step for step in steps)
        )

    def test_a_confirmed_plan_is_swept_over_papers_the_agent_never_searched(self):
        searched = self.paper("Paper one", "Benchmark A uses 100 examples")
        unsearched = self.paper("Paper two", "Benchmark B is run on 12 tasks")
        search = ToolCall(
            name="search_all_files", args={"query": "examples"}, id="call-1"
        )

        investigation = StubChartOperations(
            reply(tool_calls=[search]), reply("Only one paper reports examples.")
        ).investigate_chart_fields(
            prompt="chart examples by benchmark",
            papers=[searched, unsearched],
            plan=simple_plan(),
            **self.scope,
        )

        self.assertEqual(
            investigation.evidence[unsearched[0]], ["1: Benchmark B is run on 12 tasks"]
        )
        self.assertIn(
            "1: Benchmark A uses 100 examples", investigation.evidence[searched[0]]
        )

    def test_a_chat_request_is_investigated_planned_verified_and_extracted(self):
        report = "Most papers report a score per benchmark. " * 20 + "F1 is rare."
        one = self.paper("Paper one", "Benchmark A reports a score of 91.")
        two = self.paper("Paper two", "Benchmark B reports a score of 72.")
        copy = self.paper("Paper two, again", "Benchmark B reports a score of 72.")
        operations = StubChartOperations(
            reply(report),
            SCORE_BY_BENCHMARK,
            reply("Both papers report a score per benchmark."),
            records_json(
                point(one[0], "A", "91", "Benchmark A reports a score of 91."),
                point(two[0], "B", "72", "Benchmark B reports a score of 72."),
                point(copy[0], "B", "72", "Benchmark B reports a score of 72."),
            ),
        )

        artifact, _ = operations.create_chart_artifact(
            prompt="chart the scores", papers=[one, two, copy], **self.scope
        )

        assert artifact is not None
        # The plan is chosen from the investigator's whole report.
        self.assertIn(report, prompt_text(operations.calls[1]))
        # The agent searched nothing: the sweep over the chosen plan is what
        # got both papers read.
        self.assertEqual(
            [(r.paper_id, r.values["score"].number) for r in artifact.records],
            [(one[0], 91.0), (two[0], 72.0)],
        )
        # A second copy of a paper is not a second study.
        self.assertEqual(artifact.coverage.searched_paper_ids, [one[0], two[0]])

    def test_a_confirmed_plan_is_extracted_over_what_the_chat_already_gathered(self):
        """The chat's own passages count toward which papers are opened,
        beside what the sweep finds."""
        swept = self.paper("Paper one", "Benchmark A reports a score of 91.")
        cited = self.paper("Paper two", "Results are in the appendix table.")
        plan = simple_plan()
        operations = StubChartOperations(
            reply("Reported."),
            records_json(
                point(swept[0], "A", "91", "Benchmark A reports a score of 91."),
                point(cited[0], "B", "72", "Benchmark B reports a score of 72."),
            ),
        )

        artifact, _ = operations.create_chart_artifact(
            prompt="chart the scores",
            papers=[swept, cited],
            plan=plan,
            prior_evidence={cited[0]: ["9: benchmark B, with a score of 72"]},
            **self.scope,
        )

        assert artifact is not None
        self.assertEqual(artifact.plan, plan)
        self.assertEqual(artifact.coverage.included_paper_ids, [swept[0], cited[0]])

    def test_a_request_the_planner_declines_ends_with_its_question(self):
        one = self.paper("Paper one", "Benchmark A reports a score of 91.")
        declined = json.dumps({"candidates": [], "clarification": "Which measure?"})

        artifact, trace = StubChartOperations(
            reply("Nothing stands out."), declined
        ).create_chart_artifact(prompt="chart these papers", papers=[one], **self.scope)

        self.assertIsNone(artifact)
        self.assertEqual(trace["clarification"], "Which measure?")


if __name__ == "__main__":
    unittest.main()
