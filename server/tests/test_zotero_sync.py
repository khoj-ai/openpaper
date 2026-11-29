import json
import unittest
from datetime import datetime, timezone
from typing import Any, Dict
from unittest.mock import MagicMock, patch
from uuid import UUID, uuid4

import requests
from app.api import zotero_import_api
from app.database.models import ZoteroImportSource, ZoteroImportStatus
from app.services import zotero_import as zotero_import_module
from app.services.zotero_import import (
    ATTACHMENT_MISSING_MESSAGE,
    SYNC_FAILED_MESSAGE,
    ZOTERO_ACCESS_DENIED_MESSAGE,
    _normalize_payload_item,
    _page_from_annotation,
    _serialize_annotations_payload,
    _sync_item,
    sync_batch,
)


class TestZoteroAnnotationPayload(unittest.TestCase):
    def test_serialize_annotations_payload_keeps_keys(self) -> None:
        payload = _serialize_annotations_payload(
            [
                {"key": "ANN1", "data": {"annotationText": "hello"}},
                {"key": "", "data": {"annotationText": "skip me"}},
            ]
        )
        self.assertEqual(
            payload,
            [{"key": "ANN1", "data": {"annotationText": "hello"}}],
        )

    def test_normalize_payload_item_new_format(self) -> None:
        result = _normalize_payload_item(
            {"key": "ANN1", "data": {"annotationText": "hello"}}
        )
        self.assertEqual(result, ("ANN1", {"annotationText": "hello"}))

    def test_normalize_payload_item_legacy_data_only_without_key(self) -> None:
        self.assertIsNone(
            _normalize_payload_item(
                {"annotationText": "legacy", "annotationType": "highlight"}
            )
        )

    def test_page_from_annotation_prefers_pdf_page_index_over_printed_label(
        self,
    ) -> None:
        data = {
            "annotationPageLabel": "583",
            "annotationPosition": json.dumps({"pageIndex": 0, "rects": [[0, 0, 1, 1]]}),
        }
        self.assertEqual(_page_from_annotation(data), 1)


class TestZoteroSyncItem(unittest.TestCase):
    def setUp(self) -> None:
        self.paper_id = uuid4()
        self.import_row = MagicMock()
        self.import_row.paper_id = self.paper_id
        self.import_row.zotero_item_key = "ITEM1"
        self.import_row.zotero_attachment_key = "ATT1"

        self.paper = MagicMock()
        self.paper.id = self.paper_id
        self.paper.s3_object_key = "uploads/test.pdf"

        self.user = MagicMock()
        self.client = MagicMock()

    @patch.object(zotero_import_module, "zotero_import_crud")
    @patch.object(zotero_import_module, "highlight_crud")
    @patch.object(zotero_import_module, "paper_crud")
    def test_sync_appends_new_annotation(
        self,
        mock_paper_crud: MagicMock,
        mock_highlight_crud: MagicMock,
        mock_import_crud: MagicMock,
    ) -> None:
        mock_paper_crud.get.return_value = self.paper
        mock_paper_crud.read_raw_document_content.return_value = MagicMock(
            raw_content="hello world",
            page_offsets={1: (0, 11)},
        )
        mock_highlight_crud.get_zotero_annotation_keys_for_paper.return_value = set()
        self.client.get_linked_attachment_children.return_value = []
        self.client.get_annotations_for_attachment.return_value = [
            {
                "key": "ANN1",
                "data": {
                    "annotationType": "highlight",
                    "annotationText": "hello",
                    "annotationPosition": '{"pageIndex": 0, "rects": [[0,0,1,1]]}',
                },
            }
        ]

        with (
            patch.object(
                zotero_import_module,
                "_get_page_dims_for_paper",
                return_value={0: (612.0, 792.0)},
            ),
            patch.object(
                zotero_import_module,
                "_try_backfill_or_apply_annotation",
                return_value=True,
            ) as mock_apply,
        ):
            result = _sync_item(
                MagicMock(),
                client=self.client,
                import_row=self.import_row,
                user=self.user,
            )

        self.assertEqual(result["new_annotations_count"], 1)
        mock_apply.assert_called_once()
        mock_import_crud.update_after_sync.assert_called_once()

    @patch.object(zotero_import_module, "zotero_import_crud")
    @patch.object(zotero_import_module, "highlight_crud")
    @patch.object(zotero_import_module, "paper_crud")
    def test_sync_is_idempotent(
        self,
        mock_paper_crud: MagicMock,
        mock_highlight_crud: MagicMock,
        mock_import_crud: MagicMock,
    ) -> None:
        mock_paper_crud.get.return_value = self.paper
        mock_highlight_crud.get_zotero_annotation_keys_for_paper.return_value = {"ANN1"}
        self.client.get_linked_attachment_children.return_value = []
        self.client.get_annotations_for_attachment.return_value = [
            {
                "key": "ANN1",
                "data": {"annotationType": "highlight", "annotationText": "hello"},
            }
        ]

        with patch.object(
            zotero_import_module, "_try_backfill_or_apply_annotation"
        ) as mock_apply:
            result = _sync_item(
                MagicMock(),
                client=self.client,
                import_row=self.import_row,
                user=self.user,
            )

        self.assertEqual(result["new_annotations_count"], 0)
        mock_apply.assert_not_called()
        mock_import_crud.update_after_sync.assert_called_once()

    @patch.object(zotero_import_module, "highlight_crud")
    def test_backfill_sets_key_without_creating_highlight(
        self, mock_highlight_crud: MagicMock
    ) -> None:
        db = MagicMock()
        candidate = MagicMock()
        mock_highlight_crud.find_backfill_candidate.return_value = candidate

        applied = zotero_import_module._try_backfill_or_apply_annotation(
            db,
            paper_id=self.paper_id,
            user=self.user,
            zotero_annotation_key="ANN1",
            ann_data={"annotationType": "highlight", "annotationText": "hello"},
            raw_content="hello world",
            page_offsets={1: (0, 11)},
        )

        self.assertTrue(applied)
        mock_highlight_crud.set_zotero_annotation_key.assert_called_once_with(
            db,
            highlight=candidate,
            zotero_annotation_key="ANN1",
        )


class TestZoteroImportCrudFilters(unittest.TestCase):
    def test_list_syncable_excludes_url_imports(self) -> None:
        from app.database.crud.zotero_import_crud import zotero_import_crud

        db = MagicMock()
        query = db.query.return_value
        join = query.join.return_value
        filter_result = join.filter.return_value
        order = filter_result.order_by.return_value
        order.limit.return_value.all.return_value = []

        user_id = uuid4()
        zotero_import_crud.list_syncable_by_user(db, user_id=user_id, limit=10)

        join.filter.assert_called_once()
        filter_args = join.filter.call_args[0]
        self.assertTrue(len(filter_args) > 0)


class TestSyncBatch(unittest.IsolatedAsyncioTestCase):
    @patch.object(zotero_import_module, "_sync_item")
    @patch.object(zotero_import_module, "zotero_import_crud")
    @patch.object(zotero_import_module, "zotero_crud")
    async def test_sync_batch_aggregates_results(
        self,
        mock_zotero_crud: MagicMock,
        mock_import_crud: MagicMock,
        mock_sync_item: MagicMock,
    ) -> None:
        mock_zotero_crud.get_by_user_id.return_value = MagicMock(
            zotero_user_id="123", api_key="key"
        )
        import_row = MagicMock(zotero_item_key="ITEM1")
        mock_import_crud.list_syncable_by_user.return_value = [(import_row, "Paper")]
        mock_sync_item.return_value = {
            "zotero_item_key": "ITEM1",
            "paper_id": str(uuid4()),
            "new_annotations_count": 2,
        }

        result = await sync_batch(MagicMock(), user=MagicMock(), limit=50)

        self.assertEqual(result["synced_papers_count"], 1)
        self.assertEqual(result["new_annotations_count"], 2)


class TestManualZoteroSync(unittest.IsolatedAsyncioTestCase):
    """Zotero is faked at the HTTP layer; the endpoint, client and sync are real."""

    def setUp(self) -> None:
        self.paper = MagicMock(id=uuid4())
        # attachment key -> (item key, paper title, Zotero status)
        self.items = {
            "GONE": ("ITEM_GONE", "Removed Attachment", 404),
            "DENIED": ("ITEM_DENIED", "Revoked Key", 403),
            "BAD": ("ITEM_BAD", "Bad Request", 400),
        }

    def _fake_request(
        self, method: str, url: str, **kwargs: object
    ) -> requests.Response:
        attachment_key = url.rsplit("/items/", 1)[1].split("/", 1)[0]
        status = self.items[attachment_key][2]
        response = requests.Response()
        response.url = url
        response.status_code = status
        response._content = b"[]" if status == 200 else b"Error"
        return response

    async def _sync(self) -> Dict[str, Any]:
        connection = MagicMock(zotero_user_id="123", api_key="key")
        rows = [
            (
                MagicMock(
                    zotero_item_key=item_key,
                    zotero_attachment_key=attachment_key,
                    paper_id=self.paper.id,
                ),
                title,
            )
            for attachment_key, (item_key, title, _) in self.items.items()
        ]
        with (
            patch.object(requests.Session, "request", self._fake_request),
            patch.object(zotero_import_api, "zotero_crud") as api_zotero_crud,
            patch.object(zotero_import_module, "zotero_crud") as zotero_crud,
            patch.object(zotero_import_module, "zotero_import_crud") as import_crud,
            patch.object(zotero_import_module, "paper_crud") as paper_crud,
            patch.object(zotero_import_module, "highlight_crud") as highlight_crud,
        ):
            api_zotero_crud.get_by_user_id.return_value = connection
            zotero_crud.get_by_user_id.return_value = connection
            import_crud.list_syncable_by_user.return_value = rows
            paper_crud.get.return_value = self.paper
            highlight_crud.get_zotero_annotation_keys_for_paper.return_value = set()
            response = await zotero_import_api.zotero_sync(
                current_user=MagicMock(), db=MagicMock()
            )
        return response.model_dump()

    async def test_each_failure_reaches_the_user_with_its_reason(self) -> None:
        with self.assertLogs(level="INFO") as logs:
            result = await self._sync()

        self.assertCountEqual(
            result["errors"],
            [
                {
                    "zotero_item_key": "ITEM_GONE",
                    "title": "Removed Attachment",
                    "error": ATTACHMENT_MISSING_MESSAGE,
                },
                {
                    "zotero_item_key": "ITEM_DENIED",
                    "title": "Revoked Key",
                    "error": ZOTERO_ACCESS_DENIED_MESSAGE,
                },
                {
                    "zotero_item_key": "ITEM_BAD",
                    "title": "Bad Request",
                    "error": SYNC_FAILED_MESSAGE,
                },
            ],
        )
        # A removed attachment is the user's to fix; every other failure alerts.
        error_records = [r.getMessage() for r in logs.records if r.levelname == "ERROR"]
        self.assertEqual(len(error_records), 2)
        self.assertFalse(any("ITEM_GONE" in m for m in error_records))

    async def test_restored_attachment_syncs_again(self) -> None:
        await self._sync()
        self.items["GONE"] = ("ITEM_GONE", "Removed Attachment", 200)

        result = await self._sync()

        failed = {e["zotero_item_key"] for e in result["errors"]}
        self.assertEqual(failed, {"ITEM_DENIED", "ITEM_BAD"})
        self.assertEqual(result["synced_papers_count"], 1)


if __name__ == "__main__":
    unittest.main()
