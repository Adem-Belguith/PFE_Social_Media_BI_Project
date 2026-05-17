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


def _make_estimator(
    algorithm: str,
    n_estimators: int = 200,
    max_depth: int = 10,
    min_samples_leaf: int = 5,
    seed: int = 42,
):
    """Bake-off factory: sklearn-API regressor for the named algorithm.

    NOTE: `score_grid()` below currently uses `model.estimators_` (a
    RandomForest-specific attribute) to compute per-tree quantile bounds.
    LightGBM/HistGB don't expose individual estimators in the same shape;
    if either wins the bake-off we'll need to add a quantile-aware
    score_grid path. For now the bake-off swaps the base regressor for
    holdout-metric comparison only.
    """
    if algorithm == "random_forest":
        return RandomForestRegressor(
            n_estimators=n_estimators,
            max_depth=max_depth,
            min_samples_leaf=min_samples_leaf,
            n_jobs=-1,
            random_state=seed,
        )
    if algorithm == "lightgbm":
        from lightgbm import LGBMRegressor
        return LGBMRegressor(
            n_estimators=n_estimators,
            max_depth=max_depth,
            min_child_samples=min_samples_leaf,
            random_state=seed,
            verbosity=-1,
            n_jobs=-1,
        )
    if algorithm == "histgb":
        from sklearn.ensemble import HistGradientBoostingRegressor
        return HistGradientBoostingRegressor(
            max_iter=n_estimators,
            max_depth=max_depth,
            random_state=seed,
        )
    raise ValueError(
        f"Unknown algorithm '{algorithm}'. "
        "Valid: random_forest | lightgbm | histgb"
    )


def train(
    train_df: pd.DataFrame,
    feat_pipe: FeaturePipeline,
    n_estimators: int = 200,
    max_depth: int = 10,
    min_samples_leaf: int = 5,
    algorithm: str = "random_forest",
    seed: int = 42,
    real_weight: float = 20.0,
) -> tuple[object, dict]:
    """Fit the chosen regressor on training set only.

    Target is log1p(impressions). Metadata-only features (no volume columns).

    Sample-weight semantics (real_weight): see etl/ml/models/engagement.py
    for the rationale. Real posts dominate the loss gradient; synthetic
    posts contribute distributional coverage. real_weight=1 disables.
    """
    n_real = int(train_df["is_real"].sum()) if "is_real" in train_df.columns else len(train_df)
    log.info(
        f"[impressions] {algorithm} on {len(train_df):,} rows "
        f"({n_real:,} real @ weight={real_weight:g}, "
        f"{len(train_df) - n_real:,} synth @ weight=1), seed={seed}"
    )
    X = feat_pipe.transform(train_df)[feat_pipe.metadata_features].values
    y = np.log1p(train_df["impressions"].astype(float).values)

    sw = None
    if "is_real" in train_df.columns and real_weight != 1.0:
        is_real = train_df["is_real"].astype(bool).values
        sw = np.where(is_real, real_weight, 1.0)

    model = _make_estimator(
        algorithm,
        n_estimators=n_estimators,
        max_depth=max_depth,
        min_samples_leaf=min_samples_leaf,
        seed=seed,
    )
    if sw is not None:
        model.fit(X, y, sample_weight=sw)
    else:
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
    model: object,
    model_version: str,
) -> pd.DataFrame:
    """Score every unique (platform, program, day_of_week, published_hour) tuple.

    Used by Power BI's "Best time to post" visual. Lower/upper bounds are
    derived from per-tree percentile spread when the model exposes its
    ensemble (`estimators_` attribute — RandomForest only); for boosting
    models (LightGBM / HistGB) without that attribute, we fall back to a
    fixed ±30% multiplier around the central prediction so the column
    still has *some* width and the Power BI ribbon visual renders.
    Proper quantile bounds on boosting models = future quantile-regression
    upgrade.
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

    center = np.expm1(model.predict(X))
    if hasattr(model, "estimators_"):
        # RandomForest path: real per-tree percentile spread.
        tree_preds_log = np.array([t.predict(X) for t in model.estimators_])
        tree_preds = np.expm1(tree_preds_log)
        lower = np.percentile(tree_preds, 10, axis=0)
        upper = np.percentile(tree_preds, 90, axis=0)
    else:
        # Boosting path (LightGBM, HistGB): fall back to ±30% fixed band
        # so the visual still has uncertainty information. Replace with
        # quantile-regression bounds when score_grid_quantile lands.
        lower = center * 0.70
        upper = center * 1.30
        log.info(
            f"[impressions] {type(model).__name__} has no .estimators_; "
            "using ±30% fallback bands for the grid"
        )

    out = pd.DataFrame({
        "platform": grid["platform"].values,
        "program": grid["program"].values,
        "day_of_week": grid["day_of_week"].values,
        "published_hour": grid["published_hour"].astype(int).values,
        "predicted_impressions": center.clip(0).astype(int),
        "lower_bound": lower.clip(0).astype(int),
        "upper_bound": upper.clip(0).astype(int),
        "model_version": model_version,
    })
    return out
