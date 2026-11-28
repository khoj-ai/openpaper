"""The product path, driven over HTTP.

The benchmark is only meaningful if it exercises what users exercise, so every
step here is the same request the Next.js client makes:

    POST /api/paper/upload/?project_id=…   PDF -> jobs service -> webhook
    GET  /api/paper/upload/status/{job_id} poll until the paper is ready
    POST /api/projects/conversations/{id}  a project chat thread
    POST /api/message/chat/everything      the multi-paper agentic answer

The only thing done out-of-band is creating the eval user and its session
token, which has no public endpoint (real users arrive via Google OAuth).

Isolation: one dedicated user, one project per (persona, corpus tier). Papers
are uploaded once and joined to larger-tier projects as associations, so
switching ``--corpus-size`` never re-ingests a PDF.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import requests
from app.database.crud.subscription_crud import subscription_crud
from app.database.crud.user_crud import user as user_crud
from app.database.models import SubscriptionPlan, SubscriptionStatus
from app.schemas.user import CurrentUser

logger = logging.getLogger(__name__)

EVAL_USER_EMAIL = "corpus-qa-eval@openpaper.ai"
EVAL_USER_NAME = "CorpusQA Benchmark"
DEFAULT_BASE_URL = "http://localhost:8000"

# The server frames each streamed chat chunk with this sentinel.
STREAM_DELIMITER = "END_OF_STREAM"

UPLOAD_POLL_INTERVAL = 5
UPLOAD_TIMEOUT_SECONDS = 900
CHAT_TIMEOUT_SECONDS = 900
GET_ATTEMPTS = 3


def project_title(persona_display: str, corpus_size: int) -> str:
    return f"CorpusQA — {persona_display} (tier {corpus_size})"


@dataclass
class ChatResult:
    answer: str
    citations: list[dict[str, Any]]
    status_messages: list[str]
    trace: Optional[dict[str, Any]]
    latency_seconds: float
    conversation_id: str
    error: Optional[str] = None
    # Seconds from sending the question to the first visible answer text.
    ttfa_seconds: Optional[float] = None
    # The turn's LLM usage as the server reports it in its `usage` event.
    usage: Optional[dict[str, Any]] = None

    @property
    def cited_paper_ids(self) -> list[str]:
        seen: list[str] = []
        for c in self.citations:
            pid = c.get("paper_id")
            if pid and pid not in seen:
                seen.append(pid)
        return seen

    def tool_call_names(self) -> list[str]:
        calls = (self.trace or {}).get("tool_calls") or []
        return [c.get("name", "?") for c in calls if isinstance(c, dict)]


@dataclass
class EvalUser:
    current_user: CurrentUser
    token: str


def ensure_eval_user(db) -> EvalUser:
    """Create (or reuse) the dedicated benchmark user with a Researcher plan.

    The Researcher limits are what let one user hold 90+ papers and 120-paper
    projects; on the default Basic plan ingestion would be rejected at paper 11.
    The user is an admin, as the server reports a turn's LLM usage to admins
    only.
    """
    user_obj = user_crud.get_by_email(db, email=EVAL_USER_EMAIL)
    if not user_obj:
        logger.info(f"Creating eval user {EVAL_USER_EMAIL}")
        user_obj = user_crud.create_email_user(
            db, email=EVAL_USER_EMAIL, name=EVAL_USER_NAME
        )
    if not user_obj.is_admin:
        user_crud.update(db, db_obj=user_obj, obj_in={"is_admin": True})

    user_id = uuid.UUID(str(user_obj.id))
    subscription = {
        "status": SubscriptionStatus.ACTIVE.value,
        "plan": SubscriptionPlan.RESEARCHER.value,
        "current_period_start": datetime.now(timezone.utc),
        "current_period_end": datetime.now(timezone.utc) + timedelta(days=365),
        "cancel_at_period_end": False,
    }
    # SubscriptionCreate carries no `plan` field, so the create branch always
    # lands on BASIC (10 papers). The second call takes the update branch,
    # which does apply the plan.
    for _ in range(2):
        subscription_crud.create_or_update(
            db, user_id=user_id, subscription_data=subscription
        )

    session = user_crud.create_session(db, user_id=user_id, expires_in_days=7)
    return EvalUser(
        current_user=CurrentUser(
            id=user_id,
            email=str(user_obj.email),
            name=str(user_obj.name) if user_obj.name else None,
            is_admin=True,
            is_email_verified=True,
            is_active=True,
        ),
        token=str(session.token),
    )


class ApiError(RuntimeError):
    pass


@dataclass
class OpenPaperClient:
    """Thin HTTP client for the endpoints the production client calls.

    Questions and uploads run concurrently, so each thread gets its own
    ``requests.Session`` rather than sharing one.
    """

    token: str
    base_url: str = DEFAULT_BASE_URL
    _local: threading.local = field(default_factory=threading.local)

    @property
    def session(self) -> requests.Session:
        existing = getattr(self._local, "session", None)
        if existing is None:
            existing = requests.Session()
            self._local.session = existing
        return existing

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}

    def _request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        headers = {**self._headers(), **kwargs.pop("headers", {})}
        timeout = kwargs.pop("timeout", 120)
        # A pooled keep-alive connection the server has already closed fails
        # on reuse. Reads are safe to resend; writes are not.
        attempts = GET_ATTEMPTS if method == "GET" else 1
        for attempt in range(1, attempts + 1):
            try:
                resp = self.session.request(
                    method,
                    f"{self.base_url}{path}",
                    headers=headers,
                    timeout=timeout,
                    **kwargs,
                )
                break
            except requests.ConnectionError:
                if attempt == attempts:
                    raise
                time.sleep(attempt)
        if resp.status_code >= 400:
            raise ApiError(f"{method} {path} -> {resp.status_code}: {resp.text[:400]}")
        return resp

    # -- health ------------------------------------------------------------

    def health(self) -> None:
        self._request("GET", "/api/health", timeout=10)

    # -- projects ----------------------------------------------------------

    def list_projects(self) -> list[dict[str, Any]]:
        payload = self._request("GET", "/api/projects").json()
        return payload if isinstance(payload, list) else payload.get("projects", [])

    def create_project(self, title: str, description: str) -> dict[str, Any]:
        return self._request(
            "POST", "/api/projects", json={"title": title, "description": description}
        ).json()

    def ensure_project(self, title: str, description: str) -> str:
        for project in self.list_projects():
            if project.get("title") == title:
                return str(project["id"])
        return str(self.create_project(title, description)["id"])

    def delete_project(self, project_id: str) -> None:
        self._request("DELETE", f"/api/projects/{project_id}")

    def project_papers(self, project_id: str) -> list[dict[str, Any]]:
        payload = self._request("GET", f"/api/projects/papers/{project_id}").json()
        if isinstance(payload, list):
            return payload
        return payload.get("papers", [])

    def add_papers_to_project(self, project_id: str, paper_ids: list[str]) -> None:
        if not paper_ids:
            return
        self._request(
            "POST", f"/api/projects/papers/{project_id}", json={"paper_ids": paper_ids}
        )

    # -- ingestion ---------------------------------------------------------

    def upload_pdf(self, pdf_bytes: bytes, filename: str, project_id: str) -> str:
        resp = self._request(
            "POST",
            f"/api/paper/upload/?project_id={project_id}",
            files={"file": (filename, pdf_bytes, "application/pdf")},
            timeout=300,
        )
        return str(resp.json()["job_id"])

    def upload_status(self, job_id: str) -> dict[str, Any]:
        return self._request("GET", f"/api/paper/upload/status/{job_id}").json()

    def wait_for_upload(
        self, job_id: str, timeout: int = UPLOAD_TIMEOUT_SECONDS
    ) -> str:
        """Poll an upload job the way the client does. Returns the paper id."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                status = self.upload_status(job_id)
            except ApiError as e:
                # The job row is created before the paper; a 404 here means the
                # webhook has not landed yet.
                if "404" not in str(e):
                    raise
                time.sleep(UPLOAD_POLL_INTERVAL)
                continue
            state = str(status.get("status", "")).lower()
            if state == "completed" and status.get("paper_id"):
                return str(status["paper_id"])
            if state == "failed":
                raise ApiError(
                    f"upload job {job_id} failed: {status.get('celery_error')}"
                )
            time.sleep(UPLOAD_POLL_INTERVAL)
        raise ApiError(f"upload job {job_id} did not complete in {timeout}s")

    def remove_from_project(self, project_id: str, paper_id: str) -> None:
        self._request("DELETE", f"/api/projects/papers/{project_id}/{paper_id}")

    def paper_text(self, paper_id: str) -> str:
        """The text the server extracted from a paper at ingestion."""
        paper = self._request("GET", f"/api/paper?id={paper_id}").json()
        return str(paper.get("raw_content") or "")

    def delete_paper(self, paper_id: str) -> None:
        self._request("DELETE", f"/api/paper?id={paper_id}")

    # -- chat --------------------------------------------------------------

    def create_conversation(self, project_id: str, title: str) -> str:
        resp = self._request(
            "POST", f"/api/projects/conversations/{project_id}", json={"title": title}
        )
        return str(resp.json()["id"])

    def chat(
        self,
        project_id: str,
        conversation_id: str,
        question: str,
        mentioned_paper_ids: Optional[list[str]] = None,
    ) -> ChatResult:
        """Run one multi-paper turn and collect the streamed answer."""
        start = time.time()
        answer_parts: list[str] = []
        citations: list[dict[str, Any]] = []
        statuses: list[str] = []
        trace: Optional[dict[str, Any]] = None
        error: Optional[str] = None
        ttfa: Optional[float] = None
        usage: Optional[dict[str, Any]] = None

        with self.session.post(
            f"{self.base_url}/api/message/chat/everything",
            headers=self._headers(),
            json={
                "conversation_id": conversation_id,
                "user_query": question,
                "project_id": project_id,
                "include_usage": True,
                **(
                    {"mentioned_paper_ids": mentioned_paper_ids}
                    if mentioned_paper_ids
                    else {}
                ),
            },
            stream=True,
            timeout=CHAT_TIMEOUT_SECONDS,
        ) as resp:
            if resp.status_code >= 400:
                raise ApiError(f"chat -> {resp.status_code}: {resp.text[:400]}")

            buffer = ""
            for chunk in resp.iter_content(chunk_size=None, decode_unicode=True):
                if not chunk:
                    continue
                buffer += chunk
                while STREAM_DELIMITER in buffer:
                    raw, buffer = buffer.split(STREAM_DELIMITER, 1)
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        event = json.loads(raw)
                    except json.JSONDecodeError:
                        logger.warning(f"Unparseable stream frame: {raw[:120]}")
                        continue
                    kind = event.get("type")
                    content = event.get("content")
                    if kind == "content":
                        answer_parts.append(str(content))
                        if ttfa is None and str(content).strip():
                            ttfa = time.time() - start
                    elif kind == "references":
                        citations = (content or {}).get("citations", [])
                    elif kind == "status":
                        statuses.append(str(content))
                    elif kind == "trace":
                        trace = content
                    elif kind == "error":
                        error = str(content)
                    elif kind == "usage":
                        usage = content

        return ChatResult(
            answer="".join(answer_parts).strip(),
            citations=citations,
            status_messages=statuses,
            trace=trace,
            latency_seconds=time.time() - start,
            conversation_id=conversation_id,
            error=error,
            ttfa_seconds=ttfa,
            usage=usage,
        )

    def converse(
        self,
        project_id: str,
        title: str,
        turns: list[str],
        mentioned_paper_ids: Optional[list[str]] = None,
    ) -> tuple[ChatResult, list[ChatResult]]:
        """Ask ``turns`` in order in one new thread.

        Returns the last turn's result and the earlier ones. Each turn waits for
        the previous answer to finish streaming, which is when the server saves
        it into the history the next turn is answered against.
        """
        conversation_id = self.create_conversation(project_id, title)
        earlier: list[ChatResult] = []
        for turn in turns[:-1]:
            result = self.chat(project_id, conversation_id, turn)
            if result.error or not result.answer:
                return result, earlier
            earlier.append(result)
        final = self.chat(project_id, conversation_id, turns[-1], mentioned_paper_ids)
        return final, earlier
