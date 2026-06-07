# etl/db.py
"""
PostgreSQL connection helper.
All modules import get_conn() from here — one place to change if credentials move.
"""

import logging
import os
import sys

import psycopg2
import psycopg2.extras  # for execute_values (fast batch insert)

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from config.settings import pg_kwargs

log = logging.getLogger(__name__)


def get_conn():
    """Return an open psycopg2 connection. Caller is responsible for closing it."""
    kwargs = pg_kwargs()
    # Debug log to verify environment variables
    log.info(f"DEBUG: Attempting connection to {kwargs['host']}:{kwargs['port']}")
    try:
        conn = psycopg2.connect(**kwargs)
        conn.autocommit = False
        return conn
    except psycopg2.OperationalError as e:
        log.error(
            f"Cannot connect to PostgreSQL at {kwargs['host']}:{kwargs['port']} "
            f"db={kwargs['dbname']} user={kwargs['user']} — {e}"
        )
        raise


def get_readonly_conn():
    """Return a connection as a dedicated *read-only* role when one is
    configured, else fall back to the primary connection.

    Used by the chat data agent's SQL tool so the queries it runs are
    physically incapable of writing — defense-in-depth on top of the
    per-statement ``SET TRANSACTION READ ONLY`` guard.

    Activated by setting ``PG_READONLY_USER`` (+ ``PG_READONLY_PASSWORD``).
    Unset = no behaviour change (the agent keeps using ``get_conn()``). If the
    role exists in env but the connection fails, falls back to the primary so
    the assistant degrades to "still works, slightly less hardened" rather
    than breaking.
    """
    ro_user = os.getenv("PG_READONLY_USER")
    if not ro_user:
        return get_conn()
    kwargs = pg_kwargs()
    kwargs["user"] = ro_user
    kwargs["password"] = os.getenv("PG_READONLY_PASSWORD", "")
    try:
        conn = psycopg2.connect(**kwargs)
        conn.autocommit = False
        return conn
    except psycopg2.OperationalError as e:
        log.warning(
            f"read-only role '{ro_user}' connect failed ({e}); "
            f"falling back to primary connection"
        )
        return get_conn()


def ensure_readonly_role() -> None:
    """Best-effort, idempotent creation of the read-only role + SELECT grants
    on the analytics schemas. No-op unless both ``PG_READONLY_USER`` and
    ``PG_READONLY_PASSWORD`` are set. Requires the primary user to be able to
    create roles; any failure is swallowed (logged) so startup never breaks.
    """
    user = os.getenv("PG_READONLY_USER")
    pw = os.getenv("PG_READONLY_PASSWORD")
    if not (user and pw):
        return
    # Role/identifier names can't be parameterised; they come from trusted
    # server-side env (operator-controlled), not user input.
    ident = '"' + user.replace('"', '""') + '"'
    try:
        conn = get_conn()
        conn.autocommit = True
        kwargs = pg_kwargs()
        dbname = kwargs["dbname"]
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (user,))
        if cur.fetchone() is None:
            cur.execute(f"CREATE ROLE {ident} LOGIN PASSWORD %s", (pw,))
            log.info(f"created read-only role {user!r}")
        cur.execute(f'GRANT CONNECT ON DATABASE "{dbname}" TO {ident}')
        # The chat agent is an analytics tool — grant SELECT on the curated
        # warehouse only, NOT the raw staging/ETL layer.
        for schema in ("warehouse",):
            cur.execute(f"GRANT USAGE ON SCHEMA {schema} TO {ident}")
            cur.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA {schema} TO {ident}")
            cur.execute(
                f"ALTER DEFAULT PRIVILEGES IN SCHEMA {schema} "
                f"GRANT SELECT ON TABLES TO {ident}"
            )
        cur.close()
        conn.close()
        log.info(f"read-only role {user!r} grants ensured on warehouse + staging")
    except Exception as e:  # noqa: BLE001 — never fail startup over hardening
        log.warning(f"ensure_readonly_role skipped ({e})")


def test_connection() -> bool:
    """Return True if the database is reachable, False otherwise."""
    try:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("SELECT version()")
        version = cur.fetchone()[0]
        cur.close()
        conn.close()
        log.info(f"PostgreSQL connection OK — {version.split(',')[0]}")
        return True
    except Exception as e:
        log.error(f"Connection test failed: {e}")
        return False


def execute_values(conn, sql: str, rows: list[tuple], page_size: int = 500) -> int:
    """
    Batch-insert rows using psycopg2.extras.execute_values.
    Returns number of rows inserted.
    Uses page_size chunks to avoid hitting parameter limits.
    """
    if not rows:
        return 0
    cur = conn.cursor()
    psycopg2.extras.execute_values(cur, sql, rows, page_size=page_size)
    count = cur.rowcount
    cur.close()
    return count
