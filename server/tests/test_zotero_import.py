"""Importing papers from a Zotero library.

An import uploads the item's PDF, creates the paper from Zotero's own metadata
and hands it to the jobs worker, whose result brings in the item's
annotations. An item for a paper the user already has, matched by DOI, is
linked to that paper rather than imported again, and an import never takes
the user past their plan's paper limit.
"""

import unittest
from datetime import datetime, timedelta, timezone

from app.database.crud.zotero_import_crud import zotero_import_crud
from app.database.models import (
    Highlight,
    Paper,
    SubscriptionPlan,
    ZoteroImportedItem,
    ZoteroImportSource,
    ZoteroImportStatus,
)
from app.schemas.user import CurrentUser
from app.services.zotero_import import (
    FILE_NOT_STORED_MESSAGE,
    apply_zotero_annotations,
    auto_import_new_papers,
    import_batch,
    sync_batch,
)
from tests.zotero_fake import PAGE_TEXT, ZoteroTestCase, article, highlight, pdf

QUOTE = "We propose the Transformer, based solely on attention."


class ImportTestCase(ZoteroTestCase):
    def papers(self, user: CurrentUser) -> list[Paper]:
        self.db.expire_all()
        return self.db.query(Paper).filter(Paper.user_id == user.id).all()

    def record(self, user: CurrentUser, item_key: str) -> ZoteroImportedItem:
        self.db.expire_all()
        record = zotero_import_crud.get_by_item_key(
            self.db, user_id=user.id, zotero_item_key=item_key
        )
        assert record is not None
        return record

    def highlights(self, paper: Paper) -> list[Highlight]:
        self.db.expire_all()
        return self.db.query(Highlight).filter(Highlight.paper_id == paper.id).all()


class TestImport(ImportTestCase):
    async def test_an_item_becomes_a_paper_with_zoteros_metadata(self) -> None:
        user = self.connected_user()
        file = pdf()
        attachment = self.zotero.add(
            article(
                "ITEM1",
                DOI="10.1234/attention",
                abstractNote="A new network architecture.",
                tags=[{"tag": "transformers"}, {"tag": " "}],
            ),
            file=file,
            annotations=(highlight("ANN1", QUOTE),),
        )

        result = await import_batch(self.db, user=user, item_keys=["ITEM1"])

        self.assertEqual((result["imported_count"], result["errors"]), (1, []))
        (paper,) = self.papers(user)
        self.assertEqual(
            (paper.title, paper.authors, paper.doi, paper.abstract),
            (
                "Attention Is All You Need",
                ["Ada Lovelace"],
                "10.1234/attention",
                "A new network architecture.",
            ),
        )
        self.assertEqual(paper.publish_date.date().isoformat(), "2017-06-12")
        self.assertEqual([tag.name for tag in paper.tags], ["transformers"])
        self.assertEqual(self.s3.objects[paper.s3_object_key], file)

        # The record holds what finishing the import takes, once the worker
        # is done: the paper, and the annotations to put on it.
        record = self.record(user, "ITEM1")
        self.assertEqual(
            (record.status, record.paper_id, record.zotero_attachment_key),
            (ZoteroImportStatus.PROCESSING, paper.id, attachment),
        )
        self.assertEqual([a["key"] for a in record.annotations_payload], ["ANN1"])

        # Zotero's metadata stands, so the worker is told not to extract its own.
        task = self.send_task.call_args.kwargs["kwargs"]
        self.assertEqual(
            (task["s3_object_key"], task["skip_metadata_extraction"]),
            (paper.s3_object_key, True),
        )
        self.assertTrue(
            task["webhook_url"].endswith(f"/paper-processing/{record.upload_job_id}")
        )

    async def test_the_workers_result_brings_in_the_items_annotations(self) -> None:
        user = self.connected_user()
        self.zotero.add(
            article("ITEM1"),
            file=pdf(),
            annotations=(
                highlight(
                    "ANN1",
                    QUOTE,
                    annotationComment="The central claim.",
                    annotationPageLabel="583",
                ),
                highlight("ANN2", "", annotationType="ink"),
            ),
        )
        await import_batch(self.db, user=user, item_keys=["ITEM1"])
        (paper,) = self.papers(user)
        # The worker's text of the PDF, as the processing webhook saves it.
        paper.raw_content = PAGE_TEXT
        paper.page_offset_map = {"1": [0, len(PAGE_TEXT)]}
        self.db.commit()

        apply_zotero_annotations(
            self.db,
            upload_job_id=str(self.record(user, "ITEM1").upload_job_id),
            paper_id=str(paper.id),
            user=user,
        )

        (made,) = self.highlights(paper)
        self.assertEqual(
            (made.zotero_annotation_key, made.raw_text, made.color),
            ("ANN1", QUOTE, "green"),
        )
        self.assertEqual(PAGE_TEXT[made.start_offset : made.end_offset], QUOTE)
        # The page of the PDF, not the journal's page number printed on it.
        self.assertEqual(made.page_number, 1)
        # Placed in the PDF's own coordinates, on a page of the PDF's size.
        self.assertEqual(
            made.position["boundingRect"],
            {
                "x1": 72,
                "y1": 700,
                "x2": 300,
                "y2": 712,
                "width": 612,
                "height": 792,
                "pageNumber": 1,
            },
        )
        self.assertTrue(made.position["usePdfCoordinates"])
        self.assertEqual([a.content for a in made.annotations], ["The central claim."])
        self.assertEqual(
            self.record(user, "ITEM1").status, ZoteroImportStatus.COMPLETED
        )

    async def test_an_item_without_a_pdf_is_imported_from_its_url(self) -> None:
        user = self.connected_user()
        url = "https://arxiv.org/pdf/1706.03762"
        self.zotero.add(article("ITEM1", url=url), attached=False)
        self.zotero.web[url] = pdf()

        result = await import_batch(self.db, user=user, item_keys=["ITEM1"])

        self.assertEqual((result["imported_count"], result["imported_via_url"]), (1, 1))
        (paper,) = self.papers(user)
        record = self.record(user, "ITEM1")
        self.assertEqual(
            (record.import_source, record.source_url, record.zotero_attachment_key),
            (ZoteroImportSource.URL, url, None),
        )

        # There is no Zotero attachment to take annotations from.
        apply_zotero_annotations(
            self.db,
            upload_job_id=str(record.upload_job_id),
            paper_id=str(paper.id),
            user=user,
        )
        self.assertEqual(
            self.record(user, "ITEM1").status, ZoteroImportStatus.COMPLETED
        )

    async def test_an_item_whose_pdf_cannot_be_fetched_says_what_to_do(self) -> None:
        user = self.connected_user()
        # Zotero lists a stored copy, but the file never reached its storage.
        self.zotero.add(article("UNSTORED", title="A"))
        self.zotero.add(article("LINKED", title="B"), link_mode="linked_file")
        self.zotero.add(article("BARE", title="C"), attached=False)
        self.zotero.add(article("REFUSED", title="D"), file=pdf())
        self.zotero.failing["REFUSED-PDF"] = 403

        result = await import_batch(
            self.db, user=user, item_keys=["UNSTORED", "LINKED", "BARE", "REFUSED"]
        )

        errors = {e["zotero_item_key"]: e["error"] for e in result["errors"]}
        self.assertEqual(errors["UNSTORED"], FILE_NOT_STORED_MESSAGE)
        self.assertIn("Store Copy of File", errors["LINKED"])
        self.assertEqual(errors["BARE"], "No PDF attached to this item in Zotero.")
        self.assertEqual(errors["REFUSED"], "PDF attachment download failed.")
        self.assertEqual(self.papers(user), [])
        # The reason is kept for the import's status, shown after a reload.
        record = self.record(user, "UNSTORED")
        self.assertEqual(
            (record.status, record.error_message),
            (ZoteroImportStatus.FAILED, FILE_NOT_STORED_MESSAGE),
        )

    async def test_a_paper_that_cannot_reach_the_worker_is_not_kept(self) -> None:
        user = self.connected_user()
        self.zotero.add(article("ITEM1"), file=pdf())
        self.send_task.side_effect = ConnectionRefusedError("broker is down")

        result = await import_batch(self.db, user=user, item_keys=["ITEM1"])

        self.assertEqual(
            (result["imported_count"], len(result["errors"])), (0, 1), result
        )
        # No paper is left in the library with nothing to read in it.
        self.assertEqual(self.papers(user), [])
        self.assertEqual(self.record(user, "ITEM1").status, ZoteroImportStatus.FAILED)


class TestImportOnce(ImportTestCase):
    async def test_an_item_whose_doi_the_user_has_is_linked_to_that_paper(self) -> None:
        user, stranger = self.connected_user(), self.connected_user()
        # The same DOI, however each side writes it.
        mine = self.paper(user, doi="https://doi.org/10.1234/ATTENTION")
        self.zotero.add(
            article("ITEM1", DOI="10.1234/attention"),
            file=pdf(),
            annotations=(highlight("ANN1", QUOTE),),
        )
        # Someone else's copy of a paper is not the user's.
        self.paper(stranger, doi="10.5555/theirs")
        self.zotero.add(
            article("ITEM2", title="Their paper", DOI="10.5555/theirs"), file=pdf()
        )

        result = await import_batch(self.db, user=user, item_keys=["ITEM1", "ITEM2"])

        self.assertEqual(
            (result["imported_count"], result["skipped_already_imported"]), (1, 1)
        )
        self.assertEqual(
            {paper.title for paper in self.papers(user)},
            {"Attention Is All You Need", "Their paper"},
        )
        record = self.record(user, "ITEM1")
        self.assertEqual(
            (record.status, record.paper_id), (ZoteroImportStatus.COMPLETED, mine.id)
        )
        # The item's annotations come to the paper it was linked to.
        self.assertEqual(
            [h.zotero_annotation_key for h in self.highlights(mine)], ["ANN1"]
        )

    async def test_two_items_for_one_doi_in_a_batch_become_one_paper(self) -> None:
        user = self.connected_user()
        for key in ("ITEM1", "ITEM2"):
            self.zotero.add(
                article(key, DOI="10.1234/attention"),
                file=pdf(),
                annotations=(highlight(f"{key}-ANN", QUOTE),),
            )

        result = await import_batch(self.db, user=user, item_keys=["ITEM1", "ITEM2"])

        self.assertEqual(
            (result["imported_count"], result["skipped_already_imported"]), (1, 1)
        )
        (paper,) = self.papers(user)
        second = self.record(user, "ITEM2")
        self.assertEqual(
            (second.status, second.paper_id), (ZoteroImportStatus.COMPLETED, paper.id)
        )

        # The second item's annotations wait for the worker's text of the
        # paper, and come in with the sync after it.
        paper.raw_content = PAGE_TEXT
        paper.page_offset_map = {"1": [0, len(PAGE_TEXT)]}
        self.db.commit()
        await sync_batch(self.db, user=user)

        self.assertEqual(
            [h.zotero_annotation_key for h in self.highlights(paper)], ["ITEM2-ANN"]
        )

    async def test_items_sharing_only_a_title_are_both_imported(self) -> None:
        # A title is not an identity: a preprint and its published version, or
        # two papers that happen to share one, are different papers.
        user = self.connected_user()
        for key in ("ITEM1", "ITEM2"):
            self.zotero.add(article(key), file=pdf())

        result = await import_batch(self.db, user=user, item_keys=["ITEM1", "ITEM2"])

        self.assertEqual(
            (result["imported_count"], result["skipped_already_imported"]), (2, 0)
        )
        self.assertEqual(len(self.papers(user)), 2)

    async def test_an_imported_item_is_skipped_while_its_paper_exists(self) -> None:
        user = self.connected_user()
        paper = self.paper(user)
        self.imported(user, "ITEM1", paper)
        self.zotero.add(article("ITEM1"), file=pdf())

        again = await import_batch(self.db, user=user, item_keys=["ITEM1"])

        self.assertEqual(
            (again["imported_count"], again["skipped_already_imported"]), (0, 1)
        )
        self.assertEqual(len(self.papers(user)), 1)

        # Deleting the paper frees its item to be imported again.
        self.db.delete(paper)
        self.db.commit()

        after = await import_batch(self.db, user=user, item_keys=["ITEM1"])

        self.assertEqual(after["imported_count"], 1)
        (imported,) = self.papers(user)
        record = self.record(user, "ITEM1")
        self.assertEqual(
            (record.status, record.paper_id),
            (ZoteroImportStatus.PROCESSING, imported.id),
        )


class TestPaperLimit(ImportTestCase):
    def library(self, *keys: str) -> list[str]:
        for key in keys:
            self.zotero.add(article(key, title=f"Paper {key}"), file=pdf())
        return list(keys)

    async def test_an_import_stops_at_the_papers_left_on_the_plan(self) -> None:
        basic = self.connected_user()
        researcher = self.connected_user(SubscriptionPlan.RESEARCHER)
        for user in (basic, researcher):
            for _ in range(9):
                self.paper(user)
        keys = self.library("ITEM1", "ITEM2")

        capped = await import_batch(self.db, user=basic, item_keys=keys)
        roomy = await import_batch(self.db, user=researcher, item_keys=keys)

        self.assertEqual((capped["imported_count"], roomy["imported_count"]), (1, 2))

    async def test_nothing_is_imported_at_the_limit(self) -> None:
        user = self.connected_user()
        for _ in range(10):
            self.paper(user)
        keys = self.library("ITEM1", "ITEM2")

        result = await import_batch(self.db, user=user, item_keys=keys)

        self.assertEqual(result["imported_count"], 0)
        self.assertEqual([e["zotero_item_key"] for e in result["errors"]], keys)
        self.assertIn("paper upload limit (10 papers)", result["errors"][0]["error"])
        self.assertEqual(len(self.papers(user)), 10)


class TestAutoImport(ImportTestCase):
    """Papers added to Zotero after a user's first import follow on their own."""

    async def test_only_items_added_since_the_last_import_are_brought_in(self) -> None:
        user = self.connected_user(SubscriptionPlan.RESEARCHER)
        self.imported(user, "FIRST", self.paper(user))
        soon = datetime.now(timezone.utc) + timedelta(hours=1)
        self.zotero.add(article("FIRST", title="Imported by hand"), file=pdf())
        self.zotero.add(article("OLD", title="In Zotero all along"), file=pdf())
        self.zotero.add(
            article(
                "NEW", title="Just added", dateAdded=soon.strftime("%Y-%m-%dT%H:%M:%SZ")
            ),
            file=pdf(),
        )

        result = await auto_import_new_papers(self.db, user=user)

        self.assertEqual(result["auto_imported_count"], 1)
        self.assertEqual(
            {paper.title for paper in self.papers(user)},
            {"Attention Is All You Need", "Just added"},
        )

    async def test_nothing_follows_until_the_user_has_imported_something(self) -> None:
        user = self.connected_user(SubscriptionPlan.RESEARCHER)
        self.zotero.add(article("ITEM1"), file=pdf())

        result = await auto_import_new_papers(self.db, user=user)

        self.assertEqual(result["auto_imported_count"], 0)
        self.assertEqual(self.papers(user), [])


if __name__ == "__main__":
    unittest.main()
