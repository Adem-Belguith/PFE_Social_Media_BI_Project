"""
ML pipeline orchestrator.

Replaces the monolithic `run()` in the old etl/ml_predictions.py with an
explicit train → evaluate → score sequence per model. Every model run
records a row in warehouse.ml_model_runs so holdout metrics are queryable
from Power BI and from MLflow (later phase) without re-running training.

Entry points:
    run(dry_run: bool = False)   — called by run_pipeline.py
    main()                       — called by the Airflow DAG

Both are also re-exported from etl/ml_predictions.py as a back-compat shim,
so neither caller needs to change.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime

from etl.db import get_conn
from etl.ml import backtest, mlflow_setup
from etl.ml import nlp_features as nlp
from etl.ml.data import load_fact_data
from etl.ml.features import FeaturePipeline
from etl.ml.models import anomaly, engagement, hashtag, impressions, performance, trend
from etl.ml.splits import time_based_split
from etl.ml.writers import (
    record_model_run,
    truncate_and_insert,
    upsert_backtest_posts,
    upsert_backtest_summary,
    upsert_calibration_rows,
    upsert_predictions,
)

log = logging.getLogger(__name__)

MIN_ROWS_TO_TRAIN = 50


def _make_version() -> str:
    return datetime.now(UTC).strftime("v%Y%m%d_%H%M%S")


def _make_run_id() -> str:
    return uuid.uuid4().hex[:12]


def run(dry_run: bool = False) -> None:
    log.info("=== Express FM — ML pipeline ===")
    log.info(f"  dry_run = {dry_run}")
    model_version = _make_version()
    log.info(f"  model_version = {model_version}")

    # MLflow setup — graceful: missing server or env var falls back to a
    # local file store at ./mlruns. Each training step logs its own run.
    try:
        mlflow_setup.configure()
    except Exception as e:
        log.warning(f"[mlflow] setup failed — runs will not be tracked: {e}")

    conn = get_conn()
    try:
        # ── NLP features (step 8) — populate cache before loading the join ───
        # Graceful: if torch/transformers aren't installed or the model
        # download fails, the run continues with NULL NLP columns and the
        # engagement model degrades to its pre-NLP feature set.
        try:
            n_nlp = nlp.score_nlp_features(conn)
            conn.commit()
            log.info(f"[nlp] cache refreshed for {n_nlp} posts")
        except Exception as e:
            log.warning(f"[nlp] score_nlp_features failed — continuing without NLP: {e}")
            conn.rollback()

        # ── Load ──────────────────────────────────────────────────────────────
        df = load_fact_data(conn)
        if len(df) < MIN_ROWS_TO_TRAIN:
            log.warning(
                f"Only {len(df)} fact rows available "
                f"(< {MIN_ROWS_TO_TRAIN}). Skipping ML stage."
            )
            return

        # ── Split (time-based, honest holdout) ────────────────────────────────
        train_df, test_df = time_based_split(df, holdout_days=30)
        train_ids = set(train_df["post_id"])

        # ── Feature pipeline fit ONCE on training data ────────────────────────
        feat_pipe = FeaturePipeline().fit(train_df)

        # ── Model 1: Engagement Rate (LightGBM + Split-Conformal + SHAP) ──────
        eng_model, eng_base_lgbm, eng_train_m = engagement.train(train_df, feat_pipe)
        eng_holdout_m = engagement.evaluate(test_df, feat_pipe, eng_model)
        eng_preds = engagement.score_full(
            df, feat_pipe, eng_model, eng_base_lgbm, train_ids, model_version
        )

        # ── Model 2: Impression Forecaster ────────────────────────────────────
        imp_model, imp_train_m = impressions.train(train_df, feat_pipe)
        imp_holdout_m = impressions.evaluate(test_df, feat_pipe, imp_model)
        imp_grid = impressions.score_grid(df, feat_pipe, imp_model, model_version)

        # ── Model 3: Performance Classifier (RF + isotonic calibration) ──────
        perf_cal, perf_raw_rf, perf_train_m, perf_thresholds = performance.train(
            train_df, feat_pipe
        )
        perf_holdout_m, perf_reliability = performance.evaluate(
            test_df, feat_pipe, perf_cal, perf_raw_rf, perf_thresholds
        )
        perf_labels = performance.score_full(
            df, feat_pipe, perf_cal, perf_raw_rf, perf_thresholds, train_ids, model_version
        )

        # ── Model 4: Anomaly Detector (residual-based, contextual) ────────────
        # Reuses the LightGBM engagement model: predict expected engagement,
        # then flag posts where actual deviates significantly from expected.
        # Categories: NORMAL / VIRAL / UNDERPERFORMED / DATA_QUALITY.
        sigma_train, ano_train_m = anomaly.fit(train_df, feat_pipe, eng_model)
        anomalies = anomaly.score_full(
            df, feat_pipe, eng_model, sigma_train, model_version
        )
        n_anom = int(anomalies["is_anomaly"].sum())
        cat_counts = anomalies["anomaly_category"].value_counts().to_dict()
        log.info(
            f"[anomaly] flagged {n_anom:,} / {len(anomalies):,} posts: {cat_counts}"
        )

        # ── Model 5: Trend Forecast ───────────────────────────────────────────
        trend_forecast = trend.forecast(df, days_ahead=30, model_version=model_version)

        # ── Model 6: Hashtag Performance Scorer ───────────────────────────────
        hashtag_perf = hashtag.score(conn, model_version=model_version)

        # ── Persist ───────────────────────────────────────────────────────────
        if dry_run:
            log.info("Dry run — skipping warehouse writes.")
            log.info(f"  engagement holdout MAE = {eng_holdout_m['holdout_mae']:.4f}")
            log.info(f"  impressions holdout linear MAE = {imp_holdout_m['holdout_mae']:,.0f}")
            log.info(f"  performance holdout F1 = {perf_holdout_m['holdout_f1_macro']:.4f}")
            return

        # ── Write predictions (upsert keyed on model_version → preserves history)
        upsert_predictions(
            conn, "warehouse.ml_engagement_predictions", eng_preds,
            conflict_cols=("post_id", "model_version"),
        )
        conn.commit()
        upsert_predictions(
            conn, "warehouse.ml_performance_labels", perf_labels,
            conflict_cols=("post_id", "model_version"),
        )
        conn.commit()
        upsert_predictions(
            conn, "warehouse.ml_anomaly_flags", anomalies,
            conflict_cols=("post_id", "model_version"),
        )
        conn.commit()
        if not hashtag_perf.empty:
            upsert_predictions(
                conn, "warehouse.ml_hashtag_performance", hashtag_perf,
                conflict_cols=("hashtag_id", "model_version"),
            )
            conn.commit()

        # Forecast grids have no natural per-row PK → replace each run.
        truncate_and_insert(conn, "warehouse.ml_impression_forecast", imp_grid)
        conn.commit()
        truncate_and_insert(conn, "warehouse.ml_trend_forecast", trend_forecast)
        conn.commit()

        # ── Per-model run record (holdout metrics for the thesis) ─────────────
        run_id_eng = _make_run_id()
        eng_params = {
            "model": "LGBMRegressor+SplitConformal",
            "n_estimators": 400, "learning_rate": 0.05,
            "objective": "regression_l1",
            "conformal_alpha": 0.2,
        }
        eng_notes = "Phase 3a step 4 — LightGBM + Split-Conformal Prediction."
        record_model_run(
            conn, run_id_eng, "engagement", model_version,
            train_n=len(train_df), holdout_n=len(test_df),
            holdout_metrics=eng_holdout_m, train_metrics=eng_train_m,
            params=eng_params,
            notes=eng_notes,
        )
        # MLflow parallel record — params + metrics + artifact. Best-effort:
        # tracking server unreachable is a warning, not a pipeline failure.
        try:
            mlflow_setup.log_model_run(
                model_name="engagement",
                params=eng_params,
                train_metrics=eng_train_m,
                holdout_metrics=eng_holdout_m,
                expressfm_run_id=run_id_eng,
                model_version=model_version,
                sklearn_model=eng_base_lgbm,
                notes=eng_notes,
            )
        except Exception as e:
            log.warning(f"[mlflow] engagement log failed: {e}")

        # ── Counterfactual backtest (step 11) ─────────────────────────────────
        # Reuses the engagement model + held-out test_df to ask: "what slot
        # would have maximised predicted ER, and what did similar historical
        # posts at that slot actually achieve?" — the analysis chapter that
        # justifies the whole project.
        backtest_summary, backtest_rows = backtest.compute_backtest(
            train_df=train_df,
            test_df=test_df,
            feat_pipe=feat_pipe,
            eng_model=eng_model,
            model_version=model_version,
            run_id=run_id_eng,
        )
        if backtest_summary:
            upsert_backtest_summary(
                conn, backtest.summary_to_row_tuple(backtest_summary)
            )
            upsert_backtest_posts(conn, backtest_rows)
            conn.commit()
        record_model_run(
            conn, _make_run_id(), "impressions", model_version,
            train_n=len(train_df), holdout_n=len(test_df),
            holdout_metrics=imp_holdout_m, train_metrics=imp_train_m,
            params={"model": "RandomForestRegressor", "n_estimators": 200},
            notes="Baseline before LightGBM quantile upgrade",
        )
        upsert_calibration_rows(
            conn, "performance", model_version, perf_reliability
        )
        conn.commit()
        record_model_run(
            conn, _make_run_id(), "performance", model_version,
            train_n=len(train_df), holdout_n=len(test_df),
            holdout_metrics=perf_holdout_m, train_metrics=perf_train_m,
            params={
                "model": "RF+IsotonicCalibration",
                "n_estimators": 200,
                "calibration_method": "isotonic",
                "calibration_cv": "prefit",
            },
            notes="Phase 3a step 9 — isotonic calibration + reliability diagram.",
        )
        record_model_run(
            conn, _make_run_id(), "anomaly", model_version,
            train_n=len(train_df), holdout_n=0,
            holdout_metrics={
                "n_anomalies_total": n_anom,
                "category_counts": cat_counts,
            },
            train_metrics=ano_train_m,
            params={
                "model": "ResidualBased",
                "base_model": "engagement_lightgbm_conformal",
                "z_anomaly": 2.5, "z_data_quality": 5.0,
            },
            notes="Phase 3a step 5 — residual-based with VIRAL/UNDERPERFORMED/DATA_QUALITY.",
        )
        conn.commit()

        log.info("=== ML pipeline complete — model_runs recorded ===")

    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def main() -> None:
    """Airflow DAG entry point."""
    run(dry_run=False)
