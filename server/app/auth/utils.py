import os
from datetime import datetime, timezone
from typing import Literal, Optional

from app.auth.dependencies import SESSION_COOKIE_NAME
from dotenv import load_dotenv
from fastapi import Request, Response
from pydantic import EmailStr, TypeAdapter, ValidationError

load_dotenv()

# Environment variables
SESSION_COOKIE_DOMAIN = os.getenv("SESSION_COOKIE_DOMAIN", None)
SECURE_COOKIES = os.getenv("SECURE_COOKIES", "false").lower() == "true"

_email_validator = TypeAdapter(EmailStr)


def set_session_cookie(
    response: Response,
    token: str,
    expires_at: datetime,
    http_only: bool = True,
    same_site: Literal["lax", "strict", "none"] = "lax",
) -> None:
    """
    Set a session cookie in the response.

    Args:
        response: FastAPI Response object
        token: Session token
        expires_at: When the session expires
        http_only: Whether the cookie is HTTP only
        same_site: SameSite cookie setting (lax, strict, none)
    """
    # Calculate max_age in seconds
    now = datetime.now(timezone.utc)
    max_age = int((expires_at - now).total_seconds())

    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=max_age,  # seconds until expiration
        expires=expires_at.strftime("%a, %d %b %Y %H:%M:%S GMT"),  # RFC format
        domain=SESSION_COOKIE_DOMAIN,
        path="/",
        secure=SECURE_COOKIES,  # Only send over HTTPS
        httponly=http_only,  # Not accessible via JavaScript
        samesite=same_site,  # Controls cross-site sending
    )


def clear_session_cookie(response: Response) -> None:
    """
    Clear the session cookie from the response.

    Args:
        response: FastAPI Response object
    """
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        domain=SESSION_COOKIE_DOMAIN,
        path="/",
    )


def normalize_email(raw: str) -> Optional[str]:
    """
    Normalize an email address for storage and lookup.

    Args:
        raw: The address as the caller supplied it

    Returns:
        str: The trimmed, lowercased address, or None if it isn't a valid
        address. Deliverability is not checked; that needs a DNS lookup on the
        request path and the verification code already proves the mailbox.
    """
    try:
        return str(_email_validator.validate_python(raw.strip())).lower()
    except ValidationError:
        return None
