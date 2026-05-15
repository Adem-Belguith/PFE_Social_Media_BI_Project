"""
Hashtag Performance Scorer — rule-based aggregation over warehouse.fact_hashtag_performance.

This is explicitly NOT machine learning — it is percentile-tier assignment +
recent-vs-historical trend comparison computed from already-aggregated facts.
Kept in the ml package because it produces a `warehouse.ml_*` table consumed
by Power BI in the same way as the model outputs, and because Phase 3a step 7
adds graph-theoretic features (PageRank / Louvain communities) computed from
the hashtag co-occurrence network — those ARE non-trivial features and will
be joined onto this aggregate before it lands in the warehouse.
"""

from __future__ import annotations

import logging

import pandas as pd

from etl.ml.graph_features import compute_for_db

log = logging.getLogger(__name__)


HASHTAG_FACT_SQL = """
    SELECT
        dh.hashtag_id,
        fh.hashtag,
        SUM(fh.post_count)                              AS total_posts,
        SUM(fh.impressions)                             AS total_impressions,
        SUM(fh.reach)                                   AS total_reach,
        SUM(fh.video_views)                             AS total_video_views,
        SUM(fh.clicks)                                  AS total_clicks,
        SUM(fh.engagement_total)                        AS total_engagement,
        CASE WHEN SUM(fh.reach) > 0
             THEN SUM(fh.engagement_total)::DOUBLE PRECISION / SUM(fh.reach)
             ELSE 0 END                                 AS avg_engagement_rate,
        SUM(CASE WHEN fh.published_date >= CURRENT_DATE - INTERVAL '30 days'
                 THEN fh.post_count   ELSE 0 END)       AS posts_last_30d,
        SUM(CASE WHEN fh.published_date >= CURRENT_DATE - INTERVAL '30 days'
                 THEN fh.impressions  ELSE 0 END)       AS impressions_last_30d,
        MIN(fh.published_date)                          AS first_seen_date,
        MAX(fh.published_date)                          AS last_seen_date,
        (SELECT fh2.platform
         FROM warehouse.fact_hashtag_performance fh2
         WHERE fh2.hashtag = fh.hashtag
         GROUP BY fh2.platform
         ORDER BY SUM(fh2.impressions) DESC
         LIMIT 1)                                       AS top_platform,
        (SELECT fh2.program
         FROM warehouse.fact_hashtag_performance fh2
         WHERE fh2.hashtag = fh.hashtag
         GROUP BY fh2.program
         ORDER BY SUM(fh2.impressions) DESC
         LIMIT 1)                                       AS top_program
    FROM warehouse.fact_hashtag_performance fh
    JOIN warehouse.dim_hashtag dh ON dh.hashtag = fh.hashtag
    GROUP BY dh.hashtag_id, fh.hashtag
    HAVING SUM(fh.post_count) >= 1
    ORDER BY total_impressions DESC
"""


def score(conn, model_version: str) -> pd.DataFrame:
    """Pull aggregates → assign tiers + trends → return DataFrame.

    Output matches warehouse.ml_hashtag_performance schema exactly so the
    writer doesn't need to know about hashtag-specific columns.
    """
    cur = conn.cursor()
    try:
        cur.execute(HASHTAG_FACT_SQL)
        cols = [d[0] for d in cur.description]
        rows = cur.fetchall()
    finally:
        cur.close()

    df = pd.DataFrame(rows, columns=cols)
    if df.empty:
        log.warning("[hashtag] fact_hashtag_performance is empty — skipping")
        return df

    log.info(f"[hashtag] scoring {len(df):,} unique hashtags")

    # Numeric coercion — PG returns BIGINTs / NUMERICs as Decimal.
    numeric_cols = [
        "total_posts", "total_impressions", "total_reach", "total_engagement",
        "avg_engagement_rate", "total_video_views", "total_clicks",
        "posts_last_30d", "impressions_last_30d",
    ]
    for col in numeric_cols:
        df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0).astype(float)

    # Engagement lift vs global average ER.
    nonzero_er = df["avg_engagement_rate"].replace(0, float("nan"))
    global_avg = nonzero_er.mean()
    df["engagement_lift"] = (
        df["avg_engagement_rate"] / global_avg if global_avg and global_avg > 0 else 1.0
    )

    # Tier by impressions percentile, inactive if no recent posts.
    p80 = df["total_impressions"].quantile(0.80)
    p40 = df["total_impressions"].quantile(0.40)

    def _tier(row: pd.Series) -> str:
        if row["posts_last_30d"] == 0:
            return "INACTIVE"
        if row["total_impressions"] >= p80:
            return "TOP"
        if row["total_impressions"] >= p40:
            return "MID"
        return "NICHE"

    df["performance_tier"] = df.apply(_tier, axis=1)

    # Trend — recent daily vs historical daily.
    df["days_active"] = (
        pd.to_datetime(df["last_seen_date"]) - pd.to_datetime(df["first_seen_date"])
    ).dt.days.clip(lower=1)
    df["historical_daily_avg"] = df["total_impressions"] / df["days_active"]
    df["recent_daily_avg"] = df["impressions_last_30d"] / 30.0

    def _trend(row: pd.Series) -> str:
        hist = row["historical_daily_avg"]
        rec = row["recent_daily_avg"]
        if hist == 0:
            return "STABLE"
        ratio = rec / hist
        if ratio > 1.2:
            return "GROWING"
        if ratio < 0.8:
            return "DECLINING"
        return "STABLE"

    df["trend_direction"] = df.apply(_trend, axis=1)
    df["model_version"] = model_version

    # ── Graph features (step 7): merge PageRank / betweenness / community ──
    # Built from the hashtag co-occurrence network. See etl/ml/graph_features.py.
    graph_df = compute_for_db(conn)
    if not graph_df.empty:
        df = df.merge(graph_df, on="hashtag", how="left")
    else:
        df["pagerank"] = float("nan")
        df["betweenness_centrality"] = float("nan")
        df["community_id"] = pd.NA
        df["community_size"] = pd.NA
        df["community_label"] = ""

    # Power BI consumes these columns in this exact order.
    return df[[
        "hashtag_id", "hashtag",
        "total_posts", "total_impressions", "total_reach", "total_engagement",
        "avg_engagement_rate", "total_video_views", "total_clicks",
        "performance_tier", "engagement_lift", "trend_direction",
        "posts_last_30d", "impressions_last_30d",
        "top_platform", "top_program",
        "first_seen_date", "last_seen_date",
        "pagerank", "betweenness_centrality",
        "community_id", "community_size", "community_label",
        "model_version",
    ]]
