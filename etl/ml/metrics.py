"""
Honest metric reporters — distinguishes training metrics from holdout metrics.

Convention used everywhere in etl/ml/:
    - "train_*"   metrics computed on the training set (used to fit the model)
    - "holdout_*" metrics computed on the held-out 30-day test window
                  → these are the numbers that go into model cards / thesis
                  → an examiner who reruns the pipeline gets the SAME numbers

Never write training metrics to the warehouse `prediction_error` columns —
those columns are reserved for honest residuals against held-out targets.
"""

from __future__ import annotations

import logging

import numpy as np
import pandas as pd
from sklearn.metrics import (
    accuracy_score,
    balanced_accuracy_score,
    classification_report,
    cohen_kappa_score,
    f1_score,
    mean_absolute_error,
    mean_absolute_percentage_error,
    mean_squared_error,
    r2_score,
)

log = logging.getLogger(__name__)


def regression_metrics(
    y_true: np.ndarray | pd.Series,
    y_pred: np.ndarray | pd.Series,
    prefix: str = "",
) -> dict:
    """MAE / MAPE / RMSE on numeric predictions."""
    y_true = np.asarray(y_true, dtype=float)
    y_pred = np.asarray(y_pred, dtype=float)
    safe_true = np.where(np.abs(y_true) < 1e-9, 1e-9, y_true)

    return {
        f"{prefix}n":    int(len(y_true)),
        f"{prefix}mae":  float(mean_absolute_error(y_true, y_pred)),
        f"{prefix}rmse": float(np.sqrt(mean_squared_error(y_true, y_pred))),
        f"{prefix}mape": float(mean_absolute_percentage_error(safe_true, y_pred)),
        f"{prefix}r2":   float(r2_score(y_true, y_pred)) if len(y_true) > 1 else 0.0,
    }


def classification_metrics(
    y_true: np.ndarray | pd.Series,
    y_pred: np.ndarray | pd.Series,
    prefix: str = "",
) -> dict:
    """Accuracy + balanced-accuracy + macro-F1 + Cohen's kappa + per-class report.

    `kappa` corrects accuracy for chance agreement — for a balanced 3-class
    problem chance accuracy is ~0.33, so raw accuracy alone overstates skill.
    kappa=0 means no better than chance, 1 means perfect. Report both in the
    thesis so the headline accuracy is read against the right baseline.
    """
    y_true = np.asarray(y_true)
    y_pred = np.asarray(y_pred)
    return {
        f"{prefix}n":                 int(len(y_true)),
        f"{prefix}accuracy":          float(accuracy_score(y_true, y_pred)),
        f"{prefix}balanced_accuracy": float(balanced_accuracy_score(y_true, y_pred)),
        f"{prefix}f1_macro":          float(f1_score(y_true, y_pred, average="macro", zero_division=0)),
        f"{prefix}cohen_kappa":       float(cohen_kappa_score(y_true, y_pred)),
        f"{prefix}report":            classification_report(
            y_true, y_pred, zero_division=0, output_dict=True
        ),
    }


def log_metrics(model_name: str, metrics: dict) -> None:
    """Pretty-print a metrics dict to the logger."""
    log.info(f"[{model_name}] metrics:")
    for k, v in metrics.items():
        if isinstance(v, dict):
            continue  # nested report objects logged separately
        if isinstance(v, float):
            log.info(f"    {k:<20} {v:.4f}")
        else:
            log.info(f"    {k:<20} {v}")
