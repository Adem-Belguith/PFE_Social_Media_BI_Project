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
from etl.ml import backtest, bakeoff, feature_store, mlflow_setup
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

        # ── Load (two flavours: full + real-only) ────────────────────────────
        # 2026-05-17 (post-50k-scale): synthetic posts add ~25x cohort
        # density (great for the matched-cohort backtest) and demonstrate
        # the drift monitor (~7 features with PSI 0.3-2.5), but their
        # ER/impressions labels are SAMPLED from the empirical marginal —
        # they have no causal feature -> outcome link. A regressor learns
        # this as irreducible noise → MAE inflates ~17% on engagement
        # and ~50% on impressions vs the real-only baseline.
        # Classification metrics integrate that noise across class
        # boundaries, so performance F1 actually GAINS ~20% from the
        # extra data. Different ML tasks benefit differently from this
        # dataset; we partition accordingly:
        #   * df_full: feature_store + scoring + drift_monitor + performance
        #   * df_real: engagement + impressions + anomaly + backtest
        df_full = load_fact_data(conn)
        df_real = load_fact_data(conn, real_only=True)
        if len(df_full) < MIN_ROWS_TO_TRAIN:
            log.warning(
                f"Only {len(df_full)} fact rows available "
                f"(< {MIN_ROWS_TO_TRAIN}). Skipping ML stage."
            )
            return

        # ── Split (time-based, honest holdout) for both partitions ───────────
        train_full, test_full = time_based_split(df_full, holdout_days=30)
        train_real, test_real = time_based_split(df_real, holdout_days=30)
        train_ids = set(train_full["post_id"])
        log.info(
            f"[split] full: train={len(train_full):,} test={len(test_full):,}  "
            f"real-only: train={len(train_real):,} test={len(test_real):,}"
        )

        # ── Feature pipeline fit ONCE on FULL training data ──────────────────
        # The transformer is shared across both regression and classification:
        # one-hot + PCA learned on the full corpus generalise to any subset
        # (the regressors then train on the real-only subset using this same
        # transformer, so the feature space stays consistent at scoring time).
        feat_pipe = FeaturePipeline().fit(train_full)

        # ── Feature store snapshot (Phase 3b.4) ───────────────────────────────
        # Persist every input feature for every post (FULL dataset). Drift
        # detection needs the synthetic posts to have an interesting signal
        # to compare against the baseline window.
        if not dry_run:
            try:
                transformed_full = feat_pipe.transform(df_full)
                feature_store.persist_features(
                    conn,
                    raw_df=df_full,
                    transformed_df=transformed_full,
                    feature_set_version=model_version,
                )
            except Exception as e:
                log.warning(f"[feature_store] persist failed — drift check will skip: {e}")
                conn.rollback()

        # ── Active algorithm choices (from bake-off, if any) ──────────────────
        # When `python -m etl.ml.bakeoff --auto-promote-winner` has run,
        # config/active_algorithm.yaml carries the chosen algorithm per model.
        # If the file is missing or a key is absent, the model defaults apply
        # (lightgbm for engagement, random_forest for performance/impressions).
        active_algos = bakeoff.load_active_algorithms()
        eng_algo = active_algos.get("engagement_algorithm", "lightgbm")
        perf_algo = active_algos.get("performance_algorithm", "random_forest")
        imp_algo = active_algos.get("impressions_algorithm", "random_forest")
        log.info(
            f"[runner] active algorithms — engagement={eng_algo}, "
            f"performance={perf_algo}, impressions={imp_algo}"
        )

        # ── Model 1: Engagement Rate (REAL-ONLY training to avoid synthetic noise) ──
        # train_real keeps MAE meaningful (synthetic ER is sampled from a
        # marginal, not derived from features — adds irreducible noise to
        # the regression target). score_full() writes predictions for ALL
        # posts using df_full, so the API + Power BI still see every post.
        eng_model, eng_base_lgbm, eng_train_m = engagement.train(
            train_real, feat_pipe, algorithm=eng_algo
        )
        eng_holdout_m = engagement.evaluate(test_real, feat_pipe, eng_model)
        eng_preds = engagement.score_full(
            df_full, feat_pipe, eng_model, eng_base_lgbm, train_ids, model_version
        )

        # ── Model 2: Impression Forecaster (REAL-ONLY training, same reasoning) ──
        imp_model, imp_train_m = impressions.train(train_real, feat_pipe, algorithm=imp_algo)
        imp_holdout_m = impressions.evaluate(test_real, feat_pipe, imp_model)
        imp_grid = impressions.score_grid(df_full, feat_pipe, imp_model, model_version)

        # ── Model 3: Performance Classifier (FULL dataset — benefits from scale) ──
        # Unlike the regressors, classification metrics integrate label
        # noise across class boundaries, so the +47k synthetic posts
        # actually improve F1 (~20% gain observed on the first 49k run).
        perf_cal, perf_raw_rf, perf_train_m, perf_thresholds = performance.train(
            train_full, feat_pipe, algorithm=perf_algo
        )
        perf_holdout_m, perf_reliability = performance.evaluate(
            test_full, feat_pipe, perf_cal, perf_raw_rf, perf_thresholds
        )
        perf_labels = performance.score_full(
            df_full, feat_pipe, perf_cal, perf_raw_rf, perf_thresholds, train_ids, model_version
        )

        # ── Model 4: Anomaly Detector (residual-based, contextual) ────────────
        # Reuses the engagement model (which was trained on real-only); the
        # residual-z anchor is calibrated against the same training set so
        # the z-score thresholds stay meaningful. score_full runs on the
        # FULL dataset so every post — real or synthetic — gets a flag.
        sigma_train, ano_train_m = anomaly.fit(train_real, feat_pipe, eng_model)
        anomalies = anomaly.score_full(
            df_full, feat_pipe, eng_model, sigma_train, model_version
        )
        n_anom = int(anomalies["is_anomaly"].sum())
        cat_counts = anomalies["anomaly_category"].value_counts().to_dict()
        log.info(
            f"[anomaly] flagged {n_anom:,} / {len(anomalies):,} posts: {cat_counts}"
        )

        # ── Model 5: Trend Forecast (full dataset for richer history) ─────────
        trend_forecast = trend.forecast(df_full, days_ahead=30, model_version=model_version)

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
        eng_notes = (
            "Phase 3a step 4 — LightGBM + Split-Conformal Prediction. "
            "Trained on real-only subset to avoid synthetic-data label noise."
        )
        record_model_run(
            conn, run_id_eng, "engagement", model_version,
            train_n=len(train_real), holdout_n=len(test_real),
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
                # Phase 4 prereq: ship feat_pipe + the conformal wrapper as
                # extra artifacts so the FastAPI service can transform a
                # draft post into the model's feature matrix AND emit the
                # distribution-free 80% prediction interval. The registered
                # model itself is the base estimator for TreeSHAP attribution.
                extra_artifacts={
                    "feature_pipeline": feat_pipe,
                    "conformal_model": eng_model,
                },
                notes=eng_notes,
            )
            mlflow_setup.promote_if_better(
                "engagement",
                new_version_metric=eng_holdout_m["holdout_mae"],
                metric_key="holdout_mae",
                direction="min",
            )
        except Exception as e:
            log.warning(f"[mlflow] engagement log failed: {e}")

        # ── Counterfactual backtest (step 11) ─────────────────────────────────
        # Reuses the engagement model + held-out test set to ask: "what slot
        # would have maximised predicted ER, and what did similar historical
        # posts at that slot actually achieve?" — the analysis chapter that
        # justifies the whole project. Uses real-only data (matching the
        # engagement model's training) so the matched-cohort lift isn't
        # contaminated by synthetic posts whose actual ER was sampled, not
        # observed.
        backtest_summary, backtest_rows = backtest.compute_backtest(
            train_df=train_real,
            test_df=test_real,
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
        imp_run_id = _make_run_id()
        imp_params = {"model": "RandomForestRegressor", "n_estimators": 200}
        imp_notes = (
            "Baseline before LightGBM quantile upgrade. Trained on real-only "
            "subset to avoid synthetic-data label noise."
        )
        record_model_run(
            conn, imp_run_id, "impressions", model_version,
            train_n=len(train_real), holdout_n=len(test_real),
            holdout_metrics=imp_holdout_m, train_metrics=imp_train_m,
            params=imp_params,
            notes=imp_notes,
        )
        try:
            mlflow_setup.log_model_run(
                model_name="impressions",
                params=imp_params,
                train_metrics=imp_train_m,
                holdout_metrics=imp_holdout_m,
                expressfm_run_id=imp_run_id,
                model_version=model_version,
                sklearn_model=imp_model,
                notes=imp_notes,
            )
            mlflow_setup.promote_if_better(
                "impressions",
                new_version_metric=imp_holdout_m["holdout_log_mae"],
                metric_key="holdout_log_mae",
                direction="min",
            )
        except Exception as e:
            log.warning(f"[mlflow] impressions log failed: {e}")
        upsert_calibration_rows(
            conn, "performance", model_version, perf_reliability
        )
        conn.commit()
        perf_run_id = _make_run_id()
        perf_params = {
            "model": "RF+IsotonicCalibration",
            "n_estimators": 200,
            "calibration_method": "isotonic",
            "calibration_cv": "prefit",
        }
        perf_notes = (
            "Phase 3a step 9 — isotonic calibration + reliability diagram. "
            "Trained on full dataset (synthetic-data noise averages out across "
            "class boundaries; F1 improves with scale)."
        )
        record_model_run(
            conn, perf_run_id, "performance", model_version,
            train_n=len(train_full), holdout_n=len(test_full),
            holdout_metrics=perf_holdout_m, train_metrics=perf_train_m,
            params=perf_params,
            notes=perf_notes,
        )
        try:
            mlflow_setup.log_model_run(
                model_name="performance",
                params=perf_params,
                train_metrics=perf_train_m,
                holdout_metrics=perf_holdout_m,
                expressfm_run_id=perf_run_id,
                model_version=model_version,
                sklearn_model=perf_cal,  # the calibrated classifier — what scoring uses
                notes=perf_notes,
            )
            mlflow_setup.promote_if_better(
                "performance",
                new_version_metric=perf_holdout_m["holdout_f1_macro"],
                metric_key="holdout_f1_macro",
                direction="max",  # higher F1 is better
            )
        except Exception as e:
            log.warning(f"[mlflow] performance log failed: {e}")
        ano_run_id = _make_run_id()
        ano_params = {
            "model": "ResidualBased",
            "base_model": "engagement_lightgbm_conformal",
            "z_anomaly": 2.5, "z_data_quality": 5.0,
        }
        ano_notes = "Phase 3a step 5 — residual-based with VIRAL/UNDERPERFORMED/DATA_QUALITY."
        # Flatten cat_counts into top-level metrics so MLflow's numeric-only
        # metrics store accepts them. Per-category counts make the run easy
        # to query later: how did the VIRAL count trend across deploys?
        ano_holdout_m = {
            "n_anomalies_total": n_anom,
            **{f"n_{k.lower()}": int(v) for k, v in cat_counts.items()},
        }
        record_model_run(
            conn, ano_run_id, "anomaly", model_version,
            train_n=len(train_real), holdout_n=0,
            holdout_metrics={"n_anomalies_total": n_anom, "category_counts": cat_counts},
            train_metrics=ano_train_m,
            params=ano_params,
            notes=ano_notes,
        )
        try:
            # No sklearn artifact for the anomaly detector (it reuses the
            # engagement model + a scalar sigma_train). Log params + metrics
            # + a tag pointing at the engagement run for traceability.
            mlflow_setup.log_model_run(
                model_name="anomaly",
                params=ano_params,
                train_metrics={**ano_train_m, "sigma_train_value": sigma_train},
                holdout_metrics=ano_holdout_m,
                expressfm_run_id=ano_run_id,
                model_version=model_version,
                sklearn_model=None,  # nothing to register
                notes=ano_notes,
            )
        except Exception as e:
            log.warning(f"[mlflow] anomaly log failed: {e}")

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
