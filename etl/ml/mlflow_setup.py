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
    extra_artifacts: dict[str, object] | None = None,
    notes: str | None = None,
    train_n: int | None = None,
    holdout_n: int | None = None,
) -> None:
    """Convenience wrapper — one call logs everything we care about per model.

    Mirrors the shape of `writers.record_model_run` so callers don't have to
    think about which fields go where: pass the same dicts to BOTH writers
    and MLflow gets a parallel record. Lets us deprecate ml_model_runs
    later if we want to consolidate on MLflow alone.

    `sklearn_model` is optional — when provided, the fit pipeline is logged
    as an artifact so it can be loaded by `mlflow.sklearn.load_model(...)`.

    `extra_artifacts` (Phase 4 prereq) is an optional dict of
    {artifact_filename → picklable object}. Each value is joblib-dumped and
    logged under the `extras/` subpath of the run so the FastAPI service
    can fetch them alongside the registered model. Used by the engagement
    model to ship the FeaturePipeline + SplitConformalRegressor; the
    registered model itself is the base estimator for TreeSHAP, but the
    API needs feat_pipe to transform draft posts and sc_model for the
    distribution-free interval.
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
        # collisions). Also stamp train_n + holdout_n as metrics so the
        # promote_if_better hysteresis rule can read them without a
        # separate query — these are the most important numbers for
        # judging "is the new model measured more reliably than the
        # incumbent?" beyond the headline metric.
        flat_metrics = {}
        for k, v in {**train_metrics, **holdout_metrics}.items():
            if isinstance(v, int | float) and not isinstance(v, bool):
                flat_metrics[k] = float(v)
        if train_n is not None:
            flat_metrics["train_n"] = float(train_n)
        if holdout_n is not None:
            flat_metrics["holdout_n"] = float(holdout_n)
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

        # Extra artifacts (feat_pipe, conformal model, etc.) — joblib-dumped
        # to a temp dir then logged under extras/. Failures here are
        # non-fatal: the registered model is still usable for basic scoring,
        # just without conformal bands or feature transforms.
        if extra_artifacts:
            import tempfile

            import joblib

            try:
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp)
                    for fname, obj in extra_artifacts.items():
                        if obj is None:
                            continue
                        target = tmp_path / f"{fname}.joblib"
                        joblib.dump(obj, target)
                        mlflow.log_artifact(str(target), artifact_path="extras")
            except Exception as exc:
                log.warning(
                    f"[mlflow] log extra_artifacts failed for {model_name}: "
                    f"{exc.__class__.__name__}: {exc}"
                )


# ─────────────────────────────────────────────────────────────────────────────
# Registry promotion — "auto-promote if better than @production"
# ─────────────────────────────────────────────────────────────────────────────
def promote_if_better(
    model_name: str,
    new_version_metric: float,
    metric_key: str,
    *,
    direction: str = "min",
    tolerance: float = 0.0,
    train_size_ratio: float = 5.0,
) -> str:
    """If the latest version beats the current @production on `metric_key`,
    move the @production alias to it. Otherwise leave the alias alone.

    direction: "min" — lower is better (MAE, RMSE, Brier, log-loss)
               "max" — higher is better (F1, accuracy, AUC)

    Returns a one-line summary the caller can log: 'promoted', 'kept',
    'promoted_tied_more_data', or 'no_baseline' (first run, no incumbent
    to compare against).

    Hysteresis (2026-05-17 fix, refined 2026-05-17 evening)
    ------------------------------------------------------
    Strict "lower MAE = better" treats measurement NOISE as signal when
    the TRAINING SIZE differs significantly. v6 trained on 1,840 real
    posts; v13 trained on 47k full posts (real + synthetic with 20:1
    sample weighting). Both are evaluated on the same fixed real-only
    holdout (~98 posts), so holdout_n is identical — what differs is
    how reliably the underlying model captures the feature space.

    To prevent the rule from preserving an old model just because a
    later model didn't strictly beat its metric, we promote when EITHER:

      (a) The new metric is strictly better than the incumbent's,  OR
      (b) The new metric is within `tolerance` of the incumbent's
          AND the new TRAINING set is at least `train_size_ratio`x
          larger (because the new model has seen significantly more
          patterns, even if the holdout is too small to measure the
          improvement).

    `tolerance` is 0 by default to preserve back-compat. Callers that
    KNOW their metric has measurement noise can pass a meaningful
    tolerance (e.g. 0.001 for MAE on small holdout sizes). Requires
    train_n to be logged as an MLflow metric (set by log_model_run
    via the train_n kwarg).
    """
    configure()
    registered_name = f"expressfm_{model_name}"
    from mlflow import MlflowClient

    client = MlflowClient()

    # Latest version of this registered model (just created by log_model)
    versions = client.search_model_versions(filter_string=f"name='{registered_name}'")
    if not versions:
        return "no_versions"
    versions = sorted(versions, key=lambda v: int(v.version))
    new_version = versions[-1]
    new_run = client.get_run(new_version.run_id)
    new_train_n = float(new_run.data.metrics.get("train_n", 0))

    # Existing @production version, if any
    try:
        prod_version = client.get_model_version_by_alias(registered_name, "production")
        prod_run = client.get_run(prod_version.run_id)
        prod_metric_value = prod_run.data.metrics.get(metric_key)
        prod_train_n = float(prod_run.data.metrics.get("train_n", 0))
    except Exception:
        prod_version = None
        prod_metric_value = None
        prod_train_n = 0.0

    # First-run-ever case: nothing to compare against; promote unconditionally
    # so downstream consumers (the API in Phase 4) have a target to query.
    if prod_version is None or prod_metric_value is None:
        client.set_registered_model_alias(
            registered_name, "production", new_version.version
        )
        log.info(
            f"[mlflow] {registered_name} v{new_version.version} -> @production "
            f"(first version, no baseline)"
        )
        return "no_baseline"

    # Rule (a) — strict improvement.
    new_better = (
        new_version_metric < prod_metric_value
        if direction == "min"
        else new_version_metric > prod_metric_value
    )
    if new_better:
        client.set_registered_model_alias(
            registered_name, "production", new_version.version
        )
        log.info(
            f"[mlflow] {registered_name} v{new_version.version} -> @production "
            f"({metric_key}: {new_version_metric:.4f} beats "
            f"v{prod_version.version}'s {prod_metric_value:.4f})"
        )
        return "promoted"

    # Rule (b) — within tolerance AND new model trained on much more data.
    within_tolerance = (
        new_version_metric <= prod_metric_value + tolerance
        if direction == "min"
        else new_version_metric >= prod_metric_value - tolerance
    )
    more_data = (
        prod_train_n > 0
        and new_train_n >= prod_train_n * train_size_ratio
    )
    if tolerance > 0 and within_tolerance and more_data:
        client.set_registered_model_alias(
            registered_name, "production", new_version.version
        )
        log.info(
            f"[mlflow] {registered_name} v{new_version.version} -> @production "
            f"(TIE within tolerance={tolerance}: {new_version_metric:.4f} "
            f"vs v{prod_version.version}'s {prod_metric_value:.4f}; "
            f"new train_n={int(new_train_n)} vs incumbent's "
            f"{int(prod_train_n)} — promoting because new model trained on "
            f"{new_train_n / prod_train_n:.1f}x more data)"
        )
        return "promoted_tied_more_data"

    log.info(
        f"[mlflow] {registered_name} v{new_version.version} kept off "
        f"@production ({metric_key}: {new_version_metric:.4f} vs "
        f"v{prod_version.version}'s {prod_metric_value:.4f})"
    )
    return "kept"
