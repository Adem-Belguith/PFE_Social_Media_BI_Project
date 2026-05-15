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

**KPI ownership:** the engine only persists *physically-defined* metrics (raw counts) + the three recomputed rates from Pass 8 (`er_by_reach`, `er_by_impressions`, `ctr_computed`). All higher-level KPIs (`reach_rate`, `virality_rate`, `content_score`, …) live in Power BI as **DAX measures**, not in Python — by design. Don't add a `pass_derived_kpis` back to this file; if a new KPI is needed for ML, add it to the feature pipeline (`etl/ml/features.py`, to be created in Phase 3), not the quality engine.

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

### 4. ML — [etl/ml_predictions.py](etl/ml_predictions.py)
Six models writing to `warehouse.ml_*` tables so Power BI consumes a single source:
1. `ml_engagement_predictions` — Ridge regression on engagement rate.
2. `ml_impression_forecast` — RandomForest grid over (platform, program, day_of_week, hour).
3. `ml_performance_labels` — RandomForest LOW/MED/HIGH classifier.
4. `ml_anomaly_flags` — IsolationForest outlier flags.
5. `ml_trend_forecast` — linear 30-day forecast per (platform, program).
6. `ml_hashtag_performance` — rule-based scoring on `fact_hashtag_performance`, joined back to `dim_hashtag` by `hashtag_id`.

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
