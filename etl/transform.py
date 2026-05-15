# etl/transform.py
"""
Express FM -- Transform  (PostgreSQL edition)
==============================================
Architecture:
  - fact_post_metrics     : one row per post, FK to all dimensions
  - fact_hashtag_performance : one row per (hashtag, platform, program, date)
                               — proper star schema fact, replaces bridge table
  - Soft-deleted posts (is_deleted = TRUE) are EXCLUDED from the warehouse
  - Incremental upsert on both fact tables

SCHEMA v4 CHANGES:
  - REMOVED  bridge_post_hashtag  (wrong pattern for Power BI star schema)
  - ADDED    warehouse.dim_hashtag          (new dimension)
  - ADDED    warehouse.fact_hashtag_performance  (new fact, FK to all dims)
  - MIGRATION: drops bridge, creates dim_hashtag + fact_hashtag_performance

Star schema layout:
                        dim_date
                           ↑
  dim_program → fact_post_metrics ← dim_platform
                           ↓
                        dim_city

                        dim_date
                           ↑
  dim_program → fact_hashtag_performance ← dim_platform
                           ↓
                        dim_hashtag

Tables produced:
  Dimensions : dim_platform, dim_program, dim_date, dim_city, dim_hashtag
  Facts      : fact_post_metrics, fact_hashtag_performance
"""

import logging
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from config.settings import LOG_FORMAT, LOG_LEVEL
from etl.db import get_conn

logging.basicConfig(level=LOG_LEVEL, format=LOG_FORMAT)
log = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Warehouse DDL
# ─────────────────────────────────────────────────────────────────────────────
WAREHOUSE_DDL_STATEMENTS = [

    "CREATE SCHEMA IF NOT EXISTS warehouse",

    # ── Dimensions ────────────────────────────────────────────────────────────
    """
    CREATE TABLE IF NOT EXISTS warehouse.dim_platform (
        platform_id   SERIAL  PRIMARY KEY,
        platform_name TEXT    NOT NULL UNIQUE
    )
    """,

    """
    CREATE TABLE IF NOT EXISTS warehouse.dim_program (
        program_id   SERIAL  PRIMARY KEY,
        program_name TEXT    NOT NULL UNIQUE,
        category     TEXT
    )
    """,

    """
    CREATE TABLE IF NOT EXISTS warehouse.dim_date (
        date_id      INTEGER  PRIMARY KEY,   -- YYYYMMDD
        full_date    DATE,
        year         INTEGER,
        month        INTEGER,
        week         INTEGER,
        day_of_week  VARCHAR(10),
        season       VARCHAR(10),
        is_weekend   BOOLEAN,
        month_name   VARCHAR(15)
    )
    """,

    """
    CREATE TABLE IF NOT EXISTS warehouse.dim_city (
        city_id   SERIAL  PRIMARY KEY,
        city_name TEXT    NOT NULL UNIQUE,
        country   TEXT
    )
    """,

    # ── dim_hashtag (NEW) ─────────────────────────────────────────────────────
    """
    CREATE TABLE IF NOT EXISTS warehouse.dim_hashtag (
        hashtag_id   SERIAL  PRIMARY KEY,
        hashtag      TEXT    NOT NULL UNIQUE
    )
    """,

    # ── Fact 1: post-level metrics ────────────────────────────────────────────
    """
    CREATE TABLE IF NOT EXISTS warehouse.fact_post_metrics (
        post_id                     TEXT    PRIMARY KEY,
        platform_id                 INTEGER NOT NULL REFERENCES warehouse.dim_platform(platform_id),
        program_id                  INTEGER NOT NULL REFERENCES warehouse.dim_program(program_id),
        date_id                     INTEGER NOT NULL REFERENCES warehouse.dim_date(date_id),
        city_id                     INTEGER NOT NULL REFERENCES warehouse.dim_city(city_id),
        published_hour              INTEGER,
        -- content descriptor (needed for Power BI visuals / drill-through)
        title                       TEXT,
        -- volume
        impressions                 BIGINT,
        reach                       BIGINT,
        video_views                 BIGINT,
        watch_time_seconds          BIGINT,
        avg_view_duration_seconds   DOUBLE PRECISION,
        clicks                      BIGINT,
        -- engagement components
        likes                       BIGINT,
        comments                    BIGINT,
        shares                      BIGINT,
        saves                       BIGINT,
        engagement_total            BIGINT,
        -- metadata / lineage
        quality_flags               TEXT,
        content_language            VARCHAR(5),
        -- pipeline tracking
        loaded_at                   TIMESTAMPTZ,
        updated_at                  TIMESTAMPTZ DEFAULT NOW()
    )
    """,

    # ── Fact 2: hashtag performance (NEW — replaces bridge_post_hashtag) ─────
    # Grain: one row per (hashtag × platform × program × date)
    # All dimension FKs present → proper Power BI star schema
    """
    CREATE TABLE IF NOT EXISTS warehouse.fact_hashtag_performance (
        id                  BIGSERIAL   PRIMARY KEY,
        -- dimension FKs
        hashtag_id          INTEGER     NOT NULL REFERENCES warehouse.dim_hashtag(hashtag_id),
        platform_id         INTEGER     NOT NULL REFERENCES warehouse.dim_platform(platform_id),
        program_id          INTEGER     NOT NULL REFERENCES warehouse.dim_program(program_id),
        date_id             INTEGER     NOT NULL REFERENCES warehouse.dim_date(date_id),
        -- natural key for upsert
        hashtag             TEXT        NOT NULL,
        platform            TEXT        NOT NULL,
        program             TEXT        NOT NULL,
        published_date      DATE        NOT NULL,
        -- aggregated metrics for this (hashtag, platform, program, date)
        post_count          INTEGER     NOT NULL DEFAULT 0,
        impressions         BIGINT      DEFAULT 0,
        reach               BIGINT      DEFAULT 0,
        video_views         BIGINT      DEFAULT 0,
        clicks              BIGINT      DEFAULT 0,
        likes               BIGINT      DEFAULT 0,
        comments            BIGINT      DEFAULT 0,
        shares              BIGINT      DEFAULT 0,
        saves               BIGINT      DEFAULT 0,
        engagement_total    BIGINT      DEFAULT 0,
        -- pipeline tracking
        updated_at          TIMESTAMPTZ DEFAULT NOW(),
        UNIQUE (hashtag, platform, program, published_date)
    )
    """,
]

WAREHOUSE_INDEXES = [
    # fact_post_metrics
    "CREATE INDEX IF NOT EXISTS idx_fact_platform  ON warehouse.fact_post_metrics(platform_id)",
    "CREATE INDEX IF NOT EXISTS idx_fact_program   ON warehouse.fact_post_metrics(program_id)",
    "CREATE INDEX IF NOT EXISTS idx_fact_date      ON warehouse.fact_post_metrics(date_id)",
    "CREATE INDEX IF NOT EXISTS idx_fact_city      ON warehouse.fact_post_metrics(city_id)",
    "CREATE INDEX IF NOT EXISTS idx_fact_hour      ON warehouse.fact_post_metrics(published_hour)",
    "CREATE INDEX IF NOT EXISTS idx_fact_title     ON warehouse.fact_post_metrics(title)",
    # fact_hashtag_performance
    "CREATE INDEX IF NOT EXISTS idx_fhp_hashtag_id  ON warehouse.fact_hashtag_performance(hashtag_id)",
    "CREATE INDEX IF NOT EXISTS idx_fhp_platform_id ON warehouse.fact_hashtag_performance(platform_id)",
    "CREATE INDEX IF NOT EXISTS idx_fhp_program_id  ON warehouse.fact_hashtag_performance(program_id)",
    "CREATE INDEX IF NOT EXISTS idx_fhp_date_id     ON warehouse.fact_hashtag_performance(date_id)",
    "CREATE INDEX IF NOT EXISTS idx_fhp_hashtag     ON warehouse.fact_hashtag_performance(hashtag)",
    "CREATE INDEX IF NOT EXISTS idx_fhp_date        ON warehouse.fact_hashtag_performance(published_date)",
    # dim_hashtag
    "CREATE INDEX IF NOT EXISTS idx_dim_hashtag     ON warehouse.dim_hashtag(hashtag)",
]

# ─────────────────────────────────────────────────────────────────────────────
# Migration DDL — safe to run on existing deployments (idempotent)
# ─────────────────────────────────────────────────────────────────────────────
MIGRATION_DDL = [
    # v3 migration: add title column if missing
    """
    ALTER TABLE warehouse.fact_post_metrics
        ADD COLUMN IF NOT EXISTS title TEXT
    """,
    # v4 migration: drop the old bridge table (replaced by fact_hashtag_performance)
    # DROP is safe here — bridge_post_hashtag was an internal staging artefact,
    # not referenced by any FK. Power BI should be reconnected to the new fact table.
    """
    DROP TABLE IF EXISTS warehouse.bridge_post_hashtag
    """,
]


# ─────────────────────────────────────────────────────────────────────────────
# Transform steps (SQL)
# ─────────────────────────────────────────────────────────────────────────────
STEPS = [

    ("dim_platform", """
        INSERT INTO warehouse.dim_platform (platform_name)
        SELECT DISTINCT platform
        FROM staging.raw_posts
        WHERE platform IS NOT NULL
          AND is_deleted = FALSE
        ON CONFLICT (platform_name) DO NOTHING
    """),

    ("dim_program", """
        INSERT INTO warehouse.dim_program (program_name, category)
        SELECT DISTINCT program, category
        FROM staging.raw_posts
        WHERE program IS NOT NULL
          AND is_deleted = FALSE
        ON CONFLICT (program_name) DO UPDATE SET
            category = EXCLUDED.category
    """),

    ("dim_date", """
        INSERT INTO warehouse.dim_date
            (date_id, full_date, year, month, week,
             day_of_week, season, is_weekend, month_name)
        SELECT DISTINCT
            TO_CHAR(published_date, 'YYYYMMDD')::INTEGER,
            published_date,
            year, month, week,
            day_of_week,
            CASE
                WHEN month IN (12,1,2)  THEN 'Winter'
                WHEN month IN (3,4,5)   THEN 'Spring'
                WHEN month IN (6,7,8)   THEN 'Summer'
                ELSE 'Autumn'
            END,
            day_of_week IN ('Saturday','Sunday'),
            TO_CHAR(published_date, 'Month')
        FROM staging.raw_posts
        WHERE published_date IS NOT NULL
          AND is_deleted = FALSE
        ON CONFLICT (date_id) DO NOTHING
    """),

    # FIX: Insert real cities AND guarantee an "Unknown" fallback row exists.
    # This prevents posts with blank top_city from being silently dropped by
    # the INNER JOIN in the fact INSERT below.
    ("dim_city", """
        -- Ensure the Unknown sentinel exists first
        INSERT INTO warehouse.dim_city (city_name, country)
        VALUES ('Unknown', 'Unknown')
        ON CONFLICT (city_name) DO NOTHING;

        INSERT INTO warehouse.dim_city (city_name, country)
        SELECT DISTINCT top_city, country
        FROM staging.raw_posts
        WHERE top_city IS NOT NULL AND top_city <> ''
          AND is_deleted = FALSE
        ON CONFLICT (city_name) DO NOTHING
    """),

    # ── dim_hashtag (NEW) ─────────────────────────────────────────────────────
    # Populate from staging.raw_post_hashtags — every known hashtag gets a row.
    ("dim_hashtag", """
        INSERT INTO warehouse.dim_hashtag (hashtag)
        SELECT DISTINCT LOWER(TRIM(hashtag))
        FROM staging.raw_post_hashtags
        WHERE hashtag IS NOT NULL AND TRIM(hashtag) <> ''
        ON CONFLICT (hashtag) DO NOTHING
    """),

    # ── Fact 1: post-level metrics (unchanged logic) ──────────────────────────
    ("fact_post_metrics", """
        INSERT INTO warehouse.fact_post_metrics (
            post_id, platform_id, program_id, date_id, city_id,
            published_hour,
            title,
            impressions, reach, video_views, watch_time_seconds,
            avg_view_duration_seconds, clicks,
            likes, comments, shares, saves, engagement_total,
            quality_flags, content_language, loaded_at, updated_at
        )
        SELECT
            p.post_id,
            pl.platform_id,
            pr.program_id,
            TO_CHAR(p.published_date, 'YYYYMMDD')::INTEGER,
            c.city_id,
            p.published_hour,
            p.title,
            p.impressions, p.reach, p.video_views,
            p.watch_time_seconds, p.avg_view_duration_seconds, p.clicks,
            p.likes, p.comments, p.shares, p.saves, p.engagement_total,
            p.quality_flags, p.content_language,
            p.loaded_at, NOW()
        FROM staging.raw_posts p
        JOIN warehouse.dim_platform pl ON pl.platform_name = p.platform
        JOIN warehouse.dim_program  pr ON pr.program_name  = p.program
        JOIN warehouse.dim_city      c ON c.city_name = COALESCE(NULLIF(p.top_city, ''), 'Unknown')
        WHERE p.is_deleted = FALSE
        ON CONFLICT (post_id) DO UPDATE SET
            platform_id               = EXCLUDED.platform_id,
            program_id                = EXCLUDED.program_id,
            date_id                   = EXCLUDED.date_id,
            city_id                   = EXCLUDED.city_id,
            published_hour            = EXCLUDED.published_hour,
            title                     = EXCLUDED.title,
            impressions               = EXCLUDED.impressions,
            reach                     = EXCLUDED.reach,
            video_views               = EXCLUDED.video_views,
            watch_time_seconds        = EXCLUDED.watch_time_seconds,
            avg_view_duration_seconds = EXCLUDED.avg_view_duration_seconds,
            clicks                    = EXCLUDED.clicks,
            likes                     = EXCLUDED.likes,
            comments                  = EXCLUDED.comments,
            shares                    = EXCLUDED.shares,
            saves                     = EXCLUDED.saves,
            engagement_total          = EXCLUDED.engagement_total,
            quality_flags             = EXCLUDED.quality_flags,
            content_language          = EXCLUDED.content_language,
            updated_at                = NOW()
    """),

    # Soft-delete propagation: remove from fact if source marked deleted
    ("fact_post_metrics (delete sync)", """
        DELETE FROM warehouse.fact_post_metrics
        WHERE post_id IN (
            SELECT post_id FROM staging.raw_posts WHERE is_deleted = TRUE
        )
    """),

    # ── Fact 2: hashtag performance (NEW) ────────────────────────────────────
    # Grain: (hashtag × platform × program × published_date)
    # Aggregates all posts that used each hashtag on a given day/platform/program.
    # This is the correct star schema pattern for Power BI:
    #   fact_hashtag_performance → dim_hashtag  (on hashtag_id)
    #   fact_hashtag_performance → dim_platform (on platform_id)
    #   fact_hashtag_performance → dim_program  (on program_id)
    #   fact_hashtag_performance → dim_date     (on date_id)
    ("fact_hashtag_performance", """
        INSERT INTO warehouse.fact_hashtag_performance (
            hashtag_id, platform_id, program_id, date_id,
            hashtag, platform, program, published_date,
            post_count,
            impressions, reach, video_views, clicks,
            likes, comments, shares, saves, engagement_total,
            updated_at
        )
        SELECT
            dh.hashtag_id,
            pl.platform_id,
            pr.program_id,
            TO_CHAR(p.published_date, 'YYYYMMDD')::INTEGER  AS date_id,
            LOWER(TRIM(h.hashtag))                          AS hashtag,
            p.platform,
            p.program,
            p.published_date,
            COUNT(DISTINCT p.post_id)                       AS post_count,
            SUM(p.impressions)                              AS impressions,
            SUM(p.reach)                                    AS reach,
            SUM(p.video_views)                              AS video_views,
            SUM(p.clicks)                                   AS clicks,
            SUM(p.likes)                                    AS likes,
            SUM(p.comments)                                 AS comments,
            SUM(p.shares)                                   AS shares,
            SUM(p.saves)                                    AS saves,
            SUM(p.engagement_total)                         AS engagement_total,
            NOW()
        FROM staging.raw_post_hashtags h
        JOIN staging.raw_posts          p  ON p.post_id       = h.post_id
        JOIN warehouse.dim_hashtag      dh ON dh.hashtag      = LOWER(TRIM(h.hashtag))
        JOIN warehouse.dim_platform     pl ON pl.platform_name = p.platform
        JOIN warehouse.dim_program      pr ON pr.program_name  = p.program
        WHERE p.is_deleted = FALSE
          AND h.hashtag IS NOT NULL
          AND TRIM(h.hashtag) <> ''
        GROUP BY
            dh.hashtag_id, pl.platform_id, pr.program_id,
            TO_CHAR(p.published_date, 'YYYYMMDD')::INTEGER,
            LOWER(TRIM(h.hashtag)), p.platform, p.program, p.published_date
        ON CONFLICT (hashtag, platform, program, published_date) DO UPDATE SET
            hashtag_id       = EXCLUDED.hashtag_id,
            platform_id      = EXCLUDED.platform_id,
            program_id       = EXCLUDED.program_id,
            date_id          = EXCLUDED.date_id,
            post_count       = EXCLUDED.post_count,
            impressions      = EXCLUDED.impressions,
            reach            = EXCLUDED.reach,
            video_views      = EXCLUDED.video_views,
            clicks           = EXCLUDED.clicks,
            likes            = EXCLUDED.likes,
            comments         = EXCLUDED.comments,
            shares           = EXCLUDED.shares,
            saves            = EXCLUDED.saves,
            engagement_total = EXCLUDED.engagement_total,
            updated_at       = NOW()
    """),

    # Soft-delete propagation for hashtag fact
    ("fact_hashtag_performance (delete sync)", """
        DELETE FROM warehouse.fact_hashtag_performance
        WHERE hashtag IN (
            SELECT LOWER(TRIM(h.hashtag))
            FROM staging.raw_post_hashtags h
            JOIN staging.raw_posts p ON p.post_id = h.post_id
            WHERE p.is_deleted = TRUE
        )
        AND (platform, program, published_date) IN (
            SELECT p.platform, p.program, p.published_date
            FROM staging.raw_posts p
            WHERE p.is_deleted = TRUE
        )
    """),
]


# ─────────────────────────────────────────────────────────────────────────────
# Post-load data quality assertions
# ─────────────────────────────────────────────────────────────────────────────
ASSERTIONS = [
    ("No reach > impressions in fact",
     "SELECT COUNT(*) FROM warehouse.fact_post_metrics WHERE reach > impressions"),
    ("No null platform_id in fact",
     "SELECT COUNT(*) FROM warehouse.fact_post_metrics WHERE platform_id IS NULL"),
    ("No null program_id in fact",
     "SELECT COUNT(*) FROM warehouse.fact_post_metrics WHERE program_id IS NULL"),
    ("No null title in fact",
     "SELECT COUNT(*) FROM warehouse.fact_post_metrics WHERE title IS NULL OR title = ''"),
    ("No negative impressions",
     "SELECT COUNT(*) FROM warehouse.fact_post_metrics WHERE impressions < 0"),
    ("Fact count matches active staging",
     """SELECT ABS(
            (SELECT COUNT(*) FROM warehouse.fact_post_metrics)
          - (SELECT COUNT(*) FROM staging.raw_posts WHERE is_deleted = FALSE)
        )"""),
    ("No Unknown city rows (data completeness check — warn only)",
     """SELECT COUNT(*) FROM warehouse.fact_post_metrics f
        JOIN warehouse.dim_city c ON c.city_id = f.city_id
        WHERE c.city_name = 'Unknown'"""),
    # hashtag fact assertions
    ("No null hashtag_id in fact_hashtag_performance",
     "SELECT COUNT(*) FROM warehouse.fact_hashtag_performance WHERE hashtag_id IS NULL"),
    ("No null platform_id in fact_hashtag_performance",
     "SELECT COUNT(*) FROM warehouse.fact_hashtag_performance WHERE platform_id IS NULL"),
    ("No null program_id in fact_hashtag_performance",
     "SELECT COUNT(*) FROM warehouse.fact_hashtag_performance WHERE program_id IS NULL"),
    ("No null date_id in fact_hashtag_performance",
     "SELECT COUNT(*) FROM warehouse.fact_hashtag_performance WHERE date_id IS NULL"),
    ("No orphan hashtag_id in fact_hashtag_performance",
     """SELECT COUNT(*) FROM warehouse.fact_hashtag_performance f
        LEFT JOIN warehouse.dim_hashtag dh ON dh.hashtag_id = f.hashtag_id
        WHERE dh.hashtag_id IS NULL"""),
]


# ─────────────────────────────────────────────────────────────────────────────
# Runner
# ─────────────────────────────────────────────────────────────────────────────
def run() -> None:
    log.info("=== Transform (v4 — proper star schema, fact_hashtag_performance) ===")
    log.info("(Schema is assumed to exist — run scripts/init_db.py once if not.)")
    conn = get_conn()

    try:
        cur = conn.cursor()

        # Execute transform steps
        for name, sql in STEPS:
            log.info(f"  Building warehouse.{name} ...")
            # Some steps have multiple statements separated by semicolons (e.g. dim_city)
            for single_stmt in [s.strip() for s in sql.split(";") if s.strip()]:
                cur.execute(single_stmt)
            # Row count (skip for DELETE steps)
            if not name.endswith("(delete sync)"):
                table = name.split()[0]
                cur.execute(f"SELECT COUNT(*) FROM warehouse.{table}")
                n = cur.fetchone()[0]
                log.info(f"    ✓ {n:,} rows")
            conn.commit()

        # Post-load assertions
        WARN_ONLY = {"No Unknown city rows (data completeness check — warn only)"}
        log.info("Running post-load assertions...")
        all_passed = True
        for label, query in ASSERTIONS:
            cur.execute(query)
            result = cur.fetchone()[0]
            if label in WARN_ONLY:
                log.info(f"  [INFO] {label}: {result} posts mapped to Unknown city")
            else:
                status = "✓ PASS" if result == 0 else f"✗ FAIL ({result})"
                log.info(f"  [{status}] {label}")
                if result != 0:
                    all_passed = False

        cur.close()

    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    if all_passed:
        log.info("=== Transform complete — all assertions passed ===")
    else:
        log.warning("=== Transform complete — some assertions FAILED ===")


if __name__ == "__main__":
    run()
