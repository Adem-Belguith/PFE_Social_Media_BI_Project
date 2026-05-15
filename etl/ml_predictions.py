"""
Express FM — Machine Learning & Predictions
============================================
Trains models on warehouse.fact_post_metrics and writes results back to
the database so Power BI can consume them directly.

Models
------
1. Engagement Rate Predictor      (Ridge Regression)
   → Predicts engagement_rate for each post given its metadata.
   → Table: warehouse.ml_engagement_predictions

2. Impression Forecaster          (RandomForest Regressor)
   → Predicts future impressions per (platform, program, day_of_week, hour).
   → Table: warehouse.ml_impression_forecast

3. Post Performance Classifier    (RandomForest Classifier)
   → Labels each post LOW / MEDIUM / HIGH based on engagement percentile.
   → Table: warehouse.ml_performance_labels

4. Content Anomaly Detector       (IsolationForest)
   → Flags statistical outliers worth reviewing.
   → Table: warehouse.ml_anomaly_flags

5. 30-Day Rolling Trend Forecast  (Linear trend per platform+program)
   → Forecasts impressions for the next 30 days.
   → Table: warehouse.ml_trend_forecast

6. Hashtag Performance Scorer     (Rule-based + statistical scoring)
   → Reads from warehouse.fact_hashtag_performance (proper star schema fact).
   → Scores each hashtag: performance_tier, engagement_lift, trend_direction.
   → Table: warehouse.ml_hashtag_performance
   → Relates to dim_hashtag on hashtag_id (FK-safe for Power BI).

Usage
-----
    python -m etl.ml_predictions          # train + score + write to DB
    python -m etl.ml_predictions --dry-run  # train + score only, no DB writes

Power BI usage
--------------
Connect each warehouse.ml_* table as a new data source.
Relate on post_id or (platform, program, published_date) as appropriate.
ml_hashtag_performance relates to dim_hashtag on hashtag_id.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
import psycopg2
import psycopg2.extras
from sklearn.ensemble import IsolationForest, RandomForestClassifier, RandomForestRegressor
from sklearn.linear_model import Ridge
from sklearn.metrics import mean_absolute_error
from sklearn.model_selection import cross_val_score
from sklearn.preprocessing import LabelEncoder, StandardScaler

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from config.settings import LOG_FORMAT, LOG_LEVEL
from etl.db import get_conn

logging.basicConfig(level=LOG_LEVEL, format=LOG_FORMAT)
log = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# DDL — ML output tables (all in warehouse schema, Power BI-ready)
# ─────────────────────────────────────────────────────────────────────────────
ML_DDL = """
CREATE TABLE IF NOT EXISTS warehouse.ml_engagement_predictions (
    post_id                 TEXT PRIMARY KEY,
    platform                TEXT,
    program                 TEXT,
    published_date          DATE,
    actual_engagement_rate  DOUBLE PRECISION,
    predicted_engagement_rate DOUBLE PRECISION,
    prediction_error        DOUBLE PRECISION,
    abs_error_pct           DOUBLE PRECISION,
    model_version           TEXT,
    scored_at               TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS warehouse.ml_impression_forecast (
    forecast_id             SERIAL PRIMARY KEY,
    platform                TEXT,
    program                 TEXT,
    day_of_week             TEXT,
    published_hour          INTEGER,
    predicted_impressions   BIGINT,
    lower_bound             BIGINT,
    upper_bound             BIGINT,
    model_version           TEXT,
    scored_at               TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS warehouse.ml_performance_labels (
    post_id                 TEXT PRIMARY KEY,
    platform                TEXT,
    program                 TEXT,
    published_date          DATE,
    impressions             BIGINT,
    engagement_total        BIGINT,
    performance_label       TEXT,
    confidence_score        DOUBLE PRECISION,
    model_version           TEXT,
    scored_at               TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS warehouse.ml_anomaly_flags (
    post_id                 TEXT PRIMARY KEY,
    platform                TEXT,
    program                 TEXT,
    published_date          DATE,
    is_anomaly              BOOLEAN,
    anomaly_score           DOUBLE PRECISION,
    anomaly_reason          TEXT,
    model_version           TEXT,
    scored_at               TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS warehouse.ml_trend_forecast (
    forecast_id             SERIAL PRIMARY KEY,
    platform                TEXT,
    program                 TEXT,
    forecast_date           DATE,
    predicted_impressions   DOUBLE PRECISION,
    trend_direction         TEXT,
    model_version           TEXT,
    scored_at               TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS warehouse.ml_hashtag_performance (
    hashtag_id              INTEGER PRIMARY KEY REFERENCES warehouse.dim_hashtag(hashtag_id),
    hashtag                 TEXT    NOT NULL,
    -- aggregate metrics (summed from fact_hashtag_performance)
    total_posts             INTEGER,
    total_impressions       BIGINT,
    total_reach             BIGINT,
    total_engagement        BIGINT,
    avg_engagement_rate     DOUBLE PRECISION,
    total_video_views       BIGINT,
    total_clicks            BIGINT,
    -- ML-derived signals
    performance_tier        TEXT,           -- TOP / MID / NICHE / INACTIVE
    engagement_lift         DOUBLE PRECISION, -- ratio vs. global avg ER
    trend_direction         TEXT,           -- GROWING / STABLE / DECLINING
    -- recency window
    posts_last_30d          INTEGER,
    impressions_last_30d    BIGINT,
    -- convenience denorm for Power BI tooltips
    top_platform            TEXT,
    top_program             TEXT,
    first_seen_date         DATE,
    last_seen_date          DATE,
    model_version           TEXT,
    scored_at               TIMESTAMPTZ DEFAULT NOW()
);
"""

MODEL_VERSION = datetime.now(UTC).strftime("v%Y%m%d")


# ─────────────────────────────────────────────────────────────────────────────
# Data loader — pulls clean data from the warehouse
# ─────────────────────────────────────────────────────────────────────────────
def load_fact_data(conn) -> pd.DataFrame:
    """
    Load fact_post_metrics joined with dimensions into a flat DataFrame.
    Only non-deleted, non-null rows with impressions > 0 are included.
    Uses manual cursor iteration to avoid psycopg2 hanging issues in Airflow.
    """
    sql = """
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
    log.info("Loading fact data from warehouse...")
    cur = conn.cursor()
    try:
        cur.execute(sql)
        # Fetch column names
        colnames = [desc[0] for desc in cur.description]
        # Fetch all rows as list of tuples
        rows = cur.fetchall()
        # Convert to DataFrame
        df = pd.DataFrame(rows, columns=colnames)
        log.info(f"  Loaded {len(df):,} rows × {len(df.columns)} columns")
        return df
    finally:
        cur.close()


# ─────────────────────────────────────────────────────────────────────────────
# Feature engineering — shared across all models
# ─────────────────────────────────────────────────────────────────────────────
DAY_ORDER = {
    "Monday": 0, "Tuesday": 1, "Wednesday": 2, "Thursday": 3,
    "Friday": 4, "Saturday": 5, "Sunday": 6
}

def engineer_features(df: pd.DataFrame) -> pd.DataFrame:
    """Add encoded / normalised columns used as model inputs."""
    df = df.copy()

    # Cyclical hour encoding (avoids midnight discontinuity: 23 ≈ 0)
    df["hour_sin"] = np.sin(2 * np.pi * df["published_hour"] / 24)
    df["hour_cos"] = np.cos(2 * np.pi * df["published_hour"] / 24)

    # Cyclical month encoding
    df["month_sin"] = np.sin(2 * np.pi * df["month"] / 12)
    df["month_cos"] = np.cos(2 * np.pi * df["month"] / 12)

    # Day of week as ordinal
    df["day_num"] = df["day_of_week"].map(DAY_ORDER).fillna(0)

    # Label encode categoricals
    for col in ["platform", "program", "category", "season", "content_language"]:
        le = LabelEncoder()
        df[f"{col}_enc"] = le.fit_transform(df[col].fillna("Unknown").astype(str))

    # Boolean to int
    df["is_weekend_int"] = df["is_weekend"].astype(int)

    return df


# ─────────────────────────────────────────────────────────────────────────────
# Model 1 — Engagement Rate Predictor (Ridge Regression)
# ─────────────────────────────────────────────────────────────────────────────
ENGAGEMENT_FEATURES = [
    "platform_enc", "program_enc", "category_enc",
    "hour_sin", "hour_cos", "month_sin", "month_cos",
    "day_num", "is_weekend_int", "season_enc",
    "impressions",
    "video_views",
    "content_language_enc",
]

def train_engagement_predictor(df: pd.DataFrame) -> tuple[Ridge, StandardScaler, dict]:
    """Train Ridge regression to predict engagement_rate."""
    log.info("Training engagement rate predictor (Ridge Regression)...")
    df_feat = engineer_features(df)

    X = df_feat[ENGAGEMENT_FEATURES].fillna(0).values
    y = df_feat["engagement_rate"].clip(0, 1).values

    scaler = StandardScaler()
    X_scaled = scaler.fit_transform(X)

    model = Ridge(alpha=1.0)
    cv_scores = cross_val_score(model, X_scaled, y, cv=5, scoring="neg_mean_absolute_error")
    log.info(f"  CV MAE: {-cv_scores.mean():.4f} ± {cv_scores.std():.4f}")

    model.fit(X_scaled, y)
    preds = model.predict(X_scaled)

    metrics = {
        "mae": mean_absolute_error(y, preds),
        "cv_mae_mean": -cv_scores.mean(),
        "cv_mae_std": cv_scores.std(),
        "n_train": len(y),
    }
    log.info(f"  Train MAE: {metrics['mae']:.4f} | Samples: {metrics['n_train']:,}")
    return model, scaler, metrics


def score_engagement_predictions(
    df: pd.DataFrame, model: Ridge, scaler: StandardScaler
) -> pd.DataFrame:
    """Return DataFrame ready for warehouse.ml_engagement_predictions."""
    df_feat = engineer_features(df)
    X = df_feat[ENGAGEMENT_FEATURES].fillna(0).values
    X_scaled = scaler.transform(X)
    predicted = model.predict(X_scaled).clip(0, 1)

    out = df[["post_id", "platform", "program", "published_date",
              "engagement_rate"]].copy()
    out["predicted_engagement_rate"] = predicted
    out["prediction_error"] = out["engagement_rate"] - out["predicted_engagement_rate"]
    out["abs_error_pct"] = (
        np.abs(out["prediction_error"]) /
        out["engagement_rate"].replace(0, np.nan) * 100
    ).fillna(0)
    out["model_version"] = MODEL_VERSION
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Model 2 — Impression Forecaster (RandomForest)
# ─────────────────────────────────────────────────────────────────────────────
IMPRESSION_FEATURES = [
    "platform_enc", "program_enc", "category_enc",
    "hour_sin", "hour_cos", "month_sin", "month_cos",
    "day_num", "is_weekend_int", "season_enc",
]

def train_impression_forecaster(df: pd.DataFrame) -> tuple[RandomForestRegressor, dict]:
    """Train RandomForest to predict impressions from metadata alone."""
    log.info("Training impression forecaster (RandomForest)...")
    df_feat = engineer_features(df)

    X = df_feat[IMPRESSION_FEATURES].fillna(0).values
    y = np.log1p(df_feat["impressions"].values)

    model = RandomForestRegressor(
        n_estimators=200, max_depth=10, min_samples_leaf=5,
        n_jobs=-1, random_state=42
    )
    cv_scores = cross_val_score(model, X, y, cv=5, scoring="neg_mean_absolute_error")
    log.info(f"  CV log-MAE: {-cv_scores.mean():.4f} ± {cv_scores.std():.4f}")

    model.fit(X, y)
    metrics = {
        "cv_log_mae_mean": -cv_scores.mean(),
        "cv_log_mae_std": cv_scores.std(),
        "n_train": len(y),
    }
    log.info(f"  Samples: {metrics['n_train']:,}")
    return model, metrics


def score_impression_forecast(
    df: pd.DataFrame, model: RandomForestRegressor
) -> pd.DataFrame:
    """
    Score every unique (platform, program, day_of_week, published_hour)
    combination — useful for 'best time to post' analysis in Power BI.
    """
    df_feat = engineer_features(df)

    grid = (
        df_feat[["platform", "program", "day_of_week", "published_hour",
                 "platform_enc", "program_enc", "category_enc",
                 "day_num", "is_weekend_int", "season_enc"]]
        .drop_duplicates()
        .copy()
    )
    med_month = int(df["month"].median())
    grid["month_sin"] = np.sin(2 * np.pi * med_month / 12)
    grid["month_cos"] = np.cos(2 * np.pi * med_month / 12)
    grid["hour_sin"]  = np.sin(2 * np.pi * grid["published_hour"] / 24)
    grid["hour_cos"]  = np.cos(2 * np.pi * grid["published_hour"] / 24)

    X_grid = grid[IMPRESSION_FEATURES].fillna(0).values

    tree_preds = np.array([
        np.expm1(t.predict(X_grid)) for t in model.estimators_
    ])
    grid["predicted_impressions"] = np.expm1(model.predict(X_grid)).astype(int)
    grid["lower_bound"] = np.percentile(tree_preds, 10, axis=0).astype(int).clip(0)
    grid["upper_bound"] = np.percentile(tree_preds, 90, axis=0).astype(int)
    grid["model_version"] = MODEL_VERSION

    return grid[["platform", "program", "day_of_week", "published_hour",
                 "predicted_impressions", "lower_bound", "upper_bound",
                 "model_version"]]


# ─────────────────────────────────────────────────────────────────────────────
# Model 3 — Performance Classifier (RandomForest)
# LOW = bottom 33rd percentile of engagement_rate
# MEDIUM = 33rd–66th percentile
# HIGH = top 33rd percentile
# ─────────────────────────────────────────────────────────────────────────────
CLASSIFIER_FEATURES = IMPRESSION_FEATURES + ["video_views", "content_language_enc"]

def _label_performance(df: pd.DataFrame) -> np.ndarray:
    p33 = df["engagement_rate"].quantile(0.33)
    p66 = df["engagement_rate"].quantile(0.66)
    return pd.cut(
        df["engagement_rate"],
        bins=[-np.inf, p33, p66, np.inf],
        labels=["LOW", "MEDIUM", "HIGH"]
    ).astype(str).values


def train_performance_classifier(df: pd.DataFrame) -> tuple[RandomForestClassifier, dict]:
    log.info("Training performance classifier (RandomForest)...")
    df_feat = engineer_features(df)

    X = df_feat[CLASSIFIER_FEATURES].fillna(0).values
    y = _label_performance(df_feat)

    model = RandomForestClassifier(
        n_estimators=200, max_depth=8, min_samples_leaf=5,
        class_weight="balanced", n_jobs=-1, random_state=42
    )
    cv_scores = cross_val_score(model, X, y, cv=5, scoring="f1_macro")
    log.info(f"  CV F1-macro: {cv_scores.mean():.4f} ± {cv_scores.std():.4f}")

    model.fit(X, y)
    metrics = {
        "cv_f1_mean": cv_scores.mean(),
        "cv_f1_std": cv_scores.std(),
        "n_train": len(y),
        "class_distribution": {
            label: int((y == label).sum()) for label in ["LOW", "MEDIUM", "HIGH"]
        }
    }
    log.info(f"  Class dist: {metrics['class_distribution']}")
    return model, metrics


def score_performance_labels(
    df: pd.DataFrame, model: RandomForestClassifier
) -> pd.DataFrame:
    df_feat = engineer_features(df)
    X = df_feat[CLASSIFIER_FEATURES].fillna(0).values

    predicted_labels = model.predict(X)
    proba = model.predict_proba(X)
    confidence = proba.max(axis=1)

    out = df[["post_id", "platform", "program", "published_date",
              "impressions", "engagement_total"]].copy()
    out["performance_label"] = predicted_labels
    out["confidence_score"] = confidence
    out["model_version"] = MODEL_VERSION
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Model 4 — Anomaly Detector (IsolationForest)
# ─────────────────────────────────────────────────────────────────────────────
ANOMALY_FEATURES = [
    "impressions", "reach", "engagement_total", "video_views",
    "watch_time_seconds", "clicks", "likes", "shares",
    "engagement_rate", "ctr",
]

def train_anomaly_detector(df: pd.DataFrame) -> tuple[IsolationForest, StandardScaler]:
    log.info("Training anomaly detector (IsolationForest)...")
    X = df[ANOMALY_FEATURES].fillna(0).values
    scaler = StandardScaler()
    X_scaled = scaler.fit_transform(X)

    model = IsolationForest(
        n_estimators=200, contamination=0.05,
        n_jobs=-1, random_state=42
    )
    model.fit(X_scaled)
    log.info(f"  Fitted on {len(X):,} samples")
    return model, scaler


def score_anomalies(
    df: pd.DataFrame, model: IsolationForest, scaler: StandardScaler
) -> pd.DataFrame:
    X = df[ANOMALY_FEATURES].fillna(0).values
    X_scaled = scaler.transform(X)

    raw_scores = model.decision_function(X_scaled)
    is_anomaly = model.predict(X_scaled) == -1

    def _reason(row: pd.Series) -> str:
        reasons = []
        if row["impressions"] > df["impressions"].quantile(0.97):
            reasons.append("spike:impressions")
        if row["engagement_rate"] > df["engagement_rate"].quantile(0.97):
            reasons.append("spike:engagement_rate")
        if row["engagement_total"] == 0 and row["impressions"] > 1000:
            reasons.append("zero_engagement_high_impressions")
        if row["video_views"] > row["impressions"] * 1.2:
            reasons.append("views_exceeds_impressions")
        return "; ".join(reasons) if reasons else "statistical_outlier"

    out = df[["post_id", "platform", "program", "published_date"]].copy()
    out["is_anomaly"] = is_anomaly
    out["anomaly_score"] = raw_scores
    out["anomaly_reason"] = df.apply(_reason, axis=1)
    out.loc[~is_anomaly, "anomaly_reason"] = ""
    out["model_version"] = MODEL_VERSION
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Model 5 — 30-Day Rolling Trend Forecast (Linear trend per platform+program)
# ─────────────────────────────────────────────────────────────────────────────
def compute_trend_forecast(df: pd.DataFrame, days_ahead: int = 30) -> pd.DataFrame:
    """
    For each (platform, program) pair: fit a linear trend on weekly
    aggregated impressions, then extrapolate forward.
    Outputs one row per (platform, program, forecast_date).
    """
    log.info(f"Computing {days_ahead}-day trend forecasts...")
    df = df.copy()
    df["published_date"] = pd.to_datetime(df["published_date"])

    rows = []
    today = df["published_date"].max()
    forecast_dates = [today + timedelta(days=i+1) for i in range(days_ahead)]

    for (platform, program), grp in df.groupby(["platform", "program"]):
        weekly = (
            grp.set_index("published_date")["impressions"]
            .resample("W").sum()
            .reset_index()
        )
        if len(weekly) < 3:
            continue

        weekly["t"] = np.arange(len(weekly))
        X = weekly["t"].values.reshape(-1, 1)
        y = weekly["impressions"].values.astype(float)

        scaler = StandardScaler()
        X_sc = scaler.fit_transform(X)
        ridge = Ridge(alpha=1.0)
        ridge.fit(X_sc, y)

        last_t = weekly["t"].max()
        slope = ridge.coef_[0]
        if slope > 0.05 * y.mean():
            direction = "GROWING"
        elif slope < -0.05 * y.mean():
            direction = "DECLINING"
        else:
            direction = "STABLE"

        for i, fdate in enumerate(forecast_dates):
            t_new = np.array([[last_t + (i + 1) / 7]])
            t_sc  = scaler.transform(t_new)
            pred  = float(ridge.predict(t_sc)[0]) / 7
            pred  = max(pred, 0)
            rows.append({
                "platform": platform,
                "program": program,
                "forecast_date": fdate.date(),
                "predicted_impressions": pred,
                "trend_direction": direction,
                "model_version": MODEL_VERSION,
            })

    out = pd.DataFrame(rows)
    log.info(f"  Generated {len(out):,} forecast rows")
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Model 6 — Hashtag Performance Scorer
# Reads from warehouse.fact_hashtag_performance (proper star schema fact).
# No sklearn — rule-based + statistical scoring on aggregated data.
# Output table: warehouse.ml_hashtag_performance
#   → FK to dim_hashtag on hashtag_id  (Power BI relationship: 1-to-1)
# ─────────────────────────────────────────────────────────────────────────────
HASHTAG_FACT_SQL = """
    SELECT
        dh.hashtag_id,
        fh.hashtag,
        -- totals across all time
        SUM(fh.post_count)                              AS total_posts,
        SUM(fh.impressions)                             AS total_impressions,
        SUM(fh.reach)                                   AS total_reach,
        SUM(fh.video_views)                             AS total_video_views,
        SUM(fh.clicks)                                  AS total_clicks,
        SUM(fh.engagement_total)                        AS total_engagement,
        CASE WHEN SUM(fh.reach) > 0
             THEN SUM(fh.engagement_total)::DOUBLE PRECISION / SUM(fh.reach)
             ELSE 0 END                                 AS avg_engagement_rate,
        -- recency window (last 30 days)
        SUM(CASE WHEN fh.published_date >= CURRENT_DATE - INTERVAL '30 days'
                 THEN fh.post_count   ELSE 0 END)       AS posts_last_30d,
        SUM(CASE WHEN fh.published_date >= CURRENT_DATE - INTERVAL '30 days'
                 THEN fh.impressions  ELSE 0 END)       AS impressions_last_30d,
        -- date range
        MIN(fh.published_date)                          AS first_seen_date,
        MAX(fh.published_date)                          AS last_seen_date,
        -- top platform and program by impressions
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


def compute_hashtag_performance(conn) -> pd.DataFrame:
    """
    Model 6: Hashtag Performance Scorer.

    Pulls pre-aggregated data from warehouse.fact_hashtag_performance
    (which is the correct star schema fact table — replaces the old bridge).

    Computes three ML-derived signals per hashtag:
      - performance_tier  : TOP (top 20%) / MID (20–60%) / NICHE (bottom 40%) / INACTIVE
      - engagement_lift   : ratio of this hashtag's ER vs. global average ER
      - trend_direction   : GROWING / STABLE / DECLINING based on recent vs. historical daily avg

    Uses manual cursor iteration to avoid psycopg2 hanging issues in Airflow.
    """
    log.info("Model 6: Scoring hashtag performance (from fact_hashtag_performance)...")

    try:
        cur = conn.cursor()
        cur.execute(HASHTAG_FACT_SQL)
        colnames = [desc[0] for desc in cur.description]
        rows = cur.fetchall()
        cur.close()
        df = pd.DataFrame(rows, columns=colnames)
    except Exception as e:
        log.warning(f"  Could not load fact_hashtag_performance: {e}. Skipping Model 6.")
        return pd.DataFrame()

    if df.empty:
        log.warning("  No hashtag data found — skipping Model 6.")
        return df

    log.info(f"  Loaded {len(df):,} unique hashtags from fact_hashtag_performance")

    # ── Convert Decimal to float for computation ──────────────────────────────
    # PostgreSQL returns BIGINT as Decimal; convert for quantile calculations
    numeric_cols = [
        "total_posts", "total_impressions", "total_reach", "total_engagement",
        "avg_engagement_rate", "total_video_views", "total_clicks",
        "posts_last_30d", "impressions_last_30d"
    ]
    for col in numeric_cols:
        if col in df.columns:
            df[col] = df[col].astype(float)

    # ── Engagement lift vs. global average ───────────────────────────────────
    global_avg_er = df["avg_engagement_rate"].replace(0, float("nan")).mean()
    if global_avg_er and global_avg_er > 0:
        df["engagement_lift"] = df["avg_engagement_rate"] / global_avg_er
    else:
        df["engagement_lift"] = 1.0

    # ── Performance tier — impressions percentile ─────────────────────────────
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

    # ── Trend direction — recent vs. historical daily average ─────────────────
    df["days_active"] = (
        pd.to_datetime(df["last_seen_date"]) - pd.to_datetime(df["first_seen_date"])
    ).dt.days.clip(lower=1)

    df["historical_daily_avg"] = df["total_impressions"] / df["days_active"]
    df["recent_daily_avg"]     = df["impressions_last_30d"] / 30.0

    def _trend(row: pd.Series) -> str:
        hist = row["historical_daily_avg"]
        rec  = row["recent_daily_avg"]
        if hist == 0:
            return "STABLE"
        ratio = rec / hist
        if ratio > 1.2:
            return "GROWING"
        if ratio < 0.8:
            return "DECLINING"
        return "STABLE"

    df["trend_direction"] = df.apply(_trend, axis=1)

    # ── Build output DataFrame ────────────────────────────────────────────────
    out = df[[
        "hashtag_id",
        "hashtag",
        "total_posts",
        "total_impressions",
        "total_reach",
        "total_engagement",
        "avg_engagement_rate",
        "total_video_views",
        "total_clicks",
        "performance_tier",
        "engagement_lift",
        "trend_direction",
        "posts_last_30d",
        "impressions_last_30d",
        "top_platform",
        "top_program",
        "first_seen_date",
        "last_seen_date",
    ]].copy()

    out["model_version"] = MODEL_VERSION

    # ── Log summary ───────────────────────────────────────────────────────
    tier_counts   = out["performance_tier"].value_counts().to_dict()
    trend_counts  = out["trend_direction"].value_counts().to_dict()
    log.info(f"  Tiers    : {tier_counts}")
    log.info(f"  Trends   : {trend_counts}")
    log.info(f"  Avg lift : {out['engagement_lift'].mean():.3f}")

    return out


# ─────────────────────────────────────────────────────────────────────────────
# Database writers
# ─────────────────────────────────────────────────────────────────────────────
def _truncate_and_insert(conn, table: str, df: pd.DataFrame) -> None:
    """TRUNCATE then bulk-insert a DataFrame into a warehouse ML table."""
    cur = conn.cursor()
    cur.execute(f"TRUNCATE TABLE {table} CASCADE")
    cols = list(df.columns)
    col_list = ", ".join(cols)
    rows = [tuple(row) for row in df.itertuples(index=False, name=None)]
    psycopg2.extras.execute_values(
        cur,
        f"INSERT INTO {table} ({col_list}) VALUES %s",
        rows,
        page_size=500,
    )
    cur.close()
    log.info(f"  ✓ {table}: {len(rows):,} rows written")


def create_ml_schema(conn) -> None:
    """Create all ML output tables if they don't exist."""
    cur = conn.cursor()
    for stmt in [s.strip() for s in ML_DDL.split(";") if s.strip()]:
        cur.execute(stmt)
    conn.commit()
    cur.close()
    log.info("ML schema ready.")


# ─────────────────────────────────────────────────────────────────────────────
# Main pipeline
# ─────────────────────────────────────────────────────────────────────────────
def run(dry_run: bool = False) -> None:
    log.info("=== Express FM — ML Predictions Pipeline ===")
    log.info(f"  Model version : {MODEL_VERSION}")
    log.info(f"  Dry run       : {dry_run}")

    conn = get_conn()
    try:
        # ── 0. Schema setup ───────────────────────────────────────────────────
        if not dry_run:
            create_ml_schema(conn)

        # ── 1. Load data ──────────────────────────────────────────────────────
        df = load_fact_data(conn)
        if len(df) < 50:
            log.warning(
                f"Only {len(df)} rows available — models may be unreliable. "
                "Load more data before running predictions."
            )

        # ── 2. Feature engineering ────────────────────────────────────────────
        df = engineer_features(df)

        # ── 3. Train & score all models ───────────────────────────────────────

        # Model 1: Engagement Rate Predictor
        eng_model, eng_scaler, eng_metrics = train_engagement_predictor(df)
        eng_preds = score_engagement_predictions(df, eng_model, eng_scaler)
        log.info(f"  Engagement predictions: {len(eng_preds):,} rows")

        # Model 2: Impression Forecaster
        imp_model, imp_metrics = train_impression_forecaster(df)
        imp_forecast = score_impression_forecast(df, imp_model)
        log.info(f"  Impression forecast grid: {len(imp_forecast):,} rows")

        # Model 3: Performance Classifier
        clf_model, clf_metrics = train_performance_classifier(df)
        perf_labels = score_performance_labels(df, clf_model)
        log.info(f"  Performance labels: {len(perf_labels):,} rows")

        # Model 4: Anomaly Detector
        ano_model, ano_scaler = train_anomaly_detector(df)
        anomalies = score_anomalies(df, ano_model, ano_scaler)
        n_anomalies = anomalies["is_anomaly"].sum()
        log.info(f"  Anomalies flagged: {n_anomalies:,} / {len(anomalies):,}")

        # Model 5: Trend Forecast
        trend_fc = compute_trend_forecast(df, days_ahead=30)
        log.info(f"  Trend forecast: {len(trend_fc):,} rows")

        # Model 6: Hashtag Performance Scorer
        # NOTE: reads from warehouse.fact_hashtag_performance — run transform.py first
        hashtag_perf = compute_hashtag_performance(conn)
        if not hashtag_perf.empty:
            log.info(f"  Hashtag performance: {len(hashtag_perf):,} hashtags scored")

        # ── 4. Write to DB ────────────────────────────────────────────────────
        if dry_run:
            log.info("Dry run — skipping database writes.")
            log.info("Sample engagement predictions:")
            log.info(eng_preds.head(5).to_string(index=False))
            log.info("Sample performance labels:")
            log.info(perf_labels["performance_label"].value_counts().to_string())
            log.info("Sample anomalies:")
            log.info(anomalies[anomalies["is_anomaly"]].head(5).to_string(index=False))
            if not hashtag_perf.empty:
                log.info("Sample hashtag performance:")
                log.info(hashtag_perf[["hashtag", "performance_tier",
                                       "engagement_lift", "trend_direction"]]
                         .head(10).to_string(index=False))
        else:
            _truncate_and_insert(
                conn,
                "warehouse.ml_engagement_predictions",
                eng_preds.rename(columns={"engagement_rate": "actual_engagement_rate"})
            )
            conn.commit()

            _truncate_and_insert(conn, "warehouse.ml_impression_forecast", imp_forecast)
            conn.commit()

            _truncate_and_insert(conn, "warehouse.ml_performance_labels", perf_labels)
            conn.commit()

            _truncate_and_insert(conn, "warehouse.ml_anomaly_flags", anomalies)
            conn.commit()

            _truncate_and_insert(conn, "warehouse.ml_trend_forecast", trend_fc)
            conn.commit()

            if not hashtag_perf.empty:
                _truncate_and_insert(
                    conn, "warehouse.ml_hashtag_performance", hashtag_perf
                )
                conn.commit()

        log.info("=== ML Predictions Pipeline complete ===")
        log.info("Model metrics summary:")
        log.info(f"  Engagement predictor   — CV MAE:      {eng_metrics['cv_mae_mean']:.4f}")
        log.info(f"  Performance classifier — CV F1-macro: {clf_metrics['cv_f1_mean']:.4f}")
        log.info(f"  Impression forecaster  — CV log-MAE:  {imp_metrics['cv_log_mae_mean']:.4f}")
        if not hashtag_perf.empty:
            log.info(f"  Hashtag scorer         — {len(hashtag_perf):,} hashtags | "
                     f"TOP: {(hashtag_perf['performance_tier']=='TOP').sum()} | "
                     f"GROWING: {(hashtag_perf['trend_direction']=='GROWING').sum()}")

    except Exception as e:
        conn.rollback()
        log.error(f"ML pipeline failed: {e}")
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Express FM ML Predictions Pipeline")
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Train and score models but do not write results to the database"
    )
    args = parser.parse_args()
    run(dry_run=args.dry_run)


def main() -> None:
    """Entry point for Airflow DAG."""
    run(dry_run=False)
