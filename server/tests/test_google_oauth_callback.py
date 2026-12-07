"""The Google sign-in callback, with Google's endpoints faked at HTTP and the
route, the claim on the state and the session it creates all real.

The callback is a GET that performs a single-use exchange, and we do not
control who calls it: link scanners and prefetchers fetch the URL too, before
or after the browser, with the same authorization code. Only one of those
hits may spend the code against Google, and the rest get its session.
"""

import datetime
import secrets
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import requests
from app.auth.google import GoogleAuthClient
from app.database.crud.google_oauth_crud import google_oauth_state_crud
from app.database.models import GoogleOAuthState
from app.main import app
from fastapi.testclient import TestClient
from tests.db import DatabaseTestCase


def _response(status_code: int, body: str) -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    response._content = body.encode()
    response.url = "https://oauth2.googleapis.com/token"
    return response


TOKEN = _response(200, '{"access_token": "tok"}')


class TestAuthUrl(unittest.TestCase):
    def test_params_are_percent_encoded(self) -> None:
        client = GoogleAuthClient()
        client.client_id = "cid"
        client.redirect_uri = "https://openpaper.ai/api/auth/google/callback"

        url = client.get_auth_url(state="abc123")

        # The scope holds spaces and the redirect a scheme: both have to
        # survive as query syntax.
        query = parse_qs(urlparse(url).query)
        self.assertEqual(query["scope"], ["openid email profile"])
        self.assertEqual(
            query["redirect_uri"], ["https://openpaper.ai/api/auth/google/callback"]
        )
        self.assertEqual(query["state"], ["abc123"])
        self.assertNotIn(" ", urlparse(url).query)


class TestCallback(DatabaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = TestClient(app, follow_redirects=False)
        self.user = self.make_user(
            auth_provider="google", provider_user_id=secrets.token_hex(8)
        )
        self.state = f"test-{secrets.token_urlsafe(16)}"
        google_oauth_state_crud.create(self.db, state=self.state)
        self.addCleanup(self._delete_states)

    def _delete_states(self) -> None:
        self.db.rollback()
        self.db.query(GoogleOAuthState).filter(
            GoogleOAuthState.state.like("test-%")
        ).delete(synchronize_session=False)
        self.db.commit()

    def callback(self, *token_answers, **params) -> tuple[str, int, str]:
        """Hit the callback while Google's token endpoint gives the answers in
        turn. Returns where it redirected, how many times Google was asked
        for a token, and the cookie it set."""
        user_info = _response(
            200,
            f'{{"id": "{self.user.provider_user_id}", "email": "{self.user.email}"}}',
        )
        with patch("requests.post", side_effect=list(token_answers)) as post, patch(
            "requests.get", return_value=user_info
        ):
            response = self.client.get(
                "/api/auth/google/callback",
                params={"code": "auth-code", "state": self.state, **params},
            )
        self.assertEqual(response.status_code, 302)
        return (
            response.headers["location"],
            post.call_count,
            response.headers.get("set-cookie", ""),
        )

    def test_a_callback_google_sent_nothing_to_exchange_returns_to_login(self) -> None:
        declined, asked, _ = self.callback(error="access_denied", code="")
        self.assertIn("error=login_cancelled", declined)
        self.assertEqual(asked, 0)

        # A scanner stripping the query, not a malformed request to reject.
        bare, asked, _ = self.callback(code="")
        self.assertIn("error=missing_code", bare)
        self.assertEqual(asked, 0)

    def test_a_state_we_did_not_issue_or_that_expired_is_not_exchanged(self) -> None:
        for state in ("test-never-issued", "test-\x00"):
            forged, asked, _ = self.callback(state=state)
            self.assertIn("error=callback_failed", forged)
            self.assertEqual(asked, 0)

        record = self.db.query(GoogleOAuthState).filter_by(state=self.state).one()
        record.expires_at = datetime.datetime.now(  # type: ignore[assignment]
            datetime.timezone.utc
        ) - datetime.timedelta(minutes=1)
        self.db.commit()

        expired, asked, _ = self.callback()
        self.assertIn("error=login_expired", expired)
        self.assertEqual(asked, 0)

    def test_a_second_hit_gets_the_first_ones_session_without_asking_google(
        self,
    ) -> None:
        first, _, cookie = self.callback(TOKEN)
        replay, asked, replay_cookie = self.callback()

        self.assertIn("success=true", first)
        self.assertIn("success=true", replay)
        self.assertEqual(asked, 0)
        token = cookie.split(";")[0]
        self.assertTrue(token.startswith("session_token="))
        self.assertEqual(replay_cookie.split(";")[0], token)

    def test_a_code_google_refuses_stays_spent(self) -> None:
        refused = _response(
            400, '{"error": "invalid_grant", "error_description": "Bad Request"}'
        )

        first, _, _ = self.callback(refused)
        # The code is gone for good, so a retry of the same URL is a replay
        # with no session to hand back, not another exchange.
        retry, asked, cookie = self.callback()

        self.assertIn("error=authentication_error", first)
        self.assertIn("error=callback_failed", retry)
        self.assertEqual((asked, cookie), (0, ""))

    def test_an_exchange_that_fails_on_our_side_can_be_retried(self) -> None:
        # None of these spent the code: a client secret Google rejects, a
        # gateway error, a 200 carrying no token, and no answer at all.
        failures = [
            _response(401, '{"error": "invalid_client"}'),
            _response(502, "<html>bad gateway</html>"),
            _response(200, "{}"),
            requests.ConnectionError("connection reset"),
        ]
        for failure in failures:
            with self.subTest(failure=failure):
                failed, _, _ = self.callback(failure)
                self.assertIn("error=authentication_error", failed)

        retry, asked, cookie = self.callback(TOKEN)

        self.assertIn("success=true", retry)
        self.assertEqual(asked, 1)
        self.assertIn("session_token=", cookie)


if __name__ == "__main__":
    unittest.main()
