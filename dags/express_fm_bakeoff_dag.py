"""
Express FM — Weekly Algorithm Bake-off DAG
============================================

Schedule : Every Monday 03:00 Africa/Tunis (3 hours before the daily ETL DAG)
Purpose  : Re-validate the algorithm choice for engagement / performance /
           impressions on the current dataset. Trains each candidate × 5
           seeds, logs every run to MLflow, applies the multi-criteria
           selector, and writes the winners to config/active_algorithm.yaml.
           The daily ETL DAG picks up the new config at its next 06:00 run.

Why a separate DAG (not part of the daily ETL):
  - Bake-off takes ~3 minutes (45 model fits + MLflow round-trip per fit).
  - Algorithm choice should rarely change — weekly cadence avoids
    "winner flips on coin-flip-noise every single day" behaviour.
  - Failures here don't block the daily pipeline; warehouse predictions
    keep using the LAST successfully promoted algorithm until the next
    successful bake-off.

Tasks:
    start → run_bakeoff → notify_success → end
                       └── (on_failure_callback fires + notify_failure)

Trigger manually any time from the Airflow UI when you want to force
a re-validation without waiting for Monday.
"""

from __future__ import annotations

import logging
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

from airflow import DAG
from airflow.operators.empty import EmptyOperator
from airflow.operators.python import PythonOperator
from airflow.utils.trigger_rule import TriggerRule

log = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Project root — same convention as express_fm_etl_dag.py
# ─────────────────────────────────────────────────────────────────────────────
PROJECT_ROOT = Path(os.environ.get("EXPRESS_FM_ROOT", "/opt/airflow/project"))
sys.path.insert(0, str(PROJECT_ROOT))


# ─────────────────────────────────────────────────────────────────────────────
# Task callables
# ─────────────────────────────────────────────────────────────────────────────
def _run_bakeoff(**ctx):
    """Run all three bake-offs, write winners to config/active_algorithm.yaml.

    Pushes a per-model summary to XCom so notify_success can produce a
    readable run report.
    """
    from etl.ml.bakeoff import run_all_bakeoffs

    results = run_all_bakeoffs(auto_promote=True, mlflow_log=True)

    summary = {}
    for model_name, result in results.items():
        if result is None:
            summary[model_name] = {"status": "FAILED", "winner": None}
            continue
        summary[model_name] = {
            "status": "SUCCESS",
            "winner": result.winner,
            "n_candidates": len(result.per_algorithm),
            "n_repeats": result.spec.n_repeats,
        }

    n_success = sum(1 for s in summary.values() if s["status"] == "SUCCESS")
    n_total = len(summary)
    log.info(
        f"[bakeoff_dag] {n_success}/{n_total} model bake-offs succeeded. "
        f"Winners: " + ", ".join(
            f"{m}={s['winner']}" for m, s in summary.items() if s["winner"]
        )
    )

    if n_success == 0:
        raise RuntimeError(
            "All bake-offs failed — no algorithm choices updated. "
            "Check task logs above for the underlying error."
        )

    ctx["ti"].xcom_push(key="bakeoff_summary", value=summary)


def _notify_success(**ctx):
    """Log the per-model results for operators tailing the DAG."""
    summary = ctx["ti"].xcom_pull(task_ids="run_bakeoff", key="bakeoff_summary") or {}
    log.info(
        "\n" + "=" * 55 + "\n"
        "  Weekly bake-off complete\n"
        "  Run ID    : " + str(ctx["run_id"]) + "\n"
        "  Exec date : " + ctx["logical_date"].strftime("%Y-%m-%d %H:%M UTC") + "\n"
        + "\n".join(
            f"  {model:<12} {info['status']:<8} winner={info.get('winner')}"
            for model, info in summary.items()
        ) + "\n"
        + "=" * 55
    )


def _notify_failure(context):
    task_id = context["task_instance"].task_id
    run_id  = context["run_id"]
    exec_dt = context["logical_date"]
    dag_id  = context["dag"].dag_id
    exc = context.get("exception", "unknown")
    log.error(
        f"[bakeoff_dag] FAILED on task {task_id}: {exc}\n"
        "The daily ETL DAG will keep using the LAST successfully promoted "
        "algorithm choice; nothing in the warehouse is affected."
    )

    # Same n8n routing as the daily ETL DAG. Skips silently if no webhook
    # URL is configured. WARN severity (not ERROR) because a bake-off
    # failure is non-blocking — the warehouse is unaffected.
    from etl.notifications import post_failure_to_n8n
    post_failure_to_n8n({
        "dag_id": dag_id,
        "task_id": task_id,
        "run_id": run_id,
        "logical_date": exec_dt.isoformat() if exec_dt else None,
        "severity": "WARN",
        "error_message": str(exc),
        "source": "airflow",
    })


# ─────────────────────────────────────────────────────────────────────────────
# DAG definition
# ─────────────────────────────────────────────────────────────────────────────
DEFAULT_ARGS = {
    "owner":            "express_fm",
    "depends_on_past":  False,
    "email_on_failure": False,
    "email_on_retry":   False,
    "retries":          1,
    "retry_delay":      timedelta(minutes=15),
    "execution_timeout": timedelta(minutes=30),  # plenty of headroom for 45 fits
}


with DAG(
    dag_id="express_fm_weekly_bakeoff",
    default_args=DEFAULT_ARGS,
    description=(
        "Weekly multi-algorithm bake-off — re-validates which algorithm "
        "each supervised model should use; writes winners to "
        "config/active_algorithm.yaml."
    ),
    # Monday 03:00 Africa/Tunis — 3 hours before the daily ETL DAG, so any
    # promoted winner is in place for that morning's training.
    schedule="0 3 * * 1",
    start_date=datetime(2026, 5, 1),
    catchup=False,
    max_active_runs=1,
    tags=["express_fm", "mlops", "weekly"],
    on_failure_callback=_notify_failure,
) as dag:

    start = EmptyOperator(task_id="start")

    run_bakeoff = PythonOperator(
        task_id="run_bakeoff",
        python_callable=_run_bakeoff,
        sla=timedelta(minutes=20),
    )

    notify_success = PythonOperator(
        task_id="notify_success",
        python_callable=_notify_success,
        trigger_rule=TriggerRule.ALL_SUCCESS,
    )

    end = EmptyOperator(
        task_id="end",
        trigger_rule=TriggerRule.ALL_DONE,
    )

    start >> run_bakeoff >> notify_success >> end
