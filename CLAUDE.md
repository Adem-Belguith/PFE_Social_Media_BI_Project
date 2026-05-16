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

# Tests — pure Python, no DB required
pytest tests\ -v
pytest tests\test_data_quality.py::TestFullPipeline -v
pytest tests\test_data_quality.py::TestFullPipeline::test_near_dup_resolved -v

# Airflow stack (Docker)
.\deploy.ps1                        # first-time init + start
docker compose up -d                # subsequent starts
docker compose down                 # stop (keeps data)
docker compose down -v              # full reset (deletes Airflow metadata DB)
# UI: http://localhost:8080  (admin / admin)
# pgAdmin: http://localhost:5050  (admin@example.com / admin)
# Warehouse DB host-side: localhost:5433 (mapped from container 5432)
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
├── runner.py           — orchestrator: nlp → load → split → train → evaluate → score → write
└── models/
    ├── engagement.py   — LightGBM (regression_l1) + MAPIE SplitConformalRegressor + SHAP
    ├── impressions.py  — RandomForestRegressor on metadata only (no volume leakage)
    ├── performance.py  — RandomForestClassifier + isotonic calibration (FrozenEstimator)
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

**`warehouse.ml_model_runs`** — one row per (model, model_version) with `train_metrics` + `holdout_metrics` + `params` + `notes` as JSONB. This is the per-run audit trail Power BI plots for model-card dashboards; MLflow will subsume this in a later phase.

**Schema-relevant columns added in Phase 3a (when changing, update both [etl/ml/ddl.py](etl/ml/ddl.py) and the DAG's `ASSERTIONS` list):**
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

### Orchestration

[dags/express_fm_etl_dag.py](dags/express_fm_etl_dag.py): `start → test_db_connection → extract_and_load → transform → quality_gate → ml_predictions → notify_success → end`. The `quality_gate` task runs raw SQL assertions against the warehouse (FK integrity on `fact_hashtag_performance`, `reach ≤ impressions`, fact-count vs non-deleted staging count, etc.) and **hard-fails the DAG** on any violation. When changing the warehouse schema, update both the DDL in `transform.py` and the `ASSERTIONS` list in the DAG.

`docker-compose.yml` provisions **two separate** Postgres instances: `airflow-db` (Airflow metadata, internal-only) and `expressfm-db` (warehouse, exposed on host port **5433** to avoid clashing with a local Postgres on 5432). Inside containers the warehouse host is `expressfm-db:5432`; from your host machine it's `localhost:5433`. The image is `ademblggg/expressfm:latest`, built from [Dockerfile](Dockerfile) (Airflow 2.9.2 base).

## Conventions

- **Module sys.path hack**: each `etl/*.py` prepends the project root via `sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))` so modules work both as `python -m etl.foo` and when imported from `run_pipeline.py`/Airflow. Keep this pattern when adding new modules.
- **Run modules with `python -m etl.module`**, not `python etl/module.py` — the latter breaks relative imports.
- **Single DB connection helper**: never instantiate `psycopg2.connect` directly outside `etl/db.py` (the one exception is `scripts/reset_database.py`, which has to connect to the `postgres` system DB before `expressfm` exists). New batch inserts should go through `execute_values` from `etl/db.py`.
- **Star schema is the contract with Power BI**: relationships and DAX measures are documented in [README.md](README.md). Changing a fact or dimension key breaks the `.pbix` file — bump the schema "v" comment in `transform.py` and update the migration block.
- **`config/settings.py` is the single tuning surface** — environment-driven, with sensible defaults. Add new tunables here, not as module-level constants in `etl/`.
- **All `ml_*` DDL lives in [etl/ml/ddl.py](etl/ml/ddl.py)** — never `CREATE TABLE` inside a model module. `scripts/init_db.py` is the single owner that calls `init_staging() → init_warehouse() → init_ml()`. Migrations are idempotent `ALTER … IF NOT EXISTS` or `DO $$ … END $$` blocks; append to `ML_MIGRATIONS` in chronological order, never edit historical entries.
- **Honest holdout discipline:** any new ML model added to `etl/ml/models/` MUST take a `train_df` / `test_df` separation from `splits.time_based_split()`. Fit on `train_df` only; report holdout metrics via [etl/ml/metrics.py](etl/ml/metrics.py) with `prefix="holdout_"`. Persist via [writers.record_model_run()](etl/ml/writers.py) into `warehouse.ml_model_runs`. If a future contributor uses `cross_val_score(cv=5)` on temporal data, reject it on review.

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

**Test count:** 94 (47 data quality + 47 ML covering splits, features, metrics, calibration, anomaly categorisation, graph features, NLP helpers, Tunisian holidays, backtest bootstrap + cohort lookup).

**Phase 3a pinned deps** in [requirements.txt](requirements.txt):
- `lightgbm==4.6.0`, `mapie==1.4.0`, `shap==0.51.0`, `networkx==3.6.1`, `prophet==1.3.0`
- NLP stack: `torch>=2.10,<3`, `transformers>=4.46,<5` (5.x has an XLM-R tokenizer regression — do not upgrade), `sentence-transformers==5.5.0`, `sentencepiece==0.2.1`

**Where the outputs are consumed:**
- **Power BI (`DashboardPFE.pbix`)** — retrospective analytics. Connect to `localhost:5433` and consume the new columns: conformal bands on engagement predictions, SHAP drill-through JSONB, reliability diagrams (`ml_calibration`), anomaly categories, Prophet forecast bands, hashtag communities, backtest lift cards.
- **Web app (Phase 4, not yet built)** — predictive + interactive. FastAPI loads the LightGBM model + a Streamlit front-end exposes a "score this draft post" endpoint with SHAP explanation and "best slot for this content" recommendation. This is the defense demo.

**Phase 1 — Real API ingestion: DROPPED** (no client credentials for Express FM accounts). Frame in thesis as "deferred pending credential access"; the architecture is connector-agnostic so a future Meta/LinkedIn/YouTube connector is a localised swap. See [PFE upgrade plan memory](C:/Users/ademb/.claude/projects/c--Users-ademb-Desktop-PFE-Social-Media-BI-Project/memory/pfe-upgrade-plan.md) for the full revised plan.

**Next: Phase 3b (MLflow + feature store + drift) or Phase 4 (NLP + FastAPI + Streamlit demo).** Decide based on whether you want production infrastructure (3b) or the live defense demo (4) first.
