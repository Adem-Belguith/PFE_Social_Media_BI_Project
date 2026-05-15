# Express FM — Social Intelligence ETL Pipeline (PostgreSQL edition)

```
PFE_Social_Media_BI_Project/
├── config/
│   ├── __init__.py
│   └── settings.py              ← all constants + PostgreSQL credentials
├── etl/
│   ├── __init__.py
│   ├── db.py                    ← psycopg2 connection helper
│   ├── data_quality.py          ← 10-pass cleaning engine
│   ├── extract_load.py          ← extract → clean → load staging tables
│   ├── transform.py             ← staging → warehouse dimensions + facts
│   └── ml_predictions.py        ← train ML models → write predictions to DB
├── dags/
│   └── express_fm_etl_dag.py    ← Apache Airflow DAG (optional)
├── tests/
│   ├── __init__.py
│   └── test_data_quality.py     ← unit + integration tests
├── scripts/
│   └── reset_database.py        ← drop & recreate the expressfm database
├── docs/
│   ├── AIRFLOW_SETUP.md         ← Airflow orchestration guide
│   ├── ML_POWERBI_INTEGRATION.md ← ML tables → Power BI guide
│   └── PROJECT_REVIEW.md        ← architecture review & improvement notes
├── data/                        ← drop raw JSON/CSV files here
├── reports/                     ← quality_report_YYYYMMDD_HHMMSS.json
├── logs/                        ← Airflow logs (if using Airflow)
├── plugins/                     ← Airflow plugins (if using Airflow)
├── run_pipeline.py              ← standalone entry point (no Airflow needed)
├── requirements.txt
├── docker-compose.yml           ← Airflow + PostgreSQL + pgAdmin stack
├── Dockerfile
├── deploy.ps1                   ← Windows: bring up the Airflow stack
└── README.md
```

---

## Quick start

```bash
# 1. Install
pip install -r requirements.txt

# 2. Create the database in PostgreSQL
psql -U postgres -c "CREATE DATABASE expressfm;"

# 3. Set credentials (Linux / macOS)
export PG_HOST=localhost
export PG_PORT=5432
export PG_DB=expressfm
export PG_USER=postgres
export PG_PASSWORD=password

# 3b. Set credentials (Windows PowerShell)
# $env:PG_HOST="localhost"; $env:PG_PORT="5432"; $env:PG_DB="expressfm"
# $env:PG_USER="postgres"; $env:PG_PASSWORD="password"

# 4. Initialise database schemas (one-time, idempotent)
python scripts/init_db.py

# 5. Run the full pipeline
python run_pipeline.py
python run_pipeline.py --with-ml     # also runs the ML stage

# 6. Run tests (no DB needed)
pytest tests/ -v
```

---

## Credentials

Credentials come from environment variables — the pipeline reads them at runtime via [config/settings.py](config/settings.py) `pg_kwargs()`:

```python
PG_HOST     = os.getenv("PG_HOST",     "localhost")
PG_PORT     = int(os.getenv("PG_PORT", "5432"))
PG_DB       = os.getenv("PG_DB",       "expressfm")
PG_USER     = os.getenv("PG_USER",     "postgres")
PG_PASSWORD = os.getenv("PG_PASSWORD", "password")
```

For Docker, copy `.env.example` to `.env` and edit it. Never commit the real `.env`.

---

## Connect Power BI to PostgreSQL

1. Open Power BI Desktop → **Get Data → PostgreSQL database**
2. Server: `localhost` (or your server IP), Port: `5432`
3. Database: `expressfm`
4. Data Connectivity mode: **Import**
5. Enter credentials: user `postgres`, password `password`
6. In Navigator, expand `warehouse` schema and load:
   - **Facts**: `fact_post_metrics`, `fact_hashtag_performance`
   - **Dimensions**: `dim_platform`, `dim_program`, `dim_date`, `dim_city`, `dim_hashtag`
   - **ML Predictions** (optional): `ml_engagement_predictions`, `ml_impression_forecast`, 
     `ml_performance_labels`, `ml_anomaly_flags`, `ml_trend_forecast`, `ml_hashtag_performance`

### Relationships to create in Model view

**Fact Post Metrics:**
```
fact_post_metrics[platform_id] → dim_platform[platform_id]   (many-to-one)
fact_post_metrics[program_id]  → dim_program[program_id]      (many-to-one)
fact_post_metrics[date_id]     → dim_date[date_id]            (many-to-one)
fact_post_metrics[city_id]     → dim_city[city_id]            (many-to-one)
```

**Fact Hashtag Performance:**
```
fact_hashtag_performance[hashtag_id]  → dim_hashtag[hashtag_id]    (many-to-one)
fact_hashtag_performance[platform_id] → dim_platform[platform_id]  (many-to-one)
fact_hashtag_performance[program_id]  → dim_program[program_id]    (many-to-one)
fact_hashtag_performance[date_id]     → dim_date[date_id]          (many-to-one)
```

### DAX measures

```dax
-- Basic metrics
Total Impressions = SUM(fact_post_metrics[impressions])
Total Reach = SUM(fact_post_metrics[reach])
Total Engagement = SUM(fact_post_metrics[engagement_total])

-- Engagement rate (engagement / reach)
Avg Engagement Rate % = DIVIDE(SUM(fact_post_metrics[engagement_total]), SUM(fact_post_metrics[reach])) * 100

-- Click-through rate (clicks / impressions)
Avg CTR % = DIVIDE(SUM(fact_post_metrics[clicks]), SUM(fact_post_metrics[impressions])) * 100

-- Video metrics
Total Watch Hours = DIVIDE(SUM(fact_post_metrics[watch_time_seconds]), 3600)
Avg View Duration = AVERAGE(fact_post_metrics[avg_view_duration_seconds])

-- Breakdown by engagement type
Total Likes = SUM(fact_post_metrics[likes])
Total Comments = SUM(fact_post_metrics[comments])
Total Shares = SUM(fact_post_metrics[shares])
Total Saves = SUM(fact_post_metrics[saves])
```

---

## Run options

```bash
# Standalone runner — extract & load → transform (warehouse)
python run_pipeline.py

# Same, plus ML stage (requires ≥50 fact rows)
python run_pipeline.py --with-ml

# Run an individual stage as a module
python -m etl.extract_load                  # extract & load only
python -m etl.extract_load --data-dir ./data
python -m etl.transform                     # transform only (staging must exist)
python -m etl.ml_predictions                # train + score + write to DB
python -m etl.ml_predictions --dry-run      # train + score only, no DB writes

# One-off: wipe and recreate the warehouse DB (prompts for confirmation)
python scripts/reset_database.py
```
