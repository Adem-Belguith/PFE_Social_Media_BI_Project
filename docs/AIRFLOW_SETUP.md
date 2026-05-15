# Airflow Setup Guide — Express FM ETL

## Prerequisites

- Docker & Docker Compose installed
- Your `.env` file configured (copy from `.env.example`)
- PostgreSQL running locally on localhost:5432 with database `expressfm`

## Quick Start

### 1. Environment Configuration

Your `.env` file is already configured with:
```
PG_HOST=localhost
PG_PORT=5432
PG_DB=expressfm
PG_USER=postgres
PG_PASSWORD=password
```

### 2. Start Airflow Stack

```bash
# Initialize the Airflow database (one-time only)
docker compose up airflow-init

# Start scheduler and webserver in background
docker compose up -d

# Check status
docker compose ps
```

### 3. Access the UI

- **URL:** http://localhost:8080
- **Username:** admin
- **Password:** admin

### 4. Enable the DAG

1. Open http://localhost:8080
2. Find "express_fm_daily_etl" in the DAG list
3. Click the toggle to **enable** the DAG
4. The DAG will run automatically at **06:00 (Africa/Tunis timezone)** every day

### 5. Manual DAG Trigger (for testing)

```bash
# Trigger a manual run
docker compose exec airflow-scheduler airflow tasks test express_fm_daily_etl extract_and_load 2026-04-09

# Or use the UI: click the play button on the DAG
```

## File Structure

```
.
├── dags/
│   └── express_fm_etl_dag.py       # Main ETL orchestration
├── logs/                            # Airflow task logs
├── plugins/                         # Custom plugins (optional)
├── docker-compose.yml               # Stack definition
├── .env                             # Your configuration (DO NOT COMMIT)
├── .env.example                     # Template (safe to commit)
├── .gitignore                       # Git ignore rules
├── config/                          # App config
├── etl/                             # ETL modules
├── data/                            # Source data
├── reports/                         # Quality reports
└── README.md                        # Project docs
```

## DAG Pipeline (6 tasks)

```
start
  ↓
test_db_connection (2 min SLA)
  ↓
extract_and_load (45 min SLA)
  ↓
transform (75 min SLA)
  ↓
quality_gate (80 min SLA)
  ↓
notify_success (on success only)
  ↓
end
```

## Logs & Monitoring

### View Airflow Logs

```bash
# Real-time logs of the scheduler
docker compose logs -f airflow-scheduler

# Real-time logs of the webserver
docker compose logs -f airflow-webserver

# Logs for a specific task
docker compose logs airflow-scheduler | grep "extract_and_load"
```

### View ETL Logs

The ETL generates detailed logs in:
- `logs/` — Airflow task logs
- `reports/quality_report_*.json` — Quality audit reports

### View PostgreSQL Logs

```bash
docker compose logs -f airflow-db
```

## Stopping & Cleanup

### Stop the Stack (keeps data)

```bash
docker compose down
```

### Full Reset (deletes Airflow DB, keeps ETL data)

```bash
docker compose down -v
rm -rf airflow_db_data/
```

## Troubleshooting

### DAG not showing up?

```bash
# Check DAG syntax
docker compose exec airflow-scheduler airflow dags test express_fm_daily_etl

# List all DAGs
docker compose exec airflow-scheduler airflow dags list

# Check logs for parse errors
docker compose logs airflow-scheduler | grep -i error
```

### Database connection error?

Verify your `.env` credentials:
```bash
docker compose exec airflow-scheduler python -c "
from config.settings import pg_kwargs
from etl.db import test_connection
print('Connecting...')
ok = test_connection()
print(f'Connected: {ok}')
"
```

### Out of memory?

Increase Docker memory in Docker Desktop settings or:
```bash
docker compose down
# Adjust memory in Docker Desktop > Preferences > Resources
docker compose up -d
```

## Advanced Configuration

### Add Email Alerts

Edit `.env`:
```
AIRFLOW__EMAIL__EMAIL_BACKEND=airflow.providers.sendgrid.utils.sendgrid.SendgridEmailBackend
SENDGRID_MAIL_FROM=your_email@example.com
SENDGRID_API_KEY=your_sendgrid_key
```

Then enable in the DAG:
```python
DEFAULT_ARGS = {
    "email": ["alerts@expressfm.tn"],
    "email_on_failure": True,
}
```

### Add Slack Alerts

1. Create a Slack Webhook: https://api.slack.com/apps
2. Add to `.env`: `SLACK_WEBHOOK_URL=https://hooks.slack.com/...`
3. Enable in the DAG (uncomment the Slack section in `_notify_failure`)

### Scale to Remote PostgreSQL

Update `.env`:
```
PG_HOST=your.remote.postgres.host
PG_PORT=5432
PG_DB=expressfm
PG_USER=your_user
PG_PASSWORD=your_password
```

## Monitoring Commands

```bash
# Show all running containers
docker compose ps

# Show resource usage
docker stats --no-stream

# SSH into scheduler
docker compose exec airflow-scheduler bash

# Run a manual extraction test
docker compose exec airflow-scheduler python -c "
from etl.extract_load import run
from pathlib import Path
report = run(Path('/opt/airflow/project/data'))
print(f'Extracted {report.total_output} records')
"
```

## Next Steps

1. ✅ Docker Compose stack is ready
2. ✅ DAG is created and configured
3. ✅ Database credentials are set
4. 🚀 Run `docker compose up airflow-init && docker compose up -d`
5. 🚀 Open http://localhost:8080 and enable the DAG
6. ✅ DAG will auto-run at 06:00 AM every day (Africa/Tunis time)

---

**Questions?** Check the logs:
```bash
docker compose logs -f airflow-scheduler
```
