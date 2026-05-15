"""
Performance Classifier — LOW / MEDIUM / HIGH labels by engagement percentile.

Tier thresholds are fit on the training set only (33rd / 66th percentile),
then applied to both train and holdout — so the holdout F1 is a real test
score, not a leakage artifact.

Refactor faithful to the original RandomForestClassifier baseline.
Subsequent commits will add isotonic calibration + a reliability diagram so
the `confidence_score` we write to the warehouse is actually meaningful.
"""

from __future__ import annotations

import logging

import numpy as np
import pandas as pd
from sklearn.ensemble import RandomForestClassifier

from etl.ml.features import FeaturePipeline
from etl.ml.metrics import classification_metrics

log = logging.getLogger(__name__)


def _compute_thresholds(train_df: pd.DataFrame) -> tuple[float, float]:
    p33 = float(train_df["engagement_rate"].quantile(0.33))
    p66 = float(train_df["engagement_rate"].quantile(0.66))
    return p33, p66


def _label(er: np.ndarray, p33: float, p66: float) -> np.ndarray:
    # pandas 3 returns a StringArray from .astype(str) which has no .values
    # attribute — use to_numpy() for forward compatibility.
    return pd.cut(
        er, bins=[-np.inf, p33, p66, np.inf], labels=["LOW", "MEDIUM", "HIGH"]
    ).astype(str).to_numpy()


def train(
    train_df: pd.DataFrame,
    feat_pipe: FeaturePipeline,
    n_estimators: int = 200,
    max_depth: int = 8,
    min_samples_leaf: int = 5,
) -> tuple[RandomForestClassifier, dict, tuple[float, float]]:
    """Fit RF classifier on training set.

    Returns (model, train_metrics, thresholds). Thresholds are reused at
    holdout-evaluation and score-time so the label definition is stable.
    """
    p33, p66 = _compute_thresholds(train_df)
    log.info(f"[performance] tier thresholds (train) p33={p33:.4f} p66={p66:.4f}")

    X = feat_pipe.transform(train_df)[feat_pipe.all_features].values
    y = _label(train_df["engagement_rate"].values, p33, p66)

    model = RandomForestClassifier(
        n_estimators=n_estimators,
        max_depth=max_depth,
        min_samples_leaf=min_samples_leaf,
        class_weight="balanced",
        n_jobs=-1,
        random_state=42,
    )
    model.fit(X, y)

    train_metrics = classification_metrics(y, model.predict(X), prefix="train_")
    train_metrics["thresholds_p33"] = p33
    train_metrics["thresholds_p66"] = p66
    log.info(f"[performance] train F1-macro={train_metrics['train_f1_macro']:.4f}")
    return model, train_metrics, (p33, p66)


def evaluate(
    test_df: pd.DataFrame,
    feat_pipe: FeaturePipeline,
    model: RandomForestClassifier,
    thresholds: tuple[float, float],
) -> dict:
    p33, p66 = thresholds
    X = feat_pipe.transform(test_df)[feat_pipe.all_features].values
    y_true = _label(test_df["engagement_rate"].values, p33, p66)
    y_pred = model.predict(X)

    metrics = classification_metrics(y_true, y_pred, prefix="holdout_")
    log.info(
        f"[performance] HOLDOUT F1-macro={metrics['holdout_f1_macro']:.4f} "
        f"(n={metrics['holdout_n']})"
    )
    return metrics


def score_full(
    full_df: pd.DataFrame,
    feat_pipe: FeaturePipeline,
    model: RandomForestClassifier,
    thresholds: tuple[float, float],
    train_post_ids: set,
    model_version: str,
) -> pd.DataFrame:
    """Score every post; return DataFrame matching ml_performance_labels schema."""
    X = feat_pipe.transform(full_df)[feat_pipe.all_features].values
    proba = model.predict_proba(X)
    labels = model.predict(X)
    confidence = proba.max(axis=1)

    out = full_df[["post_id", "platform", "program", "published_date",
                   "impressions", "engagement_total"]].copy()
    out["performance_label"] = labels
    out["confidence_score"] = confidence
    out["split"] = out["post_id"].apply(
        lambda pid: "train" if pid in train_post_ids else "holdout"
    )
    out["model_version"] = model_version
    return out
