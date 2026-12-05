"""What the jobs service's callbacks do to the server's state, with the route
and the database real.

The worker reports each upload it processed to the paper-processing webhook.
Celery can deliver a task twice, so the same job may be reported twice, by
workers that disagree on how it went; and the report may say the worker
failed, or carry less than a paper needs. The periodic Zotero sync is
started by a call only the jobs service may make.
"""

import os
import secrets
import unittest
import uuid
from unittest.mock import AsyncMock, patch

from app.api import webhook_api
from app.database.database import engine
from app.database.models import (
    Conversation,
    JobStatus,
    Message,
    Paper,
    PaperPassage,
    PaperUploadJob,
    Project,
    ProjectPaper,
    ProjectRole,
)
from app.helpers.advisory_locks import AdvisoryLock, AdvisoryLockNamespace
from app.main import app
from botocore.exceptions import EndpointConnectionError
from fastapi.testclient import TestClient
from tests.db import DatabaseTestCase

TEXT = "\n".join(f"Accuracy rises with model size in trial {n}." for n in range(1, 9))
USER_MESSAGE = "This PDF is a scan with no text to read."


class TestPaperProcessingWebhook(DatabaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = TestClient(app)
        self.user = self.make_user()
        self.upload()
        # Looking the paper up elsewhere needs services these tests are not
        # about: two metadata indexes, web search and a model.
        hydrate = patch.object(
            webhook_api,
            "hydrate_paper_metadata",
            side_effect=lambda *, paper, **_: paper,
        )
        hydrate.start()
        self.addCleanup(hydrate.stop)

    def upload(self) -> None:
        """An upload handed to a worker: a running job, and the paper as the
        placeholder it is from the moment of upload."""
        self.task_id = f"task-{secrets.token_hex(8)}"
        job = PaperUploadJob(
            user_id=self.user.id, status=JobStatus.RUNNING, task_id=self.task_id
        )
        self.db.add(job)
        self.db.flush()
        self.job_id = job.id
        self.db.add(
            Paper(
                user_id=self.user.id,
                file_url="https://files.example.com/paper.pdf",
                upload_job_id=job.id,
            )
        )
        self.db.commit()

    def report(self, status: str = "completed", **fields):
        return self.client.post(
            f"/api/webhooks/paper-processing/{self.job_id}",
            json={"task_id": self.task_id, "status": status, **fields},
        )

    def processed(self, **overrides) -> dict:
        """What a worker that finished the paper reports."""
        return {
            "success": True,
            "job_id": str(self.job_id),
            "raw_content": TEXT,
            "page_offset_map": {"1": [0, len(TEXT)]},
            "file_url": "https://files.example.com/paper.pdf",
            "preview_url": "https://files.example.com/paper.png",
            "metadata": {
                "title": "Scaling Laws for Accuracy",
                "authors": ["A. Author"],
                "abstract": "We study accuracy at scale.",
                "keywords": ["scaling"],
                "summary": "Accuracy rises with size [^1].",
                "summary_citations": [
                    {"text": "Accuracy rises with model size in trial 1.", "index": 1}
                ],
            },
            **overrides,
        }

    def job(self) -> PaperUploadJob:
        self.db.expire_all()
        return self.db.get(PaperUploadJob, self.job_id)

    def paper(self) -> Paper | None:
        self.db.expire_all()
        return self.db.query(Paper).filter_by(upload_job_id=self.job_id).one_or_none()

    def summaries(self) -> list[Message]:
        paper = self.paper()
        assert paper is not None
        return (
            self.db.query(Message)
            .join(Conversation, Message.conversation_id == Conversation.id)
            .filter(Conversation.conversable_id == paper.id)
            .all()
        )

    def test_a_processed_paper_is_filled_in_and_made_searchable(self) -> None:
        response = self.report(result=self.processed())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.job().status, JobStatus.COMPLETED)
        paper = self.paper()
        assert paper is not None
        self.assertEqual(
            (paper.title, paper.raw_content, [tag.name for tag in paper.tags]),
            ("Scaling Laws for Accuracy", TEXT, ["scaling"]),
        )
        # The summary opens the paper's conversation, citations attached.
        (summary,) = self.summaries()
        self.assertEqual(summary.content, "Accuracy rises with size [^1].")
        self.assertEqual(
            summary.references["citations"][0]["reference"],
            "Accuracy rises with model size in trial 1.",
        )
        self.assertGreater(
            self.db.query(PaperPassage).filter_by(paper_id=paper.id).count(), 0
        )

    def test_a_second_report_cannot_undo_or_repeat_a_finished_paper(self) -> None:
        self.report(result=self.processed())

        # The task was delivered twice: one more success, then a worker that
        # failed where the first did not.
        again = self.report(result=self.processed())
        late_failure = self.report("failed", error="worker lost")

        self.assertEqual((again.status_code, late_failure.status_code), (200, 200))
        self.assertEqual(self.job().status, JobStatus.COMPLETED)
        paper = self.paper()
        assert paper is not None
        self.assertEqual(paper.title, "Scaling Laws for Accuracy")
        self.assertEqual(len(self.summaries()), 1)

    def test_a_report_arriving_while_another_is_handled_is_set_aside(self) -> None:
        handling = AdvisoryLock(
            engine,
            namespace=AdvisoryLockNamespace.PAPER_PROCESSING_WEBHOOK,
            key=str(self.job_id),
        )
        self.assertTrue(handling.acquire())
        self.addCleanup(handling.release)

        response = self.report("failed", error="worker lost")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.job().status, JobStatus.RUNNING)
        self.assertIsNotNone(self.paper())

    def test_a_failed_upload_is_removed_and_tells_the_user_why(self) -> None:
        # The upload went into a project, which holds the paper in place
        # until the two are unlinked.
        paper = self.paper()
        assert paper is not None
        project = Project(title="Reading group", admin_id=self.user.id)
        self.db.add(project)
        self.db.flush()
        self.db.add_all(
            [
                ProjectRole(project_id=project.id, user_id=self.user.id),
                ProjectPaper(project_id=project.id, paper_id=paper.id),
            ]
        )
        self.db.commit()
        self.addCleanup(self._delete_project, project.id)

        # A worker that fails before it has a result reports only its error.
        response = self.report(
            "failed", error="ScannedPdfError: no text layer", user_message=USER_MESSAGE
        )

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(self.paper())
        job = self.job()
        self.assertEqual(
            (job.status, job.error_message), (JobStatus.FAILED, USER_MESSAGE)
        )

    def test_a_result_missing_what_a_paper_needs_fails_the_upload(self) -> None:
        incomplete = {
            "no text": {"raw_content": ""},
            "no metadata": {"metadata": None},
            "no file": {"file_url": None},
        }
        for case, missing in incomplete.items():
            with self.subTest(case):
                self.upload()
                self.report(result=self.processed(**missing))

                self.assertIsNone(self.paper())
                self.assertEqual(self.job().status, JobStatus.FAILED)

    def test_an_error_while_saving_fails_the_upload_and_the_report(self) -> None:
        with patch.object(
            webhook_api.s3_service.s3_client,
            "head_object",
            side_effect=EndpointConnectionError(endpoint_url="https://s3.example.com"),
        ):
            response = self.report(
                result=self.processed(s3_object_key="uploads/paper.pdf")
            )

        self.assertEqual(response.status_code, 500)
        self.assertIsNone(self.paper())
        self.assertEqual(self.job().status, JobStatus.FAILED)

    def test_a_report_for_a_task_the_job_was_not_given_is_refused(self) -> None:
        response = self.client.post(
            f"/api/webhooks/paper-processing/{self.job_id}",
            json={"task_id": "some-other-task", "status": "failed", "error": "x"},
        )

        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.job().status, JobStatus.RUNNING)
        self.assertIsNotNone(self.paper())

    def _delete_project(self, project_id: uuid.UUID) -> None:
        self.db.rollback()
        self.db.query(ProjectPaper).filter_by(project_id=project_id).delete()
        self.db.query(ProjectRole).filter_by(project_id=project_id).delete()
        self.db.query(Project).filter_by(id=project_id).delete()
        self.db.commit()


class TestPeriodicZoteroSyncAuth(DatabaseTestCase):
    """Only a caller presenting JOBS_INTERNAL_SECRET may start a sync of every
    connected library."""

    def trigger(
        self, configured: str | None, presented: str | None
    ) -> tuple[int, bool]:
        """Call the endpoint. Returns its status and whether a sync started."""
        headers = {"Authorization": presented} if presented is not None else {}
        with patch.dict(os.environ), patch.object(
            webhook_api, "_run_zotero_sync_all", new_callable=AsyncMock
        ) as sync:
            os.environ.pop("JOBS_INTERNAL_SECRET", None)
            if configured:
                os.environ["JOBS_INTERNAL_SECRET"] = configured
            response = TestClient(app).post(
                "/api/webhooks/internal/zotero-sync-all", headers=headers
            )
        return response.status_code, sync.called

    def test_the_shared_secret_starts_a_sync(self) -> None:
        self.assertEqual(self.trigger("s3cret", "Bearer s3cret"), (200, True))

    def test_any_other_caller_is_refused(self) -> None:
        for presented in (None, "", "Bearer ", "Bearer wrong", "s3cret"):
            with self.subTest(presented=presented):
                self.assertEqual(self.trigger("s3cret", presented), (403, False))

    def test_no_caller_is_trusted_while_no_secret_is_configured(self) -> None:
        for presented in (None, "", "Bearer ", "Bearer None"):
            with self.subTest(presented=presented):
                self.assertEqual(self.trigger(None, presented), (403, False))


if __name__ == "__main__":
    unittest.main()
