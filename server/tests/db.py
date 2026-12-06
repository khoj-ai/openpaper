"""Harness for tests whose behavior only exists at the database.

Conditional writes, joins, constraints and locks cannot be asserted against a
mocked session, so these tests run against the Postgres in DATABASE_URL. Without
a database migrated to head they skip locally and fail in CI, where a skip would
quietly drop them from the run.
"""

import os
import secrets
import unittest
from functools import cache
from pathlib import Path
from typing import Any

from alembic.script import ScriptDirectory
from app.database.database import SessionLocal, engine
from app.database.models import User
from sqlalchemy import text
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.orm import Session

MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"


@cache
def _unavailable_reason() -> str | None:
    head = ScriptDirectory(str(MIGRATIONS)).get_current_head()
    try:
        with engine.connect() as connection:
            current = connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar()
    except (OperationalError, ProgrammingError) as error:
        return f"no migrated Postgres at DATABASE_URL ({type(error).__name__})"
    if current != head:
        return f"database is at migration {current}, the tests need {head}"
    return None


class DatabaseTestCase(unittest.TestCase):
    """Opens a session and deletes the users a test made, with all they own."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        reason = _unavailable_reason()
        if reason and os.getenv("CI"):
            raise RuntimeError(f"Database tests cannot run: {reason}")
        if reason:
            raise unittest.SkipTest(reason)

    def setUp(self) -> None:
        super().setUp()
        self.db: Session = SessionLocal()
        self._user_ids: list[Any] = []
        self.addCleanup(self._delete_users)

    def make_user(self, **fields: Any) -> User:
        token = secrets.token_hex(8)
        user = User(
            **{
                "email": f"test-{token}@example.com",
                "name": f"Tester {token[:4]}",
                "auth_provider": "email",
                "provider_user_id": token,
                **fields,
            }
        )
        self.db.add(user)
        self.db.commit()
        self._user_ids.append(user.id)
        return user

    def _delete_users(self) -> None:
        self.db.rollback()
        for user in self.db.query(User).filter(User.id.in_(self._user_ids)):
            self.db.delete(user)
        self.db.commit()
        self.db.close()
