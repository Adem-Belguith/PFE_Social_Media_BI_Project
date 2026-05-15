"""
Anomaly Detector — Residual-based, business-meaningful categorisation.

Phase 3a step 5 upgrade.

Why residual-based, not IsolationForest
---------------------------------------
The previous design ran IsolationForest on raw metrics (impressions, reach,
engagement_total, ...). It flagged posts with unusually high engagement as
"anomalies" — but those are exactly the posts you WANT (viral hits), not
data quality issues. The detector confused "rare" with "wrong" and produced
output Power BI couldn't act on.

The fix is contextual: predict expected engagement given the post's context
(platform, program, time, season, ...), then flag posts where the actual
deviates significantly from the expected. We reuse the LightGBM-conformal
engagement model that already exists — no separate model needs to be
trained — and label deviations by their direction and magnitude:

    NORMAL          |z| < 2.5
    VIRAL           z > +2.5   actual >> expected (good outlier — celebrate)
    UNDERPERFORMED  z < -2.5   actual << expected (investigate / drop content)
    DATA_QUALITY    |z| > 5.0  outside any reasonable model error envelope

`z` is the standardised residual: (actual - expected) / σ_train, where
σ_train is the standard deviation of residuals computed on the training
set (post-conformalisation). That makes the thresholds dimensionless and
comparable across deploys and dataset sizes.

Output columns added to warehouse.ml_anomaly_flags:
    actual_engagement      DOUBLE PRECISION
    expected_engagement    DOUBLE PRECISION  (engagement model's prediction)
    residual               DOUBLE PRECISION  (actual - expected)
    residual_zscore        DOUBLE PRECISION  (residual / sigma_train)
    anomaly_category       TEXT              (one of the four labels above)

`is_anomaly` is now True iff category != NORMAL — preserves the old
boolean for Power BI consumers that don't care about the category.
"""

from __future__ import annotations

import logging

import numpy as np
import pandas as pd
from mapie.regression import SplitConformalRegressor

from etl.ml.features import FeaturePipeline

log = logging.getLogger(__name__)


# Standardised-residual thresholds. Symmetric around 0; values chosen so that
# under a perfectly-calibrated Gaussian residual distribution we'd flag ~1.2%
# of posts as anomalies (|z|>2.5) and ~6e-7 as DATA_QUALITY (|z|>5). Real
# residual distributions are heavier-tailed, so empirical rates land higher.
Z_ANOMALY = 2.5
Z_DATA_QUALITY = 5.0


def _categorise(z: np.ndarray) -> np.ndarray:
    """Vectorised category assignment from residual z-scores."""
    cat = np.full(z.shape, "NORMAL", dtype=object)
    cat[(z >= Z_ANOMALY) & (z < Z_DATA_QUALITY)] = "VIRAL"
    cat[(z <= -Z_ANOMALY) & (z > -Z_DATA_QUALITY)] = "UNDERPERFORMED"
    cat[np.abs(z) >= Z_DATA_QUALITY] = "DATA_QUALITY"
    return cat


def fit(
    train_df: pd.DataFrame,
    feat_pipe: FeaturePipeline,
    eng_model: SplitConformalRegressor,
) -> tuple[float, dict]:
    """Compute σ of training residuals — the only "training" step.

    Returns
    -------
    sigma_train  : float, standard deviation of (actual - predicted) on
                   the training set. Used to standardise residuals at
                   score time so thresholds are unitless.
    metrics      : dict with sigma, train residual mean, n.
    """
    X = feat_pipe.transform(train_df)[feat_pipe.all_features].values
    y_true = train_df["engagement_rate"].clip(0, 1).to_numpy()
    y_pred, _ = eng_model.predict_interval(X)
    y_pred = np.asarray(y_pred).reshape(-1).clip(0, 1)

    residuals = y_true - y_pred
    sigma = float(residuals.std(ddof=1))
    if sigma <= 0:
        # Degenerate case (perfect model) — fall back to a small floor
        # so division below is well-defined. In practice never hit on
        # real data, but defended for tiny synthetic test sets.
        sigma = 1e-6
    metrics = {
        "train_n": len(train_df),
        "train_residual_mean": float(residuals.mean()),
        "train_residual_sigma": sigma,
        "z_anomaly_threshold": Z_ANOMALY,
        "z_data_quality_threshold": Z_DATA_QUALITY,
    }
    log.info(
        f"[anomaly] residual sigma_train = {sigma:.4f}  "
        f"(mean residual = {metrics['train_residual_mean']:+.4f}, "
        f"thresholds |z|>{Z_ANOMALY}/{Z_DATA_QUALITY})"
    )
    return sigma, metrics


def score_full(
    full_df: pd.DataFrame,
    feat_pipe: FeaturePipeline,
    eng_model: SplitConformalRegressor,
    sigma_train: float,
    model_version: str,
) -> pd.DataFrame:
    """Predict expected engagement, compute residual z-scores, categorise."""
    X = feat_pipe.transform(full_df)[feat_pipe.all_features].values
    y_true = full_df["engagement_rate"].clip(0, 1).to_numpy()
    y_pred, _ = eng_model.predict_interval(X)
    y_pred = np.asarray(y_pred).reshape(-1).clip(0, 1)

    residual = y_true - y_pred
    z = residual / sigma_train
    category = _categorise(z)
    is_anomaly = category != "NORMAL"

    # Human-readable reason summarises category + magnitude.
    def _reason(cat: str, z_val: float, actual: float, expected: float) -> str:
        if cat == "NORMAL":
            return ""
        return (
            f"{cat} | actual={actual:.4f} expected={expected:.4f} "
            f"z={z_val:+.2f}"
        )

    out = full_df[["post_id", "platform", "program", "published_date"]].copy()
    out["is_anomaly"] = is_anomaly
    out["anomaly_score"] = z                       # standardised residual replaces opaque IsolationForest decision_function
    out["actual_engagement"] = y_true
    out["expected_engagement"] = y_pred
    out["residual"] = residual
    out["residual_zscore"] = z
    out["anomaly_category"] = category
    out["anomaly_reason"] = [
        _reason(c, zv, a, e)
        for c, zv, a, e in zip(category, z, y_true, y_pred, strict=True)
    ]
    out["model_version"] = model_version
    return out
