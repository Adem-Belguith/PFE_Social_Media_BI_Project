"""
Quality gates — single source of truth for the assertions that protect
both the warehouse layer and the ML output layer.

Before this module existed, the same SQL assertions were duplicated in
two places: `etl/transform.py:run()` (raised on failure to abort the
ETL stage) and `dags/express_fm_etl_dag.py:_quality_gate` (re-ran them
as a separate Airflow task). Any new assertion added to one but not the
other silently drifted; the DAG re-ran SQL the transform stage already
ran moments earlier.

Now there are TWO assertion lists, each with a clear scope:

  WAREHOUSE_ASSERTIONS  — facts/dims consistency. Run by transform.run()
                          as part of the transform stage; raises on
                          violation -> halts the pipeline before ML.

  ML_OUTPUT_ASSERTIONS  — ML tables populated, no null model_version,
                          per-run audit row exists, prediction counts
                          match active staging. Run by the DAG's
                          `quality_gate` task AFTER ml_predictions ->
                          catches "ML stage finished without raising
                          but didn't actually write anything" bugs.

Both lists are imported, not re-typed, anywhere they are used. Adding a
check is editing exactly one file.
"""

from __future__ import annotations

import logging

log = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Warehouse-level assertions — run inside etl/transform.py:run() after the
# fact/dim loads. Each tuple is (label, SQL returning a non-negative integer
# where 0 = pass and >0 = violation count).
# ─────────────────────────────────────────────────────────────────────────────
WAREHOUSE_ASSERTIONS: list[tuple[str, str]] = [
    ("No reach > impressions in fact",
     "SELECT COUNT(*) FROM warehouse.fact_post_metrics WHERE reach > impressions"),
    ("No null platform_id in fact",
     "SELECT COUNT(*) FROM warehouse.fact_post_metrics WHERE platform_id IS NULL"),
    ("No null program_id in fact",
     "SELECT COUNT(*) FROM warehouse.fact_post_metrics WHERE program_id IS NULL"),
    ("No null title in fact",
     "SELECT COUNT(*) FROM warehouse.fact_post_metrics WHERE title IS NULL OR title = ''"),
    ("No negative impressions",
     "SELECT COUNT(*) FROM warehouse.fact_post_metrics WHERE impressions < 0"),
    ("Fact count matches active staging",
     """SELECT ABS(
            (SELECT COUNT(*) FROM warehouse.fact_post_metrics)
          - (SELECT COUNT(*) FROM staging.raw_posts WHERE is_deleted = FALSE)
        )"""),
    ("No null hashtag_id in fact_hashtag_performance",
     "SELECT COUNT(*) FROM warehouse.fact_hashtag_performance WHERE hashtag_id IS NULL"),
    ("No null platform_id in fact_hashtag_performance",
     "SELECT COUNT(*) FROM warehouse.fact_hashtag_performance WHERE platform_id IS NULL"),
    ("No null program_id in fact_hashtag_performance",
     "SELECT COUNT(*) FROM warehouse.fact_hashtag_performance WHERE program_id IS NULL"),
    ("No null date_id in fact_hashtag_performance",
     "SELECT COUNT(*) FROM warehouse.fact_hashtag_performance WHERE date_id IS NULL"),
    ("No orphan hashtag_id in fact_hashtag_performance",
     """SELECT COUNT(*) FROM warehouse.fact_hashtag_performance f
        LEFT JOIN warehouse.dim_hashtag dh ON dh.hashtag_id = f.hashtag_id
        WHERE dh.hashtag_id IS NULL"""),
]


# Labels here are informational only — they're logged but don't fail the gate.
# Useful for "this is normal-but-flag-worthy" observations.
WAREHOUSE_WARN_ONLY: set[str] = {
    "No Unknown city rows (data completeness check — warn only)",
}


# ─────────────────────────────────────────────────────────────────────────────
# ML-output assertions — run AFTER ml_predictions by the DAG's quality_gate
# task. These catch the failure mode "ml_predictions returned 0 without
# raising, but no rows actually landed in the ml_* tables" — which can
# happen if a model crashed mid-write or a transaction rolled back silently.
# ─────────────────────────────────────────────────────────────────────────────
ML_OUTPUT_ASSERTIONS: list[tuple[str, str]] = [
    ("ml_engagement_predictions populated for latest model_version",
     """SELECT CASE WHEN (
            SELECT COUNT(*) FROM warehouse.ml_engagement_predictions
            WHERE model_version = (
                SELECT MAX(model_version) FROM warehouse.ml_engagement_predictions
            )
        ) > 0 THEN 0 ELSE 1 END"""),
    ("ml_performance_labels populated for latest model_version",
     """SELECT CASE WHEN (
            SELECT COUNT(*) FROM warehouse.ml_performance_labels
            WHERE model_version = (
                SELECT MAX(model_version) FROM warehouse.ml_performance_labels
            )
        ) > 0 THEN 0 ELSE 1 END"""),
    ("ml_anomaly_flags populated for latest model_version",
     """SELECT CASE WHEN (
            SELECT COUNT(*) FROM warehouse.ml_anomaly_flags
            WHERE model_version = (
                SELECT MAX(model_version) FROM warehouse.ml_anomaly_flags
            )
        ) > 0 THEN 0 ELSE 1 END"""),
    ("ml_model_runs has at least one entry for latest model_version",
     """SELECT CASE WHEN (
            SELECT COUNT(*) FROM warehouse.ml_model_runs
            WHERE model_version = (
                SELECT MAX(model_version) FROM warehouse.ml_model_runs
            )
        ) > 0 THEN 0 ELSE 1 END"""),
    ("No null model_version in ml_engagement_predictions (any version)",
     "SELECT COUNT(*) FROM warehouse.ml_engagement_predictions WHERE model_version IS NULL"),
    ("Engagement predictions count matches fact_post_metrics for latest version",
     """SELECT ABS(
            (SELECT COUNT(*) FROM warehouse.ml_engagement_predictions
             WHERE model_version = (
                SELECT MAX(model_version) FROM warehouse.ml_engagement_predictions
             ))
          - (SELECT COUNT(*) FROM warehouse.fact_post_metrics)
        )"""),
    # Phase 3b.4 — feature store presence + parity checks.
    # The feature store is the SOURCE for drift detection AND the
    # reproducibility contract — silent absence means both downstream
    # capabilities are broken without anyone noticing for weeks.
    ("features_post populated for latest model_version",
     """SELECT CASE WHEN (
            SELECT COUNT(*) FROM warehouse.features_post
            WHERE feature_set_version = (
                SELECT MAX(model_version) FROM warehouse.ml_engagement_predictions
            )
        ) > 0 THEN 0 ELSE 1 END"""),
    ("features_post row count matches fact_post_metrics for latest version",
     """SELECT ABS(
            (SELECT COUNT(*) FROM warehouse.features_post
             WHERE feature_set_version = (
                SELECT MAX(model_version) FROM warehouse.ml_engagement_predictions
             ))
          - (SELECT COUNT(*) FROM warehouse.fact_post_metrics)
        )"""),
]


# ─────────────────────────────────────────────────────────────────────────────
# Generic executor — used by both transform.run() and the DAG quality_gate.
# ─────────────────────────────────────────────────────────────────────────────
def run_assertions(
    conn,
    assertions: list[tuple[str, str]],
    *,
    warn_only: set[str] | None = None,
) -> list[str]:
    """Execute each (label, sql) pair, log PASS/FAIL/INFO, return failures.

    Failures are returned as a list of "label: N violation(s)" strings so the
    caller can build a single error message. Empty list = everything green.
    `warn_only` labels log as INFO with the count and are excluded from
    the failure list — useful for tracked-but-non-blocking observations.
    """
    warn_only = warn_only or set()
    failures: list[str] = []
    cur = conn.cursor()
    try:
        for label, sql in assertions:
            cur.execute(sql)
            result = cur.fetchone()[0] or 0
            if label in warn_only:
                log.info(f"  [INFO] {label}: {result}")
                continue
            if result == 0:
                log.info(f"  [✓ PASS] {label}")
            else:
                log.warning(f"  [✗ FAIL] {label} — {result} violation(s)")
                failures.append(f"{label}: {result} violation(s)")
    finally:
        cur.close()
    return failures


def assert_clean(
    conn,
    assertions: list[tuple[str, str]],
    *,
    stage_label: str,
    warn_only: set[str] | None = None,
) -> None:
    """Convenience wrapper — run_assertions + raise with a unified message."""
    failures = run_assertions(conn, assertions, warn_only=warn_only)
    if failures:
        raise ValueError(
            f"{stage_label} quality gate FAILED — "
            f"{len(failures)} assertion(s) failed:\n"
            + "\n".join(f"  • {f}" for f in failures)
        )
