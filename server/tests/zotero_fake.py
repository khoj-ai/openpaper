"""A Zotero library to import from and sync with, and the test case built on it.

Only what lies outside the app is faked: Zotero's Web API (and any other URL a
PDF is fetched from) at `requests.Session.request`, S3 at its client, and the
jobs queue at Celery's `send_task`. The API client, the import and sync
services and their queries run for real against the database.
"""

import io
import json
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pymupdf
import requests
from app.database.models import (
    Paper,
    Subscription,
    SubscriptionPlan,
    SubscriptionStatus,
    ZoteroConnection,
    ZoteroImportedItem,
    ZoteroImportSource,
    ZoteroImportStatus,
)
from app.helpers.s3 import s3_service
from app.schemas.user import CurrentUser
from tests.db import DatabaseTestCase

ZOTERO_USER_ID = "4242"
API = f"https://api.zotero.org/users/{ZOTERO_USER_ID}"

PAGE_TEXT = (
    "Attention mechanisms relate positions of a single sequence.\n"
    "We propose the Transformer, based solely on attention.\n"
) + "\n".join(f"Line {n} of the body of the paper." for n in range(40))


def pdf(text: str = PAGE_TEXT) -> bytes:
    with pymupdf.open() as doc:
        doc.new_page(width=612, height=792).insert_text((72, 72), text)
        return doc.tobytes()


def article(key: str, *, title: str = "Attention Is All You Need", **data: Any) -> dict:
    return {
        "key": key,
        "data": {
            "key": key,
            "itemType": "journalArticle",
            "title": title,
            "creators": [
                {"creatorType": "author", "firstName": "Ada", "lastName": "Lovelace"},
                {"creatorType": "editor", "firstName": "Ed", "lastName": "Itor"},
            ],
            "date": "2017-06-12",
            "dateAdded": "2024-01-01T00:00:00Z",
            **data,
        },
    }


def highlight(key: str, text: str, **data: Any) -> dict:
    """A highlight on the first page of the PDF, as Zotero's reader saves it."""
    return {
        "key": key,
        "data": {
            "itemType": "annotation",
            "annotationType": "highlight",
            "annotationText": text,
            "annotationColor": "#5fb236",
            "annotationPosition": json.dumps(
                {"pageIndex": 0, "rects": [[72, 700, 300, 712]]}
            ),
            **data,
        },
    }


def response(status: int, body: Any = b"", url: str = "") -> requests.Response:
    reply = requests.Response()
    reply.status_code = status
    reply.url = url
    reply._content = body if isinstance(body, bytes) else json.dumps(body).encode()
    reply._content_consumed = True  # type: ignore[attr-defined]
    return reply


class FakeZotero:
    """Answers requests from the library it holds; an item or attachment it
    doesn't hold is a 404, as it is for Zotero."""

    def __init__(self) -> None:
        self.items: dict[str, dict] = {}
        self.children: dict[str, list[dict]] = {}
        self.files: dict[str, bytes] = {}
        # A status to answer with, for every request under an item's key. A
        # list is answered from in turn, then the request goes through.
        self.failing: dict[str, int | list[int | Exception]] = {}
        # PDFs served from outside Zotero, by URL.
        self.web: dict[str, bytes] = {}
        self.requested: list[str] = []

    def add(
        self,
        item: dict,
        *,
        file: bytes | None = None,
        annotations: tuple[dict, ...] = (),
        link_mode: str = "imported_file",
        attached: bool = True,
    ) -> str:
        """Hold an item, with a PDF attachment unless told otherwise. `file`
        is what Zotero stores of it. Returns the attachment's key."""
        key = item["key"]
        attachment_key = f"{key}-PDF"
        self.items[key] = item
        self.children[key] = []
        if attached:
            self.children[key].append(
                {
                    "key": attachment_key,
                    "data": {
                        "itemType": "attachment",
                        "contentType": "application/pdf",
                        "linkMode": link_mode,
                        "parentItem": key,
                    },
                }
            )
            self.children[attachment_key] = list(annotations)
        if file is not None:
            self.files[attachment_key] = file
        return attachment_key

    def request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        self.requested.append(url)
        if not url.startswith(API):
            body = self.web.get(url)
            return response(404 if body is None else 200, body or b"", url)

        params = kwargs.get("params") or {}
        path = url.removeprefix(API).strip("/").split("/")
        if path == ["collections"]:
            return response(200, [], url)
        if path == ["items", "top"]:
            start = params.get("start", 0)
            items = list(self.items.values())[start : start + params["limit"]]
            return response(200, items, url)
        if path == ["items"] and "itemKey" in params:
            keys = params["itemKey"].split(",")
            return response(200, [self.items[k] for k in keys if k in self.items], url)
        if path == ["items"]:
            attachments = [
                child
                for children in self.children.values()
                for child in children
                if child["data"]["itemType"] == "attachment"
            ]
            return response(200, attachments[params.get("start", 0) :], url)

        _, key, resource = path
        failure = self.failing.get(key)
        if isinstance(failure, list):
            failure = failure.pop(0) if failure else None
        if isinstance(failure, Exception):
            raise failure
        if failure:
            return response(failure, b"Error", url)
        held = self.files if resource == "file" else self.children
        if key not in held:
            return response(404, b"Not found", url)
        return response(200, held[key], url)


class FakeS3:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def upload_fileobj(self, file: io.BytesIO, bucket: str, key: str, **_: Any) -> None:
        self.objects[key] = file.read()

    def get_object(self, Bucket: str, Key: str) -> dict:
        return {"Body": io.BytesIO(self.objects[Key])}


class ZoteroTestCase(DatabaseTestCase, unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.zotero = FakeZotero()
        self.s3 = FakeS3()
        self.send_task = self.start(
            patch("celery.Celery.send_task", return_value=SimpleNamespace(id="task-1"))
        )
        self.start(patch.object(requests.Session, "request", self.zotero.request))
        self.start(patch.object(s3_service, "s3_client", self.s3))

    def start(self, patcher: Any) -> Any:
        self.addCleanup(patcher.stop)
        return patcher.start()

    def connected_user(self, plan: SubscriptionPlan | None = None) -> CurrentUser:
        """A user whose Zotero account is connected, on the Basic plan unless
        given a paid one."""
        user = self.make_user()
        self.db.add(
            ZoteroConnection(
                user_id=user.id, zotero_user_id=ZOTERO_USER_ID, api_key="zotero-key"
            )
        )
        if plan:
            self.db.add(
                Subscription(
                    user_id=user.id,
                    plan=plan.value,
                    status=SubscriptionStatus.ACTIVE.value,
                    current_period_end=datetime.now(timezone.utc) + timedelta(days=30),
                )
            )
        self.db.commit()
        return CurrentUser(id=user.id, email=user.email, name=user.name)

    def paper(self, user: CurrentUser, **fields: Any) -> Paper:
        """A processed paper in the user's library, its PDF in S3."""
        key = f"uploads/{len(self.s3.objects)}-{user.id}.pdf"
        self.s3.objects[key] = pdf()
        paper = Paper(
            **{
                "user_id": user.id,
                "file_url": f"https://files.example.com/{key}",
                "s3_object_key": key,
                "title": "Attention Is All You Need",
                "raw_content": PAGE_TEXT,
                "page_offset_map": {"1": [0, len(PAGE_TEXT)]},
                **fields,
            }
        )
        self.db.add(paper)
        self.db.commit()
        return paper

    def imported(
        self, user: CurrentUser, item_key: str, paper: Paper | None, **fields: Any
    ) -> ZoteroImportedItem:
        """The record of a finished import from the item's PDF attachment."""
        row = ZoteroImportedItem(
            **{
                "user_id": user.id,
                "zotero_item_key": item_key,
                "zotero_attachment_key": f"{item_key}-PDF",
                "import_source": ZoteroImportSource.PDF_ATTACHMENT,
                "status": ZoteroImportStatus.COMPLETED,
                "paper_id": paper.id if paper else None,
                **fields,
            }
        )
        self.db.add(row)
        self.db.commit()
        return row
