# n8n — workflow automation for Express FM

n8n sits next to Airflow and handles the "operational glue" jobs that don't
belong in a data DAG: receiving alert webhooks, fanning them out to Slack /
Discord / email, daily KPI digests, future auto-publish of approved drafts,
etc.

| Service | URL                         | Auth                                                       |
| ------- | --------------------------- | ---------------------------------------------------------- |
| n8n     | http://localhost:5678       | Owner account created on first visit (one-time wizard)     |
| Webhook | http://n8n:5678/webhook/... | Inside the docker network; from host use `localhost:5678/` |

The full stack stays optional — if the n8n container is stopped, every
Airflow callback that targets it logs a warning and continues. Nothing in
the data pipeline depends on n8n being healthy.

---

## First-time setup (~5 minutes)

```powershell
docker compose up -d n8n
```

Open <http://localhost:5678>, complete the owner-account wizard (email +
password — stored only locally in the `n8n_data` volume).

### 1 — Create the Postgres credential

Workflows need a connection to the warehouse to write alerts:

1. Sidebar → **Credentials** → **+ Add credential** → search **Postgres**.
2. Fill in:
   - **Credential name:** `Express FM warehouse` *(must match — workflow
     JSON references this exact name)*
   - **Host:** `expressfm-db` *(in-network hostname, NOT `localhost`)*
   - **Database:** `expressfm`
   - **User:** `postgres`
   - **Password:** `password` *(or your `$env:PG_PASSWORD`)*
   - **Port:** `5432`
   - **SSL:** disable
3. **Save** — the test should turn green.

### 2 — Import the starter workflow

1. Sidebar → **Workflows** → top-right **⋯** → **Import from file**.
2. Pick `n8n/workflows/airflow_failure_alert.json` *(also mounted read-only
   inside the container at `/workflows/airflow_failure_alert.json` if you'd
   rather paste than upload).*
3. Open the imported workflow, verify the **Postgres** node is bound to
   the `Express FM warehouse` credential (n8n shows a red badge if not).
4. **Important gotcha — remove the `id` row:** when n8n imports the
   Postgres node, the "Map Each Column Manually" mode auto-populates
   every column it sees in the table schema, **including the `id`
   primary key (defaulted to `0`)**. If you leave it, the first insert
   succeeds with `id=0` and every subsequent insert fails with a
   duplicate-key error. To fix: open the Postgres node → scroll to
   **Values to Send** → hover the `id` row → click the trash icon on
   its left to remove it. The list must contain exactly 8 rows:
   `dag_id`, `task_id`, `run_id`, `logical_date`, `severity`,
   `error_message`, `source`, `payload`. Then **Save** + **Publish**.
5. Top-right **Publish** → orange **Publish** in the modal.

That's it — the webhook is now live at:

```
http://n8n:5678/webhook/airflow-failure      (inside docker network)
http://localhost:5678/webhook/airflow-failure (from host)
```

---

## Smoke test

From the host, fire a fake failure event:

```powershell
$body = @{
  dag_id        = "express_fm_daily_etl"
  task_id       = "ml_predictions"
  run_id        = "manual__2026-05-18T10:00:00"
  logical_date  = "2026-05-18T10:00:00+00:00"
  severity      = "ERROR"
  error_message = "smoke test from PowerShell"
  source        = "manual"
} | ConvertTo-Json

Invoke-RestMethod -Method Post -Uri http://localhost:5678/webhook/airflow-failure `
  -ContentType "application/json" -Body $body
```

Then check the alert landed:

```powershell
docker compose exec expressfm-db psql -U postgres -d expressfm `
  -c "SELECT id, dag_id, task_id, severity, error_message, created_at
      FROM staging.pipeline_alerts ORDER BY id DESC LIMIT 5;"
```

You should see your `smoke test from PowerShell` row.

---

## How Airflow calls this

Both DAGs (`express_fm_daily_etl`, `express_fm_weekly_bakeoff`) declare an
`on_failure_callback` that ends up in [etl/notifications.py](../etl/notifications.py):

```python
post_failure_to_n8n({
    "dag_id": dag_id,
    "task_id": task_id,
    "run_id": run_id,
    "logical_date": exec_dt.isoformat(),
    "severity": "ERROR",
    "error_message": str(exception),
    "source": "airflow",
})
```

The webhook URL comes from the `N8N_WEBHOOK_URL_FAILURE` env var on the
airflow services (set in `docker-compose.yml`). Override to `""` to disable
the routing without touching code — the helper logs and returns silently.

---

## Inspecting alerts

```sql
-- Recent unacknowledged alerts
SELECT id, dag_id, task_id, severity, created_at, error_message
FROM staging.pipeline_alerts
WHERE NOT acknowledged
ORDER BY created_at DESC
LIMIT 20;

-- Acknowledge an alert
UPDATE staging.pipeline_alerts
SET acknowledged = TRUE, acknowledged_at = NOW()
WHERE id = <alert_id>;

-- Failure frequency per task in the last 30 days
SELECT task_id, COUNT(*) AS n_failures
FROM staging.pipeline_alerts
WHERE created_at > NOW() - INTERVAL '30 days'
GROUP BY task_id
ORDER BY n_failures DESC;
```

---

## What to add next (not done yet)

The starter workflow only persists the alert. Real ops needs:

1. **Slack / Discord / email fan-out** — add a second node downstream of the
   Postgres insert. n8n has first-class nodes for all three; the Discord
   path needs only a webhook URL (1-min setup on a server you own).
2. **De-dup window** — silence repeat alerts for the same `(dag_id, task_id)`
   within a 30-min window. Add an `IF` node that queries
   `pipeline_alerts` for recent matches before fanning out.
3. **Drift escalation** — second workflow: when `drift_monitor` flags a
   feature as significantly drifting, post to GitHub Issues with the
   feature list pre-filled.
4. **Daily KPI digest** — cron-triggered (07:00), query the warehouse for
   yesterday's top posts + ER trend, render HTML email, send to the editor.
