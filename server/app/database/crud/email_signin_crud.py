"""Pending email sign-ins, from the code being sent to it being redeemed.

Each throttle is a single conditional statement on the address's row, so
concurrent requests on any number of server workers are counted exactly.
"""

import datetime
import hmac
import secrets
from dataclasses import dataclass
from typing import Optional

from app.database.models import EmailSignIn
from sqlalchemy import Boolean, and_, case, delete, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

CODE_TTL = datetime.timedelta(minutes=10)
RESEND_COOLDOWN = datetime.timedelta(minutes=1)
SEND_WINDOW = datetime.timedelta(hours=1)
MAX_SENDS_PER_WINDOW = 5
# Guesses allowed per code. With the send cap, that is 25 of the million
# codes per address per hour.
MAX_VERIFY_ATTEMPTS = 5


@dataclass
class RedeemedSignIn:
    name: Optional[str]


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _is_live(now: datetime.datetime) -> ColumnElement[Boolean]:
    return and_(
        EmailSignIn.expires_at > now,
        EmailSignIn.verify_attempts < MAX_VERIFY_ATTEMPTS,
    )


class CRUDEmailSignIn:
    def issue_code(self, db: Session, *, email: str) -> Optional[str]:
        """Start, or restart, the sign-in for an address with a fresh code.

        Returns None, changing nothing, when the address had a code within
        the cooldown or has used up its sends for the window. Otherwise not
        committed: the caller commits once the code is sent, so a failed send
        leaves the address as it was, with any code it already holds.
        """
        now = _now()
        code = f"{secrets.randbelow(10**6):06d}"
        expires_at = now + CODE_TTL
        window_over = EmailSignIn.window_started_at <= now - SEND_WINDOW

        statement = insert(EmailSignIn).values(
            email=email,
            code=code,
            expires_at=expires_at,
            verify_attempts=0,
            sent_at=now,
            window_started_at=now,
            sends_in_window=1,
        )
        issued = db.execute(
            statement.on_conflict_do_update(
                index_elements=[EmailSignIn.email],
                set_={
                    "code": code,
                    "expires_at": expires_at,
                    "verify_attempts": 0,
                    "sent_at": now,
                    "window_started_at": case(
                        (window_over, now), else_=EmailSignIn.window_started_at
                    ),
                    "sends_in_window": case(
                        (window_over, 1), else_=EmailSignIn.sends_in_window + 1
                    ),
                },
                where=and_(
                    EmailSignIn.sent_at <= now - RESEND_COOLDOWN,
                    or_(
                        window_over,
                        EmailSignIn.sends_in_window < MAX_SENDS_PER_WINDOW,
                    ),
                ),
            ).returning(EmailSignIn.id)
        ).first()
        if not issued:
            db.rollback()
            return None
        return code

    def has_live_code(self, db: Session, *, email: str) -> bool:
        """Whether the address holds a code that can still be redeemed."""
        return (
            db.execute(
                select(EmailSignIn.id).where(
                    EmailSignIn.email == email, _is_live(_now())
                )
            ).first()
            is not None
        )

    def set_name(self, db: Session, *, email: str, name: str) -> bool:
        """Hold the name for the account a pending sign-in will create."""
        updated = (
            db.query(EmailSignIn)
            .filter(EmailSignIn.email == email, _is_live(_now()))
            .update({"name": name}, synchronize_session=False)
        )
        db.commit()
        return bool(updated)

    def redeem(self, db: Session, *, email: str, code: str) -> Optional[RedeemedSignIn]:
        """Spend one of the code's attempts, and consume the sign-in if right.

        The attempt is counted under the row lock before the code is compared,
        so concurrent guesses queue and no more than the cap are ever checked.
        A right code deletes the row without committing: the caller commits it
        with the account and session it creates, so a failure there leaves the
        code usable, and a concurrent redeem waits and then finds nothing.
        """
        row = db.execute(
            update(EmailSignIn)
            .where(EmailSignIn.email == email, _is_live(_now()))
            .values(verify_attempts=EmailSignIn.verify_attempts + 1)
            .returning(EmailSignIn.id, EmailSignIn.code, EmailSignIn.name)
        ).first()

        if row is None or not hmac.compare_digest(row.code.encode(), code.encode()):
            db.commit()
            return None

        db.execute(delete(EmailSignIn).where(EmailSignIn.id == row.id))
        return RedeemedSignIn(name=row.name)

    def delete_stale(self, db: Session) -> int:
        """Drop sign-ins with neither a live code nor a send window open."""
        now = _now()
        deleted = (
            db.query(EmailSignIn)
            .filter(
                EmailSignIn.expires_at <= now,
                EmailSignIn.window_started_at <= now - SEND_WINDOW,
            )
            .delete(synchronize_session=False)
        )
        db.commit()
        return deleted


email_signin_crud = CRUDEmailSignIn()
