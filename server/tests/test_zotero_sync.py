"""Syncing annotations from Zotero into the papers imported from it.

A sync adds the annotations made in Zotero since the last one as highlights,
each once, and tells the user why a paper could not be synced. Only papers
imported from a PDF attachment have annotations to sync. The API client
underneath retries what another attempt could fix and nothing else. The
callback that connects an account sends a token it cannot match back to
settings.
"""

import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import requests
from app.api import zotero_import_api
from app.database.crud.zotero_crud import zotero_crud
from app.database.crud.zotero_import_crud import zotero_import_crud
from app.database.models import Highlight, Paper, ZoteroImportSource, ZoteroImportStatus
from app.integrations.zotero_api import ZoteroApiClient
from app.main import app
from app.schemas.user import CurrentUser
from app.services.zotero_import import (
    ATTACHMENT_MISSING_MESSAGE,
    SYNC_FAILED_MESSAGE,
    ZOTERO_ACCESS_DENIED_MESSAGE,
    sync_batch,
)
from fastapi.testclient import TestClient
from tests.db import DatabaseTestCase
from tests.zotero_fake import (
    ZOTERO_USER_ID,
    FakeZotero,
    ZoteroTestCase,
    article,
    highlight,
    pdf,
)

QUOTE = "We propose the Transformer, based solely on attention."


def ago(**elapsed: float) -> datetime:
    return datetime.now(timezone.utc) - timedelta(**elapsed)


class SyncTestCase(ZoteroTestCase):
    def linked(
        self, user: CurrentUser, key: str = "ITEM1", *annotations: dict, **record
    ) -> Paper:
        """A paper imported from the item's PDF, which Zotero still holds."""
        paper = self.paper(user, title=f"Paper {key}")
        self.imported(user, key, paper, **record)
        self.zotero.add(article(key), file=pdf(), annotations=annotations)
        return paper

    def sync(self, user: CurrentUser) -> dict:
        response = zotero_import_api.zotero_sync(current_user=user, db=self.db)
        return response.model_dump()

    def highlights(self, paper: Paper) -> list[Highlight]:
        self.db.expire_all()
        return self.db.query(Highlight).filter(Highlight.paper_id == paper.id).all()


class TestAnnotationSync(SyncTestCase):
    def test_annotations_made_in_zotero_become_highlights_once(self) -> None:
        user = self.connected_user()
        paper = self.linked(
            user, "ITEM1", highlight("ANN1", QUOTE, annotationComment="Key claim.")
        )

        first = self.sync(user)
        again = self.sync(user)
        self.zotero.children["ITEM1-PDF"].append(
            highlight("ANN2", "Attention mechanisms relate positions")
        )
        later = self.sync(user)

        self.assertEqual(
            [r["new_annotations_count"] for r in (first, again, later)], [1, 0, 1]
        )
        made = {h.zotero_annotation_key: h for h in self.highlights(paper)}
        self.assertEqual(set(made), {"ANN1", "ANN2"})
        self.assertEqual((made["ANN1"].raw_text, made["ANN1"].page_number), (QUOTE, 1))
        self.assertEqual([a.content for a in made["ANN1"].annotations], ["Key claim."])

    def test_a_highlight_the_user_already_made_is_not_duplicated(self) -> None:
        # The same passage highlighted on both sides is one highlight, which
        # takes the Zotero annotation's key so later syncs leave it alone.
        user = self.connected_user()
        paper = self.linked(user, "ITEM1", highlight("ANN1", QUOTE))
        self.db.add(
            Highlight(paper_id=paper.id, user_id=user.id, raw_text=QUOTE, page_number=1)
        )
        self.db.commit()

        self.sync(user)

        self.assertEqual(
            [h.zotero_annotation_key for h in self.highlights(paper)], ["ANN1"]
        )

    def test_a_paper_that_cannot_sync_says_why_and_resumes(self) -> None:
        user = self.connected_user()
        self.linked(user, "FINE", highlight("ANN1", QUOTE))
        for key in ("GONE", "DENIED", "BROKEN"):
            self.linked(user, key)
        # The user removed the attachment from their Zotero library.
        removed = self.zotero.children.pop("GONE-PDF")
        self.zotero.failing["DENIED-PDF"] = 403
        self.zotero.failing["BROKEN-PDF"] = 400

        result = self.sync(user)

        self.assertEqual(
            {e["title"]: e["error"] for e in result["errors"]},
            {
                "Paper GONE": ATTACHMENT_MISSING_MESSAGE,
                "Paper DENIED": ZOTERO_ACCESS_DENIED_MESSAGE,
                "Paper BROKEN": SYNC_FAILED_MESSAGE,
            },
        )
        # The papers that can sync still do.
        self.assertEqual(
            (result["synced_papers_count"], result["new_annotations_count"]), (1, 1)
        )

        self.zotero.children["GONE-PDF"] = removed
        restored = self.sync(user)

        self.assertEqual(
            {e["zotero_item_key"] for e in restored["errors"]}, {"DENIED", "BROKEN"}
        )
        self.assertEqual(restored["synced_papers_count"], 2)

    def test_only_finished_imports_of_a_pdf_attachment_are_synced(self) -> None:
        user, stranger = self.connected_user(), self.connected_user()
        self.linked(user, "RECENT", last_synced_at=ago(hours=1))
        self.linked(user, "NEVER")
        self.linked(user, "STALE", last_synced_at=ago(days=2))
        # None of these has annotations in Zotero to bring in.
        self.linked(
            user,
            "FROM-URL",
            import_source=ZoteroImportSource.URL,
            zotero_attachment_key=None,
        )
        self.linked(user, "IN-PROGRESS", status=ZoteroImportStatus.PROCESSING)
        self.linked(user, "FAILED", status=ZoteroImportStatus.FAILED)
        self.imported(user, "PAPER-DELETED", None)
        self.linked(stranger, "THEIRS")

        result = sync_batch(self.db, user=user, limit=50)

        # The longest unsynced first, so a library larger than one sync's
        # limit is worked through over successive syncs.
        self.assertEqual(
            [synced["zotero_item_key"] for synced in result["synced"]],
            ["NEVER", "STALE", "RECENT"],
        )
        self.assertEqual(result["errors"], [])


class TestDueForPeriodicSync(SyncTestCase):
    def test_users_with_a_connection_and_an_import_gone_a_day_unsynced(self) -> None:
        users = {
            name: self.connected_user()
            for name in ("never", "stale", "fresh", "disconnected", "url-only")
        }
        self.linked(users["never"])
        self.linked(users["stale"], last_synced_at=ago(hours=25))
        self.linked(users["fresh"], last_synced_at=ago(hours=1))
        # Imported papers outlive the connection they came through.
        self.linked(users["disconnected"])
        zotero_crud.delete_by_user_id(self.db, user_id=users["disconnected"].id)
        self.linked(
            users["url-only"],
            import_source=ZoteroImportSource.URL,
            zotero_attachment_key=None,
        )

        due = set(zotero_import_crud.list_user_ids_due_for_sync(self.db))

        self.assertEqual(
            due & {user.id for user in users.values()},
            {users["never"].id, users["stale"].id},
        )


class TestRequestRetries(unittest.TestCase):
    def setUp(self) -> None:
        self.zotero = FakeZotero()
        self.zotero.add(article("ITEM1"), file=pdf())
        for patcher in (
            patch.object(requests.Session, "request", self.zotero.request),
            patch("app.integrations.zotero_api.time.sleep"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = ZoteroApiClient(zotero_user_id=ZOTERO_USER_ID, api_key="key")

    def test_a_failure_another_attempt_could_clear_is_retried(self) -> None:
        for failures in ([503, 429], [requests.ConnectionError("connection reset")]):
            with self.subTest(failures=failures):
                self.zotero.failing["ITEM1"] = list(failures)

                children = self.client.get_children("ITEM1")

                self.assertEqual([child["key"] for child in children], ["ITEM1-PDF"])

    def test_a_request_zotero_refuses_is_not_sent_again(self) -> None:
        # Retrying a refusal only slows an import down: a 404 is how Zotero
        # answers for every attachment whose file it never stored.
        for status in (403, 404):
            with self.subTest(status=status):
                self.zotero.failing["ITEM1"] = status
                self.zotero.requested.clear()

                with self.assertRaises(requests.HTTPError):
                    self.client.get_children("ITEM1")

                self.assertEqual(len(self.zotero.requested), 1)


class TestConnectCallback(DatabaseTestCase):
    def test_a_token_that_cannot_have_been_stored_is_sent_back(self) -> None:
        response = TestClient(app, follow_redirects=False).get(
            "/api/auth/zotero/callback",
            params={"oauth_token": "token\x00", "oauth_verifier": "verifier"},
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["location"].endswith("zotero=error"))


if __name__ == "__main__":
    unittest.main()
