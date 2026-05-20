"""
End-to-end training tests for the supervised ML models.

The unit suite (test_ml.py) exercises the statistical *helpers* on tiny
in-memory frames. This suite closes the remaining gap: it actually trains
each model's `train()` / `evaluate()` on the seeded warehouse and asserts
the outputs are sane — no NaN/inf predictions, metrics in plausible ranges,
calibrated probabilities that normalise. It's the equivalent of the
model-report CI workflow, but for ALL the models (not just engagement) and
as a pass/fail gate rather than a metrics comment.

Marked `db`: needs a populated warehouse (`fact_post_metrics`). Skips
cleanly when no Postgres is reachable OR when the warehouse has too few
rows to split — so a bare `pytest` stays green and the CI integration job
(which runs init_db → extract_load → transform first) actually exercises it.

Models are trained with deliberately small `n_estimators` to keep the suite
fast; this validates the code path + output contract, not headline accuracy
(that's the daily DAG's job with full hyperparameters).
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import numpy as np
import pytest

from etl.ml.data import load_fact_data
from etl.ml.features import FeaturePipeline
from etl.ml.models import anomaly, engagement, impressions, performance
from etl.ml.splits import time_based_split

pytestmark = pytest.mark.db

# Minimums below which a time-based split can't yield a usable train/calib/
# holdout — fewer than this and we skip rather than assert on noise.
_MIN_ROWS = 80
_MIN_TRAIN = 50
_MIN_TEST = 5

# Small, fast forests/boosters — we're testing the path, not the accuracy.
_FAST_TREES = 60


def _finite(arr) -> bool:
    """True iff every element is a finite real number (no NaN, no inf)."""
    return bool(np.isfinite(np.asarray(arr, dtype=float)).all())


@pytest.fixture(scope="module")
def ml_ctx():
    """Connect, load the warehouse, split, fit features, and pre-train the
    engagement model once (anomaly + the engagement holdout test reuse it).

    Module-scoped so the (relatively) expensive load + feature fit + one
    LightGBM fit happen a single time for the whole file.
    """
    try:
        from etl.db import get_conn

        conn = get_conn()
    except Exception:
        pytest.skip("no PostgreSQL reachable — skipping ML training tests")

    try:
        df = load_fact_data(conn, real_only=False)
    except Exception as exc:
        # load_fact_data LEFT JOINs staging.post_nlp_features (created by
        # init_db's init_ml step). On a warehouse that has facts but never
        # ran the full init, that table is absent — skip rather than error,
        # so this only runs where the schema is complete (the CI job runs
        # init_db first).
        conn.rollback()
        pytest.skip(f"warehouse not fully initialised for ML load: {exc}")
    finally:
        conn.close()

    if len(df) < _MIN_ROWS:
        pytest.skip(
            f"warehouse has {len(df)} fact rows (<{_MIN_ROWS}); "
            f"run init_db → extract_load → transform to populate it"
        )

    train_df, test_df = time_based_split(df, holdout_days=30)
    if len(train_df) < _MIN_TRAIN or len(test_df) < _MIN_TEST:
        pytest.skip(
            f"split too small (train={len(train_df)}, test={len(test_df)}) "
            f"for end-to-end training assertions"
        )

    feat_pipe = FeaturePipeline()
    feat_pipe.fit(train_df)

    # One shared engagement fit — the conformal regressor is the input to
    # both the engagement holdout test and the anomaly residual-sigma fit.
    sc_model, base_lgbm, train_metrics = engagement.train(
        train_df, feat_pipe, n_estimators=_FAST_TREES
    )

    return {
        "train_df": train_df,
        "test_df": test_df,
        "feat_pipe": feat_pipe,
        "sc_model": sc_model,
        "base_lgbm": base_lgbm,
        "engagement_train_metrics": train_metrics,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Engagement — LightGBM + conformal regressor
# ─────────────────────────────────────────────────────────────────────────────
class TestEngagementTraining:
    def test_train_returns_finite_train_mae(self, ml_ctx):
        m = ml_ctx["engagement_train_metrics"]
        assert _finite([m["train_mae"]])
        assert m["train_mae"] >= 0

    def test_holdout_predictions_are_finite_and_bounded(self, ml_ctx):
        feat_pipe = ml_ctx["feat_pipe"]
        X = feat_pipe.transform(ml_ctx["test_df"])[feat_pipe.all_features].values
        y_pred, y_pis = ml_ctx["sc_model"].predict_interval(X)
        y_pred = np.asarray(y_pred).reshape(-1)
        assert _finite(y_pred)
        # engagement_rate is a rate; predictions are clipped to [0,1] downstream,
        # but the raw point estimate should already be in a sane neighbourhood.
        assert (y_pred >= -0.5).all() and (y_pred <= 1.5).all()

    def test_evaluate_reports_coverage_in_unit_interval(self, ml_ctx):
        metrics = engagement.evaluate(
            ml_ctx["test_df"], ml_ctx["feat_pipe"], ml_ctx["sc_model"]
        )
        assert _finite([metrics["holdout_mae"]])
        assert metrics["holdout_mae"] >= 0
        assert 0.0 <= metrics["holdout_coverage"] <= 1.0

    def test_conformal_interval_lower_le_upper(self, ml_ctx):
        feat_pipe = ml_ctx["feat_pipe"]
        X = feat_pipe.transform(ml_ctx["test_df"])[feat_pipe.all_features].values
        _, y_pis = ml_ctx["sc_model"].predict_interval(X)
        lower = np.asarray(y_pis[:, 0, 0])
        upper = np.asarray(y_pis[:, 1, 0])
        assert (lower <= upper + 1e-9).all()


# ─────────────────────────────────────────────────────────────────────────────
# Impressions — metadata-only regressor on log1p(impressions)
# ─────────────────────────────────────────────────────────────────────────────
class TestImpressionsTraining:
    def test_train_then_evaluate_finite(self, ml_ctx):
        model, train_metrics = impressions.train(
            ml_ctx["train_df"], ml_ctx["feat_pipe"], n_estimators=_FAST_TREES
        )
        assert _finite([train_metrics["train_log_mae"]])

        metrics = impressions.evaluate(ml_ctx["test_df"], ml_ctx["feat_pipe"], model)
        # Reported on both log and linear scale; both must be finite + non-negative.
        assert _finite([metrics["holdout_log_mae"], metrics["holdout_mae"]])
        assert metrics["holdout_log_mae"] >= 0
        assert metrics["holdout_mae"] >= 0

    def test_predictions_are_finite(self, ml_ctx):
        model, _ = impressions.train(
            ml_ctx["train_df"], ml_ctx["feat_pipe"], n_estimators=_FAST_TREES
        )
        feat_pipe = ml_ctx["feat_pipe"]
        X = feat_pipe.transform(ml_ctx["test_df"])[feat_pipe.metadata_features].values
        assert _finite(model.predict(X))


# ─────────────────────────────────────────────────────────────────────────────
# Performance — RF + isotonic calibration, 3-tier classifier
# ─────────────────────────────────────────────────────────────────────────────
class TestPerformanceTraining:
    def test_train_returns_calibrated_classifier(self, ml_ctx):
        cal_model, raw_rf, train_metrics, thresholds = performance.train(
            ml_ctx["train_df"], ml_ctx["feat_pipe"], n_estimators=_FAST_TREES
        )
        assert 0.0 <= train_metrics["train_f1_macro"] <= 1.0
        p33, p66 = thresholds
        assert p33 <= p66  # tier cut-points must be ordered

    def test_calibrated_probabilities_normalise(self, ml_ctx):
        cal_model, raw_rf, _, _ = performance.train(
            ml_ctx["train_df"], ml_ctx["feat_pipe"], n_estimators=_FAST_TREES
        )
        feat_pipe = ml_ctx["feat_pipe"]
        X = feat_pipe.transform(ml_ctx["test_df"])[feat_pipe.all_features].values
        proba = cal_model.predict_proba(X)
        assert _finite(proba)
        # Each row is a probability distribution → sums to 1.
        assert np.allclose(proba.sum(axis=1), 1.0, atol=1e-6)

    def test_evaluate_returns_metrics_and_reliability(self, ml_ctx):
        cal_model, raw_rf, _, thresholds = performance.train(
            ml_ctx["train_df"], ml_ctx["feat_pipe"], n_estimators=_FAST_TREES
        )
        metrics, reliability = performance.evaluate(
            ml_ctx["test_df"], ml_ctx["feat_pipe"], cal_model, raw_rf, thresholds
        )
        assert 0.0 <= metrics["holdout_f1_macro"] <= 1.0
        # Reliability rows feed warehouse.ml_calibration — must be a list.
        assert isinstance(reliability, list)


# ─────────────────────────────────────────────────────────────────────────────
# Anomaly — residual sigma off the engagement model
# ─────────────────────────────────────────────────────────────────────────────
class TestAnomalyFit:
    def test_residual_sigma_is_positive(self, ml_ctx):
        sigma, metrics = anomaly.fit(
            ml_ctx["train_df"], ml_ctx["feat_pipe"], ml_ctx["sc_model"]
        )
        assert sigma > 0
        assert _finite([metrics["train_residual_mean"], metrics["train_residual_sigma"]])
        assert metrics["train_n"] == len(ml_ctx["train_df"])
