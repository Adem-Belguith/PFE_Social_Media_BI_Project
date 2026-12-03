# Engagement Intelligence

**A social media analytics and AI platform for a newsroom: it gathers every post from every channel, learns what makes content perform, and helps the team decide what to publish and when.**

My end-of-studies engineering project (PFE), built during my internship as a Data & AI Consultant at EY. It was built for a media company's social media team. The client's name and data are confidential and are not part of this repository: it ships with an invented demo dataset in the same format, so everything runs end to end.

---

## What it does, in plain words

| The team asks | The platform answers with |
| --- | --- |
| *How did we do last week?* | A warehouse of every post across Facebook, Instagram, LinkedIn and YouTube, refreshed automatically and read through Power BI dashboards. |
| *Will this post do well?* | A score for a draft before it is published, with a confidence range and the reasons behind it. |
| *When should we post it?* | The best time slot for that content on each platform, from what has worked in the past. |
| *What should we write about today?* | Drafts in French built from the day's Tunisian news, sent to the team for approval. |
| *Why did this post flop?* | Unusual results are flagged as viral, under-performing or a data problem, with a short note on what to do next. |
| *Can I just ask a question?* | A chat assistant that answers from the warehouse by running read-only SQL, not by guessing. |

---

## Screenshots

All taken from this repository running locally on the demo dataset. The AI features (Studio and Assistant) call Google Gemini.

**Sign in.** Accounts are requested, then approved by an administrator.

![Sign-in page](docs/screenshots/login.png)

**Score a draft before publishing.** A predicted engagement rate with an 80% range, how similar past posts did, and what pushes the prediction up or down.

![Scoring a draft post](docs/screenshots/score.png)

**Find the best time to post.** Every hour of the week is scored for the same draft, and the top five slots are ranked against the time the team had planned.

![Best time to post](docs/screenshots/best-time.png)

**Start from today's news.** Tunisian business and general news, one click away from the content studio.

![News feed](docs/screenshots/news.png)

**Turn an article into drafts.** The studio writes a post for each platform and language, suggests the programme it fits, and gives each draft its best slot. One click sends a draft to the scorer.

![Content studio](docs/screenshots/studio.png)

**Ask the data.** The assistant answers by running read-only SQL on the warehouse, draws a chart when it helps, and suggests follow-up questions.

![Editorial assistant](docs/screenshots/assistant.png)

**Control who gets in.** Administrators approve access requests and manage accounts.

![Administration](docs/screenshots/admin.png)

**Every model is tracked.** Each pipeline run logs its models to MLflow, and the winners are registered for production.

![MLflow training runs](docs/screenshots/mlflow-runs.png)

**Automations do the routine work.** The morning radar picks the lead story, drafts and scores a post, finds the best slot and sends it for approval.

![n8n morning radar workflow](docs/screenshots/n8n-radar.png)

The Dashboard page embeds the Power BI report, which was built on the client's data, so it is not shown here. Its model and DAX measures are documented in [`docs/`](docs).

---

## How it fits together

```mermaid
flowchart LR
  A[Social exports<br/>4 platforms<br/>+ news RSS] --> B[Ingest<br/>validate]
  B --> C[Quality<br/>10-pass cleaning]
  C --> D[(Warehouse<br/>star schema<br/>PostgreSQL)]
  D --> E[Models<br/>train, compare,<br/>register]
  E --> F[Serve<br/>FastAPI]
  D --> G[Power BI<br/>dashboards]
  F --> H[Web app<br/>Next.js]
  F --> I[Automations<br/>n8n + Gemini]
  O[Airflow orchestration · MLflow registry · Prometheus + Grafana monitoring · CI on GitHub Actions] -.- D
```

1. **Ingest.** Platform exports are validated against a schema at the door; anything malformed is logged, not silently dropped.
2. **Quality.** A ten-pass cleaning engine fixes types, duplicates, outliers and inconsistent metrics, and writes an audit trail of every change.
3. **Warehouse.** A star schema (posts and hashtags as facts; platform, programme, date, city and hashtag as dimensions), loaded incrementally.
4. **Models.** Several algorithms compete for each task in a weekly bake-off; the winner is registered in MLflow and picked up by the API without a code change.
5. **Serve.** A FastAPI service for scoring, recommendations, news and the assistant, used by a Next.js web app and by n8n automations.

---

## Why it was built this way

- **Honest validation.** Models train on older posts and are tested on the most recent ones, never on shuffled folds that let a model see the future.
- **Uncertainty, not false precision.** Engagement predictions come with a conformal interval (MAPIE).
- **Explanations.** Every prediction keeps its top SHAP drivers, so the app can say *why* a post is expected to perform.
- **Calibration.** Performance-tier probabilities are isotonic-calibrated, so "80% likely" actually means 80%.
- **Local seasonality.** Prophet forecasts per platform and programme use a Tunisian holiday calendar, Ramadan included.
- **Actionable anomalies.** Anomalies come from model residuals and are labelled, so each flag says what to do next.
- **Grounded AI.** The Gemini assistant answers data questions by querying the warehouse with read-only SQL.
- **Operations.** Everything is containerised, monitored, checked for drift daily, and tested in CI.

---

## What's inside

| Folder | What it holds |
| --- | --- |
| [`etl/`](etl) | Extract, validate, clean and load; the warehouse transform; the quality gate |
| [`etl/ml/`](etl/ml) | Features, time-based splits, models, bake-off, SHAP, drift, backtest, MLflow helpers |
| [`app/api/`](app/api) | FastAPI service: scoring, best-time recommendations, news, drafts, assistant, accounts |
| [`app/web/`](app/web) | Next.js web app: Score, Best time, Studio, News, Assistant, Dashboard, Admin |
| [`dags/`](dags) | Airflow DAGs: the daily pipeline and the weekly model bake-off |
| [`n8n/`](n8n) | Automations: morning editorial radar, content approval, run report, under-performer post-mortem |
| [`observability/`](observability) | Prometheus and Grafana configuration |
| [`docs/`](docs) | Airflow setup, Power BI model and DAX measures, ML to Power BI integration |
| [`scripts/`](scripts) | Database setup and the demo data generator |
| [`tests/`](tests) | Unit tests, plus database tests run in CI against a real PostgreSQL |

**Models:** LightGBM engagement predictor with conformal intervals · impressions forecaster · calibrated random-forest performance tiers · residual-based anomaly detector · Prophet 30-day trends · hashtag co-occurrence graph (PageRank, communities) · multilingual NLP features.

**Stack:** Python, PostgreSQL, Apache Airflow, scikit-learn, LightGBM, XGBoost, Prophet, SHAP, MAPIE, MLflow, FastAPI, Next.js, Tailwind, n8n, Google Gemini, Docker, Prometheus, Grafana, Power BI, GitHub Actions.

---

## Run it

You need Docker Desktop.

```bash
cp .env.example .env                  # then fill in the values you need
docker compose up -d --build newsroom-db mlflow api web
docker compose run --rm airflow-scheduler python scripts/init_db.py
docker compose run --rm airflow-scheduler python run_pipeline.py --with-ml
```

On Windows, `./start.ps1 -Build` does the same and prints the URLs (`-Full` adds Airflow, monitoring and n8n).

| Service | URL |
| --- | --- |
| Web app | http://localhost:3000 |
| API docs | http://localhost:8001/docs |
| MLflow | http://localhost:5000 |
| Airflow | http://localhost:8080 |
| Grafana | http://localhost:3001 |
| n8n | http://localhost:5678 |

**Data.** `data/` holds an invented demo dataset: four platforms, six fictional programmes, 2,000 posts. Regenerate or resize it with `python scripts/make_demo_data.py --posts-per-platform 1000`. Results on demo data are illustrative only.

**Tests.** `pytest -m "not db"` runs without a database; `pytest -m db` needs the warehouse loaded.

---

Adem Belguith · [Portfolio](https://adem-belguith.github.io) · [LinkedIn](https://www.linkedin.com/in/adem-belguith)
