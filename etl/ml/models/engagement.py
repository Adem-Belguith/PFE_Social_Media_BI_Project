"""
Engagement Rate Predictor.

Predicts `engagement_rate = engagement_total / reach` from post metadata
+ volume metrics.

Foundation: Ridge regression on scaled features. The hyperparameters here
match the original ml_predictions.py implementation so this commit is a
pure refactor — accuracy regression vs the previous version is the
acceptance test. Subsequent commits will replace Ridge with LightGBM
quantile regression + conformal prediction wrappers (see Phase 3a step 4).
"""

from __future__ import annotations

import logging

import numpy as np
import pandas as pd
from sklearn.linear_model import Ridge
from sklearn.preprocessing import StandardScaler

from etl.ml.features import FeaturePipeline
from etl.ml.metrics import (
    classification_metrics,  # noqa: F401 — convenience re-export site
    regression_metrics,
)

log = logging.getLogger(__name__)


def train(
    train_df: pd.DataFrame,
    feat_pipe: FeaturePipeline,
    alpha: float = 1.0,
) -> tuple[Ridge, StandardScaler, dict]:
    """Fit Ridge regression on training set only."""
    log.info(f"[engagement] training Ridge(alpha={alpha}) on {len(train_df):,} rows")
    X = feat_pipe.transform(train_df)[feat_pipe.all_features].values
    y = train_df["engagement_rate"].clip(0, 1).values

    scaler = StandardScaler()
    X_scaled = scaler.fit_transform(X)
    model = Ridge(alpha=alpha)
    model.fit(X_scaled, y)

    train_metrics = regression_metrics(y, model.predict(X_scaled), prefix="train_")
    log.info(f"[engagement] train MAE={train_metrics['train_mae']:.4f}")
    return model, scaler, train_metrics


def evaluate(
    test_df: pd.DataFrame,
    feat_pipe: FeaturePipeline,
    model: Ridge,
    scaler: StandardScaler,
) -> dict:
    """Compute honest holdout metrics — the numbers that go into the thesis."""
    X = feat_pipe.transform(test_df)[feat_pipe.all_features].values
    y_true = test_df["engagement_rate"].clip(0, 1).values
    X_scaled = scaler.transform(X)
    y_pred = model.predict(X_scaled).clip(0, 1)

    metrics = regression_metrics(y_true, y_pred, prefix="holdout_")
    log.info(
        f"[engagement] HOLDOUT MAE={metrics['holdout_mae']:.4f} "
        f"RMSE={metrics['holdout_rmse']:.4f} MAPE={metrics['holdout_mape']:.4f} "
        f"(n={metrics['holdout_n']})"
    )
    return metrics


def score_full(
    full_df: pd.DataFrame,
    feat_pipe: FeaturePipeline,
    model: Ridge,
    scaler: StandardScaler,
    train_post_ids: set,
    model_version: str,
) -> pd.DataFrame:
    """Score every post in the warehouse; tag train vs holdout split.

    Power BI wants predictions for every post so it can colour-code
    actual-vs-predicted on the dashboard. The `split` column lets DAX
    filter to holdout-only when computing honest error metrics.
    """
    X = feat_pipe.transform(full_df)[feat_pipe.all_features].values
    X_scaled = scaler.transform(X)
    predicted = model.predict(X_scaled).clip(0, 1)

    out = full_df[["post_id", "platform", "program", "published_date",
                   "engagement_rate"]].copy()
    out = out.rename(columns={"engagement_rate": "actual_engagement_rate"})
    out["predicted_engagement_rate"] = predicted
    out["prediction_error"] = out["actual_engagement_rate"] - out["predicted_engagement_rate"]
    out["abs_error_pct"] = (
        np.abs(out["prediction_error"]) /
        out["actual_engagement_rate"].replace(0, np.nan) * 100
    ).fillna(0)
    out["split"] = out["post_id"].apply(
        lambda pid: "train" if pid in train_post_ids else "holdout"
    )
    out["model_version"] = model_version
    return out
