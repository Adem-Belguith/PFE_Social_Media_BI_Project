# etl/extract_load.py
"""
Express FM — Extract & Load  (PostgreSQL edition — v2 Incremental)
===================================================================
Changes vs v1:
  - INCREMENTAL UPSERT: no full truncate; INSERT … ON CONFLICT DO UPDATE
  - CHANGE TRACKING: staging.post_change_log records NEW / UPDATED / DELETED
  - SOFT DELETES: posts absent from the source file but present in DB are
    marked is_deleted = TRUE instead of being removed.


Usage:
    python -m etl.extract_load
    python -m etl.extract_load --data-dir ./data
"""

import argparse
import csv
import hashlib
import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import psycopg2
import psycopg2.extras

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from datetime import UTC, timedelta

from config.settings import (
    CSV_FILES,
    DATA_DIR,
    LOG_FORMAT,
    LOG_LEVEL,
    PLATFORM_FILES,
    REPORTS_DIR,
)
from etl.data_quality import QualityReport, clean_and_validate
from etl.db import get_conn

logging.basicConfig(level=LOG_LEVEL, format=LOG_FORMAT)
log = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# File loaders
# ─────────────────────────────────────────────────────────────────────────────
def load_json_file(path: Path) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    return raw.get("data", raw) if isinstance(raw, dict) else raw


def load_csv_file(path: Path) -> list[dict]:
    with open(path, encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


# ─────────────────────────────────────────────────────────────────────────────
# Row fingerprint — used for change detection
# ─────────────────────────────────────────────────────────────────────────────
def _row_hash(row: dict) -> str:
    """MD5 of the metric fields — changes if any raw metric is updated."""
    metric_keys = [
        "impressions", "reach", "likes", "comments", "shares", "saves",
        "clicks", "video_views", "watch_time_seconds",
        "avg_view_duration_seconds", "engagement_total",
    ]
    payload = "|".join(str(row.get(k, "")) for k in metric_keys)
    # usedforsecurity=False: this MD5 is a change-detection fingerprint for
    # CDC (has the row's metrics changed since last load?), not a security
    # primitive. The flag documents that and keeps the hash available on
    # FIPS-restricted hosts.
    return hashlib.md5(payload.encode(), usedforsecurity=False).hexdigest()


# ─────────────────────────────────────────────────────────────────────────────
# Flatten cleaned record → staging row
# ─────────────────────────────────────────────────────────────────────────────
def flatten_to_staging_row(record: dict) -> dict:
    m  = record["metrics"]
    a  = record.get("audience", {})

    # ── Timezone normalisation ────────────────────────────────────────────────
    # Source data arrives in two forms:
    #   1. Naive timestamps (no TZ suffix)  → assumed to be Africa/Tunis local
    #      time (UTC+1) as produced by the social-platform export tool.
    #   2. UTC timestamps (+00:00 / Z)      → must be converted to local time
    #      before extracting hour/day-of-week, otherwise every UTC post is
    #      off by one hour (e.g. a 14:00 local post appears as 13:00).
    #
    # We always store published_at as UTC in the DB for lossless archiving,
    # but all derived time fields (published_hour, day_of_week, etc.) are
    # computed in Tunisia local time (UTC+1, no DST).
    TUNIS_TZ = timezone(timedelta(hours=1))

    raw_pa = str(record["published_at"])
    dt_utc = datetime.fromisoformat(raw_pa.replace("Z", "+00:00"))

    if dt_utc.tzinfo is None:
        # Naive → treat as local (UTC+1), attach timezone, keep value as-is
        dt_local = dt_utc.replace(tzinfo=TUNIS_TZ)
    else:
        # Timezone-aware (UTC) → convert to local
        dt_local = dt_utc.astimezone(TUNIS_TZ)

    row = {
        # identity
        "post_id":        record["post_id"],
        "platform":       record["platform"],
        # time — published_at stored in UTC; all derived fields in local time
        "published_at":   dt_local.astimezone(UTC).isoformat(),
        "published_date": dt_local.date().isoformat(),
        "published_hour": dt_local.hour,
        "day_of_week":    dt_local.strftime("%A"),
        "year":           dt_local.year,
        "month":          dt_local.month,
        "week":           dt_local.isocalendar()[1],
        # content
        "program":          record.get("program", ""),
        "category":         record.get("category", ""),
        "title":            record.get("title", ""),
        "description":      record.get("description", ""),
        "content_language": record.get("content_language", ""),
        # audience
        "top_city": a.get("top_city", ""),
        "country":  a.get("country", "Tunisia"),
        # ── RAW METRICS ──────────────────────────────────────────────────────
        "impressions":               m["impressions"],
        "reach":                     m["reach"],
        "likes":                     m["likes"],
        "comments":                  m["comments"],
        "shares":                    m["shares"],
        "saves":                     m["saves"],
        "clicks":                    m["clicks"],
        "video_views":               m["video_views"],
        "watch_time_seconds":        m["watch_time_seconds"],
        "avg_view_duration_seconds": m["avg_view_duration_seconds"],
        "engagement_total":          m["engagement_total"],
        # API-provided rates kept for data lineage / cross-checking only
        "engagement_rate_api": m["engagement_rate"],
        "ctr_api":             m["ctr"],
        # Recomputed engagement rates — written by pass_er_recalculation
        # in the data-quality engine. Persisted here so ML feature engineering
        # in Phase 3 can read them directly without re-deriving from raw counts.
        "er_by_reach":         m.get("er_by_reach"),
        "er_by_impressions":   m.get("er_by_impressions"),
        "ctr_computed":        m.get("ctr_computed"),
        # outlier audit
        "impressions_original": m.get("impressions_original"),
        "watch_time_original":  m.get("watch_time_seconds_original"),
        "engagement_original":  m.get("engagement_total_original"),
        # quality / pipeline metadata
        "quality_flags": ",".join(record.get("quality_flags", [])),
        "loaded_at":     datetime.now(UTC).isoformat(),
        # change tracking
        "is_deleted":    False,
        "last_seen_at":  datetime.now(UTC).isoformat(),
    }
    row["row_hash"] = _row_hash(row)
    return row


def extract_hashtags(record: dict) -> list[tuple]:
    return [(record["post_id"], tag) for tag in record.get("hashtags", [])]


# ─────────────────────────────────────────────────────────────────────────────
# Schema DDL — staging (incremental + change-tracking aware)
# ─────────────────────────────────────────────────────────────────────────────
STAGING_DDL = """
CREATE SCHEMA IF NOT EXISTS staging;

CREATE TABLE IF NOT EXISTS staging.raw_posts (
    -- identity
    post_id                   TEXT            NOT NULL PRIMARY KEY,
    platform                  TEXT            NOT NULL,
    -- time
    published_at              TIMESTAMPTZ     NOT NULL,
    published_date            DATE,
    published_hour            INTEGER,
    day_of_week               VARCHAR(10),
    year                      INTEGER,
    month                     INTEGER,
    week                      INTEGER,
    -- content
    program                   TEXT,
    category                  TEXT,
    title                     TEXT,
    description               TEXT,
    content_language          VARCHAR(5),
    -- audience
    top_city                  TEXT,
    country                   TEXT,
    -- raw metrics
    impressions               BIGINT,
    reach                     BIGINT,
    likes                     BIGINT,
    comments                  BIGINT,
    shares                    BIGINT,
    saves                     BIGINT,
    clicks                    BIGINT,
    video_views               BIGINT,
    watch_time_seconds        BIGINT,
    avg_view_duration_seconds DOUBLE PRECISION,
    engagement_total          BIGINT,
    -- API-provided rates (kept for lineage)
    engagement_rate_api       DOUBLE PRECISION,
    ctr_api                   DOUBLE PRECISION,
    -- Recomputed rates from pass_er_recalculation (used by ML features in Phase 3)
    er_by_reach               DOUBLE PRECISION,
    er_by_impressions         DOUBLE PRECISION,
    ctr_computed              DOUBLE PRECISION,
    -- outlier audit
    impressions_original      BIGINT,
    watch_time_original       BIGINT,
    engagement_original       BIGINT,
    -- quality metadata
    quality_flags             TEXT,
    loaded_at                 TIMESTAMPTZ,
    -- incremental / change-tracking columns
    row_hash                  TEXT,
    is_deleted                BOOLEAN         NOT NULL DEFAULT FALSE,
    last_seen_at              TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS staging.raw_post_hashtags (
    post_id  TEXT NOT NULL,
    hashtag  TEXT NOT NULL,
    PRIMARY KEY (post_id, hashtag)
);

CREATE TABLE IF NOT EXISTS staging.quality_audit_log (
    id        BIGSERIAL   PRIMARY KEY,
    run_id    TEXT        NOT NULL,
    post_id   TEXT,
    pass_name TEXT,
    field     TEXT,
    old_value TEXT,
    new_value TEXT,
    action    TEXT,
    severity  TEXT,        -- INFO | WARN | ERROR — drives the quality gate
    logged_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS staging.raw_hashtag_performance (
    hashtag              TEXT   PRIMARY KEY,
    posts                INTEGER,
    total_impressions    BIGINT,
    total_reach          BIGINT,
    total_engagement     BIGINT,
    avg_engagement_rate  DOUBLE PRECISION,
    total_video_views    BIGINT,
    total_clicks         BIGINT
);

CREATE TABLE IF NOT EXISTS staging.raw_program_performance (
    program              TEXT   PRIMARY KEY,
    category             TEXT,
    posts                INTEGER,
    total_impressions    BIGINT,
    total_reach          BIGINT,
    total_engagement     BIGINT,
    avg_engagement_rate  DOUBLE PRECISION,
    total_video_views    BIGINT,
    total_watch_time     BIGINT,
    total_clicks         BIGINT
);

-- CHANGE TRACKING LOG --
-- Every pipeline run appends one row per changed post_id.
-- change_type: NEW | UPDATED | DELETED
CREATE TABLE IF NOT EXISTS staging.post_change_log (
    id            BIGSERIAL   PRIMARY KEY,
    run_id        TEXT        NOT NULL,
    post_id       TEXT        NOT NULL,
    change_type   TEXT        NOT NULL,   -- NEW | UPDATED | DELETED
    old_hash      TEXT,
    new_hash      TEXT,
    changed_at    TIMESTAMPTZ DEFAULT NOW()
);

-- PIPELINE RUN METADATA --
CREATE TABLE IF NOT EXISTS staging.pipeline_runs (
    run_id        TEXT        PRIMARY KEY,
    started_at    TIMESTAMPTZ NOT NULL,
    finished_at   TIMESTAMPTZ,
    status        TEXT,           -- RUNNING | SUCCESS | FAILED
    total_input   INTEGER,
    total_output  INTEGER,
    new_records   INTEGER,
    updated_records INTEGER,
    deleted_records INTEGER,
    error_message TEXT
);

-- PIPELINE ALERTS --
-- One row per alert event raised by an external observer (Airflow
-- on_failure_callback -> n8n webhook -> here). The DAG never writes
-- this table directly. n8n is the writer so the table doubles as
-- proof the automation actually fired. Read by pgAdmin / Power BI /
-- future ops UI. NOTE: no semicolons in this comment block - the
-- naive splitter in init_db._split_sql would cut a CREATE in half.
CREATE TABLE IF NOT EXISTS staging.pipeline_alerts (
    id              BIGSERIAL    PRIMARY KEY,
    dag_id          TEXT         NOT NULL,
    task_id         TEXT         NOT NULL,
    run_id          TEXT         NOT NULL,
    logical_date    TIMESTAMPTZ,
    severity        TEXT         NOT NULL DEFAULT 'ERROR',  -- ERROR | WARN | INFO
    error_message   TEXT,
    source          TEXT         NOT NULL DEFAULT 'airflow',
    payload         JSONB,
    created_at      TIMESTAMPTZ  DEFAULT NOW(),
    acknowledged    BOOLEAN      DEFAULT FALSE,
    acknowledged_at TIMESTAMPTZ
);

-- CONTENT APPROVALS --
-- One row per editorial draft routed through the n8n content-approval
-- workflow. Like pipeline_alerts, n8n is the sole writer - the table is the
-- durable decision log behind the human-in-the-loop approve step and the
-- source for the timed post reminder. decision walks pending -> approved or
-- rejected. NOTE: no semicolons in this comment block - the init_db splitter
-- would cut the CREATE in half.
CREATE TABLE IF NOT EXISTS staging.content_approvals (
    id              BIGSERIAL    PRIMARY KEY,
    draft_id        TEXT         NOT NULL,
    platform        TEXT,
    program         TEXT,
    headline        TEXT,
    body            TEXT,
    decision        TEXT         NOT NULL DEFAULT 'pending',  -- pending | approved | rejected
    decided_by      TEXT,
    target_day      TEXT,
    target_hour     INTEGER,
    predicted_er    DOUBLE PRECISION,
    reminder_sent   BOOLEAN      DEFAULT FALSE,
    payload         JSONB,
    created_at      TIMESTAMPTZ  DEFAULT NOW(),
    decided_at      TIMESTAMPTZ
)
"""

# ─────────────────────────────────────────────────────────────────────────────
# Idempotent staging migrations — safe to re-run on existing deployments
# ─────────────────────────────────────────────────────────────────────────────
STAGING_MIGRATIONS = [
    # Severity column added 2026-05 to support the INFO/WARN/ERROR audit model.
    # Existing rows get NULL — code reads severity defensively.
    "ALTER TABLE staging.quality_audit_log ADD COLUMN IF NOT EXISTS severity TEXT",
    # Persist the recomputed engagement rates so ML feature engineering can
    # use them without re-deriving from raw counts.
    "ALTER TABLE staging.raw_posts ADD COLUMN IF NOT EXISTS er_by_reach DOUBLE PRECISION",
    "ALTER TABLE staging.raw_posts ADD COLUMN IF NOT EXISTS er_by_impressions DOUBLE PRECISION",
    "ALTER TABLE staging.raw_posts ADD COLUMN IF NOT EXISTS ctr_computed DOUBLE PRECISION",

    # ── One-time backfills (idempotent — WHERE … IS NULL gates them) ────────
    # Rows existing before the columns were added need their recomputed rates
    # filled in from raw counts. Same definitions as pass_er_recalculation.
    # NULLIF avoids divide-by-zero when reach/impressions is 0.
    """
    UPDATE staging.raw_posts SET
        er_by_reach       = engagement_total::DOUBLE PRECISION / NULLIF(reach, 0),
        er_by_impressions = engagement_total::DOUBLE PRECISION / NULLIF(impressions, 0),
        ctr_computed      = clicks::DOUBLE PRECISION           / NULLIF(impressions, 0)
    WHERE er_by_reach IS NULL OR er_by_impressions IS NULL OR ctr_computed IS NULL
    """,
    # Historical audit-log rows (from before the severity column existed) get
    # severity inferred from `action` — same mapping as DEFAULT_SEVERITY in
    # data_quality.py. WHERE IS NULL makes this idempotent.
    """
    UPDATE staging.quality_audit_log SET severity = CASE action
        WHEN 'DROPPED'    THEN 'ERROR'
        WHEN 'CAPPED'     THEN 'WARN'
        WHEN 'FLAGGED'    THEN 'WARN'
        WHEN 'FIXED'      THEN 'INFO'
        WHEN 'RECOMPUTED' THEN 'INFO'
        ELSE 'INFO'
    END
    WHERE severity IS NULL
    """,
]

STAGING_INDEXES = [
    "CREATE INDEX IF NOT EXISTS idx_raw_posts_platform    ON staging.raw_posts(platform)",
    "CREATE INDEX IF NOT EXISTS idx_raw_posts_program     ON staging.raw_posts(program)",
    "CREATE INDEX IF NOT EXISTS idx_raw_posts_date        ON staging.raw_posts(published_date)",
    "CREATE INDEX IF NOT EXISTS idx_raw_posts_deleted     ON staging.raw_posts(is_deleted)",
    "CREATE INDEX IF NOT EXISTS idx_raw_posts_hash        ON staging.raw_posts(row_hash)",
    "CREATE INDEX IF NOT EXISTS idx_change_log_run        ON staging.post_change_log(run_id)",
    "CREATE INDEX IF NOT EXISTS idx_change_log_type       ON staging.post_change_log(change_type)",
    "CREATE INDEX IF NOT EXISTS idx_hashtags_post         ON staging.raw_post_hashtags(post_id)",
    "CREATE INDEX IF NOT EXISTS idx_quality_run           ON staging.quality_audit_log(run_id)",
    "CREATE INDEX IF NOT EXISTS idx_alerts_open           ON staging.pipeline_alerts(acknowledged, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_alerts_dag            ON staging.pipeline_alerts(dag_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_approvals_decision    ON staging.content_approvals(decision, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_approvals_reminder    ON staging.content_approvals(decision, reminder_sent)",
]


# ─────────────────────────────────────────────────────────────────────────────
# Incremental upsert with change tracking
# ─────────────────────────────────────────────────────────────────────────────
class ChangeStats:
    def __init__(self):
        self.new = 0
        self.updated = 0
        self.deleted = 0


def _upsert_posts_incremental(conn, rows: list[dict], run_id: str) -> ChangeStats:
    """
    1. Fetch existing hashes from DB for all incoming post_ids.
    2. Classify each row as NEW or UPDATED.
    3. Soft-delete posts present in DB but absent from current source.
    4. Batch-upsert all rows.
    5. Insert change log entries.
    """
    stats = ChangeStats()
    if not rows:
        return stats

    cur = conn.cursor()
    incoming_ids = [r["post_id"] for r in rows]

    # Fetch existing rows (only id + hash + deleted flag)
    cur.execute(
        "SELECT post_id, row_hash, is_deleted FROM staging.raw_posts "
        "WHERE post_id = ANY(%s)",
        (incoming_ids,),
    )
    existing = {r[0]: {"hash": r[1], "deleted": r[2]} for r in cur.fetchall()}

    change_log_rows = []
    for row in rows:
        pid = row["post_id"]
        new_hash = row["row_hash"]
        if pid not in existing:
            stats.new += 1
            change_log_rows.append((run_id, pid, "NEW", None, new_hash))
        elif existing[pid]["hash"] != new_hash or existing[pid]["deleted"]:
            stats.updated += 1
            change_log_rows.append((run_id, pid, "UPDATED", existing[pid]["hash"], new_hash))

    # Soft-delete posts that disappeared from the source.
    # IMPORTANT: the disappearance check must scan ALL active posts in the DB,
    # not just the incoming batch. `existing` above is intentionally filtered to
    # incoming post_ids (for NEW/UPDATED classification) — so it can NEVER
    # contain a post that's absent from the current source, which made this a
    # silent no-op (deleted_ids was always empty). `run()` calls this once with
    # the full multi-platform `rows`, so "absent from source" == absent from the
    # entire current dataset. Fetch the full active id+hash set for the scan.
    incoming_set = set(incoming_ids)
    cur.execute(
        "SELECT post_id, row_hash FROM staging.raw_posts WHERE is_deleted = FALSE"
    )
    active_in_db = {r[0]: r[1] for r in cur.fetchall()}
    deleted_ids = [pid for pid in active_in_db if pid not in incoming_set]
    if deleted_ids:
        cur.execute(
            "UPDATE staging.raw_posts SET is_deleted = TRUE, last_seen_at = NOW() "
            "WHERE post_id = ANY(%s)",
            (deleted_ids,),
        )
        stats.deleted = len(deleted_ids)
        for pid in deleted_ids:
            change_log_rows.append((run_id, pid, "DELETED", active_in_db[pid], None))
        log.info(f"  Soft-deleted {stats.deleted} posts removed from source.")

    # Batch upsert — only NEW + UPDATED rows
    upsert_rows = [
        r for r in rows
        if r["post_id"] not in existing
        or existing[r["post_id"]]["hash"] != r["row_hash"]
        or existing[r["post_id"]]["deleted"]
    ]

    if upsert_rows:
        cols = [
            "post_id", "platform", "published_at", "published_date",
            "published_hour", "day_of_week", "year", "month", "week",
            "program", "category", "title", "description", "content_language",
            "top_city", "country",
            "impressions", "reach", "likes", "comments", "shares", "saves",
            "clicks", "video_views", "watch_time_seconds",
            "avg_view_duration_seconds", "engagement_total",
            "engagement_rate_api", "ctr_api",
            "er_by_reach", "er_by_impressions", "ctr_computed",
            "impressions_original", "watch_time_original", "engagement_original",
            "quality_flags", "loaded_at",
            "row_hash", "is_deleted", "last_seen_at",
        ]
        update_cols = [c for c in cols if c != "post_id"]
        update_clause = ", ".join(f"{c} = EXCLUDED.{c}" for c in update_cols)
        col_list = ", ".join(cols)
        # NB: no per-row placeholders — psycopg2.extras.execute_values expands
        # the VALUES %s template itself, page_size rows at a time.

        values = [tuple(r.get(c) for c in cols) for r in upsert_rows]
        psycopg2.extras.execute_values(
            cur,
            f"INSERT INTO staging.raw_posts ({col_list}) VALUES %s "
            f"ON CONFLICT (post_id) DO UPDATE SET {update_clause}",
            values,
            page_size=500,
        )

    # Insert change log
    if change_log_rows:
        psycopg2.extras.execute_values(
            cur,
            "INSERT INTO staging.post_change_log "
            "(run_id, post_id, change_type, old_hash, new_hash) VALUES %s",
            change_log_rows,
            page_size=500,
        )

    cur.close()
    return stats


def _upsert_hashtags(conn, rows: list[dict]) -> None:
    if not rows:
        return
    cur = conn.cursor()
    psycopg2.extras.execute_values(
        cur,
        "INSERT INTO staging.raw_post_hashtags (post_id, hashtag) VALUES %s "
        "ON CONFLICT (post_id, hashtag) DO NOTHING",
        [(r["post_id"], r["hashtag"]) for r in rows],
        page_size=500,
    )
    cur.close()


def _upsert_hashtag_perf(conn, rows: list[dict]) -> None:
    if not rows:
        return
    values = [
        (r["hashtag"], int(r["posts"]), int(r["total_impressions"]),
         int(r["total_reach"]), int(r["total_engagement"]),
         float(r["avg_engagement_rate"]), int(r["total_video_views"]),
         int(r["total_clicks"]))
        for r in rows
    ]
    cur = conn.cursor()
    psycopg2.extras.execute_values(
        cur,
        """
        INSERT INTO staging.raw_hashtag_performance
            (hashtag, posts, total_impressions, total_reach, total_engagement,
             avg_engagement_rate, total_video_views, total_clicks)
        VALUES %s
        ON CONFLICT (hashtag) DO UPDATE SET
            posts=EXCLUDED.posts, total_impressions=EXCLUDED.total_impressions,
            total_reach=EXCLUDED.total_reach, total_engagement=EXCLUDED.total_engagement,
            avg_engagement_rate=EXCLUDED.avg_engagement_rate,
            total_video_views=EXCLUDED.total_video_views,
            total_clicks=EXCLUDED.total_clicks
        """,
        values,
        page_size=500,
    )
    cur.close()


def _upsert_program_perf(conn, rows: list[dict]) -> None:
    if not rows:
        return
    values = [
        (r["program"], r["category"], int(r["posts"]),
         int(r["total_impressions"]), int(r["total_reach"]),
         int(r["total_engagement"]), float(r["avg_engagement_rate"]),
         int(r["total_video_views"]), int(r["total_watch_time"]),
         int(r["total_clicks"]))
        for r in rows
    ]
    cur = conn.cursor()
    psycopg2.extras.execute_values(
        cur,
        """
        INSERT INTO staging.raw_program_performance
            (program, category, posts, total_impressions, total_reach,
             total_engagement, avg_engagement_rate, total_video_views,
             total_watch_time, total_clicks)
        VALUES %s
        ON CONFLICT (program) DO UPDATE SET
            posts=EXCLUDED.posts, total_impressions=EXCLUDED.total_impressions,
            total_reach=EXCLUDED.total_reach, total_engagement=EXCLUDED.total_engagement,
            avg_engagement_rate=EXCLUDED.avg_engagement_rate,
            total_video_views=EXCLUDED.total_video_views,
            total_watch_time=EXCLUDED.total_watch_time,
            total_clicks=EXCLUDED.total_clicks
        """,
        values,
        page_size=500,
    )
    cur.close()


def _insert_quality_log(conn, report: QualityReport, run_id: str) -> None:
    entries = report.to_records()
    if not entries:
        return
    cur = conn.cursor()
    psycopg2.extras.execute_values(
        cur,
        "INSERT INTO staging.quality_audit_log "
        "(run_id, post_id, pass_name, field, old_value, new_value, action, severity) "
        "VALUES %s",
        [(run_id, e["post_id"], e["pass"], e["field"],
          e["old_value"], e["new_value"], e["action"], e.get("severity", "INFO"))
         for e in entries],
        page_size=500,
    )
    cur.close()


def _start_run(conn, run_id: str, started_at: datetime) -> None:
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO staging.pipeline_runs (run_id, started_at, status) "
        "VALUES (%s, %s, 'RUNNING') ON CONFLICT (run_id) DO NOTHING",
        (run_id, started_at),
    )
    cur.close()
    conn.commit()


def _finish_run(conn, run_id: str, stats: ChangeStats,
                total_input: int, total_output: int,
                status: str = "SUCCESS", error: str = None) -> None:
    cur = conn.cursor()
    cur.execute(
        """UPDATE staging.pipeline_runs SET
            finished_at     = NOW(),
            status          = %s,
            total_input     = %s,
            total_output    = %s,
            new_records     = %s,
            updated_records = %s,
            deleted_records = %s,
            error_message   = %s
           WHERE run_id = %s""",
        (status, total_input, total_output,
         stats.new, stats.updated, stats.deleted,
         error, run_id),
    )
    cur.close()
    conn.commit()


# ─────────────────────────────────────────────────────────────────────────────
# Main entry point
# ─────────────────────────────────────────────────────────────────────────────
def run(data_dir: Path) -> QualityReport:
    started_at = datetime.now(UTC)
    run_id = started_at.strftime("%Y%m%d_%H%M%S")
    log.info(f"=== Extract & Load (Incremental) | run_id={run_id} ===")

    # ── 0. Open DB connection + record run start FIRST ───────────────────────
    # If we fail anywhere below, staging.pipeline_runs at least shows
    # `status='FAILED'` for this run_id. Previously, failures in file load
    # or quality cleaning left no DB trace at all.
    conn = get_conn()
    try:
        _start_run(conn, run_id, started_at)
        conn.commit()
    except Exception:
        conn.close()
        raise

    # Locals referenced by the failure-path _finish_run. Initialised here so
    # they always have a defined value even if we crash before assigning them.
    all_raw: list[dict] = []
    change_stats = ChangeStats()
    report: QualityReport | None = None
    validation_failures = []

    try:
        # ── 1. Load raw files + source-boundary validation ───────────────────────
        # Validation runs PER FILE so we can pinpoint which platform export is
        # malformed if anything fails. Per-record failures are collected (one
        # bad post never tanks a whole load) and persisted to the audit table
        # later in this run.
        from etl.schemas import validate_raw_records
        for _platform, filename in PLATFORM_FILES.items():
            path = data_dir / filename
            if not path.exists():
                log.warning(f"Source file not found: {path}")
                continue
            records = load_json_file(path)
            valid, failures = validate_raw_records(records, source_file=filename)
            log.info(
                f"  Loaded {len(records):,} records ← {filename} "
                f"(validated: {len(valid):,} ok, {len(failures):,} rejected)"
            )
            if failures:
                for f in failures[:3]:  # show first 3 to avoid spam
                    log.warning(f"    rejected post {f.post_id}: {f.error}")
                if len(failures) > 3:
                    log.warning(f"    … and {len(failures) - 3} more rejections")
            all_raw.extend(valid)
            validation_failures.extend(failures)

        if not all_raw:
            raise FileNotFoundError(f"No source files found in {data_dir}")
        log.info(f"Total raw records: {len(all_raw):,} "
                 f"({len(validation_failures)} dropped at source validation)")

        # ── 2. Load CSV reference files ───────────────────────────────────────────
        program_csv: list[dict] = []
        hashtag_csv: list[dict] = []
        for key, filename in CSV_FILES.items():
            path = data_dir / filename
            if not path.exists():
                log.warning(f"CSV not found: {path}")
                continue
            rows = load_csv_file(path)
            if key == "top_programs_performance":
                program_csv = rows
            else:
                hashtag_csv = rows
            log.info(f"  Loaded {len(rows):,} CSV rows ← {filename}")

        # ── 3. Data quality pipeline ──────────────────────────────────────────────
        log.info("Running data quality pipeline...")
        clean_records, report = clean_and_validate(all_raw, program_csv, hashtag_csv)

        # Fold source-boundary validation failures into the same report so they
        # land in staging.quality_audit_log alongside the cleaning-engine audit.
        for f in validation_failures:
            report.record(
                post_id=f.post_id,
                pass_name="source_validation",
                field_name=f.source_file,
                old_val=f"index={f.post_index}",
                new_val=f.error[:200],
                action="DROPPED",
            )
        report.total_input += len(validation_failures)
        report.dropped     += len(validation_failures)

        # ── 4. Incremental upsert with change tracking ────────────────────────
        staging_rows = [flatten_to_staging_row(r) for r in clean_records]
        change_stats = _upsert_posts_incremental(conn, staging_rows, run_id)
        conn.commit()
        log.info(
            f"  → staging.raw_posts: "
            f"{change_stats.new} NEW | {change_stats.updated} UPDATED | "
            f"{change_stats.deleted} DELETED"
        )

        # ── 5. Hashtags ───────────────────────────────────────────────────────
        hashtag_pairs = [
            {"post_id": pid, "hashtag": tag}
            for r in clean_records
            for pid, tag in extract_hashtags(r)
        ]
        _upsert_hashtags(conn, hashtag_pairs)
        conn.commit()
        log.info(f"  → staging.raw_post_hashtags: {len(hashtag_pairs):,} rows")

        if hashtag_csv:
            _upsert_hashtag_perf(conn, hashtag_csv)
            conn.commit()
        if program_csv:
            _upsert_program_perf(conn, program_csv)
            conn.commit()

        _insert_quality_log(conn, report, run_id)
        conn.commit()

        _finish_run(conn, run_id, change_stats,
                    report.total_input, report.total_output)
        conn.commit()

    except Exception as e:
        log.error(f"Pipeline failed: {e}", exc_info=True)
        try:
            conn.rollback()
        except Exception:
            pass
        # Best-effort: record FAILED status with whatever counts we have.
        try:
            total_input = report.total_input if report else len(all_raw)
            _finish_run(conn, run_id, change_stats, total_input, 0, "FAILED", str(e))
            conn.commit()
        except Exception as inner:
            log.error(f"Also failed to record FAILED status: {inner}")
        raise
    finally:
        try:
            conn.close()
        except Exception:
            pass

    # ── 6. Save JSON quality report ───────────────────────────────────────────
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    report_path = REPORTS_DIR / f"quality_report_{run_id}.json"
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(
            {
                "run_id": run_id,
                "summary": {
                    "total_input":   report.total_input,
                    "total_output":  report.total_output,
                    "dropped":       report.dropped,
                    "new":           change_stats.new,
                    "updated":       change_stats.updated,
                    "deleted":       change_stats.deleted,
                    "audit_entries": len(report.entries),
                    "error_count":   report.error_count,
                },
                "entries": report.to_records(),
            },
            f, indent=2, default=str,
        )
    log.info(f"Quality report → {report_path}")
    log.info(f"=== Extract & Load complete — {report.total_output:,} clean records ===")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", default=str(DATA_DIR))
    args = parser.parse_args()
    run(Path(args.data_dir))
