"""
Express FM — Daily ETL DAG
===========================
Schedule : Every day at 06:00 (Africa/Tunis timezone)
Pipeline :
    1. test_db_connection   — verify PostgreSQL is reachable
    2. extract_and_load     — run etl/extract_load.py  (staging)
    3. transform            — run etl/transform.py     (warehouse)
    4. quality_gate         — fail the DAG if any warehouse assertion failed
    5. notify_success       — log summary on success
    6. notify_failure       — triggered only on any task failure (callback)

Alerting:
    - On failure → notify_failure task runs + on_failure_callback fires
    - On success → notify_success logs run summary
    - SLA miss   → sla_miss_callback fires if pipeline takes > 90 min
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from pathlib import Path

from airflow import DAG
from airflow.operators.empty import EmptyOperator
from airflow.operators.python import PythonOperator
from airflow.utils.trigger_rule import TriggerRule

log = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────────────────
# Project root — adjust if your repo is mounted elsewhere in Airflow
# ─────────────────────────────────────────────────────────────────────────────
import os
import sys

PROJECT_ROOT = Path(os.environ.get("EXPRESS_FM_ROOT", "/opt/airflow/project"))
sys.path.insert(0, str(PROJECT_ROOT))


# ─────────────────────────────────────────────────────────────────────────────
# Default args — applied to every task
# ─────────────────────────────────────────────────────────────────────────────
DEFAULT_ARGS = {
    "owner":            "express_fm",
    "depends_on_past":  False,
    "email_on_failure": False,   # set to True + add email if you want email alerts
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
    ok = test_connection()
    if not ok:
        raise ConnectionError("PostgreSQL is not reachable — aborting ETL run.")
    log.info("DB connection OK.")


def _extract_and_load(**ctx):
    from config.settings import DATA_DIR
    from etl.extract_load import run as el_run
    report = el_run(Path(DATA_DIR))
    # Push quality summary to XCom so downstream tasks can read it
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
    from etl.transform import run as t_run
    t_run()
    log.info("Transform complete.")


def _run_ml_predictions(**ctx):
    """
    Run ML models after warehouse is populated.
    Trains and scores: engagement predictions, impression forecasts,
    performance labels, anomaly detection, trend forecasting, and hashtag performance.
    """
    from etl.ml_predictions import main as ml_main
    ml_main()
    log.info("ML predictions complete.")


def _quality_gate(**ctx):
    """
    Re-runs the warehouse assertions and raises if any fail.
    This is a hard stop — the DAG will be marked FAILED.
    Updated for Schema v4: checks fact_hashtag_performance dimension consistency.
    """
    from etl.db import get_conn

    ASSERTIONS = [
        ("No reach > impressions",
         "SELECT COUNT(*) FROM warehouse.fact_post_metrics WHERE reach > impressions"),
        ("No null platform_id",
         "SELECT COUNT(*) FROM warehouse.fact_post_metrics WHERE platform_id IS NULL"),
        ("No null program_id",
         "SELECT COUNT(*) FROM warehouse.fact_post_metrics WHERE program_id IS NULL"),
        ("No null title",
         "SELECT COUNT(*) FROM warehouse.fact_post_metrics WHERE title IS NULL OR title = ''"),
        ("No negative impressions",
         "SELECT COUNT(*) FROM warehouse.fact_post_metrics WHERE impressions < 0"),
        ("Fact/staging count matches",
         """SELECT ABS(
                (SELECT COUNT(*) FROM warehouse.fact_post_metrics)
              - (SELECT COUNT(*) FROM staging.raw_posts WHERE is_deleted = FALSE)
            )"""),
        ("Hashtag performance FK integrity",
         """SELECT COUNT(*) FROM warehouse.fact_hashtag_performance fhp
            WHERE NOT EXISTS (
                SELECT 1 FROM warehouse.dim_hashtag dh WHERE dh.hashtag_id = fhp.hashtag_id
            )"""),
        ("Hashtag perf platform FK integrity",
         """SELECT COUNT(*) FROM warehouse.fact_hashtag_performance fhp
            WHERE NOT EXISTS (
                SELECT 1 FROM warehouse.dim_platform dp WHERE dp.platform_id = fhp.platform_id
            )"""),
    ]

    conn = get_conn()
    failures = []
    try:
        cur = conn.cursor()
        for label, sql in ASSERTIONS:
            cur.execute(sql)
            result = cur.fetchone()[0]
            status = "PASS" if result == 0 else f"FAIL ({result})"
            log.info(f"  [{status}] {label}")
            if result != 0:
                failures.append(f"{label}: {result} violation(s)")
        cur.close()
    finally:
        conn.close()

    if failures:
        raise ValueError(
            f"Quality gate FAILED — {len(failures)} assertion(s) failed:\n"
            + "\n".join(f"  • {f}" for f in failures)
        )
    log.info("Quality gate passed — all assertions clean.")


def _notify_success(**ctx):
    ti = ctx["ti"]
    ql = ti.xcom_pull(task_ids="extract_and_load", key="quality_summary") or {}
    run_id   = ctx["run_id"]
    exec_dt  = ctx["logical_date"]
    log.info(
        f"\n{'='*55}\n"
        f"  ✅  Express FM ETL — SUCCESS\n"
        f"  Run ID    : {run_id}\n"
        f"  Exec date : {exec_dt:%Y-%m-%d %H:%M UTC}\n"
        f"  Input     : {ql.get('total_input', 'n/a')}\n"
        f"  Output    : {ql.get('total_output', 'n/a')}\n"
        f"  Dropped   : {ql.get('dropped', 'n/a')}\n"
        f"  Audit log : {ql.get('audit_entries', 'n/a')} entries\n"
        f"{'='*55}"
    )


def _notify_failure(context):
    """on_failure_callback — called by Airflow on any task failure."""
    task_id  = context["task_instance"].task_id
    run_id   = context["run_id"]
    exec_dt  = context["logical_date"]
    exception = context.get("exception", "unknown error")
    log.error(
        f"\n{'='*55}\n"
        f"  ❌  Express FM ETL — FAILED\n"
        f"  Failed task : {task_id}\n"
        f"  Run ID      : {run_id}\n"
        f"  Exec date   : {exec_dt:%Y-%m-%d %H:%M UTC}\n"
        f"  Error       : {exception}\n"
        f"{'='*55}"
    )
    # ── Extend here: send Slack/email/Teams alert ─────────────────────────────
    # Example Slack webhook (add SLACK_WEBHOOK_URL to Airflow Variables):
    #
    # from airflow.models import Variable
    # import requests
    # webhook = Variable.get("SLACK_WEBHOOK_URL", default_var=None)
    # if webhook:
    #     requests.post(webhook, json={"text": f"❌ Express FM ETL failed on task `{task_id}`"})


# ─────────────────────────────────────────────────────────────────────────────
# DAG definition
# ─────────────────────────────────────────────────────────────────────────────
with DAG(
    dag_id="express_fm_daily_etl",
    default_args=DEFAULT_ARGS,
    description="Express FM — Extract → Load → Transform → Quality Gate → ML Predictions → Notify",
    # ── 06:00 Africa/Tunis every day ──────────────────────────────────────────
    schedule="0 6 * * *",
    start_date=datetime(2025, 2, 1),
    catchup=False,                    # don't backfill historical runs
    max_active_runs=1,                # never run two ETLs in parallel
    tags=["express_fm", "etl", "daily"],
    sla_miss_callback=_sla_miss_callback,
    on_failure_callback=_notify_failure,
    # ── SLA: entire pipeline must finish within 90 minutes of 06:00 ──────────
    # (set per-task below as well)
) as dag:

    start = EmptyOperator(task_id="start")

    test_db = PythonOperator(
        task_id="test_db_connection",
        python_callable=_test_db_connection,
        sla=timedelta(minutes=2),
    )

    extract_load = PythonOperator(
        task_id="extract_and_load",
        python_callable=_extract_and_load,
        sla=timedelta(minutes=45),
    )

    transform = PythonOperator(
        task_id="transform",
        python_callable=_transform,
        sla=timedelta(minutes=75),
    )

    quality_gate = PythonOperator(
        task_id="quality_gate",
        python_callable=_quality_gate,
        sla=timedelta(minutes=80),
    )

    ml_predictions = PythonOperator(
        task_id="ml_predictions",
        python_callable=_run_ml_predictions,
        sla=timedelta(minutes=85),
    )

    notify_success = PythonOperator(
        task_id="notify_success",
        python_callable=_notify_success,
        # runs even if upstream tasks are skipped, but NOT if they failed
        trigger_rule=TriggerRule.ALL_SUCCESS,
    )

    end = EmptyOperator(
        task_id="end",
        trigger_rule=TriggerRule.ALL_DONE,  # always runs to close the DAG cleanly
    )

    # ── Pipeline order ────────────────────────────────────────────────────────
    start >> test_db >> extract_load >> transform >> quality_gate >> ml_predictions >> notify_success >> end
