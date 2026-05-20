"""
Smoke tests for the FastAPI app (app/api/main.py).

These build a TestClient WITHOUT entering its context manager, so the
`lifespan` startup never runs — no model is loaded from MLflow and no DB
connection is required. That's deliberate: we assert the app's *degraded
contract* (the documented behaviour when the model bundle isn't loaded and
the warehouse is unreachable), which is exactly the state CI runs in.

Marked `api`: no DB/MLflow needed, so they run in the fast `tests` job.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest
from fastapi.testclient import TestClient

pytestmark = pytest.mark.api


@pytest.fixture(scope="module")
def client() -> TestClient:
    # Import the app INSIDE the fixture, not at module top: importing
    # app.api.main runs load_dotenv() as a side effect, which would
    # repoint PG_* env vars during *collection* of this file and break the
    # `db`-marked integration tests in the same process (they'd target the
    # Docker-internal host from .env and skip). Deferring the import means
    # it only happens when an `api` test actually runs.
    from app.api.main import app

    # No `with` → lifespan does not fire → app stays in degraded mode.
    return TestClient(app)


class TestServiceMeta:
    def test_root_advertises_service(self, client):
        r = client.get("/")
        assert r.status_code == 200
        assert "service" in r.json()

    def test_openapi_schema_is_served(self, client):
        r = client.get("/openapi.json")
        assert r.status_code == 200
        paths = r.json()["paths"]
        # Core product + auth routes must be wired into the app.
        for expected in ("/score", "/recommend", "/health", "/auth/login", "/auth/me"):
            assert expected in paths

    def test_health_returns_200_even_when_degraded(self, client):
        # /health must answer 200 with an honest status string even when the
        # DB and model are both unavailable — the front-end relies on this to
        # render specific failure modes instead of a blank error.
        r = client.get("/health")
        assert r.status_code == 200
        body = r.json()
        assert body["status"] in ("healthy", "degraded", "unhealthy")
        assert body["model_loaded"] is False  # lifespan didn't run


class TestDegradedModelContract:
    """When the model bundle isn't loaded, prediction endpoints must 503."""

    def test_score_returns_503_without_model(self, client):
        # A schema-valid body so the request passes pydantic validation and
        # actually reaches the bundle check (which 503s in degraded mode).
        r = client.post(
            "/score",
            json={
                "title": "Une nouvelle startup tunisienne lève des fonds",
                "description": "Tour de table mené par un fonds local.",
                "platform": "Facebook",
                "program": "Tech Trends TN",
                "category": "Technology",
                "day_of_week": "Monday",
                "published_hour": 10,
            },
        )
        assert r.status_code == 503

    def test_score_rejects_invalid_body_with_422(self, client):
        # Validation runs before the bundle check — a bad hour must 422,
        # proving the request contract is enforced independently of model state.
        r = client.post(
            "/score",
            json={
                "title": "x",
                "platform": "Facebook",
                "program": "P",
                "category": "C",
                "day_of_week": "Monday",
                "published_hour": 99,  # out of range (ge=0, le=23)
            },
        )
        assert r.status_code == 422

    def test_model_info_returns_503_without_model(self, client):
        assert client.get("/model-info").status_code == 503


class TestAuthGating:
    def test_me_requires_authentication(self, client):
        # No session cookie → the current_user dependency must refuse.
        r = client.get("/auth/me")
        assert r.status_code == 401

    def test_admin_pending_requires_authentication(self, client):
        r = client.get("/auth/admin/pending")
        assert r.status_code == 401

    def test_auth_config_is_public(self, client):
        # /auth/config drives the login UI (captcha on/off, etc.) and must be
        # reachable before login.
        assert client.get("/auth/config").status_code == 200
