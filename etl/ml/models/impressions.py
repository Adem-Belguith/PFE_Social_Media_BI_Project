"""
Impression Forecaster.

Predicts log-impressions from metadata only (platform, program, time, season).
Volume features are intentionally excluded — predicting impressions from
impressions would leak. Result feeds the "best time to post" Power BI grid.

Refactor faithful to the original RandomForestRegressor baseline; subsequent
commits will swap in LightGBM quantile regression for honest prediction
intervals.
"""

from __future__ import annotations

import logging

import numpy as np
import pandas as pd
from sklearn.ensemble import RandomForestRegressor

from etl.ml.features import FeaturePipeline
from etl.ml.metrics import regression_metrics

log = logging.getLogger(__name__)


def train(
    train_df: pd.DataFrame,
    feat_pipe: FeaturePipeline,
    n_estimators: int = 200,
    max_depth: int = 10,
    min_samples_leaf: int = 5,
) -> tuple[RandomForestRegressor, dict]:
    """Fit RandomForest on training set only.

    Target is log1p(impressions). Metadata-only features (no volume columns).
    """
    log.info(f"[impressions] training RandomForest on {len(train_df):,} rows")
    X = feat_pipe.transform(train_df)[feat_pipe.metadata_features].values
    y = np.log1p(train_df["impressions"].astype(float).values)

    model = RandomForestRegressor(
        n_estimators=n_estimators,
        max_depth=max_depth,
        min_samples_leaf=min_samples_leaf,
        n_jobs=-1,
        random_state=42,
    )
    model.fit(X, y)

    train_metrics = regression_metrics(y, model.predict(X), prefix="train_log_")
    log.info(f"[impressions] train log-MAE={train_metrics['train_log_mae']:.4f}")
    return model, train_metrics


def evaluate(
    test_df: pd.DataFrame,
    feat_pipe: FeaturePipeline,
    model: RandomForestRegressor,
) -> dict:
    """Holdout metrics on log scale + linear scale (for thesis reporting)."""
    X = feat_pipe.transform(test_df)[feat_pipe.metadata_features].values
    y_true_log = np.log1p(test_df["impressions"].astype(float).values)
    y_pred_log = model.predict(X)

    log_metrics = regression_metrics(y_true_log, y_pred_log, prefix="holdout_log_")
    # Also report linear-scale metrics (more interpretable for a viva)
    lin_metrics = regression_metrics(
        np.expm1(y_true_log), np.expm1(y_pred_log), prefix="holdout_"
    )
    metrics = {**log_metrics, **lin_metrics}
    log.info(
        f"[impressions] HOLDOUT log-MAE={metrics['holdout_log_mae']:.4f}  "
        f"linear MAE={metrics['holdout_mae']:,.0f}  (n={metrics['holdout_n']})"
    )
    return metrics


def score_grid(
    full_df: pd.DataFrame,
    feat_pipe: FeaturePipeline,
    model: RandomForestRegressor,
    model_version: str,
) -> pd.DataFrame:
    """Score every unique (platform, program, day_of_week, published_hour) tuple.

    Used by Power BI's "Best time to post" visual. Lower/upper bounds are
    derived from the 10th/90th percentile of individual tree predictions —
    a quick approximation of prediction intervals (proper quantile regression
    forests / conformal intervals replace this in a later commit).
    """
    # Build the grid of unique combinations seen in the data.
    grid = (
        full_df[["platform", "program", "category", "day_of_week",
                 "published_hour", "season", "content_language", "month"]]
        .drop_duplicates(subset=["platform", "program", "day_of_week", "published_hour"])
        .copy()
    )
    # Patch any columns the feature pipeline expects but the grid doesn't have
    # naturally: use medians so the prediction reflects "typical" conditions.
    if grid["month"].isna().any():
        grid["month"] = grid["month"].fillna(int(full_df["month"].median()))
    grid["is_weekend"] = grid["day_of_week"].isin(["Saturday", "Sunday"])
    # FeaturePipeline.transform() always builds the volume columns, even when
    # we only use metadata_features downstream. Pad with zeros — they're
    # discarded after the slice on the next line.
    grid["impressions"] = 0
    grid["video_views"] = 0

    X = feat_pipe.transform(grid)[feat_pipe.metadata_features].values

    # Per-tree predictions → percentile bounds
    tree_preds_log = np.array([t.predict(X) for t in model.estimators_])
    tree_preds = np.expm1(tree_preds_log)
    center = np.expm1(model.predict(X))

    out = pd.DataFrame({
        "platform": grid["platform"].values,
        "program": grid["program"].values,
        "day_of_week": grid["day_of_week"].values,
        "published_hour": grid["published_hour"].astype(int).values,
        "predicted_impressions": center.clip(0).astype(int),
        "lower_bound": np.percentile(tree_preds, 10, axis=0).clip(0).astype(int),
        "upper_bound": np.percentile(tree_preds, 90, axis=0).clip(0).astype(int),
        "model_version": model_version,
    })
    return out
