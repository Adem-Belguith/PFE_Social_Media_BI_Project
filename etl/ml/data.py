"""
Load the master training table from the warehouse star schema.

Pulls fact_post_metrics joined to all four dimensions, filters out zero-
impression rows (which would dominate MAPE), and returns a single flat
DataFrame for downstream feature engineering.

Manual cursor iteration is used instead of pandas.read_sql to avoid a
known psycopg2 hang under Airflow's PythonOperator (the connection pool's
async behaviour interacts badly with `read_sql`'s autocommit choices).
"""

from __future__ import annotations

import logging

import pandas as pd

log = logging.getLogger(__name__)


# Order by date ASC — downstream time_based_split assumes chronological order.
FACT_LOADER_SQL = """
    SELECT
        f.post_id,
        pl.platform_name        AS platform,
        pr.program_name         AS program,
        pr.category,
        d.full_date             AS published_date,
        d.year,
        d.month,
        d.week,
        d.day_of_week,
        d.is_weekend,
        d.season,
        f.published_hour,
        f.impressions,
        f.reach,
        f.video_views,
        f.watch_time_seconds,
        f.avg_view_duration_seconds,
        f.clicks,
        f.likes,
        f.comments,
        f.shares,
        f.saves,
        f.engagement_total,
        f.content_language,
        CASE WHEN f.reach > 0
             THEN f.engagement_total::DOUBLE PRECISION / f.reach
             ELSE 0 END         AS engagement_rate,
        CASE WHEN f.impressions > 0
             THEN f.clicks::DOUBLE PRECISION / f.impressions
             ELSE 0 END         AS ctr
    FROM warehouse.fact_post_metrics f
    JOIN warehouse.dim_platform pl ON pl.platform_id = f.platform_id
    JOIN warehouse.dim_program  pr ON pr.program_id  = f.program_id
    JOIN warehouse.dim_date      d ON d.date_id      = f.date_id
    WHERE f.impressions > 0
    ORDER BY d.full_date ASC
"""


def load_fact_data(conn) -> pd.DataFrame:
    log.info("[load] pulling fact_post_metrics + dimensions...")
    cur = conn.cursor()
    try:
        cur.execute(FACT_LOADER_SQL)
        colnames = [desc[0] for desc in cur.description]
        rows = cur.fetchall()
        df = pd.DataFrame(rows, columns=colnames)
    finally:
        cur.close()

    # PostgreSQL BIGINTs come back as Decimal — convert to int/float for ML libs
    int_cols = [
        "impressions", "reach", "video_views", "watch_time_seconds",
        "clicks", "likes", "comments", "shares", "saves", "engagement_total",
    ]
    for col in int_cols:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0).astype("int64")

    float_cols = ["avg_view_duration_seconds", "engagement_rate", "ctr"]
    for col in float_cols:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0).astype(float)

    log.info(f"[load] {len(df):,} rows × {len(df.columns)} columns")
    return df
