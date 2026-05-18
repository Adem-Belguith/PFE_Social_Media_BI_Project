"""
Gemini 2.5 Flash client — singleton + JSON-safe helpers.

Uses the NEW google-genai SDK (`from google import genai`) — the older
`google.generativeai` package is deprecated as of 2025-Q4.

Why Flash:
  * ~5-10x cheaper than Pro per token at comparable Tunisian-news quality
  * sub-second latency for the /chat endpoint
  * Pro is overkill for "summarise/rewrite/structure" tasks that dominate
    this product surface
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
import time
from typing import Any

log = logging.getLogger(__name__)

# Model id — Gemini 2.5 Flash (latest stable). When 2.6 lands, bump here.
MODEL_ID = "gemini-2.5-flash"

# Lazy singleton — first call to `client()` instantiates; subsequent calls
# reuse. Saves the ~50ms cold-start auth handshake per request.
_CLIENT = None

# Retry on transient upstream errors (503 UNAVAILABLE = "model is
# experiencing high demand", 429 = quota burst, 500 = transient). Gemini
# 2.5 Flash returns 503 every few minutes during peak hours; without
# retry the user sees raw error toasts that look like our bug.
_RETRY_STATUS_SUBSTRINGS = ("UNAVAILABLE", "503", "RESOURCE_EXHAUSTED", "429", "INTERNAL", "500")
_MAX_RETRIES = 3
_BASE_BACKOFF_S = 1.5


def client():
    """Return a configured Gemini client. Raises if GOOGLE_API_KEY isn't set."""
    global _CLIENT
    if _CLIENT is not None:
        return _CLIENT

    key = os.environ.get("GOOGLE_API_KEY", "").strip()
    if not key:
        raise RuntimeError(
            "GOOGLE_API_KEY env var is not set — AI endpoints are disabled. "
            "Set it in your .env (loaded by python-dotenv) or in "
            "docker-compose.yml under the api service environment block."
        )

    from google import genai  # lazy import → no hard dep at module load

    _CLIENT = genai.Client(api_key=key)
    log.info(f"[gemini] client initialised — model={MODEL_ID}")
    return _CLIENT


def _is_retryable(exc: Exception) -> bool:
    """Heuristic: error message mentions a transient upstream status.
    The google-genai SDK doesn't expose a typed exception hierarchy for
    503 / 429 in a stable way across versions, so we match on the text.
    """
    msg = str(exc).upper()
    return any(s in msg for s in _RETRY_STATUS_SUBSTRINGS)


def generate(prompt: str, *, temperature: float = 0.7) -> str:
    """Generate text from a prompt. Returns the raw response.text.

    Automatically retries with exponential backoff + jitter on transient
    Gemini errors (503 UNAVAILABLE — "model experiencing high demand",
    429 quota bursts, 500 internal). Non-retryable errors (bad API key,
    invalid prompt, content blocked) raise immediately on the first try.
    """
    last_exc: Exception | None = None
    for attempt in range(_MAX_RETRIES):
        try:
            response = client().models.generate_content(
                model=MODEL_ID,
                contents=prompt,
                config={"temperature": temperature},
            )
            text = response.text or ""
            if attempt > 0:
                log.info(f"[gemini] succeeded on attempt {attempt + 1}")
            return text.strip()
        except Exception as exc:
            last_exc = exc
            if attempt == _MAX_RETRIES - 1 or not _is_retryable(exc):
                raise
            # Exp backoff with jitter — 1.5s, 3s, 6s baselines + up to 50% jitter.
            delay = _BASE_BACKOFF_S * (2 ** attempt) * (1 + random.random() * 0.5)
            log.warning(
                f"[gemini] transient error (attempt {attempt + 1}/{_MAX_RETRIES}): "
                f"{type(exc).__name__}: {str(exc)[:120]} — retrying in {delay:.1f}s"
            )
            time.sleep(delay)
    # Unreachable — loop either returns or raises — but keeps type-checker happy.
    raise last_exc  # type: ignore[misc]


def generate_json(prompt: str, *, temperature: float = 0.4) -> dict[str, Any]:
    """Generate text expected to be a JSON object; parse + return.

    Falls back to a fence-stripping retry if Gemini wraps the JSON in
    ```json ... ``` markdown fences (which it sometimes does despite
    being asked not to).

    Raises ValueError on unparseable output — the caller decides whether
    to surface 500 or fall back to a default.
    """
    raw = generate(prompt, temperature=temperature)
    cleaned = re.sub(r"```json|```", "", raw).strip()
    # First object only — Gemini occasionally adds trailing explanation.
    match = re.search(r"\{[\s\S]*\}", cleaned)
    candidate = match.group(0) if match else cleaned
    try:
        return json.loads(candidate)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"Gemini returned non-JSON response (parse error: {exc}). "
            f"First 300 chars: {raw[:300]}"
        ) from exc
