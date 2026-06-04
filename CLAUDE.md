# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

Express FM social-media BI pipeline (PFE graduation project). ETL ingests platform JSON/CSV exports → PostgreSQL `staging` schema → `warehouse` star schema → ML scoring tables → Power BI (`DashboardPFE.pbix`). Standalone runner [run_pipeline.py](run_pipeline.py) is the dev entry point; the [Airflow DAG](dags/express_fm_etl_dag.py) is the production orchestrator. Both call the same `etl/*.run()` functions — keep them in sync.

## Commands

```powershell
# Install
pip install -r requirements.txt

# Configure DB (env vars override config/settings.py defaults)
$env:PG_HOST="localhost"; $env:PG_PORT="5432"; $env:PG_DB="expressfm"
$env:PG_USER="postgres"; $env:PG_PASSWORD="password"

# Initialise schemas (one-time, idempotent — staging + warehouse + indexes + migrations)
python scripts\init_db.py

# Wipe and recreate the expressfm database (prompts "yes" interactively — cannot be run unattended)
# Calls init_db.py automatically at the end, so post-reset the DB is ready to load.
python scripts\reset_database.py

# Run the pipeline standalone
python run_pipeline.py              # extract+load → transform
python run_pipeline.py --with-ml    # adds ML stage (requires ≥50 fact rows)

# Individual stages
python -m etl.extract_load
python -m etl.extract_load --data-dir .\data
python -m etl.transform
python -m etl.ml_predictions
python -m etl.ml_predictions --dry-run   # train+score, no DB writes

# Tests — layered by what they need (markers: `db`, `api`; see pyproject.toml)
pip install -r requirements-dev.txt        # CI-only tooling: pytest-cov, ruff, pip-audit, bandit
pytest -m "not db"                          # fast suite: unit + API smoke, no Postgres (what CI's `tests` job runs)
pytest -m db                                # integration: auth lifecycle + ML end-to-end training (needs Postgres)
pytest                                      # everything; `db` tests auto-skip if no DB is reachable
pytest --cov --cov-report=term-missing      # with coverage (config in pyproject.toml [tool.coverage])
pytest tests\test_data_quality.py::TestFullPipeline::test_near_dup_resolved -v
# NOTE: running bare `pytest` locally with a Docker-pointing .env (PG_HOST=expressfm-db) makes
# the `db` tests skip — the api tests load .env at import. Use `pytest -m db` (collects no api
# module) or `$env:PG_HOST="localhost"` to run them against the host warehouse.

# Security scans (CI `security` job — run locally before pushing app/api or etl changes)
bandit -c pyproject.toml -r etl app/api -ll -ii   # SAST hard-gate (high sev + high conf)
pip-audit -r requirements.txt --desc              # dependency vuln scan (warn-only in CI)

# Airflow stack (Docker)
.\deploy.ps1                        # first-time init + start
docker compose up -d                # subsequent starts
docker compose down                 # stop (keeps data)
docker compose down -v              # full reset (deletes Airflow metadata DB + MLflow store)
# UI:      http://localhost:8080  (admin / admin)
# pgAdmin: http://localhost:5050  (admin@example.com / admin)
# MLflow:  http://localhost:5000  (no auth — Phase 3b tracking + registry)
# n8n:     http://localhost:5678  (first-visit wizard creates owner account; see n8n/README.md)
# Prometheus: http://localhost:9090  (no auth — scrape config in observability/prometheus.yml)
# Grafana: http://localhost:3001  (admin / admin — home dashboard is "Express FM API — Live")
# Warehouse DB host-side: localhost:5433 (mapped from container 5432)

# Multi-algorithm bake-off (Phase 3b — selects the best algorithm per model
# from a candidate list using a multi-criteria rule chain). Re-run any time
# from the host; writes config/active_algorithm.yaml on success.
python -m etl.ml.bakeoff --model all --auto-promote-winner
python -m etl.ml.bakeoff --model engagement   # one model only
python -m etl.ml.bakeoff --no-mlflow          # skip MLflow logging
```

Note: the README mentions `--step` and `--dry-run` flags on `run_pipeline.py` that do **not** exist in the current code — only `--with-ml` is implemented. Use `python -m etl.<module>` to run a single stage.

## Architecture

Four layers, each in its own module under [etl/](etl/). All share [etl/db.py](etl/db.py) (`get_conn`, `execute_values`) which reads connection kwargs from [config/settings.py](config/settings.py) (`pg_kwargs()` — env-var driven).

### 1. Data quality — [etl/data_quality.py](etl/data_quality.py)
A 9-pass cleaning engine returning `(clean_records, QualityReport)`. Every mutation is recorded as an `AuditEntry` (post_id, pass, field, old/new, action). Passes are individually testable functions (`pass_schema_fix`, `pass_required_fields`, `pass_type_coercion`, `pass_range_clamp`, `pass_logical_checks`, `pass_string_normalisation`, `pass_hashtag_cleaning`, `pass_er_recalculation`, `pass_deduplication`, `pass_outlier_detection`). Configuration (`METRIC_RANGES`, `OUTLIER_*`, `DEDUP_STRATEGY`) lives in `config/settings.py` — don't hard-code thresholds in the engine. The engine has a local fallback block for these constants so it can run without the config package; keep both copies aligned if you change defaults.

**KPI ownership:** the engine only persists *physically-defined* metrics (raw counts) + the three recomputed rates from Pass 8 (`er_by_reach`, `er_by_impressions`, `ctr_computed`). All higher-level KPIs (`reach_rate`, `virality_rate`, `content_score`, …) live in Power BI as **DAX measures**, not in Python — by design. Don't add a `pass_derived_kpis` back to this file; if a new KPI is needed for ML, add it to the feature pipeline ([etl/ml/features.py](etl/ml/features.py)), not the quality engine.

**Severity model:** every `AuditEntry` carries an `INFO`/`WARN`/`ERROR` severity (default `INFO`; explicit overrides per check live in [config/settings.py](config/settings.py) `SEVERITY_OVERRIDES`). Persisted to `staging.quality_audit_log.severity`. Quality gates should fail only on `ERROR` rows — not on `INFO`/`WARN` informational flags.

**Source-boundary validation:** [etl/schemas.py](etl/schemas.py) defines pydantic models (`RawPost`, `RawEnvelope`) that validate the platform JSON envelope *before* the 9-pass engine runs. A malformed file fails loud at extract time, with file + post_id in the error, instead of producing silent drops mid-pipeline.

**Per-platform outlier fences:** `pass_outlier_detection` groups records by `platform` and computes interpolated quartiles (via `numpy.percentile`, not nearest-rank) **per platform**. A 4-hour YouTube watch_time no longer shifts the LinkedIn fence.

### 2. Extract & Load — [etl/extract_load.py](etl/extract_load.py)
True incremental CDC, not truncate-reload:
- MD5 `row_hash` over raw metrics → detects UPDATED rows.
- `INSERT … ON CONFLICT (post_id) DO UPDATE` upserts into `staging.raw_posts`.
- Posts present in DB but absent from the current file are marked `is_deleted = TRUE` (soft delete).
- Every run writes to `staging.post_change_log` (NEW/UPDATED/DELETED) and `staging.pipeline_runs`.
- Audit entries from the quality engine are persisted to `staging.quality_audit_log`.
- Timezone: source timestamps are normalised — naive timestamps are treated as Africa/Tunis (UTC+1), aware UTC timestamps are converted to local before deriving `published_hour`/`day_of_week`; `published_at` itself is stored as UTC. Don't recompute derived time fields downstream.

### 3. Transform — [etl/transform.py](etl/transform.py)
`staging` → `warehouse` star schema (currently schema **v4**):
```
Dimensions: dim_platform, dim_program, dim_date, dim_city, dim_hashtag
Facts:      fact_post_metrics, fact_hashtag_performance
```
v4 replaced the old `bridge_post_hashtag` (anti-pattern for Power BI) with a proper `dim_hashtag` + `fact_hashtag_performance` fact. The migration logic lives in `MIGRATION_DDL` inside `transform.py` and is executed by `scripts/init_db.py` (which both `reset_database.py` and the Docker `airflow-init` service call). The pipeline's `run()` function assumes the schema already exists — DDL is no longer on the hot path. Both facts use incremental upsert; soft-deleted staging rows are excluded.

### 4. ML — [etl/ml/](etl/ml/) (package, not monolith)
The original `etl/ml_predictions.py` has been refactored into [etl/ml/](etl/ml/) — `ml_predictions.py` is now a thin shim that re-exports `etl.ml.runner.run/main` so [run_pipeline.py](run_pipeline.py) and the Airflow DAG keep working unchanged. Package layout:

```
etl/ml/
├── __init__.py
├── data.py             — load_fact_data() w/ LEFT JOIN on staging.post_nlp_features
├── features.py         — FeaturePipeline (OneHotEncoder + PCA(5) over embeddings)
├── splits.py           — time_based_split() + time_series_cv_folds() (NO shuffled k-fold)
├── metrics.py          — regression/classification metrics with train_/holdout_ prefix
├── ddl.py              — all warehouse.ml_* + staging.post_nlp_features DDL + migrations
├── writers.py          — upsert_predictions, upsert_calibration_rows,
                          upsert_backtest_summary, upsert_backtest_posts, record_model_run
├── explain.py          — TreeSHAP wrapper, per-prediction top-K feature attribution
├── nlp_features.py     — multilingual sentiment + sentence embeddings cache (step 8)
├── graph_features.py   — hashtag co-occurrence graph + PageRank + betweenness + Louvain (step 7)
├── holidays.py         — Tunisian holiday calendar (Ramadan + civil) for Prophet (step 6)
├── backtest.py         — counterfactual recommendation backtest (step 11)
├── mlflow_setup.py     — Phase 3b: tracking URI bootstrap + promote_if_better helper
├── bakeoff.py          — Phase 3b: multi-algorithm bake-off engine + multi-criteria selector
├── bakeoff_specs.py    — Phase 3b: ENGAGEMENT/PERFORMANCE/IMPRESSIONS_BAKEOFF candidate lists
├── feature_store.py    — Phase 3b.4: persist_features → warehouse.features_post (wide schema)
├── drift.py            — Phase 3b.4: PSI + KS + chi-square drift detection vs fixed baseline
├── runner.py           — orchestrator: nlp → load → split → train → evaluate → score → write
└── models/
    ├── engagement.py   — _make_estimator(algorithm) factory: lightgbm | xgboost | gbr | ridge
                          + MAPIE SplitConformalRegressor + SHAP
    ├── impressions.py  — _make_estimator(algorithm) factory: random_forest | lightgbm | histgb
                          on metadata only (no volume leakage)
    ├── performance.py  — _make_estimator(algorithm) factory: random_forest | xgboost | logreg
                          + isotonic calibration (FrozenEstimator)
    ├── anomaly.py      — Residual-based: predict expected engagement → flag by z-score
    ├── trend.py        — **Prophet** per (platform, program) with Tunisian holidays + 80% bands
    └── hashtag.py      — Rule-based aggregate + graph features (PageRank/betweenness/Louvain)
```

**Honest-validation methodology (the substance of the package):**
- **Time-based holdout:** [splits.py:time_based_split()](etl/ml/splits.py) — train on rows where `published_date < max - 30d`, test on the last 30 days. **No shuffled k-fold anywhere** — for temporal data, k-fold trains on the future to predict the past and gives optimistically biased CV scores.
- **Train metrics ≠ holdout metrics:** all metric helpers in [metrics.py](etl/ml/metrics.py) take a `prefix=` argument. `train_mae` and `holdout_mae` go into different keys in [warehouse.ml_model_runs](etl/ml/ddl.py). **Never write training error to `prediction_error`** — that column is reserved for honest residuals on the holdout.
- **Sklearn 1.6+ API:** `CalibratedClassifierCV(cv='prefit')` is deprecated — use `FrozenEstimator(model)` instead (see [performance.py:train](etl/ml/models/performance.py)).

**Per-model upgrades vs the old monolith:**

| Model | New approach | Why it matters |
|---|---|---|
| `engagement` | **LightGBM (regression_l1)** + **MAPIE Split-Conformal** + **TreeSHAP** | Conformal gives distribution-free 80% intervals with empirical coverage validated each run (~88% on n=98 holdout — over-coverage in the safe direction). SHAP populates a `shap_top_features` JSONB column per post. |
| `performance` | **RF + isotonic calibration** via `CalibratedClassifierCV` on a held-back 25% calib slice | Raw RF `predict_proba` is poorly calibrated. Isotonic reduces ECE by ~15% on holdout. Per-bin reliability data persists to `warehouse.ml_calibration` for the Power BI before/after diagram. |
| `anomaly` | **Residual-based:** reuse the engagement model → `z = (actual - expected) / σ_train` → `NORMAL`/`VIRAL`/`UNDERPERFORMED`/`DATA_QUALITY` | Replaces opaque IsolationForest. Each flag is now actionable: VIRAL = study, UNDERPERFORMED = investigate, DATA_QUALITY = clean. |
| `impressions` | Baseline RF on metadata-only (no volume leakage) | Faithful refactor; LightGBM quantile + conformal could replace later. |
| `trend` | **Prophet** with custom Tunisian holiday calendar (Ramadan 29-day window + 8 civil holidays) + 80% prediction bands | Decomposable model (trend + weekly seasonality + holidays + noise). Captures intra-week posting cadence the linear baseline averaged away. 24 fits ~11 sec; emits `predicted_lower` / `predicted_upper`. |
| `hashtag` | Rule-based aggregate **+ graph features** (PageRank, betweenness, Louvain communities) | Adds `pagerank` / `betweenness_centrality` / `community_id` / `community_size` / `community_label` to `ml_hashtag_performance`. Identifies bridge hashtags (high betweenness) and auto-discovers topic communities. |

**Append-with-version writes (not TRUNCATE):** the warehouse `ml_*` tables use composite `(post_id, model_version)` PKs and `INSERT … ON CONFLICT DO UPDATE` ([writers.py:upsert_predictions](etl/ml/writers.py)). Older `model_version`s accumulate as new generations — backtesting "what did last week's model predict for this post?" is possible without re-running training. Forecast grids (no natural per-row PK) still use `TRUNCATE+INSERT`.

**`warehouse.ml_model_runs`** — one row per (model, model_version) with `train_metrics` + `holdout_metrics` + `params` + `notes` as JSONB. This is the per-run audit trail Power BI plots for model-card dashboards. As of Phase 3b, the same data is ALSO logged to MLflow — but `ml_model_runs` is kept as the source of truth for Power BI so the dashboard doesn't depend on the MLflow service being reachable.

**Schema-relevant columns added in Phase 3a (when changing, update both [etl/ml/ddl.py](etl/ml/ddl.py) and the assertion lists in [etl/quality_gate.py](etl/quality_gate.py)):**
- `ml_engagement_predictions`: `predicted_lower`, `predicted_upper`, `conformal_alpha`, `shap_top_features` (JSONB), `split`
- `ml_performance_labels`: `raw_proba` (JSONB), `calibrated_proba` (JSONB), `split` — `confidence_score` is now the **calibrated** max-proba
- `ml_anomaly_flags`: `actual_engagement`, `expected_engagement`, `residual`, `residual_zscore`, `anomaly_category` (NORMAL/VIRAL/UNDERPERFORMED/DATA_QUALITY)
- `ml_trend_forecast`: `predicted_lower`, `predicted_upper` (Prophet 80% bands)
- `ml_hashtag_performance`: `pagerank`, `betweenness_centrality`, `community_id`, `community_size`, `community_label`

**New ML tables:**
- `warehouse.ml_calibration` — per-(class × bin × method) reliability points (raw vs isotonic)
- `warehouse.ml_model_runs` — per-(model, model_version) audit row with train/holdout metrics + params JSONB
- `warehouse.ml_backtest_summary` — counterfactual lift result + 95% bootstrap CI per run_id
- `warehouse.ml_backtest_posts` — per-holdout-post recommended vs actual slot + lift_pp + cohort size
- `warehouse.features_post` (Phase 3b.4) — wide-schema feature snapshot per (post_id, feature_set_version). Source for both reproducibility and drift detection. Raw categorical strings + numeric/PCA columns.
- `warehouse.ml_drift_log` (Phase 3b.4) — per-(drift_run_id, feature_name) drift metrics. PSI + KS for numerics, chi-square + new_categories detection for categoricals. Severity bands `stable`/`minor`/`significant`.

**New staging table:**
- `staging.post_nlp_features` — multilingual sentiment + 384-dim embedding (JSONB) + text stats. text_hash drives cache invalidation (re-infer only when post text changes). Lives in staging because it's per-post derived from cleaned text.

**NLP module ([etl/ml/nlp_features.py](etl/ml/nlp_features.py)):**
- Sentiment via `cardiffnlp/twitter-xlm-roberta-base-sentiment` (multilingual: Arabic/French/English, 3-class).
- Embeddings via `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` (384-dim, PCA-reduced to 5 components inside FeaturePipeline at training time so the projection is fit on train data only).
- **transformers must stay < 5.0** — 5.x misidentifies XLM-R's SentencePiece tokenizer as tiktoken format and crashes. Pin: `transformers>=4.46,<5`.
- The runner wraps the NLP step in try/except so a model-download failure or missing torch/transformers doesn't kill the pipeline; the engagement model degrades gracefully (NULL columns → zero-filled features).

**Counterfactual backtest ([etl/ml/backtest.py](etl/ml/backtest.py)):**
For each holdout post, the engagement model scans 168 candidate (day × hour) slots and picks the one that maximises predicted ER. The counterfactual ER is then anchored to OBSERVED outcomes from matched-cohort training posts (same platform + program + day_of_week + hour ± 1). Lift = (counterfactual − actual) in percentage points; aggregated with 95% percentile bootstrap CI. **Do not use pure model-vs-model lift** — it's circular. The matched-cohort design is what makes the chapter defensible.

Requires ≥50 fact rows — fewer rows is an early-return, not a failure.

**Bake-off + algorithm selection (Phase 3b — [etl/ml/bakeoff.py](etl/ml/bakeoff.py)):**
Each supervised model (`engagement`, `performance`, `impressions`) has a `_make_estimator(algorithm, ...)` factory that dispatches to one of several candidate algorithms. The bake-off engine trains every candidate × N repeats (default 5), evaluates on the same time-based holdout, logs every fit to MLflow, then applies a **multi-criteria rule chain** to pick a winner:
1. `NoiseMarginRule(metric, margin)` — drop algorithms whose holdout metric is worse than `best + margin`. Within-noise algorithms survive.
2. `ShapNativeRule()` — prefer algorithms with native TreeSHAP support (LightGBM/XGBoost/RF) over linear models that need KernelSHAP.
3. `InferenceLatencyRule()` — tie-break on per-sample inference time (1000-sample warmup + average).

The winner is written to [config/active_algorithm.yaml](config/active_algorithm.yaml) with a `_rationale` block (selector trace). The daily ETL DAG reads this file at the top of `_run_ml_predictions` and passes `algorithm=...` to each model's `train()` — so a new winner takes effect on the next pipeline run with **zero code deploys**. If the file is missing or unreadable, models fall back to their compiled-in default algorithm.

The bake-off itself runs in two places:
- **Manually** via `python -m etl.ml.bakeoff --model all --auto-promote-winner` (host or any container).
- **Weekly** via [dags/express_fm_bakeoff_dag.py](dags/express_fm_bakeoff_dag.py) — Monday 03:00 Africa/Tunis (3 hours before daily ETL). Self-correcting algorithm selection as the dataset grows; failures here don't block the daily DAG (warehouse keeps using the last successfully promoted choice). 30-min execution timeout, 1 retry @ 15min delay.

Why weekly cadence (not daily): algorithm choice should rarely flip — daily bake-offs make winners thrash on coin-flip noise at small dataset sizes.

**MLflow (Phase 3b — [etl/ml/mlflow_setup.py](etl/ml/mlflow_setup.py)):**
- **Tracking + Registry server** in [docker-compose.yml](docker-compose.yml) under service `mlflow`. SQLite backend (`mlflow_db` volume), local artifact store (`mlflow_artifacts` volume). Required CLI flags: `--serve-artifacts --artifacts-destination /mlflow/artifacts --allowed-hosts "*"`. The `--serve-artifacts` flag tells MLflow to proxy artifact reads/writes through its HTTP API so the client doesn't need filesystem access to the server-side artifact root (otherwise the client tries to write to `/mlflow/artifacts/<exp_id>` on its own filesystem and fails). `--allowed-hosts "*"` works around MLflow 3.x's DNS-rebinding protection that rejects non-localhost Host headers (env var doesn't apply; must be CLI).
- **Per-run logging:** every model's `train()` logs params + train/holdout metrics + the fit estimator as an artifact. The same metrics are persisted to `warehouse.ml_model_runs` so Power BI doesn't need to query MLflow.
- **Registered models + alias-based promotion:** `expressfm_engagement` / `expressfm_performance` / `expressfm_impressions` / `expressfm_anomaly` are registered each run. After every run, `promote_if_better(model_name, metric, direction)` compares the new version to whatever currently holds the `production` alias; if better, the alias is moved. First version always gets promoted (no baseline).
- **Local fallback:** if `MLFLOW_TRACKING_URI` is empty/unset, logging falls back to a local file store at `./mlruns/` and registry features are skipped (the runner doesn't crash). Useful for `run_pipeline.py` runs outside Docker.

**Feature store + drift monitoring (Phase 3b.4 — [etl/ml/feature_store.py](etl/ml/feature_store.py), [etl/ml/drift.py](etl/ml/drift.py)):**
- **`warehouse.features_post`** — wide-schema snapshot of every feature value for every post, keyed by `(post_id, feature_set_version)`. `feature_set_version` is the run's `model_version` so feature→prediction provenance is a single JOIN. Categorical columns stored as **raw strings** (NOT one-hot) — one-hot is a transform artifact and new categories would explode the column count. PCA embedding components (`emb_pca_0..4`) ARE stored because they're the model's input for semantic features and we want drift on them. `day_num` is derived inside `feature_store.persist_features` from `day_of_week` using the same `DAY_ORDER` mapping the FeaturePipeline uses, so the snapshot matches what the model actually saw.
- Why a separate table (vs reading staging on demand): (a) reproducibility — re-train any model on the exact historical feature values; (b) drift detection source. Wide schema means PSI/KS run in plain SQL without JSONB unwrapping.
- **`warehouse.ml_drift_log`** — one row per `(drift_run_id, feature_name)`. Every daily ML run compares its current `feature_set_version` against the **FIXED baseline** (the earliest version in `features_post` — never moves). Rolling baselines absorb slow drift over months and defeat the whole purpose. Operator rebaseline = `DELETE FROM features_post WHERE feature_set_version = <oldest>` and the next run picks a new anchor.
- **How drift is computed** — three statistical tests, chosen per feature type:
  - **PSI** (Population Stability Index) on numerics. 10 quantile bins from baseline. Bands: `<0.10` stable, `0.10-0.25` minor, `>0.25` significant. Industry-standard.
  - **KS** (Kolmogorov-Smirnov 2-sample) on numerics. Sensitive to shape changes PSI misses when means align. Used as secondary signal — borderline-stable PSI gets upgraded to minor when KS p-value < 0.01.
  - **Chi-square goodness-of-fit** on categoricals. PSI on a fast-moving categorical (e.g. program with new shows added) overstates drift because new categories hit zero-baseline bins. New categories are detected separately and stored in `notes.new_categories` JSONB.
- **Warn-only by design** — significant drift logs loudly and surfaces in `notify_success`'s drift block + XCom, but doesn't fail the DAG. Drift is for *visibility*, not gating: the operator decides whether to retrain / rebaseline / investigate. Quality gates still hard-fail on data integrity violations (`ML_OUTPUT_ASSERTIONS`).
- **Where the orchestrator lives** — `etl/ml/drift.run_drift_check(conn, current_version=)` is the entry point used by both the DAG task and standalone scripts. The DAG calls it from the `drift_monitor` task between `ml_predictions` and `quality_gate`.

### Orchestration

Two DAGs, intentionally separated so a bake-off failure can't take down the daily pipeline:

**[dags/express_fm_etl_dag.py](dags/express_fm_etl_dag.py) — daily 06:00 Africa/Tunis** (timezone pinned via `pendulum.datetime(..., tz="Africa/Tunis")`):
```
start → test_db_connection → extract_and_load → transform → ml_predictions → drift_monitor → quality_gate → notify_success → end
```
The `quality_gate` task runs **AFTER** `ml_predictions` and `drift_monitor` (was before in an earlier design that duplicated `transform.run()`'s own warehouse assertions). It validates the **ML output layer** — every latest-model_version table is populated, no NULL `model_version`, prediction count matches `fact_post_metrics`, `ml_model_runs` got a row, **`features_post` got a row per fact for this version**. Catches the silent-failure mode "ml_predictions completed without raising but no rows actually landed in ml_*". The `drift_monitor` task (Phase 3b.4) runs PSI/KS/chi-square between the just-persisted feature snapshot and the fixed baseline (first version in `features_post`); WARN-only by design — significant drift surfaces in `notify_success` but doesn't halt the pipeline. Per-task `execution_timeout` is set; `test_db_connection` has aggressive retries (3 × 30s) for transient DB hiccups. The `notify_success` task prints a rich summary block: warehouse counts + per-model holdout metrics + active algorithms + MLflow tracking URL + drift summary.

**[dags/express_fm_bakeoff_dag.py](dags/express_fm_bakeoff_dag.py) — Monday 03:00 Africa/Tunis:** `start → run_bakeoff → notify_success → end`. Re-validates the algorithm choice for all three supervised models, writes winners to `config/active_algorithm.yaml`, logs every fit to MLflow. Failures here keep the daily DAG running on the last successfully promoted algorithms.

**Shared assertions module ([etl/quality_gate.py](etl/quality_gate.py)):** the single source of truth for both stages of validation:
- `WAREHOUSE_ASSERTIONS` — fact/dim consistency (FK integrity on `fact_hashtag_performance`, `reach ≤ impressions`, fact-count vs non-deleted staging count, no null platform_id/program_id/title in facts). Imported and run by `transform.run()` — raises before ML even starts. Also imported by `etl/transform.py:ASSERTIONS` which appends one transform-stage-specific warn-only check ("Unknown city").
- `ML_OUTPUT_ASSERTIONS` — latest model_version populated for each `ml_*` table, no null `model_version`, engagement-prediction count matches `fact_post_metrics`. Imported and run by the DAG's `quality_gate` task post-ML.
- `run_assertions(conn, assertions, warn_only=)` and `assert_clean(conn, assertions, stage_label=)` helpers used by both call-sites.

When changing the warehouse schema or adding a new ML table, edit `etl/quality_gate.py` — **never** add assertions inline in the DAG or transform module again.

**Docker stack ([docker-compose.yml](docker-compose.yml))** — six service families:
- `airflow-db` (Postgres 16, internal-only) — Airflow metadata
- `expressfm-db` (Postgres 16, host port **5433**, container port 5432) — warehouse. Inside containers: `expressfm-db:5432`; from host: `localhost:5433`. The port split avoids clashing with a local Postgres on 5432.
- `airflow-scheduler` + `airflow-webserver` + `airflow-init` — built from [Dockerfile](Dockerfile) (Airflow 2.9.2 base). Image: `ademblggg/expressfm:latest`. System packages include `libgomp1` (OpenMP runtime — required by both `lightgbm` and `xgboost` native shared libraries; absent from the Airflow base image). Python deps: CPU-only torch installed FIRST from `download.pytorch.org/whl/cpu` to skip ~1 GB of CUDA libraries, then `requirements.txt`.
- `mlflow` — Phase 3b tracking + registry. SQLite backend in volume `mlflow_db`, artifacts in volume `mlflow_artifacts`. Exposed on host port **5000**.
- `n8n` — workflow automation (Phase 4-late). Stock `n8nio/n8n:latest`, SQLite at `/home/node/.n8n` (volume `n8n_data`), exposed on host port **5678**. Starter workflow + setup in [n8n/README.md](n8n/README.md). Sits orthogonal to the data pipeline — both DAGs' `on_failure_callback` POST to `http://n8n:5678/webhook/airflow-failure` via [etl/notifications.py](etl/notifications.py); n8n writes the alert to `staging.pipeline_alerts`. If n8n is down or unreachable the helper swallows the error so the callback never raises.
- `prometheus` + `grafana` — live observability for the API serving layer (Phase 4-late). Prometheus scrapes `api:8000/metrics` every 15s (config: [observability/prometheus.yml](observability/prometheus.yml)); Grafana on host port **3001** (NOT 3000 — that's the web app) auto-provisions the Prometheus datasource + the "Express FM API — Live" dashboard from [observability/grafana/dashboards/expressfm-api.json](observability/grafana/dashboards/expressfm-api.json). The FastAPI is instrumented via [app/api/metrics.py](app/api/metrics.py) — standard HTTP series + project-specific counters (`expressfm_predictions_total`, `expressfm_model_loads_total`, `expressfm_gemini_calls_total`, `expressfm_news_fetch_seconds`) and a `expressfm_active_model_version_info` gauge that surfaces the currently loaded MLflow `@production` version.

`docker compose down -v` wipes `airflow-db`, `mlflow_db`, `n8n_data`, `prometheus_data`, AND `grafana_data` volumes (you lose any UI-edited workflows/dashboards that weren't re-exported to the committed JSON); warehouse data in `expressfm-db` is on its own volume and survives.

## Conventions

- **Module sys.path hack**: each `etl/*.py` prepends the project root via `sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))` so modules work both as `python -m etl.foo` and when imported from `run_pipeline.py`/Airflow. Keep this pattern when adding new modules.
- **Run modules with `python -m etl.module`**, not `python etl/module.py` — the latter breaks relative imports.
- **Single DB connection helper**: never instantiate `psycopg2.connect` directly outside `etl/db.py` (the one exception is `scripts/reset_database.py`, which has to connect to the `postgres` system DB before `expressfm` exists). New batch inserts should go through `execute_values` from `etl/db.py`.
- **Star schema is the contract with Power BI**: relationships and DAX measures are documented in [README.md](README.md). Changing a fact or dimension key breaks the `.pbix` file — bump the schema "v" comment in `transform.py` and update the migration block.
- **`config/settings.py` is the single tuning surface** — environment-driven, with sensible defaults. Add new tunables here, not as module-level constants in `etl/`.
- **All `ml_*` DDL lives in [etl/ml/ddl.py](etl/ml/ddl.py)** — never `CREATE TABLE` inside a model module. `scripts/init_db.py` is the single owner that calls `init_staging() → init_warehouse() → init_ml()`. Migrations are idempotent `ALTER … IF NOT EXISTS` or `DO $$ … END $$` blocks; append to `ML_MIGRATIONS` in chronological order, never edit historical entries. `DROP TABLE IF EXISTS` migrations are fine for orphaned tables (e.g. `ml_predictions`, `ml_features` — relics of the pre-Phase-3a monolith, removed in a migration).
- **Honest holdout discipline:** any new ML model added to `etl/ml/models/` MUST take a `train_df` / `test_df` separation from `splits.time_based_split()`. Fit on `train_df` only; report holdout metrics via [etl/ml/metrics.py](etl/ml/metrics.py) with `prefix="holdout_"`. Persist via [writers.record_model_run()](etl/ml/writers.py) into `warehouse.ml_model_runs`. If a future contributor uses `cross_val_score(cv=5)` on temporal data, reject it on review.
- **Quality assertions are centralised** in [etl/quality_gate.py](etl/quality_gate.py) (`WAREHOUSE_ASSERTIONS` + `ML_OUTPUT_ASSERTIONS`). Both `etl/transform.py` and the DAG's `quality_gate` task import from here — never inline SQL assertions in either file. Adding a new check = editing one file.
- **Algorithm selection is data, not code** — `config/active_algorithm.yaml` is committed to git and drives `_run_ml_predictions` in the DAG. Edit the YAML to manually override; let the weekly bake-off DAG rewrite it for automated selection. Never hard-code an algorithm choice inside `etl/ml/models/*.py` — add it to `_make_estimator()` + register it in `etl/ml/bakeoff_specs.py`.
- **Pluggable algorithm pattern in models:** every supervised model exposes a `_make_estimator(algorithm: str, ...)` factory. Train signature is `train(df, algorithm=None, ...)`; `None` means "use the package-level default". When adding a new algorithm, also add a candidate entry to the relevant `*_BAKEOFF` spec in [etl/ml/bakeoff_specs.py](etl/ml/bakeoff_specs.py) so the weekly DAG considers it.
- **n8n is operational glue, not a data engine.** Workflows live in [n8n/workflows/](n8n/workflows/) as importable JSON; the n8n container's own SQLite is the source of truth at runtime, so edits made in the UI must be re-exported (Workflow → ⋯ → Download) and committed if you want them reproducible across rebuilds. All Airflow → n8n routing goes through `etl/notifications.py:post_failure_to_n8n()` — never add inline `requests.post` calls in DAG callbacks (a callback that raises loops forever). The webhook URL is env-driven (`N8N_WEBHOOK_URL_FAILURE`); blank value disables routing without code changes.

## Recent significant changes (2026-05)

**Phase 0 — ETL hardening (commits `5b8cf36..1db52d6`)**
- 9-pass quality engine (KPIs intentionally live in Power BI DAX, not Python)
- Severity model (`INFO`/`WARN`/`ERROR`) on every audit entry
- Pydantic source-boundary validation ([etl/schemas.py](etl/schemas.py))
- Per-platform IQR outlier fences with interpolated quartiles
- Hashtag fact delete-sync rewritten as re-aggregation via `NOT EXISTS`
- Quality gate now raises (was silent log)
- Recomputed rates (`er_by_reach`, `er_by_impressions`, `ctr_computed`) persisted to staging
- `dim_date` seeded for 2020-01-01..2030-12-31 (4,018 rows)
- Batch CSV upserts via `execute_values`; `pipeline_runs` record guaranteed on early failure
- 44 unit tests for `etl/data_quality.py`

**Phase 3a — ML quality upgrade — COMPLETE (commits `b0a16f0..54e3729`, 9 steps)**

| Step | Commit | What it adds |
|---|---|---|
| 1. Foundation refactor | `b0a16f0` | `etl/ml/` package, time-based holdout, composite-PK history-preserving writes, `ml_model_runs` |
| 4. Conformal + LightGBM | `085987d` | MAPIE Split-Conformal Regressor, distribution-free 80% intervals, ~88% empirical coverage |
| 5. Residual anomaly | `dac8fba` | Reuses engagement model, categorises into VIRAL/UNDERPERFORMED/DATA_QUALITY |
| 9. Isotonic calibration | `da9db50` | RF + FrozenEstimator-based calibration, per-bin reliability data in `ml_calibration`, ECE reduced ~15% |
| 10. SHAP | `cbbf1f9` | TreeExplainer per prediction, top-5 features stored as JSONB |
| 7. Hashtag graph | `71dd33b` | PageRank, betweenness, Louvain communities on hashtag co-occurrence (e.g. `#tunisie` betweenness = 0.93) |
| 8. NLP features | `e99b5f8` | Multilingual sentiment + 384-dim sentence embedding (PCA(5)), cached by text_hash |
| 6. Prophet trend | `972aab6` | Replaces linear Ridge; per-(platform, program) Prophet with Tunisian Ramadan + civil holidays + 80% bands |
| 11. Counterfactual backtest | `54e3729` | Matched-cohort lift analysis, bootstrap 95% CI, written to `ml_backtest_summary` + `ml_backtest_posts` |

**Test count after Phase 3a:** 94 (47 data quality + 47 ML covering splits, features, metrics, calibration, anomaly categorisation, graph features, NLP helpers, Tunisian holidays, backtest bootstrap + cohort lookup).

**Phase 3a pinned deps** in [requirements.txt](requirements.txt):
- `lightgbm==4.6.0`, `mapie==1.4.0`, `shap==0.51.0`, `networkx==3.6.1`, `prophet==1.3.0`
- NLP stack: `torch>=2.10,<3`, `transformers>=4.46,<5` (5.x has an XLM-R tokenizer regression — do not upgrade), `sentence-transformers==5.5.0`, `sentencepiece==0.2.1`

**Phase 3b — MLOps wrap — COMPLETE (Docker MLflow + multi-algorithm bake-off + two-DAG architecture)**

| Step | What it adds |
|---|---|
| 3b.1 | MLflow tracking helper ([etl/ml/mlflow_setup.py](etl/ml/mlflow_setup.py)); engagement model logs params + metrics + fit estimator |
| 3b.2 | All four supervised models log to MLflow; `promote_if_better` moves `production` alias on improvement; first version auto-promoted |
| 3b.3 | MLflow service in [docker-compose.yml](docker-compose.yml) — SQLite backend (`mlflow_db` vol), local artifacts (`mlflow_artifacts` vol), `--serve-artifacts --allowed-hosts "*"`. Airflow image rebuilt with CPU-only torch (saves ~1.5 GB) + `libgomp1` system package (required by lightgbm/xgboost native libs; absent from Airflow base) |
| B++ bake-off | [etl/ml/bakeoff.py](etl/ml/bakeoff.py) — N-repeat × M-algorithm grid, multi-criteria selector (NoiseMargin → ShapNative → InferenceLatency), auto-writes `config/active_algorithm.yaml`. Weekly DAG ([dags/express_fm_bakeoff_dag.py](dags/express_fm_bakeoff_dag.py)) runs Monday 03:00 Africa/Tunis |
| Daily DAG cleanup | `quality_gate` moved AFTER `ml_predictions` and repurposed to ML output validation (uses `ML_OUTPUT_ASSERTIONS`); shared `etl/quality_gate.py` module; `pendulum`-pinned tz; per-task `execution_timeout`; enriched `notify_success` (model_version + active algorithms + holdout metrics + MLflow URL) |
| Orphan cleanup | `warehouse.ml_predictions` (0 rows) and `warehouse.ml_features` (49 stale rows) dropped via `ML_MIGRATIONS`. Both were pre-Phase-3a relics — old monolith's combined predictions table + static feature snapshot |
| 3b.4 Feature store + drift | [etl/ml/feature_store.py](etl/ml/feature_store.py) writes wide-schema feature snapshots to `warehouse.features_post` per `(post_id, feature_set_version)`. [etl/ml/drift.py](etl/ml/drift.py) computes PSI + KS + chi-square against the FIXED baseline (first version ever persisted) and writes to `warehouse.ml_drift_log`. New `drift_monitor` task in daily DAG between `ml_predictions` and `quality_gate` (warn-only). 2 new `ML_OUTPUT_ASSERTIONS` ensure feature_post parity with `fact_post_metrics`. Enriched `notify_success` summary block lists drifting features. |

**Phase 3b pinned deps** added to [requirements.txt](requirements.txt):
- `mlflow==3.12.0` (also forces `pandas>=2.3,<3` — mlflow 3.12 doesn't support pandas 3 yet)
- `xgboost>=2,<4` (second algorithm option in the bake-off; sklearn-style API, TreeSHAP-compatible)
- `scipy` (already present transitively via scikit-learn) — used by [etl/ml/drift.py](etl/ml/drift.py) for `stats.ks_2samp` + `stats.chisquare`.

**Test count after Phase 3b.4: 126** (109 + 17 new covering PSI canonical cases, KS pvalue gradient, chi-square + new-category detection, severity classification edge cases).

**Where the outputs are consumed:**
- **Power BI (`DashboardPFE.pbix`)** — retrospective analytics. Connect to `localhost:5433` and consume the new columns: conformal bands on engagement predictions, SHAP drill-through JSONB, reliability diagrams (`ml_calibration`), anomaly categories, Prophet forecast bands, hashtag communities, backtest lift cards. To avoid the historical-version NULL artifact in Navigator preview, either filter to `MAX(model_version)` in Power Query or build a `vw_ml_*_latest` view per table.
- **MLflow UI** — `http://localhost:5000`. Per-run params/metrics/artifacts, registered models with `production` alias, bake-off comparison runs grouped by experiment.
- **Web app (Phase 4, not yet built)** — predictive + interactive. FastAPI loads the model via `models:/expressfm_engagement@production` (no code change needed when the bake-off promotes a new algorithm). NOT Streamlit — target is a polished EY-themed Next.js / Reflex front-end for the defense demo.

**Phase 1 — Real API ingestion: DROPPED** (no client credentials for Express FM accounts). Frame in thesis as "deferred pending credential access"; the architecture is connector-agnostic so a future Meta/LinkedIn/YouTube connector is a localised swap. See [PFE upgrade plan memory](C:/Users/ademb/.claude/projects/c--Users-ademb-Desktop-PFE-Social-Media-BI-Project/memory/pfe-upgrade-plan.md) for the full revised plan.

**Next: Phase 4 — EY-themed FastAPI service (loads `models:/expressfm_engagement@production` from MLflow) + polished Next.js / Reflex front-end exposing "score this draft post" (SHAP explain) and "best slot for this content" (counterfactual recommender) endpoints. The defense demo.**

**Phase 4 — Inference API + Web app + Editorial AI — SHIPPED (2026-05)**

| Commit | What landed |
|---|---|
| Phase 4.1–4.6 (multiple) | FastAPI `app/api/` loading `models:/expressfm_engagement@production` at startup; endpoints `/score`, `/recommend`, `/model-info`, `/categories`, `/health`, `/refresh-model`. Next.js 14 web app at `app/web/` with pages: Score, Best time (was "Best slot"), Studio (AI drafts from news), News, Assistant (chat). EY-themed Tailwind + react-markdown for LLM output. |
| Phase 4.7 (`ebb78d7`) | Gemini 2.5 Flash via the new `google-genai` SDK. Editorial AI assistant grounded in (1) live Express FM context block (programs, platforms, top slots, recent viral posts) and (2) latest Tunisian RSS news (Business News / Webdo / Kapitalis / Mosaïque FM via `feedparser` + `httpx` + `beautifulsoup4`). Studio generates platform-tuned drafts + a long-form Markdown article. |
| `c36d46c` | Article scraper rewritten "first-match-wins → best-match-wins" (Kapitalis bodies now extract correctly; Mosaïque FM honestly reports JS-rendered). Shared `Markdown` component with EY palette. Sharper prompts. |

**Phase 4-late — Ops & polish — SHIPPED (2026-05)**

| Commit | What landed |
|---|---|
| `ad3fb07`, `e4bcb28` | **n8n workflow automation** in [docker-compose.yml](docker-compose.yml) (host port **5678**) + [n8n/README.md](n8n/README.md). Both DAGs' `on_failure_callback` POST to `http://n8n:5678/webhook/airflow-failure` via [etl/notifications.py](etl/notifications.py) → n8n writes to `staging.pipeline_alerts`. Workflow JSON committed at [n8n/workflows/airflow_failure_alert.json](n8n/workflows/airflow_failure_alert.json). Setup is **manual via the n8n UI** (first-visit owner-account wizard + Postgres credential + workflow import + publish). One known gotcha documented in the README: the imported Postgres node auto-fills the `id` PK with `0` and must be deleted manually or every insert after the first one fails with a duplicate-key error. |
| `0b06556`, `9493d4b`, `5a5f533` | **Complete CI/CD** in `.github/workflows/`. `ci.yml` — pytest matrix (Python 3.11 + 3.13), ruff, web `next lint`+`tsc --noEmit`, matrix Docker build (airflow + api + web Dockerfiles in parallel with per-image GHA cache scopes). `model-report.yml` — on PRs touching `etl/ml/**`/`data/**` spins up a throwaway Postgres service container, runs the full init → extract_load → transform → engagement-only training via [scripts/ci_train_engagement.py](scripts/ci_train_engagement.py), posts the holdout MAE/coverage/R²/interval-width to the PR as a CML comment, uploads `metrics.json` as a 30-day artifact. `release.yml` — `workflow_dispatch` only, builds + pushes `ademblggg/expressfm:<tag>` to Docker Hub (needs `DOCKERHUB_USERNAME` + `DOCKERHUB_TOKEN` repo secrets). Also fixed a **silent `.gitignore` shadow bug**: line 23 had `lib/` (intended for Python setuptools artifacts) without a leading slash, which excluded `app/web/lib/api.ts` + `app/web/lib/utils.ts` from every commit since the web app was added — local dev never noticed because files existed on disk; CI's fresh checkout was the first env to surface the breakage. Fix anchors **all** Python distribution-artifact globs (`/lib/`, `/build/`, `/dist/`, `/var/`, etc.) to the repo root so they can't shadow same-named sub-trees. |
| `300595d`, `f02ce01` | **Prometheus + Grafana** for live API observability. Prometheus on host port **9090**, Grafana on **3001** (NOT 3000 — that's the web app). FastAPI instrumented via [app/api/metrics.py](app/api/metrics.py) using `prometheus_fastapi_instrumentator` — standard HTTP series + 5 project-specific metrics (`expressfm_predictions_total{endpoint}`, `expressfm_model_loads_total{outcome}`, `expressfm_active_model_version_info{model_version,algorithm}` gauge that surfaces the currently loaded MLflow `@production` model, `expressfm_news_fetch_seconds{endpoint}` histogram, `expressfm_gemini_calls_total{endpoint,outcome}` with outcomes `success`/`api_key_missing`/`malformed`/`upstream_error`). Grafana auto-provisions the Prometheus datasource + the 9-panel "Express FM API — Live" dashboard from [observability/grafana/dashboards/expressfm-api.json](observability/grafana/dashboards/expressfm-api.json). **Dual scrape targets** (`api:8000` for container mode, `host.docker.internal:8001` for host-mode dev) so switching dev modes doesn't need a config change. **Two follow-up bugs fixed in `f02ce01`**: pinned `uid: prometheus` on the auto-provisioned datasource (Grafana was hashing it to `PBFA97CFB590B2093`, breaking every dashboard query); added `load_dotenv()` at FastAPI startup (the project had `python-dotenv` as a dep but nothing actually called it, so `GOOGLE_API_KEY` only worked when manually exported in the shell session before uvicorn launch). |
| `ca578ba` | **Gemini retry with exponential backoff** in [app/api/ai/gemini_client.py](app/api/ai/gemini_client.py). 3 attempts with 1.5s/3s/6s baselines + ≤50% jitter, retryable iff exception message contains `UNAVAILABLE`/`503`/`RESOURCE_EXHAUSTED`/`429`/`INTERNAL`/`500`. Non-retryable failures (bad API key, content blocked) raise immediately. Gemini 2.5 Flash returns 503 during peak hours every few minutes — without this the user saw raw 500 toasts that looked like our bug. |
| Polish pass | EY brand mark integrated at [app/web/public/ey-logo.png](app/web/public/ey-logo.png) (Next.js `<Image>` in [app/web/app/layout.tsx](app/web/app/layout.tsx) on a yellow tile for contrast). Admin links (MLflow + Airflow) removed from public nav — they're operator-only. Studio→Score hand-off **bug fixed**: ScoreForm now accepts an optional `prefill` prop, score page reads `?prefill=<JSON>` from URL and pre-populates the form (was broken since the studio shipped). Client-facing copy scrubbed of technical terms: "Best slot" → "Best time", "AI assistant" → "Editorial assistant", "Matched-cohort reference" → "Similar past posts", "Holdout MAE" → "Average error margin (pp)", "Express FM warehouse" → "Express FM analytics", LLM citation tags `(warehouse)` removed from prompts.py with explicit "no internal labels in answers" rule in the chat system prompt + two worked few-shot examples showing natural editorial-voice citations. |

**Docker stack final state (six service families):** see the "Docker stack" block above. URLs all colocated in the Commands block (lines 47–52). `docker compose down -v` wipes `airflow-db`, `mlflow_db`, `n8n_data`, `prometheus_data`, AND `grafana_data` volumes; warehouse data in `expressfm-db` is on its own volume and survives.

**Phase 5 — Auth, admin, email verification — SHIPPED (2026-05)**

Gated the entire web app behind login/signup with admin approval. Self-contained — no external IdP, no JWT library, no third-party auth service.

| Commit | What landed |
|---|---|
| `35df647` | **Auth foundation:** `app/api/auth/` package — [schema.py](app/api/auth/schema.py) (CITEXT-backed `auth.users` + `auth.sessions` + idempotent `ensure_auth_schema()` called at FastAPI startup + bootstrap admin from `BOOTSTRAP_ADMIN_EMAIL`/`PASSWORD` env, only inserts if missing — re-hashing on every boot would let anyone with shell access to .env take over), [service.py](app/api/auth/service.py) (passlib initially), [routes.py](app/api/auth/routes.py) (`/auth/signup`/`/login`/`/logout`/`/me` + `/admin/pending`/`/admin/approve/:id`/`/admin/reject/:id`), [deps.py](app/api/auth/deps.py) (`current_user`/`current_admin`/`optional_user` `Depends`). Web pages: `/login`, `/signup`, `/admin`. `AuthProvider` context + `ProtectedRoute`/`AdminRoute` wrappers ([app/web/lib/auth-context.tsx](app/web/lib/auth-context.tsx), [app/web/components/AuthGate.tsx](app/web/components/AuthGate.tsx)). Cookie: `expressfm_session` HttpOnly, SameSite=lax, Secure via `COOKIE_SECURE` env, ~43-char URL-safe token; DB only stores SHA-256 hash so a read-leak can't be turned into a valid cookie. 7-day TTL with `last_used_at` bumped on every authenticated request (active = stays alive, idle still expires). |
| `2295772` | **Drop passlib, use bcrypt directly:** passlib 1.7 reads `bcrypt.__about__.__version__` which bcrypt 5.x removed → crash on first hash. bcrypt's own API is small and stable; the abstraction wasn't earning its keep. New deps: `bcrypt>=4,<6`, `python-multipart>=0.0.20,<1`, `email-validator>=2,<3` (the last one backs pydantic's `EmailStr` — without it, importing any auth schema fails at startup). Explicit 72-byte input limit because bcrypt silently truncates past 72 bytes (two different passwords would collide). |
| `49e00be` | **Ops fixes:** `GOOGLE_API_KEY` added to the `api` service env block in [docker-compose.yml](docker-compose.yml) (was only working when manually exported pre-uvicorn — root cause was the AI endpoints lived in a separate container that never saw the host's loaded `.env`). DDL splitter in `ensure_auth_schema()` now strips + filters statements properly so SQL `--` comments containing semicolons don't break the `.split(";")` execute loop. |
| `e213ddf` | **Email verification + admin user mgmt + login captcha + UI polish.** Adds two new tables: `auth.pending_signups` (email + password_hash + 6-digit code_hash + 30-min TTL + 5-attempt cap; user row NOT created until code verified — failed signups never pollute `auth.users`) and `auth.password_reset_tokens` (1-hour TTL, one-time use, SHA-256-hashed token). Flow: POST `/auth/signup` → pending_signups + email code → POST `/auth/verify-email` → real user created with `email_verified=true,status=pending` → admin sees them in `/admin/pending` → approve. **Graceful demo mode:** if SMTP is unconfigured (`smtp_configured()` returns False), signup skips the code flow and auto-verifies. New endpoints: `/auth/verify-email`, `/auth/resend-verification`, `/auth/forgot-password`, `/auth/reset-password`, `/auth/config` (front-end reads to render captcha widget + verification UI conditionally). Admin: `/admin/users` (full directory), `/admin/block/:id`, `/admin/unblock/:id`, `DELETE /admin/user/:id` — block/reject deletes the user's sessions so they're kicked immediately, not at cookie expiry; admin can't block/delete themselves; bootstrap admin (from `BOOTSTRAP_ADMIN_EMAIL`) protected from deletion. **reCAPTCHA v3** ([app/api/auth/captcha.py](app/api/auth/captcha.py)) — fails closed on network errors, no-op when `RECAPTCHA_SECRET` unset (dev convenience), site key exposed via `NEXT_PUBLIC_RECAPTCHA_SITE_KEY` baked into the web bundle at build time. **SMTP** ([app/api/auth/email.py](app/api/auth/email.py)) — Gmail SMTP via app-password (STARTTLS on 587), EY-branded HTML templates in [app/api/auth/templates/](app/api/auth/templates/) (`verification.html`, `admin_notify.html`, `password_reset.html`), every send wrapped in try/except → email failure never blocks auth flow. Web: `/verify-email`, `/forgot-password`, `/reset-password` pages; admin page becomes two-tab (pending + all users with block/unblock/delete + status pills). |

**Phase 5 polish (commits `9dda4bd`, `b47b7cc`, `87b803f`, `b204280`):** `/about` page added as a quarantine zone for technology copy (model algorithm, registered name, holdout MAE %, calibration coverage %) so the main nav reads as a clean editorial tool — the rest of the app no longer leaks internals. Header reduced to **brand-only** (bigger EY logo, "Express FM" text label dropped). [Dockerfile.web](Dockerfile.web) now `COPY`s `public/` into the runtime stage (was missing → broken `<Image>` 404s); `node_modules` + `.next` added to `.dockerignore` to stop bloating build context.

**Phase 5 new env vars** (all optional; see [.env.example](.env.example)):
- `BOOTSTRAP_ADMIN_EMAIL` / `BOOTSTRAP_ADMIN_PASSWORD` — creates the first admin at startup if missing
- `SESSION_TTL_HOURS` (default 168) / `COOKIE_SECURE` (default false in dev, set true behind HTTPS)
- `RECAPTCHA_SECRET` + `NEXT_PUBLIC_RECAPTCHA_SITE_KEY` — blank disables CAPTCHA
- `SMTP_HOST` / `SMTP_PORT` / `SMTP_USER` / `SMTP_PASSWORD` / `SMTP_FROM_NAME` / `SMTP_FROM_EMAIL` — blank disables email + auto-verifies signups (demo mode)
- `ADMIN_NOTIFICATION_EMAIL` — receives "new verified signup awaiting approval" emails
- `PUBLIC_WEB_URL` (default `http://localhost:3000`) — used to build the password-reset link in emails

All wired into the `api` service in [docker-compose.yml](docker-compose.yml).

**Phase 5.1 — Auth-flow hardening (commit `e46d038`, 2026-05-18):** debugging session that surfaced four real bugs in the password-reset chain plus an email-rendering issue, all now fixed.

| Fix | Detail |
|---|---|
| EY logo in emails | All three templates ([verification.html](app/api/auth/templates/verification.html), [password_reset.html](app/api/auth/templates/password_reset.html), [admin_notify.html](app/api/auth/templates/admin_notify.html)) referenced `<img src="data:image/svg+xml;base64,…">`. **Gmail strips SVG entirely** as a security policy; Outlook desktop doesn't render SVG either. Switched to **CID inline attachment**: bundled [ey-logo.png](app/api/auth/templates/ey-logo.png) (24 KB) into the templates dir, [email.py:_send](app/api/auth/email.py) loads the bytes once at import and calls `html_part.add_related(..., cid="ey-logo")` on every outgoing email so the HTML's `<img src="cid:ey-logo">` resolves to a multipart/related inline image — the only image-embed method that survives every major email client. |
| `/auth/forgot-password` dead-end for unverified signups | Route silently no-op'd when an email wasn't in `auth.users`, so users stuck in `auth.pending_signups` (signed up but never entered the 6-digit code, or the code expired) had no path forward — they couldn't log in AND couldn't reset, with no signal why. Route now queries `auth.pending_signups` in the `else` branch; if a pending row exists, it rotates a fresh verification code and re-sends the verification email so the user can complete signup naturally. External 200 response stays generic ("If the email is registered…") to preserve the anti-enumeration design. |
| `/reset-password` redirected to `/login` | [AppShell.tsx](app/web/components/AppShell.tsx) `PUBLIC_PATHS` set listed `/login`, `/signup`, `/verify-email`, `/forgot-password` — but **not** `/reset-password`. So when an unauthenticated user clicked the email reset link, the `<Gate>` saw `status === "anonymous"` and `window.location.replace("/login")` fired before the page could render. Added `/reset-password` to the set. |
| `useSearchParams()` static-prerender error | After adding the route to PUBLIC_PATHS the web build failed: Next.js 14 needs `useSearchParams()` consumers wrapped in `<Suspense>` so the build can statically prerender the shell and hydrate the dynamic part client-side. Split the page into `ResetPasswordPage` (Suspense wrapper with "Loading…" fallback) and `ResetPasswordInner` (the form). |
| `api.resetPassword` called with wrong arg shape | [reset-password/page.tsx](app/web/app/reset-password/page.tsx) called `api.resetPassword({ token, password })` but the wrapper signature is `(token: string, password: string)`. Backend received `{"token": {token,password}}` and 422'd every submit. Fixed to positional args. Also rewrote the page to match the [login](app/web/app/login/page.tsx)/[forgot-password](app/web/app/forgot-password/page.tsx) visual language: EY logo header, shared `Card`/`Input`/`Button`/`Label` components, EY palette for the strength bar — dropped the slate-gradient background and yellow-gradient "Express FM × EY" header bar that didn't match anywhere else. |
| Reduced spam-flag risk on reset email | Removed the visible `http://localhost:…` URL block from [password_reset.html](app/api/auth/templates/password_reset.html); only the styled button remains, with a tiny "Trouble with the button? Open this secure link" fallback that doesn't echo the raw URL. Localhost links displayed verbatim are a textbook phishing signal Gmail quarantines aggressively. |

**Critical operational note from this session:** the `api` and `web` containers `COPY` their source into the image at build time (see [Dockerfile.api](Dockerfile.api), [Dockerfile.web](Dockerfile.web)) — they do NOT bind-mount the project root. So `docker compose restart api|web` does **not** pick up source code changes. You must `docker compose build api && docker compose up -d api` (or `web`). This bit twice in one session — first a route-logic change didn't take effect, then the entire `/forgot-password` form was running a pre-auth-work placeholder that did nothing but show the "Check your email" success screen without firing the fetch. Always rebuild after editing files under `app/api/` or `app/web/`.

**Phase 5.2 — News scraping: Mosaïque FM + Webdo drop (commit `e46d038`, 2026-05-18):**
- **Webdo removed** from [RSS_FEEDS](app/api/ai/news.py#L30) per editorial decision. Now scraping 3 sources: Mosaïque FM, Kapitalis, Business News.
- **Mosaïque FM article bodies now extract successfully.** Their site is a Next.js app — the article view ships as an HTML shell whose `<body>` only contains `<div id="__next">` boilerplate (no `<p>` tags), so the BeautifulSoup selector loop returned `""` for every article and the studio fell back to "title only". The fix is to parse `<script id="__NEXT_DATA__">…</script>` (the server-side hydration JSON Next.js embeds in every initial response) and pull the body field directly — no headless browser needed. Mosaïque puts the full HTML body at `props.pageProps.pagedata.article.description` (their CMS reuses one field for both summary and body). New helper [_extract_from_next_data](app/api/ai/news.py) tries this BEFORE the existing CSS-selector loop; falls through cleanly if the site isn't Next.js or none of the known body paths resolves. The probe list [_NEXT_DATA_BODY_PATHS](app/api/ai/news.py) is a tuple of dotted key-paths — adding another Next.js publisher later is one new entry, no code changes. Tested live: a Mosaïque article previously returning `""` now returns 1243 chars of real Arabic body.
- **Why not Playwright/Puppeteer:** would've added ~300 MB to the api image and 3-5s/article latency. The `__NEXT_DATA__` trick is zero-cost because the hydration JSON is *already* in the response we're fetching for the selector pass.

**Phase 5.3 — CI lint cleanup (commit `907e518`, 2026-05-18):** the `ruff` job in [.github/workflows/ci.yml](.github/workflows/ci.yml) had been failing red on every push since Phase 5 landed because no one was running `python -m ruff check .` locally before push. 60 errors accumulated across the auth package — mostly noise (40× `W293` blank-line-whitespace, 8× `UP017` `datetime.timezone.utc` → `datetime.UTC` for Py 3.11+, 5× `W291`, 2× `F541` empty f-strings, 1× `F401` unused import) but two **substantive** `B904` violations in [routes.py](app/api/auth/routes.py) where `except ValueError: raise HTTPException(...)` swallowed the original exception — fixed with `... from exc` so the 409 chain preserves the underlying cause and tracebacks distinguish a legitimate email-collision from a buried bug. All 126 tests still passed after the auto-fix (ruff's safe lints don't touch semantics). **Operational habit going forward:** run `python -m ruff check . --fix` before committing anything under `app/api/`, `etl/`, or `scripts/` — the auto-fixer handles ~85% of typical lints and the remaining ones (B904, W291 inside string literals) take seconds to resolve manually.

**Phase 6 — Power BI refresh — IN PROGRESS (2026-05-19)**

The `.pbix` predates Phase 3a/3b. Refreshing page-by-page; all measures + visual configs land in [docs/POWERBI_DAX_MEASURES.md](docs/POWERBI_DAX_MEASURES.md) (single source of truth — paste any measure from there directly into Power BI).

**Setup decisions** (one-time, baked into the .pbix):
- **Import mode** (not DirectQuery) — defense demo must survive a Docker hiccup; pipeline runs daily so "live" data buys nothing.
- **Power Query filter on all `ml_*` tables EXCEPT `ml_model_runs` / `ml_backtest_*` / `ml_drift_log`** — keeps only `model_version = List.Max(model_version)` (or `feature_set_version` for `features_post`). `List.Max` recalculates on every refresh, so new pipeline runs are picked up automatically with zero manual touching. Reason: ML tables use composite `(post_id, model_version)` PKs and accumulate generations by design (Phase 3a/3b architecture); without the Power Query filter, dashboards would average across every historical model.
- **`PostDate` calculated column on `fact_post_metrics`** — `RELATED(dim_date[full_date])`. Used as the date slicer source on every page so the slicer's slider bounds match the actual data range (Jan 2024 – Apr 2026) without filtering `dim_date` (which must keep its full 2020-2030 seed range so the Prophet forecast page can project into future months).
- **4 model-table → fact relationships** added in Model view: `ml_engagement_predictions[post_id]`, `ml_performance_labels[post_id]`, `ml_anomaly_flags[post_id]` → `fact_post_metrics[post_id]` (many-to-one, single-direction); `ml_hashtag_performance[hashtag_id]` → `dim_hashtag[hashtag_id]`.

**ETL fix landed during the refresh:** [etl/data_quality.py](etl/data_quality.py) — `engagement_total` was 148M in the warehouse vs 165M from `likes+comments+shares+saves` (source `engagement_total` missing the `saves` component on older platform exports; the Engagement Mix donut summed to 165M, confirming the discrepancy). Two fixes both required:
1. `pass_logical_checks` (Pass 5) now **always** recomputes `engagement_total = likes + comments + shares + saves` (was previously only flagged on >5% mismatch, never corrected).
2. Post-outlier consistency rescue block re-derives `engagement_total` again after Pass 10's IQR capping. Without this second pass, `engagement_total` was in `OUTLIER_METRICS` and got capped down per-platform while the atomic counts stayed uncapped — leaving the stored total smaller than the sum of its parts. Verified after both fixes: warehouse stored 165,053,323 = sum-of-parts. All 44 tests still pass.

**Pages refreshed so far:**
- **Page 1 — Overview ✅** Header subtitle now derives min/max from `fact_post_metrics` (was reading the `dim_date` seed range, showing "Jan 2020 – Dec 2030"). 6 KPI cards (Total Posts, Total Engagements, Avg ER by Reach %, ML Model, Viral Detected, Underperformers); the 3 ML cards (positions 4-6) tease the predictive layer at first glance. Bottom row's "Posts Published per Month" replaced with **Top 5 Viral Posts table** sourced from `ml_anomaly_flags` (post title, platform, actual ER %, expected ER %, Z-score, date) — Top N filter on `post_id` by `[Anomaly Z-Score]` descending, visual-level filter `anomaly_category = "VIRAL"`. Real signal: top 5 posts have Z-scores 4.4-5.0σ above expected, content topics align with editorial intuition (special interviews, success stories, fundraising).
- **Page 2 — Platform Intelligence ✅** Adds a 5th `Predicted ER %` card next to the 4 per-platform ER cards. Replaced the radar chart with **Anomaly Distribution by Platform** (stacked column over `[Viral Count]` / `[Underperformed Count]` / `[Data Quality Count]` — Normal dropped so the anomaly slices are visible; YouTube dominates viral counts as expected for video content). Platform Performance Summary table enriched with `Predicted ER %` + `Avg Prediction Error %` (MAPE per post averaged per platform; values land at 38-40% — defensible as moderate per-post variance with preserved platform ranking and ~0.8pp conservative bias). Date slicer rebuilt on `PostDate` so the slider max is Apr 2026 (was Dec 2030). Added a **Clear Filters** reset button (Bookmark action — captures the "no selections" state with Data + Display + Current Page enabled in bookmark properties).
- **Page 3 — Programs & Content ✅** Program Performance Leaderboard enriched with the same `Predicted ER %` + `Avg Prediction Error %` columns (auto-slices per program via the `program_id` relationship — same pattern as Page 2). MAPE per program lands at 37-43%, consistent with the per-platform range. Added **Viral Share by Program** as a filtered donut (`[Viral Count]` only, programs as legend slices) — used a donut instead of stacked column because the page already had a leaderboard + 4 charts + filter row eating space. Donut shows Eco Mag at 20.5% of all viral posts, Startup Tunisia 18.5%, Tech Trends 18.3% — clear editorial signal. Existing measures audited and one fix landed: `Avg ER by Impressions %` was using `AVERAGEX` (per-post average), inconsistent with Page 1's `Avg ER by Reach %` aggregate methodology — replaced with the aggregate `SUM/SUM` pattern so small-N posts don't skew the result. `Content Score` (composite `(ER × 4) + (CTR × 3) + (log10(WH+1) × 3)`) needed no formula change — but now reads correctly because the ETL `engagement_total` fix made its ER component honest.

- **Page 4 — Audience & Hashtags ✅** Surfaces the Phase 3a step 7 **hashtag co-occurrence graph features** for the first time. Hashtag Performance Detail table enriched with `pagerank` / `betweenness_centrality` / `community_label` / `community_size` (new measures over `ml_hashtag_performance`). Added a **Hashtag Communities treemap** (`community_label` × `[Community Hashtag Count]`) showing the 4 auto-discovered Louvain clusters — #tunisie (16 hashtags), #businesstn (9), #techtn (6), #media (4). Key finding: **#tunisie is the sole bridge hashtag** (betweenness 0.90 vs 0.00 for everything else — it connects all communities) and the most influential (PageRank 0.11). Two measure bugs fixed: (1) the hashtag `Total Posts` was `COUNTROWS(fact_hashtag_performance)` which counts (hashtag × platform × program × date) aggregation rows, not posts — changed to `SUM(post_count)` and renamed `Total Posts (Hashtag)` to avoid colliding with the Page 1 measure; (2) removed the redundant "Posts Distribution by City" donut (city data was shown 3 ways — bar + table + donut). "Unknown" city (the `top_city` COALESCE fallback for posts with no city) filtered out of the city slicer via "is not Unknown". Page laid out as two clean blocks: city/audience on top, hashtag intelligence below.

- **Page 5 — Timing Intelligence ✅** Kept **purely descriptive** by design (when posts did well historically) — the prescriptive counterfactual backtest goes on Page 6 where its 95% CI + caveats fit. Fixed a broken "Best Month" card (was referencing a renamed field — rewrote with the same robust `TOPN(1, ADDCOLUMNS(VALUES(month_name), "ER", [Avg ER by Reach %]), DESC)` pattern as Best Day / Best Hour; now reads "December"). Added a `day_num = WEEKDAY(full_date, 2)` calculated column to sort `day_of_week` Monday→Sunday — **must derive from `full_date`, not a SWITCH on `day_of_week`**, because the latter creates a circular dependency when you then Sort-by-column `day_of_week → day_num`. Added a `Weekend Label = IF(is_weekend, "Weekend", "Weekday")` column so the Weekend-vs-Weekday chart reads words instead of True/False. **Decision logged:** no backtest cards here — the median lift is +1.1pp but the 95% CI (−2.8 to +3.0pp) crosses zero (not significant at n=94 holdout / 11 matched cohorts), so a lone "+1.1pp" card on an action page would overclaim; full treatment with CI + sample size + selection-bias caveat lives on Page 6.

- **Page 6 — ML Insights ✅** The deep-dive page, rebuilt from scratch (the old version had 5 broken pre-Phase-3a cards). Now showcases the full methodology: **5 model-quality cards** (Holdout MAE 2.67pp, Conformal Coverage ~80% — right on the nominal target, Avg Interval Width 8.5pp, Best-Time Lift 0.5pp, Lift Range −0.6 to +1.5pp) computed **directly from the prediction tables in DAX** (no JSONB parsing — `split="holdout"` filter on `ml_engagement_predictions`); **Calibration Reliability Diagram** (raw vs isotonic vs perfect-diagonal — needs `bin_n >= 20` filter to de-noise + Average aggregation + 3 explicit measures since a line chart can't mix Legend with multiple Y-measures; isotonic hugs the diagonal, ECE 0.068→0.021); **Actual vs Predicted ER scatter** (1,588 holdout dots, reveals the conservative-bias finding — model under-predicts viral outliers, motivating the anomaly detector); **SHAP feature importance** bar chart (parsed `shap_top_features` JSONB into a flat `SHAP Features` query via Power Query `Json.Document` + list/record expansion — top features: text_length, impressions, sentiment_confidence, platform, emb_pca_*); plus the carried-over Performance Labels by Program, 30-Day Prophet forecast (Sum of predicted_impressions per program), and Anomaly flag table. **Edit interactions** set the 5 summary cards to "None" so clicking a scatter dot doesn't blank them (coverage → Blank on n=1).
- **Page 7 — Monitoring Intelligence: REMOVED.** Operational monitoring (drift, pipeline health, API metrics, data-quality audit) belongs in the purpose-built tools the project already runs — **Grafana + Prometheus** (live API metrics), **MLflow** (model tracking + registry), **Airflow UI + `pipeline_runs`**, and the DAG's `notify_success` drift block. Power BI is the **editorial/analytical layer**; duplicating PSI/KS drift into it muddies the audience and the tooling story. Clean separation of concerns ("right tool per layer") reads stronger in the defense than a half-baked monitoring page. **Final dashboard = 6 pages.**

**Power BI refresh — COMPLETE (6 pages).** All pages refreshed for Phase 3a/3b ML outputs. Measures + visual configs documented in [docs/POWERBI_DAX_MEASURES.md](docs/POWERBI_DAX_MEASURES.md). Retained utility measure `Impressions Share %` (`SUM(impressions) / CALCULATE(SUM(impressions), ALL(fact_post_metrics)) * 100`) — slice's % of total impressions, adapts to whatever dimension slices it; powers the Share of Impressions donut.

**AI-grounding bug fix — [app/api/ai/context.py](app/api/ai/context.py) (2026-05).** All 6 context queries (programs, platforms, cities, best-slots, recent-viral, total-count) filtered `WHERE post_id NOT LIKE 'syn-%'` — intended to ground the Gemini Assistant + Studio on "real posts only." But Phase 1 (real API ingestion) was dropped and the dataset is **96% synthetic by design** (47,167 syn- vs 1,881 non-syn), so the filter starved the LLM context down to 4% of the data — Studio "best slot" cohorts collapsed to 5-6 posts instead of the real ~130+. Removed all 6 filters so the AI grounds on the full 49K. (`inference.py:_cohort_reference`, which powers `/score` + `/recommend`, never had the filter — only the LLM-context layer was affected.) If real data is ever ingested alongside synthetic, reintroduce the distinction as a **config flag**, not a hardcoded WHERE.

**Local dev bind-mount — [docker-compose.override.yml](docker-compose.override.yml) (2026-05).** New override (auto-merged by `docker compose` locally) bind-mounts `./app/api`, `./etl`, `./config` into the `api` container so source edits apply via `docker compose restart api` — no image rebuild, no PyPI re-download. **Why it was needed:** the `api`/`web` containers `COPY` source at build time (immutable image for CI/CD — deliberate, unlike Airflow which bind-mounts `./` for dev iteration), so a code change otherwise requires a full `docker compose build api` — painful when the Docker cache is cold (re-pulls base image → re-downloads the entire torch+ML dependency stack, ~10 min on a slow link). The override is **dev-only**; production/CI build from `docker-compose.yml` alone, keeping the shipped image baked-in. **Caveat:** still do one clean `docker compose build api` when the network is healthy so the committed/CI image bakes in the `context.py` fix — the mount only patches the local running container.

**Pending after Phase 6:**
1. **Thesis writing** — architecture chapter, honest-validation methodology, results
2. **First GHCR release** — once `main` is green, cut `git tag v1.0.0 && git push origin v1.0.0` to trigger the GHCR publish (see CD reframe below). No secrets needed. Verify the 3 packages appear under the repo's Packages tab; they default to private — make them public if the defense demo needs anonymous `docker pull`.

**Test & CI/CD hardening — SHIPPED (commits `0cec683`, `26f4938`, `eb004b9`, 2026-05-20)**

The auth + serving layer (Phase 4/5) had shipped with **zero tests**; the ML suite tested helpers but never trained a model end-to-end. This pass closed both gaps and brought CI up to a security-aware multi-stage pipeline. **Test count: 126 → 180** (+54).

**Layered test suite** — split by what each layer needs, selected via pytest markers (registered in [pyproject.toml](pyproject.toml) `[tool.pytest.ini_options]` `markers`, enforced with `--strict-markers`):
- **(unmarked) unit** — pure-Python, no external services. The existing `test_data_quality.py` (44) + `test_ml.py` (47) plus new [tests/test_auth_service.py](tests/test_auth_service.py) (15: bcrypt round-trip / 72-byte limit / SHA-256 token determinism / verification-code format).
- **`api`** — [tests/test_api_smoke.py](tests/test_api_smoke.py) (9): FastAPI `TestClient` built **without** the `with` context so `lifespan` never fires — asserts the *degraded contract* (model not loaded → `/score` 503, `/health` 200, auth gating 401, `/openapi.json` wiring). No DB/MLflow needed, runs in the fast job.
- **`db`** — needs a live Postgres; auto-skips when none is reachable (the `db_conn` fixture in [tests/conftest.py](tests/conftest.py) returns `None` → `pytest.skip`, so a bare `pytest` on a laptop without a DB stays green). Two files:
  - [tests/test_auth_db.py](tests/test_auth_db.py) (20): full signup → verify → session → reset lifecycle against real SQL (case-insensitive email, duplicate raises, session expiry filter, blocking kills sessions, one-time reset tokens). Accounts use the reserved `@pytest.test` domain; the fixture tears them down after each test.
  - [tests/test_ml_training.py](tests/test_ml_training.py) (10): **end-to-end** `train()`/`evaluate()` for engagement / performance / impressions / anomaly on the seeded warehouse — asserts finite predictions, coverage ∈ [0,1], calibrated probabilities sum to 1, conformal lower ≤ upper, residual σ > 0. Small `n_estimators` (path validation, not headline accuracy). Skips if the warehouse has < 80 fact rows or `staging.post_nlp_features` is absent (warehouse not fully `init_db`'d).

**Test-isolation bug fixed:** [tests/test_api_smoke.py](tests/test_api_smoke.py) originally imported `app.api.main` at module top. That import runs `load_dotenv()`, and the repo `.env` sets `PG_HOST=expressfm-db` (Docker-internal, unreachable from host). So merely **collecting** the api module during a `-m db` run repointed `PG_*` and made every `db` test silently skip. Fixed by importing the app **lazily inside the `client` fixture** — collection now has no env side-effects. (CI is unaffected either way: no `.env` there, and the `tests`/`integration-tests` jobs are separate.)

**CI ([.github/workflows/ci.yml](.github/workflows/ci.yml)) — now 6 job families** (mirrors the reference security-pipeline maturity: SAST + dependency scan + container scan + SBOM):
- `tests` (matrix 3.11/3.13) — runs `-m "not db"` with `pytest-cov`; uploads `coverage.xml` (3.13 leg only).
- `integration-tests` *(new)* — Postgres 16 service; runs `init_db → extract_load → transform`, then `pytest -m db`. This is why the ML-training + auth-DB tests actually execute in CI rather than skip.
- `security` *(new)* — `pip-audit` (deps, warn-only), `bandit` (SAST, **hard gate** on our code at `-ll -ii`), Trivy fs scan (vuln+secret, warn-only), CycloneDX **SBOM** artifact.
- `lint` (ruff), `web` (next lint + tsc), `docker-build` (matrix airflow/api/web) — unchanged.
- **Gating policy:** bandit hard-fails; pip-audit + Trivy are `continue-on-error` (the torch/transformers stack carries advisories we can't unilaterally patch — visibility, not gating, same philosophy as the drift monitor).

**[.github/dependabot.yml](.github/dependabot.yml)** *(new)* — weekly grouped update PRs for pip / npm (`app/web`) / github-actions / docker. Complements the `security` job: the scanners *report*, Dependabot *opens the fix PR*.

**[requirements-dev.txt](requirements-dev.txt)** *(new)* — CI-only tooling (`pytest-cov`, `ruff==0.8.4`, `pip-audit`, `bandit[toml]`), kept out of the runtime images so `Dockerfile*` / `requirements.txt` stay lean.

**Code fixes folded in:**
- **bandit B324** (2 High findings): the CDC `row_hash` ([etl/extract_load.py](etl/extract_load.py)) and NLP `text_hash` ([etl/ml/nlp_features.py](etl/ml/nlp_features.py)) now pass `usedforsecurity=False` — they're fingerprints/cache keys, not crypto; the flag documents intent and works on FIPS hosts (digest is identical, all tests still pass). B615 (HF download without revision pin) added to `[tool.bandit] skips` with justification.
- [scripts/ci_train_engagement.py](scripts/ci_train_engagement.py): corrected an inaccurate "synthetic dataset" line in the CML report (it trains on `data/`, real posts only).

**Two CI gotchas hit while landing this (both action-resolution, not our code):**
- `DashboardPFE.pbix` grew to **118 MB** (> GitHub's 100 MB hard limit) and the push was rejected. Untracked via `git rm --cached` + `*.pbix` added to [.gitignore](.gitignore) — the workbook is **local-only** now (share via Drive or Git LFS if it must be versioned).
- `aquasecurity/trivy-action`: first pinned `@0.28.0` (tags are `v`-prefixed → unresolvable), then `@v0.30.0` resolved but the composite internally calls `aquasecurity/setup-trivy@v0.2.2`, a **yanked** sub-action tag. Final fix: drop the action entirely and **install the Trivy binary** via the official install script, then call the CLI (`trivy fs …`) — no transitive tag to break.

**CD reframe — SHIPPED (2026-05).** [.github/workflows/release.yml](.github/workflows/release.yml) rewritten from "manual Docker Hub push of the airflow image only" to **git-tag-triggered GHCR publish of all three images**. Trigger: `git push origin v1.2.3` (or manual `workflow_dispatch` with a tag input). Builds `Dockerfile` / `Dockerfile.api` / `Dockerfile.web` in a 3-way matrix (`fail-fast: false`), each pushed as `ghcr.io/<owner>/expressfm-{airflow,api,web}:<tag>` AND `:latest`. Auth uses the built-in `GITHUB_TOKEN` + `permissions: packages: write` — **no `DOCKERHUB_*` secrets needed anymore** (that pending item is now moot). GHCR repo paths are lowercased (`tr '[:upper:]'`) since the registry rejects uppercase. Reuses the per-image GHA cache scopes (`airflow`/`api`/`web`) the `ci.yml` docker-build job populates, so a release off `main` hits a warm cache. The defensible CD story: "push a tag → CI auto-builds & publishes the full deployable stack to GHCR, no deploy server required."

**First release shipped:** `v1.0.0` (commit `2287bf9`) — all 3 images published to `ghcr.io/adem-belguith/expressfm-{airflow,api,web}`. GHCR packages default to **private**; made public via each package's own settings page (`github.com/users/<user>/packages/container/<pkg>/settings` → Danger Zone → visibility). **Note: package visibility ≠ repo visibility — they're separate toggles** (making the repo public does nothing for `docker pull`). Owner must be lowercased in pull commands (`ghcr.io/adem-belguith/...`). A follow-up commit (`1ecf17f`) fixed the Actions summary to print the lowercased pull command (it was echoing the un-lowercased `github.repository_owner`).

**Run the full stack from GHCR — [docker-compose.ghcr.yml](docker-compose.ghcr.yml).** Override that swaps ONLY the 3 built services (`airflow-init`/`airflow-scheduler`/`airflow-webserver`, `api`, `web`) to `image: ghcr.io/...` instead of `build:`. Stock services (postgres, mlflow, pgadmin, prometheus, grafana, n8n) keep their pinned public images from `docker-compose.yml` unchanged — **you reference dependencies, you don't republish them** (republishing postgres/mlflow under your namespace would be wrong; CI/CD versions YOUR code, references pinned deps). Usage: `docker compose -f docker-compose.yml -f docker-compose.ghcr.yml pull && ... up -d` (explicit `-f` flags exclude the dev `docker-compose.override.yml` bind-mount, so it runs pure published images). The api still depends on expressfm-db (warehouse) + mlflow (loads `@production` model at startup) to function — the 3 images are versioned builds of your services, run against referenced infrastructure. Warehouse **data** lives in the `expressfm_db_data` volume (regenerated by the pipeline or restored from a dump), never baked into an image. Lean demo (app only, no observability/airflow): `... up -d expressfm-db mlflow api web`.

**Captcha config fix — secret-vs-public-config done right (commits `086076e` + `v1.0.1`/`v1.0.2` retags).** Surfaced while making the GHCR web image work. Two parts:
1. **[.env.example](.env.example) was stale** — it documented **hCaptcha** (`HCAPTCHA_*`, `NEXT_PUBLIC_HCAPTCHA_SITE_KEY`) but the code uses **reCAPTCHA v3** (`RECAPTCHA_SECRET` in [app/api/auth/captcha.py](app/api/auth/captcha.py); `NEXT_PUBLIC_RECAPTCHA_SITE_KEY` in [routes.py](app/api/auth/routes.py) `/auth/config`, the login/signup pages, `docker-compose.yml`, and `Dockerfile.web`). Rewrote the block to the correct reCAPTCHA names.
2. **The site key is build-time public config** — Next.js inlines `NEXT_PUBLIC_*` at `next build`, so it must be present *when the web image is built*. Local builds get it from `.env` (docker-compose build-arg, already wired). The **CI/GHCR build can't read `.env`**, so [release.yml](.github/workflows/release.yml) now passes it as a `build-arg` for the web image sourced from a GitHub Actions **Variable** (`vars.NEXT_PUBLIC_RECAPTCHA_SITE_KEY`) — set under Settings → Secrets and variables → Actions → **Variables** (NOT Secrets; the site key is public — it ships in the browser). The matrix carries `build_args` only for `web` (empty for airflow/api).

**The distinction (defense-grade):** runtime **secrets** (`RECAPTCHA_SECRET`, `GOOGLE_API_KEY`, `SMTP_*`) stay server-side as runtime env injected from `.env`/compose — they work in the GHCR images unchanged because they're read at container start. The public **site key** is the only build-time value, baked into the web bundle via CI Variable. **Gotcha hit live:** set the GitHub Variable BEFORE pushing the release tag — the `v1.0.1` build ran with an empty key because the variable was added moments after the tag push; `v1.0.2` (variable confirmed set first) baked it correctly. After a rebuild, `docker compose ... pull web && ... up -d --force-recreate web` + a hard browser refresh (Ctrl+Shift+R) are required — the container keeps the old image and the browser caches the old JS bundle otherwise.

**Phase 7 — n8n workflow suite + client-discreet rebrand — SHIPPED (2026-05-25, commits `7f20ace`..`caf3c0a`, GHCR `v1.0.3`)**

Reworked n8n from the two starter flows into a **4-workflow operational/editorial suite**, and de-branded the entire user-visible surface so the client (Express FM) stays discreet. n8n workflow JSONs live in [n8n/workflows/](n8n/workflows/) and are **imported in the UI — NOT baked into any image** (editing a file does nothing until you re-import).

**The four workflows** (see [n8n/README.md](n8n/README.md)):
1. **Pipeline Run Report** ([pipeline_run_report.json](n8n/workflows/pipeline_run_report.json)) — daily 06:45. Reads the latest `staging.pipeline_runs` row + its `staging.quality_audit_log` breakdown → a SUCCESS/FAILED digest (ingested vs loaded, NEW·UPDATED·DELETED CDC counts, 9-pass quality fixes). Surfaces the incremental-CDC work that was previously invisible. Replaces the retired failure-alert webhook (it reports FAILED runs too).
2. **Morning Editorial Radar** ([morning_editorial_radar.json](n8n/workflows/morning_editorial_radar.json)) — daily 06:30. Picks **one lead news story** → `/news/article` → `/generate-post` (all platforms × **FR/AR/EN** in a **single** Gemini call) → `/score` → `/recommend` → **one rich email** (program suggestion, expected traction, predicted ER + conformal band, best slot, every platform×language draft with hashtags + why-it-works, plus the long-form article) → POSTs the lead draft to the Content Approval webhook. The single-call design is deliberate: 3 rapid `/generate-post` calls hit Gemini free-tier per-minute limits and the 2nd/3rd came back empty; one call sidesteps it and yields a richer email. `retryOnFail` (3×) on the API nodes; `article_text` falls back `body → summary → title` so generate-post never gets empty input.
3. **Content Approval** ([content_approval.json](n8n/workflows/content_approval.json)) — human-in-the-loop (the capability nothing else in the stack has). Webhook receives a draft → inserts `staging.content_approvals` (pending) → emails Approve/Reject buttons → **`Wait` for the click** → records the decision → **`Wait` until the recommended slot** → "post now" reminder → marks `reminder_sent`. **Does NOT publish** — no platform credentials (same scope boundary as the dropped Phase 1); swapping the reminder node for a Meta/LinkedIn node is the one-node upgrade when creds exist.
4. **Underperformer Post-Mortem** ([underperformer_postmortem.json](n8n/workflows/underperformer_postmortem.json)) — weekly Sun 18:00. Worst-5 `UNDERPERFORMED` anomalies + their `shap_top_features` → Gemini coaching note per post → email. Turns the SHAP investment into an automated learning loop (the backward-looking mirror of the Radar).

**Retired:** `airflow_failure_alert.json` + `daily_editorial_brief.json`. The DAGs' `on_failure_callback` still POSTs to `N8N_WEBHOOK_URL_FAILURE`; with no sink the POST no-ops (the helper in [etl/notifications.py](etl/notifications.py) swallows it). Failure visibility now comes from the Run Report.

**New table:** `staging.content_approvals` (id, draft_id, platform, program, headline, body, decision, decided_by, target_day, target_hour, predicted_er, reminder_sent, payload, timestamps) + 2 indexes — DDL in [etl/extract_load.py](etl/extract_load.py) next to `pipeline_alerts`; n8n is the sole writer.

**Two n8n gotchas that cost real debugging time (both now documented + fixed):**
- **`EXECUTIONS_DATA_SAVE_ON_PROGRESS=true`** added to the `n8n` service in [docker-compose.yml](docker-compose.yml) — **required** for the `Wait` node. n8n defaults it to `false`, so a paused (waiting) execution is never written to the DB and the email's resume URL 404s with *"execution does not exist."*
- **Resume URL token:** in n8n 2.x `$execution.resumeUrl` already ends in `?signature=…`. Approve/Reject links must append **`&decision=…`** not `?decision=…` — a second `?` corrupts the signature → *"Invalid token."*
- **Paused executions hold the template they started with**, so old in-flight runs keep sending old-branding emails until cleared. Clear via Executions tab → Waiting → delete, or `DELETE FROM execution_entity WHERE status='waiting'` in n8n's `/home/node/.n8n/database.sqlite` then restart n8n.

**Client-discreet rebrand:** every user-visible "Express FM" → neutral wording ("the newsroom" / "your" / "the platform") with EY branding retained. Touched: web UI ([app/web/](app/web/) — pages, AppShell footer, metadata, email placeholders → `you@example.com`), auth emails + templates ([app/api/auth/email.py](app/api/auth/email.py) + [templates/](app/api/auth/templates/)), and the AI prompts ([app/api/ai/prompts.py](app/api/ai/prompts.py) + [context.py](app/api/ai/context.py)) so chat/Studio **output** never names the client. **Kept (internal):** warehouse/data, MLflow model names (`expressfm_engagement`), the `expressfm_session` cookie, Prometheus metric names, n8n credential names, and code comments. (The `#ExpressFM` hashtag was *initially* kept but later dropped — see Phase 7.1.)

**API robustness:** `/generate-post` now **raises 502 when Gemini returns no drafts** (the free tier returns a 200 with empty content when rate-limited) so callers and n8n's retry-on-fail retry instead of emitting a blank card. See [app/api/main.py](app/api/main.py).

**Release state:** GHCR `v1.0.3` carries the web + auth-email de-branding. The later [prompts.py](app/api/ai/prompts.py) genericization + `/generate-post` raise-on-empty landed **after** the tag (live locally via the bind-mount override; cut `v1.0.4` to bake them into the GHCR images).

**Phase 7.1 — design unification + report enrichment + full de-brand (2026-05-25, commits `07498ed`..`a17294b`)**

Follow-up polish after the initial Phase 7 ship:
- **All four workflow emails unified on one design** — dark header with a **white "EY"** wordmark (40px) + yellow beam accent + subtitle (the Radar's look), applied to the Run Report, Content Approval, and Post-Mortem too.
- **Emojis removed everywhere** — stripped every chrome emoji from all workflow emails (the 📡📈⏰✍📰💡🤖✅❌🔍 set), AND turned emojis off in **generated post bodies** via the generate prompt (per-platform "No emojis" + a universal rule in [prompts.py](app/api/ai/prompts.py)).
- **`#ExpressFM` dropped** from the generate prompt — it was leaking the client name into the Radar's draft hashtags (this reverses the earlier "keep hashtags"; the emphatic "no Express FM anywhere" won). The Post-Mortem subject also still read "Express FM" — removed. A repo-wide scan of the workflow emails for "Express FM" / emoji escapes now returns clean (only internal credential names remain).
- **Radar reworked to a single rich lead story** (see Phase 7): one `/generate-post` (all platforms × FR/AR/EN, one Gemini call) → rich email with every draft + the long-form article. **Why single-call:** the old 3-card design fired 3 rapid `/generate-post` calls and hit Gemini free-tier `429 RESOURCE_EXHAUSTED` (the 2nd/3rd came back empty); one call uses ~⅓ the quota and is reliable. `article_text` falls back `body → summary → title` so generate-post never gets empty input.
- **Pipeline Run Report enriched + corrected:**
  - "Data quality — 9-pass engine" → **"Data quality — pass engine"**.
  - **Quality counts scoped to records that actually changed this run** — joins `staging.post_change_log` on `(run_id, post_id)`. The 9-pass engine re-audits all ~49k records every run (stateless), so the unscoped counts showed ~51k flags even when CDC reported 0 new/updated/deleted; scoping makes a no-change run correctly read **"No quality fixes this run"** and a real-ingest run show fixes only on the new/updated posts.
  - Added three sections: **ML model health** (engagement `model_version` + holdout MAE from `warehouse.ml_model_runs`), **Drift vs baseline** (stable / N significant features from `warehouse.ml_drift_log`), **Warehouse** (total posts + total engagements + date range from `fact_post_metrics`/`dim_date`).
- **Post-Mortem** surfaces each post's **top negative SHAP drivers** as a tag line under the card (passed through from `shap_top_features`), so the Gemini coaching note is visibly grounded in the model's attribution.

**Operational reminders reinforced this session:** n8n runs its OWN stored copy of each workflow — editing a JSON file does nothing until you **re-import** in the UI; and paused executions hold the template they started with, so clear waiting executions after a redesign. The prompts.py + run-report changes are post-`v1.0.3` (local bind-mount); **cut `v1.0.4`** to publish them to GHCR.

**Phase 7.2 — Dashboard embed + NLP-blended cohort + per-platform best slots (2026-05-28)**

A polish + debug session that landed three product features and one infrastructure fix (commit `6dd79e6` for the cleanup + n8n fix; later edits live locally pending the next release tag).

**1. n8n Content Approval workflow — duplicate-key crash fixed (commit `6dd79e6`).** Every draft POSTed after the first one failed at the *Insert pending approval* node with `duplicate key value violates unique constraint "content_approvals_pkey" — Key (id)=(0) already exists.` The workflow erred at Insert → email never sent → Wait node never reached → from the user's POV "the Approve button does nothing" (there was no Approve button — the approval email never went out). Root cause: when n8n imports a Postgres Insert node, the UI's schema auto-detect adds the table's PK column (`id`) to the value map with a literal `0`, even if the imported JSON omits it. The original [n8n/README.md:112-118](n8n/README.md#L112-L118) called this out as a manual fix in the UI; the source JSON didn't actually protect against it on re-import. Fix: ship the Insert node config with an explicit `schema` array marking `id` + auto-managed columns (`decided_by`, `reminder_sent`, `created_at`, `decided_at`) as `"removed": true`, so n8n's UI no longer auto-adds them. **Live SQLite patch:** Because n8n stores its own copy of the workflow in `n8n_data` volume (re-importing is the only way to update; restart doesn't help), the running workflow had to be patched separately. Stopped n8n → `docker cp` the SQLite out → modified `workflow_entity.nodes` JSON to remove `id` from value + clear `matchingColumns` → `docker cp` back → started n8n. **One gotcha:** `docker cp` writes files as root, but n8n runs as uid 1000, which made the SQLite read-only and crashed n8n on start (`SQLITE_READONLY`). One-shot alpine container chown'd the file back to `1000:1000` before restart. The May-25 row at `id=0` is preserved as a historical audit row; Postgres uses the sequence (starting from the current `nextval`) for all new inserts.

**2. Repo cleanup (same commit).** Removed disk clutter (`new project/`, `report.zip`, `Restitution 1 (2).pdf`, `texput.log`, `reset_rebuild.log` — 20+ MB total, none were tracked in git, all untracked or covered by existing rules) and `git rm --cached` the 4 stale `reports/quality_report_*.json` files that were committed before `reports/` landed in `.gitignore`. Added safety rules: `Restitution*.pdf` + `/report.zip` so they don't sneak back if regenerated. Kept on disk (and intentionally NOT committed per user choice): the 4 `docs/PRESENTATION_*.md` files, `scripts/generate_eda_figures.py`, `scripts/generate_ml_figures.py`, and the LaTeX `report/` source tree.

**3. Dashboard section — [app/web/app/dashboard/page.tsx](app/web/app/dashboard/page.tsx).** New `/dashboard` route added to the main nav (between Assistant and About) that embeds the Power BI report via iframe with a **custom tab bar replacing Power BI's own**, so role-gating actually holds. Each of the 6 page tabs swaps `&pageName=<id>` in the iframe URL and pins `&navContentPaneEnabled=false` — Power BI's bottom tab strip is hidden so members can't navigate to admin-only pages from inside the iframe. The 6 page IDs (raw path segments after `/reports/<reportId>/` in workspace URLs, copied from the user's app.powerbi.com URLs) are in a single `PAGES` array; the `ML Insights` entry has `adminOnly: true` and is filtered out of `visible` for non-admins. The iframe `key={active.id}` forces a reload on tab switch. **`autoAuth=true` constraint:** the embed URL the user pasted requires every visitor to be signed into a Power BI account with workspace access; for a defense demo with audience that isn't logged into the tenant, swap to Publish-to-web (no auth). The tab gating logic survives either way.

**4. Download-PDF exploration — intentionally NOT shipped.** A "Download PDF" button briefly lived on `/dashboard` (admin-only — non-admins clicking it would have landed on the Power BI workspace URL where all 6 pages are visible, bypassing the role gate). The button opened the workspace URL in a new tab so the user could use Power BI's File → Export → PDF. The user wanted a true one-click direct PDF download, which requires either (a) the Power BI REST API `ExportToFile` with an AAD service-principal app + tenant admin to enable service principals + Pro license, or (b) the Power BI JS SDK's `report.print()` method which still goes through the browser print dialog. The user has Pro but wasn't set up to do the Azure registration; we opted to **remove the button entirely** rather than ship a half-measure. Code state: button removed, `REPORT_OPEN_BASE` constant removed, nav bar reverted to its original layout.

**5. Content-similarity infrastructure — `app/api/similarity.py`.** New module that loads the entire `staging.post_nlp_features` embedding corpus (~49k posts × 384-dim multilingual MiniLM vectors) as a single **L2-normalized numpy matrix in process memory** (~72 MB) at api startup AFTER the existing NLP warmup. Cosine similarity over normalized vectors == dot product; `find_similar(text, k)` embeds the query via the already-loaded sentence-transformer and `argpartition`s the top-K — ~10ms per request after warmup. **Why in-memory and not pgvector:** zero schema changes, no extension install, no migration; matrix fits in the api container's RAM budget, ANN over 49k rows is fast enough. Module-level state with `is_loaded()` guard means any failure (DB down at startup, NLP model missing, empty corpus) just returns `[]` — the `/score` endpoint stays up, the UI hides whatever surface depends on it. Startup adds ~30s for the corpus load on top of the existing NLP warm-up.

**6. Score cohort now blends metadata + NLP (`_cohort_reference()`).** The score-page "Similar past posts" card used to be metadata-only — same platform + program + day + hour±2 — yielding ~50 posts even on a 49k corpus, because the filter granularity is `1/4 × 1/8 × 1/7 × 5/24 ≈ 1/200`. The user noted "it's always 56 like the data is big but it's only 56." Fixed by **union-ing the metadata cohort with the top-50 NLP-similar posts** (cosine over draft text vs corpus), deduped by `post_id`. Typical N now ~80-100, and the average ER is content-aware (a draft about a topic that historically over/under-performs anchors the baseline differently from the slot average alone). Card subtitle updated to `"(same time slot, or similar content)"`. Same `_cohort_reference` powers `/recommend`'s top-slot enrichment, so the Best-time page benefits too without a separate code change.

**7. Studio cohort — `cohort_for_article()`, intentionally NOT shown.** A parallel NLP-only cohort helper was added for Studio (Studio has no slot to filter on — drafts are generated for multiple platforms/languages before the user picks one). New `cohort: CohortReference | None` field on `GeneratePostResponse`. **The UI card was added, then removed twice per user feedback** ("remove the top 5 below i dont like and iddint ask for it anyways"; later "i told you to remove this one too"). The backend cohort is still computed and returned but no UI surfaces it. `CohortCard` was refactored along the way from a `result: ScoreResponse` consumer into a reusable `(cohort, subtitle)` props component and exported from [Results.tsx](app/web/components/Results.tsx) — so re-enabling on Studio is one line if the user changes their mind. Same for the standalone `SimilarPostsCard` (top-5 list) that was added to both Score and Studio then removed.

**8. Studio best-slot hallucination fix — [app/api/ai/context.py](app/api/ai/context.py).** Studio's generated Facebook + LinkedIn drafts kept saying things like *"this post is scheduled for Wednesday 05:00, aligning with Instagram's top-performing slot which averages 11.30% ER over 53 posts"* — the LLM was borrowing Instagram's slot for non-Instagram drafts because Instagram dominated the top-8 by ER and the prompt's `LIMIT 8` over all platforms left Facebook/LinkedIn with no platform-specific slot to cite. Fix: SQL now uses a window function `ROW_NUMBER() OVER (PARTITION BY platform_name ORDER BY avg_er DESC) WHERE rk <= 3` to guarantee top-3 slots **per platform**, and the prompt formatter groups them under `**Facebook**` / `**Instagram**` / `**LinkedIn**` headings with an explicit *"When suggesting a slot for a draft, use the slots listed under that draft's platform. Do NOT borrow another platform's slot."* instruction. Each platform's draft now gets its own slot in `best_slot_hint`.

**Critical operational reminder reinforced (again):** the web container `COPY`s source at build time — a `docker compose restart web` does **not** pick up `.tsx` changes. Must `docker compose build web && docker compose up -d web`. Also: after rebuild, **hard refresh (Ctrl+Shift+R)** the browser because Next.js bundle hashes change but the browser may still serve the cached old page wrapper. This bit multiple times in this session — the user saw stale UI after every successful rebuild and had to be told to hard-refresh. The api container DOES bind-mount via [docker-compose.override.yml](docker-compose.override.yml), so `docker compose restart api` IS enough for `app/api/`, `etl/`, `config/` changes. (Web is not in the override because the Next.js build produces a different artifact than source code.)

**Phase 7.2 → GHCR `v1.0.4` — SHIPPED (2026-05-31).** Cut and pushed tag `v1.0.4`; the `release.yml` workflow built + published all three images to GHCR (run succeeded in ~1m20s). Verified live with `docker manifest inspect` — `expressfm-api`/`expressfm-web`/`expressfm-airflow` all carry `:v1.0.4` AND `:latest`. The published `v1.0.4` images bake in: prompts.py genericization + run-report enrichment (Phase 7.1), the similarity module + NLP-blended cohort, per-platform best-slots fix, the dashboard embed, and `cohort_for_article`.
- **What was committed for the release:** code + `CLAUDE.md` only. The presentation docs (`docs/PRESENTATION_*.md`, `docs/PROJECT_EXPLAINED_SIMPLE.md`, `docs/TECHNICAL_STUDY_GUIDE.md`), the LaTeX `report/` tree, and `scripts/generate_{eda,ml}_figures.py` stay **intentionally local-only** and are now explicit `.gitignore` entries (so they can't be accidentally committed later). `app/api/similarity.py` IS tracked (it's a runtime dependency — `main.py` imports it).
- **Airflow image "looks old" but isn't:** in the GHCR UI `expressfm-airflow` shows an older timestamp + the v1.0.3 digest's parentage because **nothing in its build context changed between v1.0.3 and v1.0.4** (the diff only touched `app/`, `config/active_algorithm.yaml`, `n8n/`, `reports/`, none of which alter the airflow Dockerfile build). Content-addressable storage = identical content → identical image → the release just **re-tagged the existing digest** `b21eab5d1bf4` with `v1.0.4` + `latest` instead of rebuilding. Confirmed: `airflow:latest` and `airflow:v1.0.4` resolve to the **same** digest `sha256:b21eab5d…`; only api/web got fresh layers. This is correct, not stale.

**Phase 8 — Agentic chat assistant (text-to-SQL + tools) — SHIPPED (2026-06, GHCR `v1.0.5`)**

Turned the editorial chat from a fixed-snapshot RAG into a genuine **agentic data analyst**. Core module: [app/api/ai/data_agent.py](app/api/ai/data_agent.py) — a ReAct loop on **Gemini 2.5 Flash** via the `google-genai` SDK's **automatic function calling** (the SDK runs the tool loop: the model reasons → calls a tool → observes → loops → answers). Wired into `/chat` in [app/api/main.py](app/api/main.py) as the primary path, with a graceful fallback to the old `build_chat_prompt`+`generate` snapshot prompt if the tool path errors (so chat never hard-fails on the new capability).

**Five tools** (built as **per-request closures** inside `_build_tools(queries, charts)` so each request collects its OWN executed SQL + charts — concurrency-safe, no shared module state):
- `run_warehouse_query(sql)` — safe read-only SQL. Guardrails: SELECT/WITH only, single statement (no `;`), forbidden-keyword regex, `SET TRANSACTION READ ONLY`, `statement_timeout = 8000`, 50-row cap. Captured into `queries` for the UI's "how I got this" toggle.
- `make_chart(title, type, labels, values)` — appends a `{title,type,labels,values}` spec the web client renders (bar/line/pie). Captured into `charts`.
- `find_similar_posts(text, k)` — semantic neighbours via [app/api/similarity.py](app/api/similarity.py) (the in-memory MiniLM embedding corpus).
- `score_draft(text, platform, program, day_of_week, hour)` — predicts ER + 80% interval + SHAP drivers for a hypothetical post by calling `inference.score()` (looks up the programme's category from `dim_program`, derives season from the current month).
- `explain_post(post_ref)` — resolves an exact `post_id` or title fragment, then returns actual vs predicted ER, the 80% interval, top SHAP drivers (parsed from the `shap_top_features` JSONB `{base_value, top_features:[{name,value,shap}]}`), and the anomaly category.

**Schema auto-introspection (the lever that makes it "answer anything about the data"):** `_schema_block()` reads `information_schema.columns` for `warehouse` + `staging` at request time (cached 1h, autocommit so one failed probe can't abort the batch) and injects EVERY table + column — so previously-invisible tables (`ml_drift_log`, `ml_backtest_summary`, `ml_calibration`, `features_post`, `staging.quality_audit_log`, `staging.pipeline_runs`, …) are now reachable. It also samples real DISTINCT values for key categoricals (`_CATEGORICAL_SAMPLES`: platform/programme/category/day/season/city/anomaly_category/performance_label/community_label) so the model uses exact spellings instead of guessing. Falls back to a static `WAREHOUSE_SCHEMA` string if introspection fails. The system prompt (`_build_system()`) = header + live schema + `METRICS_LAYER` (exact ER/CTR/best-slot formulas) + `FEW_SHOT` (the `model_version = MAX(...)` filter, a metric join, a `SELECT DISTINCT` discovery example).

**Prompt rules added:** reply in the **user's own language** (FR/AR/EN — free multilingual win); `SELECT DISTINCT` when unsure of a value; ask **one clarifying question** when genuinely ambiguous instead of guessing; ML tables filter to `MAX(model_version)`; don't expose SQL/table names in prose. Plus a `[FOLLOWUPS]` block: the model appends up to 3 follow-up questions, parsed out by `_split_followups()` and rendered as clickable chips (zero extra Gemini calls — same response). A `maximum_remote_calls=6` cap bounds the tool loop so one question can't drain the quota.

**Streaming (SSE):** new `POST /chat/stream` endpoint returns `text/event-stream`; `answer_stream()` yields `{"type":"delta","text":…}` events then a final `{"type":"meta", queries, charts, followups}`. The `[FOLLOWUPS]` tail is withheld from the streamed text (sliding-tail buffer) and delivered in the meta event so it never flashes in the UI. The client ([app/web/lib/api.ts](app/web/lib/api.ts) `chatStream`) reads the stream and falls back to non-streaming `/chat` on any stream error (the endpoint emits a clean `{"type":"error"}` frame on failure since the connection is already 200). The web talks directly to the API (`NEXT_PUBLIC_API_URL`), no Next proxy, so SSE isn't buffered.

**Read-only DB role (defense-in-depth):** [etl/db.py](etl/db.py) gained `get_readonly_conn()` (the agent's SQL tool uses it) + `ensure_readonly_role()` (best-effort idempotent role create + SELECT grants on warehouse/staging, called at API startup). Opt-in via `PG_READONLY_USER` / `PG_READONLY_PASSWORD` — **unset = no behaviour change** (the `READ ONLY` transaction + SELECT-only guard remain). New optional env vars; default safe no-op.

**Frontend:** new [app/web/components/ChartView.tsx](app/web/components/ChartView.tsx) — dependency-free SVG bar/line/pie in the EY palette (no recharts → no extra npm dep / heavier build). [app/web/app/chat/page.tsx](app/web/app/chat/page.tsx) rewritten for streaming (typing dots inside an empty assistant bubble, tokens stream in), renders charts + the "how I got this" SQL `<details>` + follow-up chips, refreshed suggestions + sidebar. [schemas.py](app/api/schemas.py): new `ChartSpec`; `ChatResponse` gains `queries` / `charts` / `followups`.

**The non-obvious gotcha that cost real time (saved to memory `genai-afc-annotations-gotcha`):** the tool module MUST NOT use `from __future__ import annotations` — it stringizes the tool functions' type hints, so google-genai's automatic schema extractor does `isinstance("str", type)` and every tool call fails at runtime with `isinstance() arg 2 must be a type…`. Symptom: the model *attempts* the call but it always errors ("can't run queries due to an internal error"). Removed the import; all annotations are valid at runtime on Python 3.12. Second gotcha: a newly-added bind-mounted file (`data_agent.py`) wasn't visible until `docker compose up -d --force-recreate api` — `restart` doesn't apply a NEW mount.

**Operational notes:** verified end-to-end live (exact warehouse matches): VIRAL count 421 + top programmes, LinkedIn weekend/weekday ER 7.48/9.69%, best slot Facebook Tue 21:00 15.79%, draft scoring, similar posts, `explain_post`, introspection reaching `ml_drift_log`. The agentic loop uses **2-4 Gemini calls per question**, so the free tier (5 req/min, 20 req/day) is tight — **enable Gemini billing** for the demo (the daily cap was hit during testing; the SSE error path + snapshot fallback both verified graceful under 429). `api` changes are live via the bind-mount; the web image was rebuilt. GHCR `v1.0.5` bakes the whole assistant in.

**Auto model-refresh (landed alongside Phase 8):** the daily ETL DAG ([dags/express_fm_etl_dag.py](dags/express_fm_etl_dag.py)) gained a `refresh_serving_model` task (chained after `quality_gate`, before `notify_success`) that POSTs to the API's `/refresh-model` (env `MODEL_REFRESH_URL`, default `http://api:8000/refresh-model`; best-effort, warn-only, 2 retries). So a freshly-trained `@production` model is hot-loaded into the live API on the next pipeline run with **no manual restart** — closes the loop between training and serving.

**One-command local launch + hardened release (2026-06).** [start.ps1](start.ps1) brings the whole stack up from the published GHCR images (lean by default: db + mlflow + api + web; `-Full` adds Airflow + Grafana/Prometheus + n8n; `-Build` builds locally instead of pulling; `-Down` stops it), waits for API health, checks the warehouse is seeded (prints the exact seed commands if empty), and prints the URLs. Uses `$LASTEXITCODE` checks rather than `ErrorActionPreference Stop` because Docker writes progress to stderr (Stop would treat that as fatal). **CI/CD completeness:** [release.yml](.github/workflows/release.yml) gained a `verify` job (ruff + `pytest -m "not db"`) that the `release` matrix `needs:`, so a tag can never publish red code. **Deployment is local by design** (no paid server): the ML-heavy stack needs ~8 GB RAM (lean) / ~16 GB (full) on amd64, which rules out the usable free VM tiers (Oracle's big tier is ARM; the images are amd64-only). A free public URL is possible via a Cloudflare Tunnel but needs a Caddy reverse proxy + a web rebuild (the API URL is baked into the Next.js bundle at build time) — deferred unless a live demo URL is required.

**Tooling note — GitHub CLI now installed on this dev machine (2026-05-31).** `gh` 2.93.0 installed via winget (`C:\Program Files\GitHub CLI\gh.exe`, on the persistent machine PATH), authenticated as `Adem-Belguith`. Use it for release/CI inspection going forward (`gh run list --workflow="Release (GHCR)"`, `gh run watch`, `gh variable list`). **Gotchas:** (1) `gh` needs `git` on PATH to auto-detect the repo — git here is bundled with GitHub Desktop (`%LOCALAPPDATA%\GitHubDesktop\app-*\resources\app\git\cmd`), not a standalone install, so non-repo-context `gh` calls need `--repo Adem-Belguith/PFE_Social_Media_BI_Project`. (2) The auth token lacks `read:packages` scope, so `gh api .../packages/...` 403s — verify published images with `docker manifest inspect ghcr.io/adem-belguith/expressfm-<svc>:<tag>` instead (no scope needed; packages are public). To enable package API calls: `gh auth refresh -h github.com -s read:packages,write:packages`.

**Running the project on a fresh machine (the deploy story for evaluators):** they need **both** the git repo AND GHCR — the repo holds the compose files + `.env.example` + the committed `data/*.json` pipeline inputs; GHCR holds the built images. GHCR alone can't run (no compose recipe); the repo alone has no images. Flow: `git clone` → `Copy-Item .env.example .env` → `docker compose -f docker-compose.yml -f docker-compose.ghcr.yml pull && ... up -d` (packages are **public**, no `docker login` needed) → **then populate data** (`docker compose exec airflow-scheduler python scripts/init_db.py` + `python run_pipeline.py --with-ml`). The critical gotcha: **images carry code, not data** — a pull-only start gives a healthy-but-empty warehouse and a degraded API (`/score` → 503) until the pipeline runs once to load the sample data and train the model. Dev mode (build locally + bind-mount source) = bare `docker compose up -d --build` (omit the `-f` flags so `docker-compose.override.yml` and local `build:` apply).
