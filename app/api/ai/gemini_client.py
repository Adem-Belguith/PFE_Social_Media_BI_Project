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
import re
from typing import Any

log = logging.getLogger(__name__)

# Model id — Gemini 2.5 Flash (latest stable). When 2.6 lands, bump here.
MODEL_ID = "gemini-2.5-flash"

# Lazy singleton — first call to `client()` instantiates; subsequent calls
# reuse. Saves the ~50ms cold-start auth handshake per request.
_CLIENT = None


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


def generate(prompt: str, *, temperature: float = 0.7) -> str:
    """Generate text from a prompt. Returns the raw response.text."""
    response = client().models.generate_content(
        model=MODEL_ID,
        contents=prompt,
        config={"temperature": temperature},
    )
    text = response.text or ""
    return text.strip()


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
