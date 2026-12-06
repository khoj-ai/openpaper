"""Cloudflare Turnstile, the bot check on routes anyone can call.

Enforced only when TURNSTILE_SECRET_KEY is set, so local runs and tests need
no Cloudflare account.
"""

import logging
import os
from typing import Optional

import requests
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)

TURNSTILE_SECRET_KEY = os.getenv("TURNSTILE_SECRET_KEY")
SITEVERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"


def passes_turnstile(token: Optional[str]) -> bool:
    """Whether Cloudflare vouches for the token the client's challenge produced.

    A token is single use, and an outage at Cloudflare fails closed: the
    client cannot get a token then either.
    """
    if not TURNSTILE_SECRET_KEY:
        return True
    if not token:
        return False

    try:
        response = requests.post(
            SITEVERIFY_URL,
            data={"secret": TURNSTILE_SECRET_KEY, "response": token},
            timeout=10,
        )
        response.raise_for_status()
        result = response.json()
    except (requests.RequestException, ValueError) as e:
        logger.warning(f"Could not verify a Turnstile token: {e}")
        return False

    if not result.get("success"):
        logger.info(
            "Turnstile rejected a token",
            extra={"turnstile_errors": result.get("error-codes")},
        )
        return False
    return True
