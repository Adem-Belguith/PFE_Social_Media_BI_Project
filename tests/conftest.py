"""
Shared pytest fixtures.

Two kinds of fixture live here:

  unique_email  — a per-test e-mail address under the reserved test domain
                  `@pytest.test`, so DB integration tests never collide with
                  each other or with real accounts.

  db_conn       — a live psycopg2 connection with the auth schema ensured.
                  AUTO-SKIPS the test (rather than erroring) when no Postgres
                  is reachable, so a bare `pytest` on a laptop without a DB
                  stays green and only the CI integration job actually
                  exercises these. Every row a test creates under the
                  `@pytest.test` domain is torn down afterwards.

The pure-unit suites (test_data_quality, test_ml, test_auth_service) need
none of this and import nothing from here.
"""

from __future__ import annotations

import os
import sys
import uuid

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

# Reserved domain for test accounts. The db_conn teardown deletes every
# auth.users / auth.pending_signups row under this domain, so tests are
# self-cleaning and re-runnable.
TEST_EMAIL_DOMAIN = "pytest.test"


@pytest.fixture
def unique_email() -> str:
    """A fresh, collision-proof test e-mail (e.g. u-3f9a@pytest.test)."""
    return f"u-{uuid.uuid4().hex[:8]}@{TEST_EMAIL_DOMAIN}"


def _try_connect():
    """Return a live connection or None if Postgres is unreachable.

    Imported lazily so collecting the unit suites never touches psycopg2's
    connection machinery.
    """
    try:
        from etl.db import get_conn

        return get_conn()
    except Exception:
        return None


@pytest.fixture
def db_conn():
    """Live DB connection with auth schema ensured; skips if no Postgres."""
    conn = _try_connect()
    if conn is None:
        pytest.skip("no PostgreSQL reachable — skipping DB integration test")

    # Auth tables must exist before the service helpers run. ensure_auth_schema
    # is idempotent, so calling it per-test is cheap and keeps each test
    # independent of init_db.py having run first.
    from app.api.auth.schema import ensure_auth_schema

    ensure_auth_schema(conn)

    try:
        yield conn
    finally:
        # Tear down anything created under the reserved test domain. Sessions
        # cascade from auth.users; the satellite tables key on email/user_id.
        try:
            cur = conn.cursor()
            cur.execute(
                "DELETE FROM auth.pending_signups WHERE email LIKE %s",
                (f"%@{TEST_EMAIL_DOMAIN}",),
            )
            cur.execute(
                "DELETE FROM auth.users WHERE email LIKE %s",
                (f"%@{TEST_EMAIL_DOMAIN}",),
            )
            conn.commit()
            cur.close()
        except Exception:
            conn.rollback()
        finally:
            conn.close()
