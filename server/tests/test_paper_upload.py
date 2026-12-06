"""A PDF upload through the route, with the database real and S3 and the jobs
queue faked at their clients."""

import asyncio
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from app.auth.dependencies import SESSION_COOKIE_NAME
from app.database.crud.user_crud import user as user_crud
from app.database.database import engine
from app.database.models import Paper, PaperUploadJob
from app.helpers.s3 import s3_service
from app.main import app
from sqlalchemy import text
from tests.db import DatabaseTestCase
from tests.zotero_fake import FakeS3, pdf


class TestPaperUpload(DatabaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.s3 = FakeS3()
        for patcher in (
            patch.object(s3_service, "s3_client", self.s3),
            patch("celery.Celery.send_task", return_value=SimpleNamespace(id="task-1")),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_the_worker_answers_while_an_upload_waits_on_the_database(self) -> None:
        user = self.make_user()
        token = user_crud.create_session(self.db, user_id=user.id).token
        locked, release, released = (threading.Event() for _ in range(3))

        def hold_papers_table() -> None:
            # Bounded, so a blocked event loop gets to run again and fail.
            with engine.connect() as conn, conn.begin():
                conn.execute(text("LOCK TABLE papers IN ACCESS EXCLUSIVE MODE"))
                locked.set()
                release.wait(timeout=10)
                released.set()

        def wait_for_lock_waiter() -> None:
            deadline = time.monotonic() + 10
            with engine.connect() as conn:
                while not conn.execute(
                    text(
                        "SELECT 1 FROM pg_stat_activity WHERE wait_event_type = "
                        "'Lock' AND datname = current_database()"
                    )
                ).first():
                    conn.rollback()
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.01)

        async def scenario() -> tuple[httpx.Response, bool]:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test",
                cookies={SESSION_COOKIE_NAME: str(token)},
            ) as client:
                upload = asyncio.create_task(
                    client.post(
                        "/api/paper/upload/",
                        files={"file": ("paper.pdf", pdf(), "application/pdf")},
                    )
                )
                await asyncio.to_thread(wait_for_lock_waiter)
                await client.get("/api/health")
                answered_while_waiting = not released.is_set()
                release.set()
                return await upload, answered_while_waiting

        holder = threading.Thread(target=hold_papers_table)
        holder.start()
        self.addCleanup(holder.join)
        self.addCleanup(release.set)
        locked.wait()

        response, answered_while_waiting = asyncio.run(scenario())

        self.assertTrue(answered_while_waiting)
        self.assertEqual(response.status_code, 202)
        self.db.expire_all()
        job = self.db.get(PaperUploadJob, response.json()["job_id"])
        paper = self.db.query(Paper).filter_by(upload_job_id=job.id).one()
        self.assertEqual(job.task_id, "task-1")
        self.assertIn(paper.s3_object_key, self.s3.objects)


if __name__ == "__main__":
    unittest.main()
