#!/usr/bin/env python3
"""
Express FM — Database Reset Script
====================================
Drops the entire expressfm database and recreates a fresh schema.
Run this before executing the ETL pipeline.

Usage:
    python scripts/reset_database.py
"""

import logging
import sys
from pathlib import Path

# Setup paths — this script lives in scripts/, so the project root is one level up
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import psycopg2
from psycopg2 import sql

from config.settings import pg_kwargs

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s — %(levelname)s — %(message)s"
)
log = logging.getLogger(__name__)


def reset_database():
    """Drop and recreate the Express FM database."""
    kwargs = pg_kwargs()
    pg_host = kwargs["host"]
    pg_port = kwargs["port"]
    pg_user = kwargs["user"]
    pg_password = kwargs["password"]
    pg_db = kwargs["dbname"]

    # Connect to PostgreSQL system database (postgres)
    sys.postgres_conn = None
    try:
        log.info(f"Connecting to PostgreSQL at {pg_host}:{pg_port}...")
        sys.postgres_conn = psycopg2.connect(
            host=pg_host,
            port=pg_port,
            user=pg_user,
            password=pg_password,
            database="postgres"  # Connect to system DB first
        )
        sys.postgres_conn.autocommit = True  # Required for DROP DATABASE

        cur = sys.postgres_conn.cursor()

        # Force disconnect any existing connections to expressfm
        log.info(f"Terminating existing connections to '{pg_db}'...")
        cur.execute(
            sql.SQL("""
                SELECT pg_terminate_backend(pg_stat_activity.pid)
                FROM pg_stat_activity
                WHERE pg_stat_activity.datname = %s
                AND pid <> pg_backend_pid()
            """),
            [pg_db]
        )

        # Drop existing database
        log.warning(f"⚠️  Dropping database '{pg_db}'...")
        cur.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(
            sql.Identifier(pg_db)
        ))
        log.info(f"✓ Database '{pg_db}' dropped successfully")

        # Create fresh database
        log.info(f"Creating fresh database '{pg_db}'...")
        cur.execute(sql.SQL("CREATE DATABASE {}").format(
            sql.Identifier(pg_db)
        ))
        log.info(f"✓ Database '{pg_db}' created successfully")

        cur.close()
        sys.postgres_conn.close()

        # Now create the schema in the fresh database
        log.info(f"Connecting to fresh database '{pg_db}'...")
        expressfm_conn = psycopg2.connect(
            host=pg_host,
            port=pg_port,
            user=pg_user,
            password=pg_password,
            database=pg_db
        )

        # The empty database is enough — init_db.py creates both schemas
        # (staging + warehouse), all tables, indexes, and migrations.
        expressfm_conn.commit()
        expressfm_conn.close()

        log.info("Database recreated. Running init_db to create schemas...")
        from scripts.init_db import run as init_db_run
        init_db_run()

        log.info("\n" + "=" * 70)
        log.info("✓ DATABASE RESET COMPLETE")
        log.info("=" * 70)
        log.info("\nNext steps:")
        log.info("  1. Ensure data files are in ./data/")
        log.info("  2. Run: python run_pipeline.py")
        log.info("  3. Then run: python -m etl.ml_predictions")
        log.info("=" * 70)

        return 0

    except psycopg2.Error as e:
        log.error(f"✗ Database error: {e}")
        return 1
    except Exception as e:
        log.error(f"✗ Error: {e}", exc_info=True)
        return 1
    finally:
        if sys.postgres_conn:
            try:
                sys.postgres_conn.close()
            except Exception:  # noqa: BLE001 - best-effort cleanup in finally
                pass


if __name__ == "__main__":
    log.warning("⚠️  WARNING: This will DELETE all data in the expressfm database!")
    response = input("Are you sure you want to continue? (yes/no): ").strip().lower()
    if response == "yes":
        sys.exit(reset_database())
    else:
        log.info("Cancelled.")
        sys.exit(0)
