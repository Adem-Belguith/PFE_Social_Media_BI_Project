# n8n — workflow automation for Express FM

n8n is the **operational + editorial automation layer** that sits next to
Airflow. Airflow orchestrates the *data pipeline*; n8n orchestrates the
*product* — the jobs that don't belong in a data DAG because they call the
serving API, wait on a human, or fan out to email. Each workflow proves a
distinct capability:

| # | Workflow | What it does | n8n capability | File |
| - | -------- | ------------ | -------------- | ---- |
| 1 | **Pipeline Run Report** | After each ETL run, emails a SUCCESS/FAILED digest: ingested + CDC changes (NEW·UPDATED·DELETED), quality fixes (scoped to records changed this run), ML model health, drift status, warehouse totals | Scheduled reporting over the CDC + quality + ML tables | [pipeline_run_report.json](workflows/pipeline_run_report.json) |
| 2 | **Morning Editorial Radar** | Picks one lead news story → drafts it for all platforms × FR/AR/EN (one Gemini call) → scores + finds best slot → emails one rich digest (every draft + long-form article) → hands the lead draft to Content Approval | Multi-step API + AI orchestration (forward-looking) | [morning_editorial_radar.json](workflows/morning_editorial_radar.json) |
| 3 | **Content Approval** | Receives a draft, emails the editor Approve/Reject buttons, **waits** for the click, logs the decision, then **waits until the recommended slot** to send a "post now" reminder | Human-in-the-loop (`Wait`/resume + timed wait) | [content_approval.json](workflows/content_approval.json) |
| 4 | **Underperformer Post-Mortem** | Weekly: pulls the posts that fell furthest below the model's expectation, feeds each one's SHAP drivers to Gemini, emails a coaching note per post | SHAP + LLM diagnostics (backward-looking) | [underperformer_postmortem.json](workflows/underperformer_postmortem.json) |

#2 and #4 are a matched pair: the Radar says *what to post next*, the
Post-Mortem says *what to learn from what missed*. #2 → #3 is the other
pair: a Radar opportunity becomes an approvable draft.

> **History:** two earlier workflows — a failure-alert webhook and a
> retrospective daily KPI brief — were retired. The Run Report (#1) now covers
> failure visibility (it reports FAILED runs too) and the Radar (#2) supersedes
> the retrospective brief. The `staging.pipeline_alerts` table and the DAGs'
> `on_failure_callback` still exist; with the webhook workflow gone those POSTs
> simply no-op (the helper in `etl/notifications.py` swallows the error). If you
> want instant failure pings back, re-add a webhook→Postgres workflow or point
> `N8N_WEBHOOK_URL_FAILURE` at a different sink.

| Service | URL                         | Auth                                                       |
| ------- | --------------------------- | ---------------------------------------------------------- |
| n8n     | http://localhost:5678       | Owner account created on first visit (one-time wizard)     |
| Webhook | http://n8n:5678/webhook/... | Inside the docker network; from host use `localhost:5678/` |

The full stack stays optional — if the n8n container is stopped, every
Airflow callback that targets it logs a warning and continues. Nothing in
the data pipeline depends on n8n being healthy.

### Shared prerequisites for the new workflows

- **Postgres credential** `Express FM warehouse` and **SMTP credential**
  `Express FM Gmail SMTP` — set up once (see the two sections far below);
  every workflow references them by these exact names.
- **API calls** (#2 Radar, #4 Post-Mortem) hit the FastAPI service at
  **`http://api:8000`** (the in-network service name from `docker-compose.yml`).
  These endpoints (`/news`, `/generate-post`, `/score`, `/recommend`, `/chat`)
  are **not auth-gated**, so no token is needed — but the `api` service must be
  up and its `@production` model loaded (`GET http://localhost:8001/health`
  → `model_loaded: true`). Gemini endpoints also need `GOOGLE_API_KEY` set on
  the `api` service.
- **`staging.content_approvals` table** (#3) is created by
  `python scripts/init_db.py` (DDL lives in [etl/extract_load.py](../etl/extract_load.py)
  next to `pipeline_alerts`). Run init once before publishing #3.
- After importing each workflow: confirm the Postgres/SMTP nodes show the
  bound credential (no red badge), replace the `CHANGE_ME` From/To addresses
  in every Email node, then **Save → Publish**.

---

## First-time setup (~5 minutes)

```powershell
docker compose up -d n8n
```

Open <http://localhost:5678>, complete the owner-account wizard (email +
password — stored only locally in the `n8n_data` volume).

### 1 — Create the Postgres credential

Workflows read the warehouse (run report, post-mortem) and log decisions (content approval):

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

### 2 — Create the Gmail SMTP credential (configure IN the n8n UI — never paste it here)

All four workflows send email, so this is required.

> ⚠️ Set the Gmail app-password **directly in the n8n Credentials screen**.
> Do NOT send it in chat or commit it — n8n stores it encrypted in the
> `n8n_data` volume.

1. Sidebar → **Credentials** → **+ Add credential** → search **SMTP**.
2. Fill in (reuse the same Gmail app-password as the API's `SMTP_*` in `.env`):
   - **Credential name:** `Express FM Gmail SMTP` *(must match — every workflow references this exact name)*
   - **Host:** `smtp.gmail.com`  ·  **Port:** `587`
   - **User:** your Gmail address
   - **Password:** the 16-char Gmail app-password (App passwords, NOT your login password)
   - **SSL/TLS:** STARTTLS (port 587)
3. **Save**.

### 3 — Import each workflow

For every file in `workflows/`: Sidebar → **Workflows** → top-right **⋯** →
**Import from file** (the folder is also mounted read-only at `/workflows/`
inside the container). After import, open the workflow and:

- confirm each **Postgres** node is bound to `Express FM warehouse` and each
  **Email** node to `Express FM Gmail SMTP` (red badge = unbound);
- replace the `CHANGE_ME` From/To addresses in every Email node;
- **Save → Publish**.

> **Postgres-insert gotcha (Content Approval only):** n8n's "Map Each Column
> Manually" mode auto-fills the `id` primary key with `0`. Leave it and the
> first insert works but every later one fails with a duplicate-key error.
> Open the *Insert pending approval* node → **Values to Send** → remove the
> `id` row (trash icon). The mapped columns should be `draft_id`, `platform`,
> `program`, `headline`, `body`, `target_day`, `target_hour`, `predicted_er`,
> `decision`, `payload` — no `id`.

---

## Per-workflow notes

### 1 · Pipeline Run Report — [pipeline_run_report.json](workflows/pipeline_run_report.json)
**Schedule 06:45 → Postgres (one query) → Code (HTML) → Email.** Reports, for
the latest `staging.pipeline_runs` row: volume, CDC changes (NEW·UPDATED·DELETED),
**data-quality fixes scoped to the records that changed this run** (joins
`post_change_log` — a no-change run reads "No quality fixes" instead of the full
~49k re-audit the stateless 9-pass engine performs every run), **ML model health**
(engagement `model_version` + holdout MAE from `ml_model_runs`), **drift** (stable /
significant features from `ml_drift_log`), and **warehouse totals**. Green/SUCCESS
or red/FAILED. Test: **Execute Workflow** (no Gemini, no webhook — the quick one).

### 2 · Morning Editorial Radar — [morning_editorial_radar.json](workflows/morning_editorial_radar.json)
**Schedule 06:30 → `GET /news` → lead story → `/news/article` → `/generate-post`
(all platforms × FR/AR/EN, ONE Gemini call) → `/score` → `/recommend` → Code
builds one rich email → Email + POSTs the lead draft to the Content Approval
webhook.** Single Gemini call by design — 3 rapid `/generate-post` calls hit the
free-tier rate limit (`429`), so we develop one lead story fully instead. The
email shows every platform×language draft + the long-form article + predicted ER +
best slot. `article_text` falls back `body → summary → title` so generate-post is
never empty. Needs the `api` service up + model loaded + `GOOGLE_API_KEY` set.
Test: **Execute Workflow** (~10–20s).

### 3 · Content Approval — [content_approval.json](workflows/content_approval.json)
**Webhook → insert pending → email Approve/Reject → `Wait` (resume) → record
decision → if approved: `Wait until slot` → reminder email → mark sent.** This
is the human-in-the-loop showcase: the approval email's buttons point at
`$execution.resumeUrl`, so clicking one resumes the paused execution. On
approve it computes the next occurrence of the draft's `(target_day,
target_hour)` and pauses until then before sending the "post now" reminder.
It **does not publish** — platform credentials are out of scope; the editor
copies the approved draft in manually (swap the reminder node for a publish
node if/when credentials exist). Writes to `staging.content_approvals` — run
`python scripts/init_db.py` once so the table exists.

Fire a test draft from the host:

```powershell
$body = @{
  draft_id     = "test-001"
  platform     = "LinkedIn"
  program      = "Eco Mag"
  headline     = "Tunisia's startup ecosystem hits record funding"
  body         = "Draft body the editor will review..."
  target_day   = "Wednesday"
  target_hour  = 12
  predicted_er = 4.2
} | ConvertTo-Json

Invoke-RestMethod -Method Post `
  -Uri http://localhost:5678/webhook/content-approval `
  -ContentType "application/json" -Body $body
```

Then check the inbox for the approval email, click **Approve**, and verify:

```powershell
docker compose exec expressfm-db psql -U postgres -d expressfm `
  -c "SELECT id, draft_id, decision, target_day, target_hour, reminder_sent, decided_at
      FROM staging.content_approvals ORDER BY id DESC LIMIT 5;"
```

### 4 · Underperformer Post-Mortem — [underperformer_postmortem.json](workflows/underperformer_postmortem.json)
**Schedule Sun 18:00 → Postgres (worst 5 underperformers + SHAP) → per post:
`/chat` (Gemini coaching note) → Code → Email.** Joins `ml_anomaly_flags`
(`anomaly_category = 'UNDERPERFORMED'`, latest `model_version`) to the post
title and the engagement model's `shap_top_features`, then asks Gemini for a
two-sentence coaching note grounded in the top negative drivers. Test:
**Execute Workflow** (needs ML outputs present in the warehouse).

---

## Future work (out of scope for the 4-workflow set)

- **Telegram/Slack fan-out + de-dup** — add a channel node to any of the
  email workflows; for failures, guard with an `IF` that checks for a recent
  matching alert before notifying.
- **Drift escalation → GitHub issue** — a 5th workflow that opens a pre-filled
  issue when `drift_monitor` flags a feature as significantly drifting.
- **Real publish step** in Content Approval — swap the reminder email for a
  Meta/LinkedIn node once platform credentials exist (a one-node change).
