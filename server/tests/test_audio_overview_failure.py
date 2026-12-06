"""What a failed audio overview does to the request that started it.

The overview is generated in a background task, after the 202 has been sent.
The client learns the outcome by polling the job, so a failure is recorded on
the job, in words meant for the user, and does not escape the task.

The task, its session and the job and paper rows are real. Only the LLM
summary, the speech synthesis and the telemetry upload are faked.
"""

import asyncio
import unittest
from unittest.mock import patch

from app.database.crud.audio_overview_crud import (
    AudioOverviewJobCreate,
    audio_overview_job_crud,
)
from app.database.models import AudioOverview, AudioOverviewJob, JobStatus, Paper
from app.llm.operations import operations
from app.schemas.responses import AudioOverviewForLLM
from app.schemas.user import CurrentUser
from app.tasks.audio_overview import generate_audio_overview
from tests.db import DatabaseTestCase


class TestAudioOverviewFailureHandling(DatabaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.user = self.make_user()
        self.current_user = CurrentUser(id=self.user.id, email=str(self.user.email))
        self.paper = Paper(
            user_id=self.user.id, file_url="https://example.com/a.pdf", title="A"
        )
        self.db.add(self.paper)
        self.db.commit()
        self.job = audio_overview_job_crud.create(
            self.db,
            obj_in=AudioOverviewJobCreate(conversable_id=self.paper.id),
            current_user=self.current_user,
        )

        summary = AudioOverviewForLLM(
            summary="A narrated walk through the paper.",
            citations=[],
            title="Overview",
        )
        for patcher in (
            patch.object(operations, "create_narrative_summary", return_value=summary),
            # What the provider raises when it won't return a synthesis this long.
            patch(
                "app.tasks.audio_overview.speaker",
                **{
                    "generate_speech_from_text.side_effect": Exception(
                        "audio response exceeds the provider's length limit"
                    )
                },
            ),
            patch("app.database.telemetry.POSTHOG_API_KEY", None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_provider_rejection_is_recorded_without_escaping_the_task(self) -> None:
        asyncio.run(
            generate_audio_overview(
                user=self.current_user,
                audio_overview_job_id=self.job.id,
                paper_id=self.paper.id,
            )
        )

        # The client learns about this by polling the job, so the row is the
        # one place the failure has to land.
        self.db.expire_all()
        job = self.db.get(AudioOverviewJob, self.job.id)
        assert job is not None
        self.assertEqual(job.status, JobStatus.FAILED)
        self.assertIsNotNone(job.completed_at)
        self.assertEqual(
            self.db.query(AudioOverview).filter_by(user_id=self.user.id).count(), 0
        )

        # And the message shown is ours, not the provider's diagnostics.
        self.assertNotIn("exceeds", str(job.status_message))
        self.assertIn("try again", str(job.status_message))


if __name__ == "__main__":
    unittest.main()
