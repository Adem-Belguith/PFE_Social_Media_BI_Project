"""
reCAPTCHA verification — graceful no-op when RECAPTCHA_SECRET is unset.

We use Google reCAPTCHA v3 for invisible verification on login/signup.

Operator setup:
  1. Go to https://www.google.com/recaptcha/admin → create a new reCAPTCHA v3 site
  2. .env (backend):  RECAPTCHA_SECRET=...
  3. .env (frontend): NEXT_PUBLIC_RECAPTCHA_SITE_KEY=...
  4. Restart uvicorn + rebuild web

When RECAPTCHA_SECRET is empty/unset:
  - verify_captcha() returns True for any input (development convenience)
  - the frontend signup form skips the widget altogether
"""

from __future__ import annotations

import logging
import os

import httpx

log = logging.getLogger(__name__)

_RECAPTCHA_VERIFY_URL = "https://www.google.com/recaptcha/api/siteverify"


def captcha_enabled() -> bool:
    return bool(os.environ.get("RECAPTCHA_SECRET", "").strip())


async def verify_captcha(token: str | None, *, remote_ip: str | None = None) -> bool:
    """Verify a reCAPTCHA token. Returns True if reCAPTCHA is disabled
    (dev mode) or if the token validates."""
    secret = os.environ.get("RECAPTCHA_SECRET", "").strip()
    if not secret:
        return True  # CAPTCHA not configured — accept all signups
    if not token:
        return False
    data = {"secret": secret, "response": token}
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            r = await client.post(_RECAPTCHA_VERIFY_URL, data=data)
            payload = r.json()
        ok = bool(payload.get("success"))
        if not ok:
            log.warning(f"[captcha] reCAPTCHA rejected: {payload.get('error-codes')}")
        return ok
    except Exception as exc:
        log.warning(f"[captcha] verification call failed: {exc}")
        # Fail closed on network errors — better to reject one signup
        # than let a bot through during a reCAPTCHA outage.
        return False

