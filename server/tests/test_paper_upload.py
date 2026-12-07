"""A PDF upload through the route, with the database real and S3 and the jobs
queue faked at their clients. PDFs fetched from a URL come from a web server
on loopback, which a fake DNS lets stand in for public hosts."""

import asyncio
import socket
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx
from app.auth.dependencies import SESSION_COOKIE_NAME
from app.database.crud.user_crud import user as user_crud
from app.database.database import engine
from app.database.models import Paper, PaperUploadJob
from app.helpers import public_http
from app.helpers.parser import URL_FETCH_FAILED_MESSAGE, validate_url_and_fetch_pdf
from app.helpers.s3 import s3_service
from app.main import app
from sqlalchemy import text
from tests.db import DatabaseTestCase
from tests.zotero_fake import FakeS3, pdf

Page = tuple[int, dict[str, str], bytes]


def serve(test: unittest.TestCase, pages: dict[str, Page]) -> tuple[int, list[str]]:
    """Serve `pages` by path on loopback. Returns the port and the paths asked for."""
    requested: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requested.append(self.path)
            status, headers, body = pages.get(self.path, (404, {}, b""))
            self.send_response(status)
            for name, value in {**headers, "Content-Length": str(len(body))}.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    test.addCleanup(server.server_close)
    test.addCleanup(server.shutdown)
    return server.server_address[1], requested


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

    def test_a_url_on_the_servers_own_network_is_refused_without_a_request(
        self,
    ) -> None:
        port, requested = serve(self, {"/paper.pdf": (200, {}, pdf())})
        token = user_crud.create_session(self.db, user_id=self.make_user().id).token

        async def upload() -> httpx.Response:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test",
                cookies={SESSION_COOKIE_NAME: str(token)},
            ) as client:
                return await client.post(
                    "/api/paper/upload/from-url/",
                    json={"url": f"http://127.0.0.1:{port}/paper.pdf"},
                )

        response = asyncio.run(upload())

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {"message": URL_FETCH_FAILED_MESSAGE})
        self.assertEqual(requested, [])


class TestFetchPdfFromUrl(unittest.TestCase):
    def test_only_public_addresses_are_reachable(self) -> None:
        public = ["8.8.8.8", "151.101.1.140", "2606:4700::1111"]
        non_public = [
            *("127.0.0.1", "10.1.2.3", "172.16.0.1", "192.168.1.1"),
            *("169.254.169.254", "100.64.0.1", "0.0.0.0", "224.0.0.1"),
            *("240.0.0.1", "255.255.255.255", "::1", "::", "fe80::1"),
            *("fd00:ec2::254", "ff0e::1", "::7f00:1", "64:ff9b::a00:1"),
            *("::ffff:127.0.0.1", "::ffff:169.254.169.254"),
        ]
        for address in public:
            self.assertTrue(public_http.is_public_address(address), address)
        for address in non_public:
            self.assertFalse(public_http.is_public_address(address), address)

    def public_web(self, pages: dict[str, Page]) -> tuple[str, list[str]]:
        """Serve `pages` as the public host papers.example: a fake DNS names
        the loopback server, and 127.0.0.1 stands in for a public address.
        Returns the base URL and the paths asked for."""
        port, requested = serve(self, pages)
        # Each lookup takes the next answer; the last one repeats.
        dns: dict[str, list[list[str]]] = {
            "papers.example": [["127.0.0.1"]],
            "intranet.example": [["10.0.0.7"]],
            "mixed.example": [["127.0.0.1", "10.0.0.7"]],
            "rebind.example": [["127.0.0.1"], ["10.0.0.7"]],
        }
        self.lookups: list[str] = []
        real_getaddrinfo = socket.getaddrinfo
        real_is_public = public_http.is_public_address

        def getaddrinfo(host: str, port: int, *args: Any, **kwargs: Any) -> Any:
            if host not in dns:
                return real_getaddrinfo(host, port, *args, **kwargs)
            self.lookups.append(host)
            answers = dns[host]
            addresses = answers.pop(0) if len(answers) > 1 else answers[0]
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))
                for address in addresses
            ]

        for patcher in (
            patch("socket.getaddrinfo", getaddrinfo),
            patch.object(
                public_http,
                "is_public_address",
                lambda address: address == "127.0.0.1" or real_is_public(address),
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        return f"http://papers.example:{port}", requested

    def test_publisher_redirects_are_followed_to_the_pdf(self) -> None:
        paper = pdf()
        pages: dict[str, Page] = {
            "/pdf/1706.03762": (302, {"Location": "/pdf/1706.03762v7"}, b""),
            "/pdf/1706.03762v7": (200, {"Content-Type": "application/pdf"}, paper),
        }
        base, requested = self.public_web(pages)
        pages["/abs/1706.03762"] = (301, {"Location": f"{base}/pdf/1706.03762"}, b"")

        result = validate_url_and_fetch_pdf(f"{base}/abs/1706.03762")

        self.assertEqual(result, (True, paper, ""))
        self.assertEqual(len(requested), 3)

    def test_a_redirect_off_the_public_internet_is_refused_before_connecting(
        self,
    ) -> None:
        pages: dict[str, Page] = {"/internal": (200, {}, pdf())}
        base, requested = self.public_web(pages)
        port = base.rsplit(":", 1)[1]
        for target in (
            f"http://intranet.example:{port}/internal",
            f"http://mixed.example:{port}/internal",
            f"http://0.0.0.0:{port}/internal",
            f"http://[::1]:{port}/internal",
            "http://[::ffff:169.254.169.254]/latest/meta-data/",
            "file:///etc/passwd",
        ):
            with self.subTest(target=target):
                requested.clear()
                pages["/paper"] = (302, {"Location": target}, b"")

                result = validate_url_and_fetch_pdf(f"{base}/paper")

                self.assertEqual(result, (False, b"", URL_FETCH_FAILED_MESSAGE))
                self.assertEqual(requested, ["/paper"])

    def test_the_address_checked_is_the_address_connected_to(self) -> None:
        paper = pdf()
        base, requested = self.public_web({"/paper.pdf": (200, {}, paper)})
        url = base.replace("papers.example", "rebind.example") + "/paper.pdf"

        result = validate_url_and_fetch_pdf(url)

        self.assertEqual(result, (True, paper, ""))
        self.assertEqual(requested, ["/paper.pdf"])
        self.assertEqual(self.lookups, ["rebind.example"])


if __name__ == "__main__":
    unittest.main()
