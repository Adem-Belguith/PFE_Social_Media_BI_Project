"""
Engagement Rate Predictor — LightGBM + Split-Conformal Prediction.

Phase 3a step 4 upgrade over the Ridge baseline:

  Base model:    LightGBM regressor with L1 loss (robust to outliers and
                 multi-modal residual distributions vs Ridge's L2).

  Uncertainty:   Split-Conformal Prediction via MAPIE. Unlike quantile
                 regression — which *estimates* an 80% interval under a
                 parametric assumption — conformal prediction gives a
                 **distribution-free** marginal coverage guarantee: across
                 exchangeable test points, the true value falls inside the
                 predicted interval at least 80% of the time, regardless
                 of the base model or the residual distribution. This is
                 the right uncertainty tool when models are imperfectly
                 specified and the calibration set is small.

Calibration split protocol
--------------------------
The runner gives us a chronological train_df (history) and test_df (last
30 days = honest holdout). For conformalization we further split train_df
chronologically: 75% goes to fitting the base LightGBM, the last 25% acts
as the calibration set. This preserves the IID-with-future-test assumption
that conformal coverage guarantees rely on under temporal data.

Output columns added to warehouse.ml_engagement_predictions:
  predicted_lower      DOUBLE PRECISION  (10th percentile bound)
  predicted_upper      DOUBLE PRECISION  (90th percentile bound)
  conformal_alpha      DOUBLE PRECISION  (miscoverage target, e.g. 0.2 for 80%)
"""

from __future__ import annotations

import logging

import numpy as np
import pandas as pd
from lightgbm import LGBMRegressor
from mapie.regression import SplitConformalRegressor

from etl.ml.explain import compute_shap_top_features
from etl.ml.features import FeaturePipeline
from etl.ml.metrics import regression_metrics

log = logging.getLogger(__name__)


# Miscoverage target — 0.2 gives 80% prediction intervals.
CONFORMAL_ALPHA = 0.2
CALIB_FRACTION = 0.25  # last 25% of train_df goes to calibration


def _split_train_calib(train_df: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Chronological train / calibration split inside train_df."""
    sorted_df = train_df.sort_values("published_date").reset_index(drop=True)
    cutoff = int(len(sorted_df) * (1 - CALIB_FRACTION))
    return sorted_df.iloc[:cutoff].copy(), sorted_df.iloc[cutoff:].copy()


def _make_estimator(
    algorithm: str,
    n_estimators: int = 400,
    learning_rate: float = 0.05,
    num_leaves: int = 31,
    min_child_samples: int = 20,
    seed: int = 42,
):
    """Factory for the bake-off: build a sklearn-API regressor for the named
    algorithm. All choices are tree-based so SHAP TreeExplainer + MAPIE
    SplitConformalRegressor work uniformly downstream.
    """
    if algorithm == "lightgbm":
        return LGBMRegressor(
            n_estimators=n_estimators,
            learning_rate=learning_rate,
            num_leaves=num_leaves,
            min_child_samples=min_child_samples,
            objective="regression_l1",
            random_state=seed,
            verbosity=-1,
        )
    if algorithm == "xgboost":
        from xgboost import XGBRegressor
        return XGBRegressor(
            n_estimators=n_estimators,
            learning_rate=learning_rate,
            max_depth=6,
            objective="reg:absoluteerror",  # L1 loss, matches LightGBM choice
            random_state=seed,
            verbosity=0,
            n_jobs=-1,
        )
    if algorithm == "histgb":
        from sklearn.ensemble import HistGradientBoostingRegressor
        return HistGradientBoostingRegressor(
            max_iter=n_estimators,
            learning_rate=learning_rate,
            loss="absolute_error",
            random_state=seed,
        )
    raise ValueError(
        f"Unknown algorithm '{algorithm}'. Valid: lightgbm | xgboost | histgb"
    )


def train(
    train_df: pd.DataFrame,
    feat_pipe: FeaturePipeline,
    n_estimators: int = 400,
    learning_rate: float = 0.05,
    num_leaves: int = 31,
    min_child_samples: int = 20,
    algorithm: str = "lightgbm",
    seed: int = 42,
    real_weight: float = 20.0,
) -> tuple[SplitConformalRegressor, object, dict]:
    """Fit LightGBM on actual_train; conformalize on the held-back calib slice.

    Sample-weight semantics (real_weight)
    -------------------------------------
    When `train_df` carries an `is_real` boolean column, the trainer builds
    a sample_weight vector where real posts get `real_weight` (default 20)
    and synthetic posts get 1. The model "sees" all rows for feature-space
    coverage but the loss gradient is dominated by real-post errors —
    matching what the model is graded on at scoring time (holdout MAE on
    real posts is what matters). If `is_real` is absent (back-compat), no
    weighting is applied. real_weight=1 disables weighting entirely.

    Returns
    -------
    sc_model    : a SplitConformalRegressor — call .predict() for point and
                  .predict_interval() for (lower, upper) bounds.
    base_lgbm   : the fitted LightGBM underneath the conformal wrapper —
                  passed to TreeSHAP at score time for per-prediction
                  feature attribution (step 10).
    metrics     : dict including train MAE on actual_train (sanity number;
                  honest holdout MAE comes from `evaluate()`).
    """
    actual_train, calib = _split_train_calib(train_df)
    n_real_at = int(actual_train["is_real"].sum()) if "is_real" in actual_train.columns else len(actual_train)
    log.info(
        f"[engagement] {algorithm} on {len(actual_train):,} rows "
        f"({n_real_at:,} real @ weight={real_weight:g}, "
        f"{len(actual_train) - n_real_at:,} synth @ weight=1), "
        f"calibration on {len(calib):,} rows, alpha={CONFORMAL_ALPHA}, seed={seed}"
    )

    X_at = feat_pipe.transform(actual_train)[feat_pipe.all_features].values
    y_at = actual_train["engagement_rate"].clip(0, 1).values

    X_cal = feat_pipe.transform(calib)[feat_pipe.all_features].values
    y_cal = calib["engagement_rate"].clip(0, 1).values

    # Build sample_weight vector if is_real is present + real_weight != 1.
    # (Calibration set deliberately unweighted: conformal coverage targets
    # the empirical distribution of the calib set, not a weighted one.)
    sw_at = None
    if "is_real" in actual_train.columns and real_weight != 1.0:
        is_real = actual_train["is_real"].astype(bool).values
        sw_at = np.where(is_real, real_weight, 1.0)

    base = _make_estimator(
        algorithm,
        n_estimators=n_estimators,
        learning_rate=learning_rate,
        num_leaves=num_leaves,
        min_child_samples=min_child_samples,
        seed=seed,
    )
    # Fit the base estimator ourselves so we keep a handle on it for TreeSHAP.
    # MAPIE's SplitConformalRegressor would also fit it internally but the
    # fitted instance isn't part of its stable public API across versions.
    if sw_at is not None:
        base.fit(X_at, y_at, sample_weight=sw_at)
    else:
        base.fit(X_at, y_at)

    sc_model = SplitConformalRegressor(
        estimator=base,
        confidence_level=1 - CONFORMAL_ALPHA,
        conformity_score="absolute",
        prefit=True,
    )
    sc_model.conformalize(X_cal, y_cal)

    train_pred = sc_model.predict(X_at)
    train_metrics = regression_metrics(y_at, train_pred, prefix="train_")
    train_metrics["train_n_actual"] = len(actual_train)
    train_metrics["calib_n"] = len(calib)
    train_metrics["conformal_alpha"] = CONFORMAL_ALPHA
    log.info(
        f"[engagement] train MAE={train_metrics['train_mae']:.4f} "
        f"(actual_train={len(actual_train)}, calib={len(calib)})"
    )
    return sc_model, base, train_metrics


def evaluate(
    test_df: pd.DataFrame,
    feat_pipe: FeaturePipeline,
    sc_model: SplitConformalRegressor,
) -> dict:
    """Honest holdout — point MAE + empirical interval coverage.

    Coverage metric is the headline conformal number: 'we built 80%
    intervals and they actually covered X% of holdout points'. Marginal
    coverage should be within ~3pp of the nominal level on a reasonable
    sample size; large gaps indicate distribution shift between calib
    and holdout windows.
    """
    X = feat_pipe.transform(test_df)[feat_pipe.all_features].values
    y_true = test_df["engagement_rate"].clip(0, 1).values

    # MAPIE 1.x predict_interval -> (y_pred, y_pis) with y_pis shape (n, 2, n_alphas)
    y_pred, y_pis = sc_model.predict_interval(X)
    y_pred = np.asarray(y_pred).reshape(-1).clip(0, 1)
    y_lower = np.asarray(y_pis[:, 0, 0]).clip(0, 1)
    y_upper = np.asarray(y_pis[:, 1, 0]).clip(0, 1)

    metrics = regression_metrics(y_true, y_pred, prefix="holdout_")

    covered = (y_true >= y_lower) & (y_true <= y_upper)
    coverage = float(covered.mean())
    nominal = 1 - CONFORMAL_ALPHA
    metrics["holdout_coverage"] = coverage
    metrics["holdout_coverage_nominal"] = nominal
    metrics["holdout_coverage_gap_pp"] = (coverage - nominal) * 100
    metrics["holdout_interval_width_mean"] = float((y_upper - y_lower).mean())

    log.info(
        f"[engagement] HOLDOUT MAE={metrics['holdout_mae']:.4f} "
        f"coverage={coverage:.3f} (nominal {nominal:.2f}, "
        f"gap {metrics['holdout_coverage_gap_pp']:+.1f}pp) "
        f"width={metrics['holdout_interval_width_mean']:.4f} (n={metrics['holdout_n']})"
    )
    return metrics


def score_full(
    full_df: pd.DataFrame,
    feat_pipe: FeaturePipeline,
    sc_model: SplitConformalRegressor,
    base_lgbm: LGBMRegressor,
    train_post_ids: set,
    model_version: str,
) -> pd.DataFrame:
    """Score every post; emit point + interval + SHAP top-K JSONB."""
    X = feat_pipe.transform(full_df)[feat_pipe.all_features].values
    # MAPIE 1.x predict_interval -> (y_pred, y_pis) with y_pis shape (n, 2, n_alphas)
    y_pred, y_pis = sc_model.predict_interval(X)
    y_pred = np.asarray(y_pred).reshape(-1).clip(0, 1)
    y_lower = np.asarray(y_pis[:, 0, 0]).clip(0, 1)
    y_upper = np.asarray(y_pis[:, 1, 0]).clip(0, 1)

    # Per-prediction SHAP top-K via TreeExplainer on the underlying LightGBM.
    shap_json = compute_shap_top_features(
        base_lgbm, X, feat_pipe.all_features, top_k=5
    )

    out = full_df[["post_id", "platform", "program", "published_date",
                   "engagement_rate"]].copy()
    out = out.rename(columns={"engagement_rate": "actual_engagement_rate"})
    out["predicted_engagement_rate"] = y_pred
    out["predicted_lower"] = y_lower
    out["predicted_upper"] = y_upper
    out["conformal_alpha"] = CONFORMAL_ALPHA
    out["shap_top_features"] = shap_json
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
