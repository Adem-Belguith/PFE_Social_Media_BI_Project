"""
MLflow tracking helpers.

Phase 3b foundation.

Why this module exists
----------------------
The training functions in `etl/ml/models/*.py` are agnostic about WHERE
their experiments get logged. This module centralises the MLflow
configuration so each model file just calls `start_run(name)` without
caring whether the tracking store is local-file, HTTP server, or
Databricks-backed.

Storage backends
----------------
Two supported modes, picked by the `MLFLOW_TRACKING_URI` env var:

  1. **Local file store** (default when env var not set) — writes to
     `./mlruns/` next to the project root. Works without any server.
     `mlflow ui` from the project root opens the browser-side viewer.

  2. **HTTP server** — set `MLFLOW_TRACKING_URI=http://localhost:5000`
     and run the `mlflow` service from `docker-compose.yml` (Postgres
     backend store + Docker volume for artifacts). This is the
     team-shareable variant that survives container restarts.

Experiment naming
-----------------
All Express FM runs land in the `express-fm-ml` experiment by default.
Override via `MLFLOW_EXPERIMENT_NAME` if you need to compare side-by-side
(e.g. A/B test against a new feature set).

Run lineage
-----------
Every MLflow run is tagged with the matching `run_id` from
`warehouse.ml_model_runs`, so we can drill from the Power BI model-card
dashboard into the MLflow UI for the same training event. Match key:
`tag.expressfm_run_id`.
"""

from __future__ import annotations

import logging
import os
from contextlib import contextmanager
from pathlib import Path

import mlflow

log = logging.getLogger(__name__)


# Project-root mlruns/ directory — the default when no env var is set.
_DEFAULT_LOCAL_STORE = (
    Path(__file__).resolve().parent.parent.parent / "mlruns"
).as_uri()  # 'file:///C:/…/mlruns'

EXPERIMENT_NAME = os.environ.get("MLFLOW_EXPERIMENT_NAME", "express-fm-ml")


def configure(tracking_uri: str | None = None) -> str:
    """Set up the MLflow tracking URI + experiment.

    Returns the resolved tracking URI so callers can log it. Idempotent;
    safe to call multiple times (MLflow caches the experiment).
    """
    uri = tracking_uri or os.environ.get("MLFLOW_TRACKING_URI", _DEFAULT_LOCAL_STORE)
    mlflow.set_tracking_uri(uri)
    mlflow.set_experiment(EXPERIMENT_NAME)
    log.info(f"[mlflow] tracking_uri={uri}  experiment={EXPERIMENT_NAME}")
    return uri


@contextmanager
def start_run(
    run_name: str,
    expressfm_run_id: str | None = None,
    model_version: str | None = None,
):
    """Context manager wrapping mlflow.start_run with our standard tagging.

    Use:
        with start_run("engagement", expressfm_run_id=run_id, model_version=ver):
            mlflow.log_params({...})
            mlflow.log_metrics({...})
            mlflow.sklearn.log_model(...)

    Guarantees:
      - `run_name` is set (visible in MLflow UI)
      - tag `expressfm_run_id` links to warehouse.ml_model_runs.run_id
      - tag `model_version` links to the pipeline-level model_version
      - exceptions inside the block still close the run cleanly
    """
    configure()  # idempotent
    with mlflow.start_run(run_name=run_name) as active:
        tags = {"team": "express-fm"}
        if expressfm_run_id is not None:
            tags["expressfm_run_id"] = expressfm_run_id
        if model_version is not None:
            tags["model_version"] = model_version
        mlflow.set_tags(tags)
        yield active


def log_model_run(
    model_name: str,
    params: dict,
    train_metrics: dict,
    holdout_metrics: dict,
    *,
    expressfm_run_id: str,
    model_version: str,
    sklearn_model=None,
    notes: str | None = None,
) -> None:
    """Convenience wrapper — one call logs everything we care about per model.

    Mirrors the shape of `writers.record_model_run` so callers don't have to
    think about which fields go where: pass the same dicts to BOTH writers
    and MLflow gets a parallel record. Lets us deprecate ml_model_runs
    later if we want to consolidate on MLflow alone.

    `sklearn_model` is optional — when provided, the fit pipeline is logged
    as an artifact so it can be loaded by `mlflow.sklearn.load_model(...)`.
    """
    # Import inside the function to avoid a hard dependency on mlflow.sklearn
    # at module-import time (e.g. for tests that don't need MLflow installed).
    from mlflow import sklearn as mlflow_sklearn

    with start_run(
        run_name=model_name,
        expressfm_run_id=expressfm_run_id,
        model_version=model_version,
    ):
        mlflow.log_params(params)
        if notes:
            mlflow.set_tag("notes", notes)
        # Metrics — flatten train + holdout into a single dict (their keys
        # are prefixed train_/holdout_ by etl/ml/metrics.py already, so no
        # collisions).
        flat_metrics = {}
        for k, v in {**train_metrics, **holdout_metrics}.items():
            if isinstance(v, int | float) and not isinstance(v, bool):
                flat_metrics[k] = float(v)
        mlflow.log_metrics(flat_metrics)

        if sklearn_model is not None:
            try:
                mlflow_sklearn.log_model(
                    sklearn_model,
                    name=model_name,
                    registered_model_name=f"expressfm_{model_name}",
                )
            except Exception as exc:
                # MLflow can fail when artifact dir isn't writable, network's
                # down etc. Don't kill the pipeline — we still have the
                # ml_model_runs row.
                log.warning(
                    f"[mlflow] log_model failed for {model_name}: "
                    f"{exc.__class__.__name__}: {exc}"
                )
