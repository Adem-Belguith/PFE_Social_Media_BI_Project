"""
Performance Classifier — RF + isotonic-calibrated probabilities (step 9).

Phase 3a step 9 upgrade.

Why calibration matters
-----------------------
RandomForest's `predict_proba` is notoriously poorly calibrated. A 'confidence'
of 0.80 from a raw RF often corresponds to ~0.60 empirical frequency — the
model is over-confident on positives and under-confident in the middle. Power
BI consumers reading `confidence_score` were being misled.

Isotonic regression solves this without touching the labels: train RF on
actual_train, then learn a monotonic mapping from raw RF proba to empirical
frequency on a held-back calibration set. The mapping is non-parametric (no
sigmoid assumption like Platt scaling) and respects class ordering.

We persist BOTH raw and calibrated probabilities so the Power BI dashboard
can show a "before / after" reliability diagram. The headline screenshot for
the thesis chapter on probability calibration writes itself.

Tier thresholds (p33, p66) are fit on actual_train only and reused on calib,
holdout, and full scoring so the label definition is stable.

Output columns added to warehouse.ml_performance_labels:
    raw_proba         JSONB   { "LOW": ..., "MEDIUM": ..., "HIGH": ... }
    calibrated_proba  JSONB   isotonic-mapped probabilities (same keys)

`confidence_score` is now the *calibrated* max probability — the number Power
BI should display next to each label.

Reliability data is written to a separate warehouse.ml_calibration table
(one row per class × bin × method) for plotting; see etl/ml/runner.py.
"""

from __future__ import annotations

import json
import logging

import numpy as np
import pandas as pd
from sklearn.calibration import CalibratedClassifierCV
from sklearn.ensemble import RandomForestClassifier
from sklearn.frozen import FrozenEstimator

from etl.ml.features import FeaturePipeline
from etl.ml.metrics import classification_metrics

log = logging.getLogger(__name__)


# Class label canonical order (used everywhere we serialise proba dicts).
LABELS = ["LOW", "MEDIUM", "HIGH"]

# Calibration split fraction — same convention as the engagement model.
CALIB_FRACTION = 0.25

# Number of bins for reliability diagrams.
N_BINS = 10


def _split_train_calib(train_df: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Chronological train / calibration split inside train_df."""
    sorted_df = train_df.sort_values("published_date").reset_index(drop=True)
    cutoff = int(len(sorted_df) * (1 - CALIB_FRACTION))
    return sorted_df.iloc[:cutoff].copy(), sorted_df.iloc[cutoff:].copy()


def _compute_thresholds(train_df: pd.DataFrame) -> tuple[float, float]:
    """Compute LOW/MEDIUM/HIGH cut points from the full training set's
    engagement_rate terciles.

    Note (2026-06): detrended/relative tiering was trialled (tier = performance
    relative to the post's time period, to beat the drift-induced time-split
    mismatch). An in-memory time-split proof showed +4.7pp, but in the FULL
    pipeline it REGRESSED accuracy 69.5% -> 67.5% — the embedding-noise features
    + conformal split + 49k scale washed out the gain. Reverted to absolute
    full-data terciles. The honest conclusion: performance sits at ~70% under
    the time-based holdout with drift, and noise/algorithm/detrend levers don't
    move it; only reducing the drift itself would (at the cost of the drift
    monitor). Left at the honest ~70%.
    """
    p33 = float(train_df["engagement_rate"].quantile(0.33))
    p66 = float(train_df["engagement_rate"].quantile(0.66))
    log.info(
        f"[performance] thresholds from {len(train_df):,} posts (full): "
        f"LOW < {p33:.4f} <= MEDIUM <= {p66:.4f} < HIGH"
    )
    return p33, p66


def _label(er, p33: float, p66: float) -> np.ndarray:
    # pandas 3.x: pd.cut on an ndarray input returns an ndarray (not a
    # Categorical), so the .astype(str).to_numpy() chain blows up. Wrap
    # in pd.Series to force the Categorical path, then to_numpy() works.
    series = er if isinstance(er, pd.Series) else pd.Series(np.asarray(er))
    return pd.cut(
        series, bins=[-np.inf, p33, p66, np.inf], labels=LABELS
    ).astype(str).to_numpy()


def _brier_multiclass(y_true_idx: np.ndarray, proba: np.ndarray, n_classes: int) -> float:
    """Mean squared error of one-hot label vs predicted proba, averaged over classes."""
    onehot = np.zeros((len(y_true_idx), n_classes), dtype=float)
    onehot[np.arange(len(y_true_idx)), y_true_idx] = 1.0
    return float(((proba - onehot) ** 2).sum(axis=1).mean())


def _reliability_bins(y_true: np.ndarray, y_proba: np.ndarray, n_bins: int) -> list[dict]:
    """Per-bin (mean_predicted, empirical_freq, n) for one class one-vs-rest.

    Empty bins are dropped so Power BI doesn't plot phantom (0, 0) points.
    """
    bin_edges = np.linspace(0.0, 1.0, n_bins + 1)
    bin_idx = np.clip(np.digitize(y_proba, bin_edges) - 1, 0, n_bins - 1)
    rows = []
    for b in range(n_bins):
        mask = bin_idx == b
        n = int(mask.sum())
        if n == 0:
            continue
        rows.append({
            "bin_index": b,
            "bin_mean_predicted": float(y_proba[mask].mean()),
            "bin_empirical_freq": float(y_true[mask].mean()),
            "bin_n": n,
        })
    return rows


def _ece(reliability_rows: list[dict]) -> float:
    """Expected Calibration Error from already-binned reliability rows."""
    if not reliability_rows:
        return float("nan")
    total_n = sum(r["bin_n"] for r in reliability_rows)
    return sum(
        (r["bin_n"] / total_n) * abs(r["bin_mean_predicted"] - r["bin_empirical_freq"])
        for r in reliability_rows
    )


class _StringLabelXGB:
    """Wrap XGBClassifier so it transparently accepts string labels.

    XGBoost requires integer-encoded targets while RandomForest/LightGBM
    handle strings natively. This wrapper encodes/decodes around fit and
    predict so the rest of the pipeline (CalibratedClassifierCV, scoring,
    evaluation) treats all bake-off algorithms identically.

    Implements the sklearn classifier protocol: fit, predict, predict_proba,
    classes_, plus the 1.x+ `__sklearn_tags__` and `_estimator_type` so
    CalibratedClassifierCV's internal `is_classifier()` check passes.
    """

    _estimator_type = "classifier"

    def __init__(self, **xgb_kwargs):
        from xgboost import XGBClassifier
        self._inner = XGBClassifier(**xgb_kwargs)
        self._le = None
        self._xgb_kwargs = xgb_kwargs

    def fit(self, X, y, **kw):
        from sklearn.preprocessing import LabelEncoder
        self._le = LabelEncoder().fit(y)
        self._inner.fit(X, self._le.transform(y), **kw)
        return self

    def predict(self, X):
        return self._le.inverse_transform(self._inner.predict(X))

    def predict_proba(self, X):
        return self._inner.predict_proba(X)

    @property
    def classes_(self):
        return self._le.classes_

    def __sklearn_is_fitted__(self) -> bool:
        return self._le is not None

    def __sklearn_tags__(self):
        # Delegate sklearn 1.x+ tags machinery to the wrapped XGBClassifier so
        # CalibratedClassifierCV / FrozenEstimator / cross_val_predict all see
        # us as a proper classifier estimator.
        return self._inner.__sklearn_tags__()

    def get_params(self, deep=True):
        # Required by sklearn's clone() (which CalibratedClassifierCV uses
        # internally when cv != "prefit"). Returns the XGB kwargs we were
        # constructed with so a fresh wrapper can be built.
        return dict(self._xgb_kwargs)

    def set_params(self, **params):
        self._xgb_kwargs.update(params)
        from xgboost import XGBClassifier
        self._inner = XGBClassifier(**self._xgb_kwargs)
        return self


def _make_estimator(
    algorithm: str,
    n_estimators: int = 200,
    max_depth: int = 8,
    min_samples_leaf: int = 5,
    seed: int = 42,
):
    """Bake-off factory: sklearn-API classifier for the named algorithm.

    All options support `predict_proba` + accept string labels (via the
    XGBoost wrapper above) so CalibratedClassifierCV downstream is
    algorithm-agnostic.
    """
    if algorithm == "random_forest":
        return RandomForestClassifier(
            n_estimators=n_estimators,
            max_depth=max_depth,
            min_samples_leaf=min_samples_leaf,
            class_weight="balanced",
            n_jobs=-1,
            random_state=seed,
        )
    if algorithm == "lightgbm":
        from lightgbm import LGBMClassifier
        return LGBMClassifier(
            n_estimators=n_estimators,
            max_depth=max_depth,
            min_child_samples=min_samples_leaf,
            class_weight="balanced",
            random_state=seed,
            verbosity=-1,
            n_jobs=-1,
        )
    if algorithm == "xgboost":
        return _StringLabelXGB(
            n_estimators=n_estimators,
            max_depth=max_depth,
            random_state=seed,
            verbosity=0,
            n_jobs=-1,
        )
    raise ValueError(
        f"Unknown algorithm '{algorithm}'. "
        "Valid: random_forest | lightgbm | xgboost"
    )


def train(
    train_df: pd.DataFrame,
    feat_pipe: FeaturePipeline,
    n_estimators: int = 200,
    max_depth: int = 8,
    min_samples_leaf: int = 5,
    algorithm: str = "random_forest",
    seed: int = 42,
) -> tuple[CalibratedClassifierCV, object, dict, tuple[float, float]]:
    """Fit base classifier on actual_train, isotonic-calibrate on calib slice.

    Note (2026-06): real-post upweighting was trialled here (mirroring the
    engagement regressor's real_weight=20) but REGRESSED holdout skill on real
    posts — Cohen's kappa went from ~0.07 to -0.09. The engagement-tier target
    has essentially no learnable signal for the ~1.8k real posts, so amplifying
    those few rows just amplifies noise. Left unweighted deliberately; this
    model's contribution is probability *calibration* (ECE 0.068->0.021), not
    raw accuracy (which sits near the 3-class chance level). See the perf
    framing experiment in commit/CLAUDE.md notes.
    """
    actual_train, calib = _split_train_calib(train_df)
    p33, p66 = _compute_thresholds(train_df)
    log.info(
        f"[performance] {algorithm} actual_train={len(actual_train)}, "
        f"calib={len(calib)}, tier thresholds p33={p33:.4f} p66={p66:.4f}"
    )

    X_at = feat_pipe.transform(actual_train)[feat_pipe.all_features].values
    y_at = _label(actual_train["engagement_rate"].to_numpy(), p33, p66)

    X_cal = feat_pipe.transform(calib)[feat_pipe.all_features].values
    y_cal = _label(calib["engagement_rate"].to_numpy(), p33, p66)

    raw_rf = _make_estimator(
        algorithm,
        n_estimators=n_estimators,
        max_depth=max_depth,
        min_samples_leaf=min_samples_leaf,
        seed=seed,
    )
    raw_rf.fit(X_at, y_at)

    # Wrap with prefit calibration on the held-back calib slice. method='isotonic'
    # is non-parametric and respects monotonicity — what we want for tabular RF.
    # sklearn 1.6+ replaced cv='prefit' with FrozenEstimator: we freeze the
    # already-fitted RF so CalibratedClassifierCV doesn't try to refit it.
    cal_model = CalibratedClassifierCV(
        estimator=FrozenEstimator(raw_rf), method="isotonic"
    )
    cal_model.fit(X_cal, y_cal)

    # Sanity train metrics on actual_train (not calib) using calibrated proba.
    y_at_pred = cal_model.predict(X_at)
    train_metrics = classification_metrics(y_at, y_at_pred, prefix="train_")
    train_metrics["thresholds_p33"] = p33
    train_metrics["thresholds_p66"] = p66
    train_metrics["calib_n"] = len(calib)
    log.info(f"[performance] train F1-macro={train_metrics['train_f1_macro']:.4f}")

    return cal_model, raw_rf, train_metrics, (p33, p66)


def evaluate(
    test_df: pd.DataFrame,
    feat_pipe: FeaturePipeline,
    cal_model: CalibratedClassifierCV,
    raw_rf: RandomForestClassifier,
    thresholds: tuple[float, float],
) -> tuple[dict, list[dict]]:
    """Holdout F1 + Brier + ECE for both raw and calibrated.

    Also returns per-class per-bin reliability data for Power BI (one row per
    (class, method, bin)); persisted by the runner into warehouse.ml_calibration.
    """
    p33, p66 = thresholds
    X = feat_pipe.transform(test_df)[feat_pipe.all_features].values
    y_true = _label(test_df["engagement_rate"].to_numpy(), p33, p66)

    raw_proba = raw_rf.predict_proba(X)
    cal_proba = cal_model.predict_proba(X)
    y_pred_cal = cal_model.predict(X)

    metrics = classification_metrics(y_true, y_pred_cal, prefix="holdout_")

    # Map class label → index in proba arrays. CalibratedClassifierCV preserves
    # the order from the underlying RF; both should agree.
    rf_classes = list(raw_rf.classes_)
    cal_classes = list(cal_model.classes_)
    assert rf_classes == cal_classes, "class order mismatch between raw and calibrated"

    y_true_idx = np.array([rf_classes.index(c) for c in y_true])

    metrics["holdout_brier_raw"] = _brier_multiclass(y_true_idx, raw_proba, len(rf_classes))
    metrics["holdout_brier_calibrated"] = _brier_multiclass(
        y_true_idx, cal_proba, len(cal_classes)
    )

    reliability_rows: list[dict] = []
    ece_raw = []
    ece_cal = []
    for cls_idx, cls in enumerate(rf_classes):
        y_bin = (y_true == cls).astype(int)
        for method, proba in [("raw", raw_proba), ("isotonic", cal_proba)]:
            bins = _reliability_bins(y_bin, proba[:, cls_idx], N_BINS)
            ece = _ece(bins)
            if method == "raw":
                ece_raw.append(ece)
            else:
                ece_cal.append(ece)
            for b in bins:
                reliability_rows.append({
                    "class_label": cls,
                    "method": method,
                    **b,
                })

    metrics["holdout_ece_raw_mean"] = float(np.nanmean(ece_raw))
    metrics["holdout_ece_calibrated_mean"] = float(np.nanmean(ece_cal))

    log.info(
        f"[performance] HOLDOUT acc={metrics['holdout_accuracy']:.4f} "
        f"bal_acc={metrics['holdout_balanced_accuracy']:.4f} "
        f"kappa={metrics['holdout_cohen_kappa']:.4f} "
        f"F1={metrics['holdout_f1_macro']:.4f}  "
        f"Brier raw={metrics['holdout_brier_raw']:.4f} "
        f"cal={metrics['holdout_brier_calibrated']:.4f}  "
        f"ECE raw={metrics['holdout_ece_raw_mean']:.4f} "
        f"cal={metrics['holdout_ece_calibrated_mean']:.4f}  (n={metrics['holdout_n']})"
    )
    return metrics, reliability_rows


def score_full(
    full_df: pd.DataFrame,
    feat_pipe: FeaturePipeline,
    cal_model: CalibratedClassifierCV,
    raw_rf: RandomForestClassifier,
    thresholds: tuple[float, float],  # unused; kept for signature parity
    train_post_ids: set,
    model_version: str,
) -> pd.DataFrame:
    """Score every post; emit calibrated label + both raw and calibrated proba."""
    X = feat_pipe.transform(full_df)[feat_pipe.all_features].values
    cal_proba = cal_model.predict_proba(X)
    raw_proba = raw_rf.predict_proba(X)
    labels = cal_model.predict(X)
    confidence = cal_proba.max(axis=1)

    cls_order = list(cal_model.classes_)

    def _proba_to_json(row: np.ndarray) -> str:
        return json.dumps({cls_order[i]: float(row[i]) for i in range(len(cls_order))})

    out = full_df[["post_id", "platform", "program", "published_date",
                   "impressions", "engagement_total"]].copy()
    out["performance_label"] = labels
    out["confidence_score"] = confidence
    out["raw_proba"] = [_proba_to_json(r) for r in raw_proba]
    out["calibrated_proba"] = [_proba_to_json(r) for r in cal_proba]
    out["split"] = out["post_id"].apply(
        lambda pid: "train" if pid in train_post_ids else "holdout"
    )
    out["model_version"] = model_version
    return out
