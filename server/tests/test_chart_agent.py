"""What the chart tool starts, and what it refuses to start.

The tool decides which papers a chart covers. Scope is settled twice, by the
calling model and by a guard that re-reads the request alone, and these tests
fix which answer stands in each case. When no job starts, the reason goes back
to the model as its tool result.
"""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.llm import chart_agent
from app.llm.chart_agent import run_create_chart_artifact
from app.schemas.chart import ChartScope
from app.schemas.message import EvidenceCollection
from app.schemas.responses import ToolCall

PROJECT_ID = "11111111-1111-1111-1111-111111111111"

ROSTER = [
    ("paper-1", "WebCoach"),
    ("paper-2", "UpBench"),
    ("paper-3", "Predicting Poverty"),
]


class StubPlanner:
    """The scope guard, with its answer supplied by the test."""

    def __init__(self, scope: ChartScope):
        self.scope = scope
        self.rosters: list[list[str]] = []

    def resolve_chart_scope(
        self, prompt, papers, conversation_id=None, current_user=None, db=None
    ) -> ChartScope:
        self.rosters.append([paper_id for paper_id, _ in papers])
        return self.scope


class StubJobs:
    """chart_job_crud, recording what it was asked to persist."""

    def __init__(self, *, grant: bool = True):
        self.grant = grant
        self.kwargs = None

    def create(self, db, **kwargs):
        self.kwargs = kwargs
        return SimpleNamespace(id="job-1") if self.grant else None

    def to_dict(self, job):
        return {"id": str(job.id), "prompt": (self.kwargs or {}).get("prompt")}


def call_tool(
    scope: ChartScope,
    *,
    paper_ids=None,
    project_id=PROJECT_ID,
    roster=ROSTER,
    grant=True,
    restrict=None,
    request="plot reported accuracy against model size",
):
    planner = StubPlanner(scope)
    jobs = StubJobs(grant=grant)
    with (
        patch.object(chart_agent, "_get_planner", lambda: planner),
        patch.object(chart_agent, "chart_job_crud", jobs),
    ):
        result = run_create_chart_artifact(
            request,
            current_user=SimpleNamespace(id="user-1"),
            db=SimpleNamespace(),
            paper_ids=paper_ids,
            project_id=project_id,
            restrict_to_paper_ids=restrict,
            conversation_id="conv-1",
            roster=roster,
        )
    return result, jobs, planner


class TestScopeIsSettledTwice(unittest.TestCase):
    def test_naming_no_papers_means_the_whole_project(self):
        # Empty is not "none" — it is the corpus, and the common case.
        result, jobs, _ = call_tool(ChartScope(covers="all_papers"))

        # The queued job goes back for the caller to dispatch.
        self.assertEqual(result.job["id"], "job-1")
        self.assertEqual(jobs.kwargs["paper_ids"], [])

    def test_the_guard_narrows_a_request_that_reached_too_wide(self):
        # The tool asked for the whole project and the request named one
        # paper: the guard's answer stands.
        result, jobs, _ = call_tool(
            ChartScope(covers="specific_papers", paper_ids=["paper-1"]),
            paper_ids=[],
        )

        self.assertIsNotNone(result.job)
        self.assertEqual(jobs.kwargs["paper_ids"], ["paper-1"])

    def test_the_guard_finding_nothing_leaves_the_tools_choice_alone(self):
        # It only ever narrows. A tool that went to the trouble of naming a
        # paper is not overruled by a second opinion that named none.
        _, jobs, _ = call_tool(
            ChartScope(covers="all_papers"),
            paper_ids=["paper-2"],
        )

        self.assertEqual(jobs.kwargs["paper_ids"], ["paper-2"])

    def test_a_paper_that_isnt_in_the_roster_is_dropped(self):
        # An invented id would narrow the chart to nothing, which reads exactly
        # like a corpus where no paper reports the measure.
        _, jobs, _ = call_tool(
            ChartScope(covers="all_papers"),
            paper_ids=["paper-1", "paper-404"],
        )

        self.assertEqual(jobs.kwargs["paper_ids"], ["paper-1"])


class TestNothingStartsWithoutAnAnswer(unittest.TestCase):
    def test_an_ambiguous_request_starts_no_job(self):
        # The guard's question reaches the model, to put to the user.
        result, jobs, _ = call_tool(
            ChartScope(
                covers="specific_papers",
                clarification="Do you mean WebCoach or UpBench?",
            ),
            paper_ids=["paper-1"],
        )

        self.assertIsNone(result.job)
        self.assertIsNone(jobs.kwargs)
        self.assertIn("WebCoach or UpBench", result.summary)

    def test_a_reader_cannot_start_one(self):
        result, _, _ = call_tool(ChartScope(covers="all_papers"), grant=False)

        self.assertIsNone(result.job)

    def test_charts_need_a_project_to_belong_to(self):
        # A job is a row against a project, so a library-wide thread has
        # nowhere to hang one — and no scope call should be spent finding out.
        result, jobs, planner = call_tool(
            ChartScope(covers="all_papers"), project_id=None
        )

        self.assertIsNone(result.job)
        self.assertIsNone(jobs.kwargs)
        self.assertEqual(planner.rosters, [])

    def test_an_empty_roster_starts_no_job(self):
        result, jobs, _ = call_tool(ChartScope(covers="all_papers"), roster=[])

        self.assertIsNone(result.job)
        self.assertIsNone(jobs.kwargs)


class TestMentionScopingIsAHardLimit(unittest.TestCase):
    def test_a_scoped_turn_charts_only_its_papers(self):
        # Neither decision can reach past the @-mentioned papers: the guard is
        # never shown the rest, and the job names the mentioned papers rather
        # than the empty list that means the whole project.
        _, jobs, planner = call_tool(
            ChartScope(covers="all_papers"),
            paper_ids=["paper-2"],
            restrict=["paper-1", "paper-3"],
        )

        self.assertEqual(planner.rosters, [["paper-1", "paper-3"]])
        self.assertEqual(jobs.kwargs["paper_ids"], ["paper-1", "paper-3"])

    def test_the_guard_still_narrows_within_the_mentioned_papers(self):
        _, jobs, _ = call_tool(
            ChartScope(covers="specific_papers", paper_ids=["paper-3"]),
            restrict=["paper-1", "paper-3"],
        )

        self.assertEqual(jobs.kwargs["paper_ids"], ["paper-3"])


class TestTheAnsweringModelHearsAboutIt(unittest.TestCase):
    """Gathering and answering are two model calls; only one sees tool results.

    Whatever the answering model is not told, it cannot mention — and a chart
    card it fails to mention is a card the user has no explanation for.
    """

    @staticmethod
    def collection(*, jobs=(), calls=()):
        collected = EvidenceCollection()
        for name, args in calls:
            collected.add_tool_call(ToolCall(name=name, args=args))
        for job in jobs:
            collected.add_chart_job(job)
        return collected

    def test_a_queued_chart_crosses_the_boundary(self):
        actions = self.collection(
            jobs=[{"id": "job-1", "prompt": "plot accuracy against model size"}],
            calls=[("create_chart_artifact", {})],
        ).describe_actions()

        self.assertIn("charts_started", actions)
        started = actions["charts_started"][0]
        self.assertEqual(started["request"], "plot accuracy against model size")

    def test_a_chart_is_not_double_counted_as_a_search(self):
        actions = self.collection(
            jobs=[{"id": "job-1", "prompt": "plot it"}],
            calls=[
                ("search_all_files", {"query": "accuracy"}),
                ("create_chart_artifact", {}),
            ],
        ).describe_actions()

        # The count is what this is about: the chart is reported under
        # charts_started, so counting it here as well would say two searches
        # ran when one did. The tool names themselves must stay out of the
        # block entirely — see test_actions_block_hides_tool_names.
        self.assertIn("1 time(s)", actions["evidence_gathering"])
        self.assertNotIn("2", actions["evidence_gathering"])

    def test_a_turn_that_did_nothing_reports_nothing(self):
        self.assertIsNone(self.collection().describe_actions())


if __name__ == "__main__":
    unittest.main()
