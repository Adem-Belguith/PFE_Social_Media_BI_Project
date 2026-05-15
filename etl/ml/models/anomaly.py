"""
Anomaly Detector — IsolationForest baseline.

This is the **statistical** baseline kept faithful to the original code so the
refactor is a pure structural change. The substantive upgrade — residual-based
detection where we predict expected engagement from context and flag posts
where the actual deviates significantly — lands in a subsequent commit and
produces business-meaningful categories (VIRAL / UNDERPERFORMED / DATA_QUALITY)
instead of opaque IsolationForest scores.
"""

from __future__ import annotations

import logging

import numpy as np
import pandas as pd
from sklearn.ensemble import IsolationForest
from sklearn.preprocessing import StandardScaler

log = logging.getLogger(__name__)


ANOMALY_FEATURES = [
    "impressions", "reach", "engagement_total", "video_views",
    "watch_time_seconds", "clicks", "likes", "shares",
    "engagement_rate", "ctr",
]


def train(
    train_df: pd.DataFrame,
    contamination: float = 0.05,
    n_estimators: int = 200,
) -> tuple[IsolationForest, StandardScaler, dict]:
    """Fit IsolationForest on training rows only.

    Holdout posts are scored using the *fitted* detector, so an apparently
    anomalous holdout post is anomalous relative to the historical
    distribution — which is exactly what we want operationally.
    """
    log.info(
        f"[anomaly] training IsolationForest(n={n_estimators}, "
        f"contamination={contamination}) on {len(train_df):,} rows"
    )
    X = train_df[ANOMALY_FEATURES].fillna(0).astype(float).values
    scaler = StandardScaler()
    X_scaled = scaler.fit_transform(X)

    model = IsolationForest(
        n_estimators=n_estimators,
        contamination=contamination,
        n_jobs=-1,
        random_state=42,
    )
    model.fit(X_scaled)

    train_anom = (model.predict(X_scaled) == -1).sum()
    train_metrics = {
        "train_n": len(X),
        "train_anomaly_rate": float(train_anom / max(len(X), 1)),
    }
    log.info(f"[anomaly] train anomaly rate = {train_metrics['train_anomaly_rate']:.3f}")
    return model, scaler, train_metrics


def score_full(
    full_df: pd.DataFrame,
    model: IsolationForest,
    scaler: StandardScaler,
    model_version: str,
) -> pd.DataFrame:
    X = full_df[ANOMALY_FEATURES].fillna(0).astype(float).values
    X_scaled = scaler.transform(X)
    raw_scores = model.decision_function(X_scaled)
    is_anomaly = model.predict(X_scaled) == -1

    # Heuristic human-readable reasons — kept faithful to original.
    p97_imp = full_df["impressions"].quantile(0.97)
    p97_er = full_df["engagement_rate"].quantile(0.97)

    def _reason(row: pd.Series) -> str:
        reasons = []
        if row["impressions"] > p97_imp:
            reasons.append("spike:impressions")
        if row["engagement_rate"] > p97_er:
            reasons.append("spike:engagement_rate")
        if row["engagement_total"] == 0 and row["impressions"] > 1000:
            reasons.append("zero_engagement_high_impressions")
        if row["video_views"] > row["impressions"] * 1.2:
            reasons.append("views_exceeds_impressions")
        return "; ".join(reasons) if reasons else "statistical_outlier"

    reasons = full_df.apply(_reason, axis=1)

    out = full_df[["post_id", "platform", "program", "published_date"]].copy()
    out["is_anomaly"] = is_anomaly
    out["anomaly_score"] = raw_scores
    out["anomaly_reason"] = np.where(is_anomaly, reasons, "")
    out["model_version"] = model_version
    return out
