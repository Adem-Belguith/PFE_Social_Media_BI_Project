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
