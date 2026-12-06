"""Email sign-in checks the address is one before it does anything with it.

Signing in creates the account and asks the mail provider to deliver a code,
so an address that cannot receive one, such as a bare "admin", is refused
ahead of both: no user row, no send.
"""

import secrets
import unittest
from typing import Any
from unittest.mock import patch

from app.database.models import User
from app.main import app as server_app
from fastapi.testclient import TestClient
from tests.db import DatabaseTestCase


class EmailSignInCase(DatabaseTestCase):
    """The sign-in route and the database are real. Only mail delivery, which
    leaves the process, and the telemetry upload are faked."""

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

    def signin(self, email: str) -> dict[str, Any]:
        response = self.client.post("/api/auth/email/signin", json={"email": email})
        self.assertEqual(response.status_code, 200)
        body: dict[str, Any] = response.json()
        return body

    def new_address(self, label: str = "new") -> str:
        """An address no account has, removed again when the test ends."""
        email = f"{label}-{secrets.token_hex(8)}@example.com"
        self.addCleanup(self._delete_email, email)
        return email

    def accounts(self, *emails: str) -> list[User]:
        self.db.expire_all()
        return self.db.query(User).filter(User.email.in_(emails)).all()

    def codes_sent_to(self, email: str) -> int:
        return sum(1 for call in self.send.call_args_list if call[0][0]["to"] == email)

    def _delete_email(self, email: str) -> None:
        self.db.rollback()
        self.db.query(User).filter_by(email=email).delete()
        self.db.commit()


class TestEmailSignInValidation(EmailSignInCase):
    def test_malformed_addresses_are_rejected_before_any_side_effect(self) -> None:
        # Bare usernames, plus the near-misses a typo produces that the
        # browser's type="email" check lets through.
        rejected = ("admin", "user", "root", "", "   ", "me@gmail", "a@b@c.com")

        for email in rejected:
            with self.subTest(email=email):
                body = self.signin(email)

                self.assertFalse(body["success"])
                self.assertIn("valid email", body["message"])

        self.assertEqual(self.accounts(*rejected, *(e.strip() for e in rejected)), [])
        self.send.assert_not_called()

    def test_valid_address_is_normalized_before_use(self) -> None:
        email = self.new_address("new.user")

        first = self.signin(f"  {email.upper()} ")

        self.assertTrue(first["success"])
        self.assertTrue(first["newly_created"])
        self.assertEqual([user.email for user in self.accounts(email)], [email])
        self.assertEqual(self.codes_sent_to(email), 1)

        # Lookup, creation and delivery all have to agree on one spelling, or
        # a second sign-in with different casing makes a duplicate account.
        second = self.signin(email.title())

        self.assertTrue(second["success"])
        self.assertFalse(second["newly_created"])
        self.assertEqual(len(self.accounts(email)), 1)
        self.assertEqual(self.codes_sent_to(email), 2)


if __name__ == "__main__":
    unittest.main()
