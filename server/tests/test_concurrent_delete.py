"""Writing to a paper that another transaction deletes, against a real
database.

A paper can be deleted while a request or a background task still holds it:
a second delete request, a metadata update after a slow model call, passages
indexed once processing ends. Each of those writes has to fail soft, and leave
its session usable for whatever the caller does next.
"""

import logging
import unittest
from unittest.mock import patch

from app.api import webhook_api
from app.database.crud.paper_crud import paper_crud
from app.database.database import SessionLocal
from app.database.models import Paper, PaperPassage, PaperTag
from app.helpers import metadata_hydration
from app.schemas.user import CurrentUser
from sqlalchemy import event, text
from tests.db import DatabaseTestCase


class TestPaperDeletedByAnotherTransaction(DatabaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.user = self.make_user()
        self.paper = Paper(
            user_id=self.user.id, file_url="https://example.com/a.pdf", title="A"
        )
        self.db.add(self.paper)
        self.db.commit()
        self.paper_id = self.paper.id

    def delete_elsewhere(self) -> None:
        with SessionLocal() as other:
            other.query(Paper).filter(Paper.id == self.paper_id).delete()
            other.commit()

    def assert_session_usable(self) -> None:
        self.assertEqual(self.db.execute(text("SELECT 1")).scalar(), 1)

    def test_an_update_fails_soft(self) -> None:
        self.delete_elsewhere()

        updated = paper_crud.update(
            self.db, db_obj=self.paper, obj_in={"doi": "10.1000/gone"}
        )

        self.assertIsNone(updated)
        self.assert_session_usable()

    def test_a_delete_that_loses_the_race_fails_soft(self) -> None:
        # A tagged paper: its tag rows go with it, and deleting rows that are
        # no longer there is what the session raises on.
        self.paper.tags.append(PaperTag(user_id=self.user.id, name="to-read"))
        self.db.commit()
        self.assertEqual(len(self.paper.tags), 1)

        # The other delete lands after this one has loaded the paper and its
        # tags, and before it flushes its own DELETEs.
        @event.listens_for(self.db, "before_flush", once=True)
        def lose_the_race(*_) -> None:
            self.delete_elsewhere()

        removed = paper_crud.remove(self.db, id=self.paper_id)

        self.assertIsNone(removed)
        self.assert_session_usable()

    def test_indexing_its_passages_is_skipped_inside_the_callers_transaction(
        self,
    ) -> None:
        kept = Paper(
            user_id=self.user.id, file_url="https://example.com/b.pdf", title="B"
        )
        self.db.add(kept)
        self.db.flush()
        self.delete_elsewhere()

        # The caller's transaction holds an unsaved paper. A failed insert for
        # the deleted one must not take it down too.
        paper_crud.index_paper_passages(
            self.db, paper_id=self.paper_id, raw_content="one\ntwo\nthree"
        )
        paper_crud.index_paper_passages(
            self.db, paper_id=kept.id, raw_content="one\ntwo\nthree"
        )
        self.db.commit()

        self.assertEqual(
            {
                passage.paper_id
                for passage in self.db.query(PaperPassage).filter(
                    PaperPassage.paper_id.in_([self.paper_id, kept.id])
                )
            },
            {kept.id},
        )

    def test_post_process_skips_cleanly_when_deleted_during_hydration(self) -> None:
        job_user = CurrentUser(
            id=self.user.id,
            email=self.user.email,
            name=self.user.name,
            is_admin=False,
        )

        def delete_during_lookup(*_args, **_kwargs) -> str:
            self.delete_elsewhere()
            return "10.1000/gone"

        with (
            patch.object(metadata_hydration, "get_doi", side_effect=delete_during_lookup),
            patch.object(webhook_api, "track_event") as track,
            self.assertLogs(webhook_api.logger, level=logging.WARNING) as captured,
        ):
            webhook_api.post_process_paper(
                paper_id=self.paper_id,
                raw_content="one\ntwo\nthree",
                title="A",
                authors=[],
                job_user=job_user,
            )

        self.assertFalse(
            any(rec.levelno >= logging.ERROR for rec in captured.records)
        )
        track.assert_not_called()


if __name__ == "__main__":
    unittest.main()
