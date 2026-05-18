"""
hCaptcha verification — graceful no-op when HCAPTCHA_SECRET is unset.

We use hCaptcha (not reCAPTCHA) because:
  - free tier for any traffic level, no Google account
  - EU-based company, no third-party tracking SDK
  - drop-in replacement for reCAPTCHA's API surface

Operator setup (when you're ready to turn it on):
  1. Sign up at https://www.hcaptcha.com → create a site → copy
     "Site key" and "Secret key"
  2. .env (backend):  HCAPTCHA_SECRET=...
  3. .env (frontend): NEXT_PUBLIC_HCAPTCHA_SITE_KEY=...
  4. Restart uvicorn + rebuild web

When HCAPTCHA_SECRET is empty/unset:
  - verify_captcha() returns True for any input (development convenience)
  - the frontend signup form skips the widget altogether
"""

from __future__ import annotations

import logging
import os

import httpx

log = logging.getLogger(__name__)

_HCAPTCHA_VERIFY_URL = "https://api.hcaptcha.com/siteverify"


def captcha_enabled() -> bool:
    return bool(os.environ.get("HCAPTCHA_SECRET", "").strip())


async def verify_captcha(token: str | None, *, remote_ip: str | None = None) -> bool:
    """Verify a CAPTCHA token. Returns True if hCaptcha is disabled
    (dev mode) or if the token validates."""
    secret = os.environ.get("HCAPTCHA_SECRET", "").strip()
    if not secret:
        return True  # CAPTCHA not configured — accept all signups
    if not token:
        return False
    data = {"secret": secret, "response": token}
    if remote_ip:
        data["remoteip"] = remote_ip
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            r = await client.post(_HCAPTCHA_VERIFY_URL, data=data)
            payload = r.json()
        ok = bool(payload.get("success"))
        if not ok:
            log.warning(f"[captcha] hCaptcha rejected: {payload.get('error-codes')}")
        return ok
    except Exception as exc:
        log.warning(f"[captcha] verification call failed: {exc}")
        # Fail closed on network errors — better to reject one signup
        # than let a bot through during an hCaptcha outage.
        return False
