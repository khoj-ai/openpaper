"""Email sign-in, from asking for a code to the session it ends in.

The routes and the database are real; only mail delivery, which leaves the
process, and the telemetry upload are faked. The account is only created once
the code mailed to the address comes back, so an address nobody reads never
becomes a user.
"""

import datetime
import re
import secrets
import unittest
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Optional
from unittest.mock import patch

import requests
from app.database.crud.email_signin_crud import (
    MAX_SENDS_PER_WINDOW,
    MAX_VERIFY_ATTEMPTS,
    email_signin_crud,
)
from app.database.database import SessionLocal
from app.database.models import EmailSignIn, User
from app.main import app as server_app
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session
from tests.db import DatabaseTestCase


def _another(code: str) -> str:
    """A well-formed code that isn't the one sent."""
    return f"{(int(code) + 1) % 10**6:06d}"


class EmailSignInCase(DatabaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.send = self.start_patch(
            patch("resend.Emails.send", return_value={"id": "fake"})
        )
        self.start_patch(patch("app.database.telemetry.POSTHOG_API_KEY", None))
        self.client = TestClient(server_app)

    def start_patch(self, patcher: Any) -> Any:
        mock = patcher.start()
        self.addCleanup(patcher.stop)
        return mock

    def post(self, route: str, **body: Any) -> dict[str, Any]:
        response = self.client.post(f"/api/auth/email/{route}", json=body)
        self.assertEqual(response.status_code, 200)
        result: dict[str, Any] = response.json()
        return result

    def signin(self, email: str) -> dict[str, Any]:
        return self.post("signin", email=email)

    def verify(self, email: str, code: str) -> dict[str, Any]:
        return self.post("verify", email=email, code=code)

    def new_address(self, label: str = "new") -> str:
        """An address no account has, removed again when the test ends."""
        email = f"{label}-{secrets.token_hex(8)}@example.com"
        self.addCleanup(self._delete_email, email)
        return email

    def accounts(self, *emails: str) -> list[User]:
        self.db.expire_all()
        return self.db.query(User).filter(User.email.in_(emails)).all()

    def codes_sent_to(self, email: str) -> list[str]:
        return [
            re.search(r"\b\d{6}\b", call[0][0]["text"]).group()  # type: ignore[union-attr]
            for call in self.send.call_args_list
            if call[0][0]["to"] == email
        ]

    def _delete_email(self, email: str) -> None:
        self.db.rollback()
        self.db.query(User).filter_by(email=email).delete()
        self.db.query(EmailSignIn).filter_by(email=email).delete()
        self.db.commit()


class TestEmailSignIn(EmailSignInCase):
    def test_malformed_addresses_are_rejected_before_any_side_effect(self) -> None:
        # Bare usernames, plus the near-misses a typo produces that the
        # browser's type="email" check lets through.
        rejected = ("admin", "user", "root", "", "   ", "me@gmail", "a@b@c.com")

        for email in rejected:
            with self.subTest(email=email):
                body = self.signin(email)

                self.assertFalse(body["success"])
                self.assertIn("valid email", body["message"])

        self.send.assert_not_called()

    def test_account_is_created_only_once_the_code_is_verified(self) -> None:
        email = self.new_address("new.user")

        # Lookup, the pending sign-in and delivery all have to agree on one
        # spelling, or a code sent to one is checked against another.
        started = self.signin(f"  {email.upper()} ")
        named = self.post("fullname", email=email.title(), name=" Ada Lovelace ")

        self.assertTrue(started["success"])
        self.assertTrue(started["newly_created"])
        self.assertTrue(named["success"])
        self.assertEqual(self.accounts(email), [])

        (code,) = self.codes_sent_to(email)
        wrong = self.verify(email, _another(code))

        self.assertFalse(wrong["success"])
        self.assertEqual(self.accounts(email), [])

        verified = self.client.post(
            "/api/auth/email/verify", json={"email": email.upper(), "code": code}
        )

        self.assertTrue(verified.json()["success"])
        self.assertIn("welcome=true", verified.json()["redirectUrl"])
        self.assertIn("session_token=", verified.headers["set-cookie"])
        (user,) = self.accounts(email)
        self.assertEqual(user.name, "Ada Lovelace")
        self.assertTrue(user.is_email_verified)

        # The code is spent, and the next sign-in is a returning one.
        self.assertFalse(self.verify(email, code)["success"])
        self.assertFalse(self.signin(email)["newly_created"])

    def test_returning_user_without_a_name_gets_the_one_they_give(self) -> None:
        user = self.make_user(name=None, is_email_verified=True)
        email = str(user.email)
        self.addCleanup(self._delete_email, email)

        started = self.signin(email)
        self.post("fullname", email=email, name="Grace Hopper")

        self.assertTrue(started["needs_name"])
        self.assertFalse(started["newly_created"])
        self.db.expire_all()
        self.assertIsNone(user.name)

        verified = self.verify(email, self.codes_sent_to(email)[-1])

        self.assertTrue(verified["success"])
        self.assertNotIn("welcome=true", verified["redirectUrl"])
        self.db.expire_all()
        self.assertEqual(user.name, "Grace Hopper")
        self.assertEqual(len(self.accounts(email)), 1)

    def test_an_account_left_unverified_is_completed_by_its_code(self) -> None:
        user = self.make_user(is_email_verified=False)
        email = str(user.email)
        self.addCleanup(self._delete_email, email)

        self.signin(email)
        verified = self.verify(email, self.codes_sent_to(email)[-1])

        self.assertIn("welcome=true", verified["redirectUrl"])
        (account,) = self.accounts(email)
        self.assertEqual(account.id, user.id)
        self.assertTrue(account.is_email_verified)


class TestEmailSignInThrottles(EmailSignInCase):
    def age(self, email: str, **columns: datetime.timedelta) -> None:
        """Move the pending sign-in's timestamps back, as if time had passed."""
        self.db.query(EmailSignIn).filter_by(email=email).update(
            {
                getattr(EmailSignIn, column): getattr(EmailSignIn, column) - by
                for column, by in columns.items()
            }
        )
        self.db.commit()

    def test_codes_to_an_address_are_rate_limited(self) -> None:
        email = self.new_address()
        a_minute = datetime.timedelta(minutes=1)

        self.signin(email)
        # Stepping back to the email form within the cooldown carries on to
        # the code already sent rather than sending another.
        again = self.signin(email)

        self.assertTrue(again["success"])
        self.assertEqual(len(self.codes_sent_to(email)), 1)

        for _ in range(MAX_SENDS_PER_WINDOW - 1):
            self.age(email, sent_at=a_minute)
            self.assertTrue(self.signin(email)["success"])
        self.assertEqual(len(self.codes_sent_to(email)), MAX_SENDS_PER_WINDOW)

        self.age(email, sent_at=a_minute, expires_at=datetime.timedelta(hours=1))
        refused = self.signin(email)

        self.assertFalse(refused["success"])
        self.assertIn("Too many", refused["message"])
        self.assertEqual(len(self.codes_sent_to(email)), MAX_SENDS_PER_WINDOW)

        self.age(email, sent_at=a_minute, window_started_at=datetime.timedelta(hours=1))

        self.assertTrue(self.signin(email)["success"])
        self.assertEqual(len(self.codes_sent_to(email)), MAX_SENDS_PER_WINDOW + 1)

    def test_a_code_that_failed_to_send_does_not_count(self) -> None:
        email = self.new_address()
        self.send.side_effect = RuntimeError("mail provider unavailable")

        self.assertFalse(self.signin(email)["success"])

        # A retry straight away sends a code rather than waiting on one that
        # never arrived.
        self.send.side_effect = None
        retry = self.signin(email)

        self.assertTrue(retry["success"])
        self.assertEqual(len(self.codes_sent_to(email)), 2)
        failed, sent = self.codes_sent_to(email)
        self.assertFalse(self.verify(email, failed)["success"])
        self.assertTrue(self.verify(email, sent)["success"])

    def test_a_code_stops_working_after_too_many_wrong_guesses(self) -> None:
        email = self.new_address()
        self.signin(email)
        (code,) = self.codes_sent_to(email)
        wrong = _another(code)

        for _ in range(MAX_VERIFY_ATTEMPTS):
            self.assertFalse(self.verify(email, wrong)["success"])

        self.assertFalse(self.verify(email, code)["success"])
        self.assertEqual(self.accounts(email), [])

        self.age(email, sent_at=datetime.timedelta(minutes=1))
        self.signin(email)

        self.assertTrue(self.verify(email, self.codes_sent_to(email)[-1])["success"])

    def test_concurrent_requests_are_counted_exactly(self) -> None:
        """Requests for one address spread over workers share the limits."""
        email = self.new_address()

        def concurrently(call: Any) -> list[Any]:
            def run(_: int) -> Any:
                db = SessionLocal()
                try:
                    return call(db)
                finally:
                    db.close()

            with ThreadPoolExecutor(max_workers=10) as pool:
                return list(pool.map(run, range(10)))

        def issue(db: Session) -> Optional[str]:
            code = email_signin_crud.issue_code(db, email=email)
            db.commit()  # as the route does once the code is sent
            return code

        codes = concurrently(issue)
        (code,) = [code for code in codes if code]
        wrong = _another(code)

        concurrently(lambda db: email_signin_crud.redeem(db, email=email, code=wrong))
        self.db.expire_all()
        signin = self.db.query(EmailSignIn).filter_by(email=email).one()

        self.assertEqual(signin.verify_attempts, MAX_VERIFY_ATTEMPTS)
        self.assertIsNone(email_signin_crud.redeem(self.db, email=email, code=code))


def _siteverify(success: bool) -> requests.Response:
    response = requests.Response()
    response.status_code = 200
    response._content = f'{{"success": {str(success).lower()}}}'.encode()
    return response


class TestEmailSignInTurnstile(EmailSignInCase):
    """Cloudflare's siteverify endpoint is faked at HTTP."""

    def test_configured_turnstile_gates_sending_a_code(self) -> None:
        email = self.new_address()
        self.start_patch(patch("app.auth.turnstile.TURNSTILE_SECRET_KEY", "secret"))
        siteverify = self.start_patch(patch("requests.post"))

        siteverify.return_value = _siteverify(success=False)
        for token in (None, "forged"):
            with self.subTest(token=token):
                refused = self.post("signin", email=email, turnstile_token=token)

                self.assertFalse(refused["success"])
                self.assertIn("human", refused["message"])

        self.assertEqual(self.codes_sent_to(email), [])

        siteverify.return_value = _siteverify(success=True)
        passed = self.post("signin", email=email, turnstile_token="solved")

        self.assertTrue(passed["success"])
        self.assertEqual(len(self.codes_sent_to(email)), 1)
        self.assertEqual(siteverify.call_args.kwargs["data"]["response"], "solved")


if __name__ == "__main__":
    unittest.main()
