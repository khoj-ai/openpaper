"""Pending email sign-ins, from the code being sent to it being redeemed."""

import datetime
import secrets
from dataclasses import dataclass
from typing import Optional

from app.database.models import EmailSignIn
from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

CODE_TTL = datetime.timedelta(minutes=10)


@dataclass
class RedeemedSignIn:
    name: Optional[str]


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


class CRUDEmailSignIn:
    def issue_code(self, db: Session, *, email: str) -> str:
        """Start, or restart, the sign-in for an address with a fresh code.

        Not committed: the caller commits once the code is sent, so a failed
        send leaves the address as it was, with any code it already holds.
        """
        code = f"{secrets.randbelow(10**6):06d}"
        expires_at = _now() + CODE_TTL
        statement = insert(EmailSignIn).values(
            email=email, code=code, expires_at=expires_at
        )
        db.execute(
            statement.on_conflict_do_update(
                index_elements=[EmailSignIn.email],
                set_={"code": code, "expires_at": expires_at},
            )
        )
        return code

    def set_name(self, db: Session, *, email: str, name: str) -> bool:
        """Hold the name for the account a pending sign-in will create."""
        updated = (
            db.query(EmailSignIn)
            .filter(EmailSignIn.email == email, EmailSignIn.expires_at > _now())
            .update({"name": name}, synchronize_session=False)
        )
        db.commit()
        return bool(updated)

    def redeem(self, db: Session, *, email: str, code: str) -> Optional[RedeemedSignIn]:
        """Consume the pending sign-in if the code is right and still live.

        The row is deleted but not committed: the caller commits it with the
        account and session it creates, so a failure there leaves the code
        usable, and a concurrent redeem of the same code waits on the row lock
        and then finds nothing.
        """
        row = db.execute(
            delete(EmailSignIn)
            .where(
                EmailSignIn.email == email,
                EmailSignIn.code == code,
                EmailSignIn.expires_at > _now(),
            )
            .returning(EmailSignIn.name)
        ).first()
        return RedeemedSignIn(name=row.name) if row else None

    def delete_stale(self, db: Session) -> int:
        """Drop sign-ins whose code has expired."""
        deleted = (
            db.query(EmailSignIn)
            .filter(EmailSignIn.expires_at <= _now())
            .delete(synchronize_session=False)
        )
        db.commit()
        return deleted


email_signin_crud = CRUDEmailSignIn()
