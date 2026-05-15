# Express FM — Social Media BI Project · Full Review

> Detailed project review: architecture analysis, résumé entry, and improvement
> recommendations. Generated as a working reference for the PFE.

---

## Table of Contents
1. [Architecture Analysis](#1-architecture-analysis)
2. [Résumé Entry](#2-résumé-entry)
3. [Improvement Suggestions](#3-improvement-suggestions)
4. [Known Bugs — Quick Reference](#4-known-bugs--quick-reference)

---

## 1. Architecture Analysis

**The system:** an end-to-end ETL + BI pipeline for Express FM (Tunisian radio
station) social media analytics. ~2,000 posts across Facebook, Instagram,
LinkedIn, and YouTube are extracted from JSON/CSV, cleaned, loaded into a
PostgreSQL warehouse, scored by 6 ML models, and surfaced in Power BI.

### Data flow (4 layers)

| Layer | File | Responsibility |
|---|---|---|
| **Quality** | `etl/data_quality.py` | Multi-pass cleaning engine with a full row-level audit trail (`QualityReport`): schema fix, required-field drops, type coercion, range clamping, logical-consistency checks (reach ≤ impressions, engagement ≤ reach, watch-time/views consistency), Unicode/string normalization, hashtag cleaning, engagement-rate recalculation, IQR outlier capping, near-duplicate resolution. |
| **Extract/Load** | `etl/extract_load.py` | Loads raw files → runs the quality engine → **incremental UPSERT** into the `staging` schema. Real change-data-capture: MD5 `row_hash` for change detection, `post_change_log` (NEW/UPDATED/DELETED), **soft deletes** for posts that disappear from source, `pipeline_runs` run-metadata table. |
| **Transform** | `etl/transform.py` | `staging` → `warehouse` star schema. 5 dimensions (`dim_platform`, `dim_program`, `dim_date`, `dim_city`, `dim_hashtag`) + 2 facts (`fact_post_metrics`, `fact_hashtag_performance`). Idempotent DDL + migrations, incremental upsert on facts, soft-delete propagation, post-load assertions. Schema is at "v4" (the old `bridge_post_hashtag` was replaced with a proper fact table). |
| **ML** | `etl/ml_predictions.py` | 6 models scored back into `warehouse.ml_*` tables: Ridge engagement-rate predictor, RandomForest impression forecaster (a "best time to post" grid), RandomForest LOW/MED/HIGH performance classifier, IsolationForest anomaly detector, linear 30-day trend forecast, rule-based hashtag scorer. |

### Orchestration & infrastructure

- **Airflow DAG** (`dags/express_fm_etl_dag.py`): daily at 06:00 Africa/Tunis,
  task chain `start → test_db_connection → extract_and_load → transform →
  quality_gate → ml_predictions → notify_success → end`. Includes retries,
  per-task SLAs, `on_failure_callback`, `sla_miss_callback`,
  `max_active_runs=1`, XCom-passed quality summary.
- **Docker Compose** (`docker-compose.yml`): Airflow (LocalExecutor) + a
  dedicated Airflow-metadata Postgres + the Express FM **warehouse** Postgres +
  pgAdmin. Custom image `ademblggg/expressfm:latest` built from `Dockerfile`
  (Airflow 2.9.2 base).
- **Standalone runner** (`run_pipeline.py`): runs the same ETL outside Airflow,
  with an optional `--with-ml` flag.
- **BI:** `DashboardPFE.pbix`, Power BI Import mode, with the star-schema
  relationships and DAX measures documented in the README.

### Design decisions worth crediting

The staging/warehouse separation, **true incremental CDC with soft deletes**
(not a naive truncate-reload), the audit-trail-on-every-mutation quality engine,
a quality **gate** in the DAG that hard-fails the run, and writing ML output
back into the warehouse so Power BI reads a single source. For a graduation
project this is a genuinely solid architecture.

---

## 2. Résumé Entry

**End-to-End Social Media BI Pipeline — Express FM**
*Python, PostgreSQL, Apache Airflow, Docker, scikit-learn, Power BI*

- Built an automated ETL pipeline ingesting ~2,000 multi-platform social media
  posts (Facebook, Instagram, LinkedIn, YouTube) into a PostgreSQL
  **star-schema data warehouse** (5 dimensions, 2 fact tables) serving Power BI
  dashboards.
- Engineered a multi-pass **data-quality engine** with a full row-level audit
  trail — type coercion, range clamping, logical-consistency validation, IQR
  outlier capping, and near-duplicate resolution — producing per-run JSON
  quality reports.
- Implemented **incremental loading with change-data-capture**: MD5 row-hashing
  for change detection, soft deletes, a change log, and pipeline-run metadata —
  replacing full reloads with `INSERT … ON CONFLICT` upserts.
- Orchestrated the workflow in **Apache Airflow** (daily schedule, retries,
  per-task SLAs, failure callbacks) with a **data-quality gate** that fails the
  run on warehouse assertion violations.
- Trained and deployed **6 ML models** (engagement-rate regression, impression
  forecasting, performance classification, anomaly detection, trend
  forecasting, hashtag scoring) with results written back to the warehouse for
  direct BI consumption.
- **Containerized the full stack** with Docker Compose — Airflow, two
  PostgreSQL instances, and pgAdmin — and published a custom Airflow image.

> **Interview note:** the ML models currently score in-sample, so present that
> bullet as "built and deployed" rather than claiming validated predictive
> accuracy — the cross-validation MAE/F1 numbers in the logs are the defensible
> figures.

---

## 3. Improvement Suggestions

### Pipeline reliability

- ~~**Restore `pass_derived_kpis`.**~~ **Resolved (2026-05):** the higher-level
  KPIs are intentionally implemented as DAX measures in the Power BI dashboard,
  not in the Python engine. Lingering references (test class, test imports,
  docstring "Pass 9" line) have been removed; `clean_and_validate` is now an
  explicit 9-pass pipeline. If a higher-level KPI is needed for ML training,
  it belongs in `etl/ml/features.py`, not in the quality engine.
- **Make the gate real everywhere.** Have `transform.py:run()` raise on failed
  assertions, and add the quality-gate check to `run_pipeline.py` so standalone
  runs are protected too. Factor one shared `assert_warehouse_quality()` called
  by both.
- **Guarantee a `pipeline_runs` record even on early failure.** If
  `extract_load` raises before `_start_run`, no run is recorded. Insert the run
  row earlier and ensure `_finish_run('FAILED', ...)` always fires in the
  `except`.
- **Fix the hashtag delete-sync** to delete on the *joined* (post-level)
  condition, not two independent `IN` sets.

### Data quality

- **Add a severity model.** Today `engagement_exceeds_reach` is just a flag
  string. Add `quality_severity` (INFO/WARN/ERROR) so the gate can fail on
  ERROR-class issues and Power BI can show a data-trust indicator.
- **Validate at the source boundary.** A `pydantic` or `jsonschema` model for
  the raw API envelope makes a malformed file fail loudly at extract time
  instead of producing silent drops deep in the passes.
- **Use interpolated quartiles** in `pass_outlier_detection`
  (`numpy.percentile`) instead of `vals[n//4]` nearest-rank — and consider
  **per-platform** fences (a YouTube watch-time outlier ≠ a LinkedIn one).
- **Reconcile the date bounds:** `settings.py` has `DATE_MAX="2030-12-31"`, the
  standalone fallback in `data_quality.py` has `"2030-01-01"`.

### Performance

- **Move DDL/migrations off the hot path.** Put schema + migrations into a
  one-time `init_db.py` or adopt **Alembic**; the pipeline should assume the
  schema exists.
- **Batch the CSV upserts.** `_upsert_hashtag_perf` / `_upsert_program_perf`
  loop row-by-row with `cur.execute`; use `execute_values` like the post upsert
  already does.
- **Call `engineer_features` once** and pass the prepared frame to every model.
  Fit encoders once — ideally an sklearn `Pipeline` + `ColumnTransformer` with
  `OneHotEncoder(handle_unknown='ignore')` — instead of refitting
  `LabelEncoder` per call.
- At 2k rows none of this bites yet; in your defense, say so explicitly
  ("designed to scale; current volume is well within single-node limits").

### Orchestration

- **Thin out the DAG.** Move logic out of the `PythonOperator` callables (or use
  the TaskFlow `@task` API) so the callables are independently testable.
- **Pin the timezone in the DAG itself** (`pendulum.timezone("Africa/Tunis")`
  on `start_date`) rather than relying on a Compose env var.
- **Wire a real alert channel.** The `on_failure_callback` only logs — connect
  the Slack webhook stub that's already commented in, or email. A
  silently-failing daily job is the classic interview gotcha.
- **Trigger on data arrival.** A `FileSensor` or an Airflow Dataset on the
  `data/` drop tells a cleaner story than a fixed 06:00 cron.
- **Split ML into its own DAG** triggered by the ETL DAG — different failure
  profile and cadence, and an ML bug shouldn't block the warehouse refresh.

### Infrastructure

- **Get secrets out of the repo.** `.env` → `.env.example` with placeholders;
  real `.env` in `.gitignore`; rotate the committed Fernet/secret keys. Mention
  Airflow Connections/Variables or a secrets backend as the production answer.
- **Add `.dockerignore`** (exclude `logs/`, `reports/`, `data/`, `.git`,
  `__pycache__`) and **pin dependency versions** in `requirements.txt` — `>=`
  ranges make builds non-reproducible, which a thesis project should not be.
- **Gate the init container** — scheduler/webserver should wait on
  `airflow-init` via `depends_on: condition: service_completed_successfully`.
- **Add CI** (GitHub Actions: `pytest` + `ruff`/`flake8` on push). This alone
  would have caught the broken test import.

### BI layer

- **Configure Power BI incremental refresh** on the fact tables (partition by
  `date_id`) instead of full Import reloads; document the on-prem data gateway
  needed for scheduled refresh.
- **Extend `dim_date` into the future** so trend-forecast dates have dimension
  rows to join against — it currently only holds dates that appear in posts.
- **Surface pipeline health in the dashboard** — a card bound to
  `staging.pipeline_runs` (last successful run, rows processed, dropped count).
  Showing the pipeline's own health in the BI layer is a strong touch.
- **Ship the DAX measures inside the .pbix** (they're documented in the README —
  good — but should live in the model, on a dedicated Measures table).

---

## 4. Known Bugs — Quick Reference

| # | Severity | Location | Issue |
|---|---|---|---|
| 1 | ~~High~~ Resolved | `etl/data_quality.py` + `tests/test_data_quality.py` | ~~`pass_derived_kpis` is imported by the tests and advertised in the README/docstring as "Pass 9", but the function does not exist.~~ Resolved 2026-05: KPIs intentionally live as DAX measures in Power BI; engine is now a 9-pass pipeline; lingering import + test class removed. |
| 2 | **High** | `README.md` vs `config/settings.py:25` | README documents `POSTGRES_*` env vars; the code actually reads `PG_*`. Following the README silently uses localhost defaults. |
| 3 | **High** | `.env` | Airflow Fernet key, webserver secret key, and DB passwords committed in plaintext. |
| 4 | Medium | `etl/transform.py` | The post-load "quality gate" computes `all_passed` but only logs a warning — it never raises. `run_pipeline.py` has no gate at all. |
| 5 | Medium | `etl/transform.py` | `fact_hashtag_performance` delete-sync uses two independent `IN` clauses, so a deleted post can wipe hashtag rows belonging to non-deleted posts. |
| 6 | Medium | `etl/ml_predictions.py` | Models `.fit()` then `.predict()` on the same rows — `prediction_error` written to the warehouse is in-sample and optimistically biased. |
| 7 | Low | `etl/ml_predictions.py` | `engineer_features` called multiple times; `LabelEncoder` refit per call (latent train/score mismatch). |
| 8 | Low | `etl/extract_load.py`, `etl/transform.py` | DDL + `DROP TABLE` migrations run on every pipeline execution. |
| 9 | Low | `etl/db.py` | `execute_values` helper imported but never used. |
| 10 | Low | `Dockerfile` / `docker-compose.yml` | Dockerfile `COPY` is redundant — Compose bind-mounts `.` over it. |
| 11 | Low | `dags/express_fm_etl_dag.py` | DAG does not pin its own timezone; relies on a Compose env var. |
