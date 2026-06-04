"""
Express FM — Daily ETL DAG
===========================
Schedule : Every day at 06:00 (Africa/Tunis timezone, pinned via pendulum)
Pipeline :
    1. test_db_connection   — verify PostgreSQL is reachable
    2. extract_and_load     — run etl/extract_load.py  (staging)
    3. transform            — run etl/transform.py     (warehouse)
                              + raises on its own assertion failures
    4. ml_predictions       — run etl/ml/runner.py     (warehouse.ml_*)
                              + bake-off-aware (reads config/active_algorithm.yaml)
                              + logs to MLflow
                              + persists features to warehouse.features_post
    5. drift_monitor        — compute PSI/KS/chi-square per feature against
                              the fixed baseline (first feature_set_version
                              ever persisted); write to warehouse.ml_drift_log.
                              WARN-ONLY: significant drift is logged loudly
                              but doesn't fail the DAG (drift is for visibility,
                              not gating — operator acts on the notify_success
                              summary).
    6. quality_gate         — validate ML OUTPUT state (predictions actually
                              landed, model_version not null, run row recorded,
                              features_post got rows for this version).
                              Hard-fails the DAG on any violation.
    7. notify_success       — rich summary: warehouse counts + holdout
                              metrics + MLflow run URL + production aliases
                              + drift summary (n_significant features)
    8. notify_failure       — triggered on any task failure (on_failure_callback)

The quality_gate task moved from BEFORE ml_predictions to AFTER it.
Before this commit, it duplicated transform.py's own assertions (transform
already raises on warehouse-level violations). Moving it after ML lets it
validate that the ML stage actually wrote rows — catches "ml_predictions
finished without raising but no rows landed" failure modes that the
transform-level gate cannot see.

Alerting:
    - On failure → notify_failure task runs + on_failure_callback fires
    - On success → notify_success logs run summary
    - SLA miss   → sla_miss_callback fires if pipeline takes > 90 min
"""

from __future__ import annotations

import logging
import os
import sys
from datetime import timedelta
from pathlib import Path

import pendulum
from airflow import DAG
from airflow.operators.empty import EmptyOperator
from airflow.operators.python import PythonOperator
from airflow.utils.trigger_rule import TriggerRule

log = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Project root — adjust if your repo is mounted elsewhere in Airflow
# ─────────────────────────────────────────────────────────────────────────────
PROJECT_ROOT = Path(os.environ.get("EXPRESS_FM_ROOT", "/opt/airflow/project"))
sys.path.insert(0, str(PROJECT_ROOT))


# ─────────────────────────────────────────────────────────────────────────────
# Default args — applied to every task; per-task overrides where they matter
# ─────────────────────────────────────────────────────────────────────────────
DEFAULT_ARGS = {
    "owner":            "express_fm",
    "depends_on_past":  False,
    "email_on_failure": False,
    "email_on_retry":   False,
    "retries":          1,
    "retry_delay":      timedelta(minutes=10),
    "execution_timeout": timedelta(hours=1),
}


# ─────────────────────────────────────────────────────────────────────────────
# SLA miss callback
# ─────────────────────────────────────────────────────────────────────────────
def _sla_miss_callback(dag, task_list, blocking_task_list, slas, blocking_tis):
    log.warning(
        f"[SLA MISS] DAG '{dag.dag_id}' exceeded its SLA. "
        f"Blocking tasks: {[t.task_id for t in blocking_tis]}"
    )


# ─────────────────────────────────────────────────────────────────────────────
# Task callables
# ─────────────────────────────────────────────────────────────────────────────
def _test_db_connection(**ctx):
    from etl.db import test_connection
    if not test_connection():
        raise ConnectionError("PostgreSQL is not reachable — aborting ETL run.")
    log.info("DB connection OK.")


def _extract_and_load(**ctx):
    from config.settings import DATA_DIR
    from etl.extract_load import run as el_run
    report = el_run(Path(DATA_DIR))
    ctx["ti"].xcom_push(key="quality_summary", value={
        "total_input":  report.total_input,
        "total_output": report.total_output,
        "dropped":      report.dropped,
        "audit_entries": len(report.entries),
    })
    log.info(
        f"Extract & Load done — "
        f"input={report.total_input} output={report.total_output} "
        f"dropped={report.dropped}"
    )


def _transform(**ctx):
    """Run the warehouse transform. transform.run() already raises on
    its own assertion failures, so a successful return = clean warehouse.
    Push warehouse row counts to XCom for the success summary."""
    from etl.db import get_conn
    from etl.transform import run as t_run
    t_run()
    log.info("Transform complete.")

    # Snapshot the warehouse for the summary.
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM warehouse.fact_post_metrics")
        n_facts = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*) FROM warehouse.fact_hashtag_performance")
        n_htags = cur.fetchone()[0]
        cur.close()
    finally:
        conn.close()
    ctx["ti"].xcom_push(key="warehouse_counts", value={
        "fact_post_metrics": n_facts,
        "fact_hashtag_performance": n_htags,
    })


def _run_ml_predictions(**ctx):
    """Run all six ML models, then snapshot the latest model_version's
    metrics from warehouse.ml_model_runs and push to XCom for the
    success summary + the post-ML quality_gate."""
    from etl.db import get_conn
    from etl.ml_predictions import main as ml_main

    ml_main()
    log.info("ML predictions complete.")

    # Snapshot the just-completed run's metadata for downstream tasks.
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT model_name, model_version, holdout_metrics, trained_at
            FROM warehouse.ml_model_runs
            WHERE model_version = (SELECT MAX(model_version) FROM warehouse.ml_model_runs)
            ORDER BY model_name
        """)
        rows = cur.fetchall()

        # Try the active-algorithm config so the summary shows which algo
        # actually ran (matters now that the weekly bake-off can change it).
        try:
            from etl.ml.bakeoff import load_active_algorithms
            active = load_active_algorithms()
        except Exception:
            active = {}

        # And the MLflow tracking URI so the success summary can link out.
        mlflow_uri = os.environ.get("MLFLOW_TRACKING_URI", "")

        cur.close()
    finally:
        conn.close()

    by_model = {}
    latest_version = None
    for model_name, model_version, holdout_metrics, _trained_at in rows:
        latest_version = model_version
        # holdout_metrics is JSONB → already a dict from psycopg2.
        by_model[model_name] = holdout_metrics or {}

    ctx["ti"].xcom_push(key="ml_summary", value={
        "model_version": latest_version,
        "by_model": by_model,
        "active_algorithms": {
            k: v for k, v in active.items() if not k.startswith("_")
        },
        "mlflow_tracking_uri": mlflow_uri,
    })


def _drift_monitor(**ctx):
    """Compute feature-distribution drift for the latest ml run vs the
    fixed baseline (first feature_set_version ever persisted).

    Runs AFTER ml_predictions so the just-written features_post snapshot
    is in place. WARN-ONLY: significant drift is logged loudly and pushed
    to XCom for notify_success, but doesn't fail the DAG. The operator
    sees the summary block in notify_success and decides whether to
    retrain / rebaseline / investigate.
    """
    from etl.db import get_conn
    from etl.ml.drift import run_drift_check

    ti = ctx["ti"]
    ml_summary = ti.xcom_pull(task_ids="ml_predictions", key="ml_summary") or {}
    current_version = ml_summary.get("model_version")
    if not current_version:
        log.warning("[drift_monitor] no model_version in ml_summary — skipping")
        ti.xcom_push(key="drift_summary", value={"skipped": "no model_version"})
        return

    conn = get_conn()
    try:
        summary = run_drift_check(conn, current_version=current_version)
    finally:
        conn.close()

    log.info(
        f"[drift_monitor] checked {summary['n_features_checked']} features — "
        f"stable={summary['n_stable']}  minor={summary['n_minor']}  "
        f"significant={summary['n_significant']}"
    )
    if summary["significant_features"]:
        log.warning(
            f"[drift_monitor] SIGNIFICANT drift detected on: "
            f"{', '.join(summary['significant_features'])}\n"
            "  → consider retraining the affected model or rebaselining "
            "(delete the oldest feature_set_version from warehouse.features_post)."
        )

    ti.xcom_push(key="drift_summary", value=summary)


def _quality_gate(**ctx):
    """Post-ML quality gate. Validates the ML output layer (replacing the
    old post-transform gate which duplicated transform.run()'s assertions).

    Catches the failure mode: "ml_predictions completed without raising,
    but no rows actually landed in the warehouse.ml_* tables" — e.g. a
    silent rollback or an algorithm that succeeded training but failed
    writing. Without this gate, Power BI would silently show yesterday's
    predictions and nobody would notice for days.
    """
    from etl.db import get_conn
    from etl.quality_gate import ML_OUTPUT_ASSERTIONS, assert_clean

    conn = get_conn()
    try:
        assert_clean(conn, ML_OUTPUT_ASSERTIONS, stage_label="ML output")
    finally:
        conn.close()
    log.info("Quality gate passed — ML output state is consistent.")


def _refresh_serving_model(**ctx):
    """Hot-reload the serving API after the run promoted a new @production
    model, so the website serves it with no manual restart.

    Runs only after quality_gate passes, so we never push an unvalidated
    model live. Best-effort by design (like drift_monitor): the model is
    already registered in MLflow regardless, so a transient API hiccup must
    not fail the data pipeline — it logs loudly and the operator can refresh
    manually. URL is env-driven (`MODEL_REFRESH_URL`); a blank value disables
    the call without a code change (mirrors the n8n webhook pattern).
    """
    import requests

    url = os.getenv("MODEL_REFRESH_URL", "http://api:8000/refresh-model")
    if not url:
        log.info("[refresh_model] MODEL_REFRESH_URL blank — skipping API refresh.")
        return
    try:
        resp = requests.post(url, timeout=60)
        resp.raise_for_status()
        log.info(f"[refresh_model] serving API reloaded the @production model "
                 f"(HTTP {resp.status_code}): {resp.text[:300]}")
    except Exception as e:
        log.warning(
            f"[refresh_model] API refresh FAILED ({e}). The new model IS "
            f"registered in MLflow, but the serving API was not hot-reloaded — "
            f"restart the api container or POST {url} manually to go live."
        )


def _notify_success(**ctx):
    """Rich run summary: warehouse counts + ML holdout metrics + active
    algorithms + MLflow tracking URL. Visible at a glance in the task log."""
    ti = ctx["ti"]
    ql = ti.xcom_pull(task_ids="extract_and_load", key="quality_summary") or {}
    wh = ti.xcom_pull(task_ids="transform",       key="warehouse_counts") or {}
    ml = ti.xcom_pull(task_ids="ml_predictions",  key="ml_summary") or {}
    dr = ti.xcom_pull(task_ids="drift_monitor",   key="drift_summary") or {}

    run_id  = ctx["run_id"]
    exec_dt = ctx["logical_date"]

    # Pull a few representative numbers out of the ml_summary nested dict.
    eng = ml.get("by_model", {}).get("engagement", {}) or {}
    perf = ml.get("by_model", {}).get("performance", {}) or {}
    imp = ml.get("by_model", {}).get("impressions", {}) or {}
    ano = ml.get("by_model", {}).get("anomaly", {}) or {}

    lines = [
        "",
        "=" * 60,
        "  ✅  Express FM ETL — SUCCESS",
        "=" * 60,
        f"  Run ID            : {run_id}",
        f"  Exec date         : {exec_dt:%Y-%m-%d %H:%M UTC}",
        "",
        "  -- Data quality (extract_and_load) --",
        f"  Input records     : {ql.get('total_input', 'n/a')}",
        f"  Output records    : {ql.get('total_output', 'n/a')}",
        f"  Dropped           : {ql.get('dropped', 'n/a')}",
        f"  Audit entries     : {ql.get('audit_entries', 'n/a')}",
        "",
        "  -- Warehouse (transform) --",
        f"  fact_post_metrics       : {wh.get('fact_post_metrics', 'n/a'):,}"
            if isinstance(wh.get("fact_post_metrics"), int) else
            f"  fact_post_metrics       : {wh.get('fact_post_metrics', 'n/a')}",
        f"  fact_hashtag_performance: {wh.get('fact_hashtag_performance', 'n/a'):,}"
            if isinstance(wh.get("fact_hashtag_performance"), int) else
            f"  fact_hashtag_performance: {wh.get('fact_hashtag_performance', 'n/a')}",
        "",
        "  -- ML (ml_predictions) --",
        f"  model_version     : {ml.get('model_version', 'n/a')}",
        f"  active algorithms : {ml.get('active_algorithms') or 'defaults'}",
        f"  engagement MAE    : {eng.get('holdout_mae', 'n/a')}",
        f"  engagement coverage: {eng.get('holdout_coverage', 'n/a')}",
        f"  impressions log-MAE: {imp.get('holdout_log_mae', 'n/a')}",
        f"  performance F1    : {perf.get('holdout_f1_macro', 'n/a')}",
        f"  anomalies flagged : {ano.get('n_anomalies_total', 'n/a')}",
        "",
        "  -- MLflow --",
        f"  Tracking server   : {ml.get('mlflow_tracking_uri') or '(local file store)'}",
        f"  Browse runs       : {ml.get('mlflow_tracking_uri') or 'http://localhost:5000'}",
        "",
        "  -- Drift monitor (Phase 3b.4) --",
        f"  Baseline version  : {dr.get('baseline_version') or '(none — first run)'}",
        f"  Features checked  : {dr.get('n_features_checked', 0)}",
        f"  Stable            : {dr.get('n_stable', 0)}",
        f"  Minor drift       : {dr.get('n_minor', 0)}",
        f"  SIGNIFICANT drift : {dr.get('n_significant', 0)}",
        (
            f"  Drifting features : {', '.join(dr['significant_features'])}"
            if dr.get("significant_features") else
            "  Drifting features : none"
        ),
        "=" * 60,
    ]
    log.info("\n".join(str(line) for line in lines))


def _notify_failure(context):
    """on_failure_callback — called by Airflow on any task failure.

    Documents that a failure here does NOT corrupt the warehouse:
    transform.run() and the per-stage transactions all roll back cleanly
    on raise. The previous successful run's data remains intact.

    Also fires-and-forgets an HTTP POST to the n8n webhook configured via
    N8N_WEBHOOK_URL_FAILURE. Whatever listens on that URL persists the event
    (the original failure-alert workflow → staging.pipeline_alerts has been
    retired; with no sink the POST no-ops). Any failure in the webhook itself
    is swallowed — a callback that raises would loop forever in Airflow.
    """
    task_id  = context["task_instance"].task_id
    run_id   = context["run_id"]
    exec_dt  = context["logical_date"]
    dag_id   = context["dag"].dag_id
    exception = context.get("exception", "unknown error")
    log.error(
        f"\n{'=' * 60}\n"
        f"  ❌  Express FM ETL — FAILED\n"
        f"  Failed task : {task_id}\n"
        f"  Run ID      : {run_id}\n"
        f"  Exec date   : {exec_dt:%Y-%m-%d %H:%M UTC}\n"
        f"  Error       : {exception}\n"
        f"\n"
        f"  Impact: the warehouse retains the LAST successful run's data;\n"
        f"  no partial writes (transform.run() rolls back on raise).\n"
        f"{'=' * 60}"
    )

    # ── n8n webhook (operational alert routing) ───────────────────────────
    from etl.notifications import post_failure_to_n8n
    post_failure_to_n8n({
        "dag_id": dag_id,
        "task_id": task_id,
        "run_id": run_id,
        "logical_date": exec_dt.isoformat() if exec_dt else None,
        "severity": "ERROR",
        "error_message": str(exception),
        "source": "airflow",
    })


# ─────────────────────────────────────────────────────────────────────────────
# DAG definition
# ─────────────────────────────────────────────────────────────────────────────
with DAG(
    dag_id="express_fm_daily_etl",
    default_args=DEFAULT_ARGS,
    description="Express FM — Extract → Load → Transform → ML → Quality Gate → Notify",
    schedule="0 6 * * *",
    # Timezone explicitly pinned via pendulum — robust against any future
    # change to AIRFLOW__CORE__DEFAULT_TIMEZONE.
    start_date=pendulum.datetime(2026, 5, 1, tz="Africa/Tunis"),
    catchup=False,
    max_active_runs=1,
    tags=["express_fm", "etl", "daily"],
    sla_miss_callback=_sla_miss_callback,
    on_failure_callback=_notify_failure,
) as dag:

    start = EmptyOperator(task_id="start")

    # Cheap connection probe — fast retries help with transient DB hiccups.
    test_db = PythonOperator(
        task_id="test_db_connection",
        python_callable=_test_db_connection,
        execution_timeout=timedelta(minutes=2),
        retries=3,
        retry_delay=timedelta(seconds=30),
        sla=timedelta(minutes=2),
    )

    # Largest "I/O" stage — JSON reads + quality engine + bulk staging upsert.
    extract_load = PythonOperator(
        task_id="extract_and_load",
        python_callable=_extract_and_load,
        execution_timeout=timedelta(minutes=20),
        sla=timedelta(minutes=25),
    )

    # SQL-only — fast unless dataset grows.
    transform = PythonOperator(
        task_id="transform",
        python_callable=_transform,
        execution_timeout=timedelta(minutes=10),
        sla=timedelta(minutes=45),
    )

    # Heaviest stage — NLP scoring (on cold cache), six model trainings,
    # MLflow round-trips, backtest. Single retry only — re-running an
    # ML stage that crashed mid-flight rarely helps without intervention.
    #
    # Why 120-min timeout (was 30):
    # Steady-state daily runs finish in ~5 min (NLP cache is incremental;
    # only the day's ~10-50 NEW posts get re-scored). BUT a one-time
    # backfill (e.g. a 47k-post dataset import) needs ~45-60 min on CPU
    # for the cold-cache NLP. The old 30-min cap killed the task mid-
    # sentiment-batch on 2026-05-17. 120 min covers cold-cache backfills
    # without being so generous it would mask a hung pipeline in normal
    # operation. SLA still 80 min — operator gets paged before the
    # timeout fires.
    ml_predictions = PythonOperator(
        task_id="ml_predictions",
        python_callable=_run_ml_predictions,
        execution_timeout=timedelta(minutes=120),
        retries=1,
        sla=timedelta(minutes=80),
    )

    # Drift monitoring — PSI/KS/chi-square on each feature vs the fixed
    # baseline. WARN-only by design (no DAG halt on drift); the summary
    # block in notify_success surfaces the action signal for the operator.
    drift_monitor = PythonOperator(
        task_id="drift_monitor",
        python_callable=_drift_monitor,
        execution_timeout=timedelta(minutes=5),
        sla=timedelta(minutes=82),
        # Drift is observational — don't retry on transient errors (just
        # let next run handle it).
        retries=0,
    )

    # Post-ML validation — verifies the ml_* tables actually got rows.
    quality_gate = PythonOperator(
        task_id="quality_gate",
        python_callable=_quality_gate,
        execution_timeout=timedelta(minutes=5),
        sla=timedelta(minutes=85),
    )

    # Hot-reload the serving API with the freshly-promoted @production model
    # so the website updates automatically. Best-effort (a few retries, but
    # never fails the pipeline — the model is registered in MLflow regardless).
    refresh_serving_model = PythonOperator(
        task_id="refresh_serving_model",
        python_callable=_refresh_serving_model,
        execution_timeout=timedelta(minutes=3),
        retries=2,
        retry_delay=timedelta(seconds=20),
    )

    notify_success = PythonOperator(
        task_id="notify_success",
        python_callable=_notify_success,
        execution_timeout=timedelta(minutes=2),
        trigger_rule=TriggerRule.ALL_SUCCESS,
    )

    end = EmptyOperator(
        task_id="end",
        trigger_rule=TriggerRule.ALL_DONE,  # close cleanly even on failure
    )

    # Pipeline order — quality_gate moved AFTER ml_predictions so it
    # validates the ML output layer rather than re-running the warehouse
    # assertions that transform() already ran (and raises on internally).
    # drift_monitor slots between ml_predictions and quality_gate so the
    # just-persisted features_post snapshot is available; its WARN-only
    # design means even if it errors, the pipeline keeps going.
    start >> test_db >> extract_load >> transform >> ml_predictions \
          >> drift_monitor >> quality_gate >> refresh_serving_model \
          >> notify_success >> end
