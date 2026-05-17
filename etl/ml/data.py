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
#
# LEFT JOIN on staging.post_nlp_features (step 8) — NULL columns when NLP
# inference hasn't been run yet. FeaturePipeline handles NaN via fillna(0)
# so the engagement model degrades gracefully if NLP is unavailable.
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
             ELSE 0 END         AS ctr,
        -- NLP features (NULLs when post hasn't been NLP-scored yet)
        n.text_length,
        n.n_hashtags_in_text,
        n.n_emojis,
        n.n_uppercase_runs,
        n.has_question,
        n.has_exclamation,
        n.has_url,
        n.sentiment_label,
        n.sentiment_score,
        n.sentiment_confidence,
        n.embedding             AS nlp_embedding_json
    FROM warehouse.fact_post_metrics f
    JOIN warehouse.dim_platform pl ON pl.platform_id = f.platform_id
    JOIN warehouse.dim_program  pr ON pr.program_id  = f.program_id
    JOIN warehouse.dim_date      d ON d.date_id      = f.date_id
    LEFT JOIN staging.post_nlp_features n ON n.post_id = f.post_id
    WHERE f.impressions > 0
    {real_only_clause}
    ORDER BY d.full_date ASC
"""

# Filter clause appended to FACT_LOADER_SQL when real_only=True. Synthetic
# posts (from scripts/generate_synthetic_posts.py) have id LIKE 'syn-%';
# real posts don't. See `load_fact_data(real_only=...)` for usage.
_REAL_ONLY_WHERE = "AND f.post_id NOT LIKE 'syn-%'"


def load_fact_data(conn, *, real_only: bool = False) -> pd.DataFrame:
    """Pull the master training table from the warehouse star schema.

    Parameters
    ----------
    real_only
        When True, exclude synthetic posts (id LIKE 'syn-%'). Use this
        for regression targets (engagement, impressions) where the
        synthetic-data label noise directly inflates MAE — see the
        2026-05-17 observation that engagement MAE went from 0.0216
        (real-only) to 0.0252 (real+synthetic) despite the larger
        training set. Synthetic posts retain causal feature-->outcome
        independence (we sample ER from a marginal distribution, not
        from a function of the post's features), which a regressor
        learns as irreducible noise. For classification targets and
        cohort lookups the noise averages out across class boundaries,
        so leave real_only=False there.

    Default False to preserve back-compat for callers that want the
    full 49k dataset (cohort lookup, classification, drift detection).
    """
    log.info(
        f"[load] pulling fact_post_metrics + dimensions "
        f"(real_only={real_only})..."
    )
    sql = FACT_LOADER_SQL.format(
        real_only_clause=_REAL_ONLY_WHERE if real_only else ""
    )
    cur = conn.cursor()
    try:
        cur.execute(sql)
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

    float_cols = ["avg_view_duration_seconds", "engagement_rate", "ctr",
                  "sentiment_score", "sentiment_confidence"]
    for col in float_cols:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0).astype(float)

    # NLP int / bool columns that should not crash if NULL (post never scored).
    for col in ["text_length", "n_hashtags_in_text", "n_emojis", "n_uppercase_runs"]:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0).astype("int64")
    for col in ["has_question", "has_exclamation", "has_url"]:
        if col in df.columns:
            df[col] = df[col].fillna(False).astype(bool)

    log.info(f"[load] {len(df):,} rows × {len(df.columns)} columns")
    n_with_nlp = df.get("nlp_embedding_json", pd.Series(dtype=object)).notna().sum() if "nlp_embedding_json" in df.columns else 0
    if "nlp_embedding_json" in df.columns:
        log.info(f"[load] {n_with_nlp:,}/{len(df):,} rows have NLP features")
    return df
