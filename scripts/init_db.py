#!/usr/bin/env python3
"""
Express FM — One-time database initialisation
==============================================
Creates the `staging` and `warehouse` schemas, all tables, indexes, and runs
idempotent migrations. Safe to re-run on an already-initialised DB (every
statement uses IF NOT EXISTS or IF EXISTS).

Why this exists
---------------
Previously, both `etl/extract_load.py:run()` and `etl/transform.py:run()`
executed their DDL on every pipeline run (hot-path migrations). That couples
schema lifecycle to ETL execution and means a schema bug only surfaces during
a data load. Moving DDL to a dedicated one-shot keeps the pipeline focused on
moving data and makes schema state inspectable independently.

Usage
-----
    # First-time setup (after `docker compose up` or after `reset_database.py`)
    python scripts/init_db.py

    # Re-running is safe — all statements are idempotent
    python scripts/init_db.py

In Docker
---------
The `airflow-init` service in docker-compose.yml runs this automatically after
`airflow db migrate` so a fresh `docker compose up airflow-init` leaves the
warehouse ready for the first DAG run.

Future
------
When the schema gets non-trivial (Phase 4: dbt) or starts needing destructive
migrations, replace this with **Alembic**. The DDL constants in
`extract_load.py` and `transform.py` are the source of truth until then.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

# Setup paths — this script lives in scripts/, project root is one level up
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from config.settings import LOG_FORMAT, LOG_LEVEL
from etl.db import get_conn
from etl.extract_load import STAGING_DDL, STAGING_INDEXES, STAGING_MIGRATIONS
from etl.ml.ddl import ML_DDL_STATEMENTS, ML_INDEXES, ML_MIGRATIONS
from etl.transform import (
    MIGRATION_DDL,
    WAREHOUSE_DDL_STATEMENTS,
    WAREHOUSE_INDEXES,
)

logging.basicConfig(level=LOG_LEVEL, format=LOG_FORMAT)
log = logging.getLogger(__name__)


def _split_sql(block: str) -> list[str]:
    """Split a multi-statement SQL block on semicolons, drop empties."""
    return [s.strip() for s in block.split(";") if s.strip()]


def init_staging(cur) -> None:
    log.info("[staging] creating schema + tables...")
    for stmt in _split_sql(STAGING_DDL):
        cur.execute(stmt)
    log.info("[staging] running migrations...")
    for stmt in STAGING_MIGRATIONS:
        cur.execute(stmt)
    log.info("[staging] creating indexes...")
    for idx in STAGING_INDEXES:
        cur.execute(idx)


def init_warehouse(cur) -> None:
    log.info("[warehouse] creating schema + tables...")
    for stmt in WAREHOUSE_DDL_STATEMENTS:
        cur.execute(stmt.strip())
    log.info("[warehouse] running migrations...")
    for stmt in MIGRATION_DDL:
        cur.execute(stmt.strip())
    log.info("[warehouse] creating indexes...")
    for idx in WAREHOUSE_INDEXES:
        cur.execute(idx)


def init_ml(cur) -> None:
    """ML output tables (warehouse.ml_*) — used by etl/ml/runner.py."""
    log.info("[ml] creating ML output tables...")
    for stmt in ML_DDL_STATEMENTS:
        cur.execute(stmt.strip())
    log.info("[ml] running ML migrations...")
    for stmt in ML_MIGRATIONS:
        cur.execute(stmt.strip())
    log.info("[ml] creating ML indexes...")
    for idx in ML_INDEXES:
        cur.execute(idx)


def run() -> int:
    log.info("=" * 60)
    log.info("Express FM — initialising database schemas")
    log.info("=" * 60)
    conn = get_conn()
    try:
        cur = conn.cursor()
        init_staging(cur)
        init_warehouse(cur)
        init_ml(cur)
        cur.close()
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    log.info("✓ Database initialised successfully.")
    log.info("Next step: python run_pipeline.py")
    return 0


if __name__ == "__main__":
    sys.exit(run())
