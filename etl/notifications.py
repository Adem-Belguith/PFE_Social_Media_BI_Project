"""
Express FM — Notification helpers.

Right now the only consumer is the Airflow `on_failure_callback`s in
[dags/express_fm_etl_dag.py](../dags/express_fm_etl_dag.py) and
[dags/express_fm_bakeoff_dag.py](../dags/express_fm_bakeoff_dag.py) —
both POST a failure event to the n8n webhook configured by
N8N_WEBHOOK_URL_FAILURE. Whatever listens on that URL persists the event
(historically an n8n workflow writing to `staging.pipeline_alerts`; that
starter workflow has since been retired — if no sink is configured the POST
simply no-ops, see below).

Design notes
------------
- **Never raise.** Airflow re-invokes a failing callback on the next task
  retry, so a callback that throws can loop forever. All errors are
  swallowed + logged.
- **Short timeout.** 10s. If n8n is unhealthy we'd rather lose one alert
  than have the pipeline hang waiting for it.
- **Truncate the error message.** Some exceptions carry stack traces or
  whole SQL bodies — we cap at 2000 chars to keep the JSONB row small.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from typing import Any

log = logging.getLogger(__name__)


def post_failure_to_n8n(payload: Mapping[str, Any]) -> None:
    """Fire-and-forget POST of a failure event to the n8n webhook.

    `payload` should at minimum carry `dag_id`, `task_id`, `run_id`,
    `severity`, `error_message`. Extra keys are passed through and end up
    in `staging.pipeline_alerts.payload` JSONB.
    """
    webhook_url = os.environ.get("N8N_WEBHOOK_URL_FAILURE", "").strip()
    if not webhook_url:
        log.info("[n8n] N8N_WEBHOOK_URL_FAILURE unset — skipping webhook post.")
        return

    body = dict(payload)
    if "error_message" in body and body["error_message"] is not None:
        body["error_message"] = str(body["error_message"])[:2000]

    try:
        import requests  # imported lazily so DAG parsing doesn't pull it in
        r = requests.post(webhook_url, json=body, timeout=10)
        log.info(
            f"[n8n] posted failure event to {webhook_url} → {r.status_code}"
        )
    except Exception as e:
        log.warning(f"[n8n] webhook post failed (non-fatal): {e}")
