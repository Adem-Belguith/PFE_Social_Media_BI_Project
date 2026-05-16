"""
DB writers — keep history (do not TRUNCATE) so backtesting is possible.

The previous design did `TRUNCATE TABLE ml_* CASCADE` before every insert,
which made the `scored_at` timestamp meaningless and prevented any
"would last week's recommendation have worked?" analysis.

The new pattern uses (post_id, model_version) as a composite PK with
INSERT … ON CONFLICT DO UPDATE — same `model_version` overwrites,
different `model_version` accumulates as a new generation. Older
generations can be pruned with a retention query if storage grows.
"""

from __future__ import annotations

import json
import logging

import pandas as pd
import psycopg2.extras

log = logging.getLogger(__name__)


def upsert_predictions(
    conn,
    table: str,
    df: pd.DataFrame,
    conflict_cols: tuple[str, ...] = ("post_id", "model_version"),
) -> int:
    """INSERT … ON CONFLICT DO UPDATE for an ML output DataFrame."""
    if df.empty:
        log.info(f"  [writers] {table}: 0 rows (empty input, skipping)")
        return 0

    cols = list(df.columns)
    col_list = ", ".join(cols)
    conflict_list = ", ".join(conflict_cols)
    update_cols = [c for c in cols if c not in conflict_cols]
    update_clause = ", ".join(f"{c} = EXCLUDED.{c}" for c in update_cols)

    rows = [tuple(row) for row in df.itertuples(index=False, name=None)]

    cur = conn.cursor()
    try:
        psycopg2.extras.execute_values(
            cur,
            f"INSERT INTO {table} ({col_list}) VALUES %s "
            f"ON CONFLICT ({conflict_list}) DO UPDATE SET {update_clause}",
            rows,
            page_size=500,
        )
    finally:
        cur.close()
    log.info(f"  [writers] {table}: {len(rows):,} rows upserted")
    return len(rows)


def truncate_and_insert(conn, table: str, df: pd.DataFrame) -> int:
    """For tables without natural PK (forecast grids) — replace all rows."""
    if df.empty:
        log.info(f"  [writers] {table}: 0 rows (empty input, skipping)")
        return 0

    cur = conn.cursor()
    try:
        cur.execute(f"TRUNCATE TABLE {table}")
        cols = list(df.columns)
        col_list = ", ".join(cols)
        rows = [tuple(row) for row in df.itertuples(index=False, name=None)]
        psycopg2.extras.execute_values(
            cur,
            f"INSERT INTO {table} ({col_list}) VALUES %s",
            rows,
            page_size=500,
        )
    finally:
        cur.close()
    log.info(f"  [writers] {table}: {len(rows):,} rows replaced")
    return len(rows)


def upsert_calibration_rows(
    conn,
    model_name: str,
    model_version: str,
    reliability_rows: list[dict],
) -> int:
    """Write per-(class, method, bin) reliability data to ml_calibration.

    Each row is a point on a reliability diagram. Power BI plots
    bin_mean_predicted on X, bin_empirical_freq on Y, with a y=x reference
    line — perfect calibration sits on the diagonal.
    """
    if not reliability_rows:
        return 0
    cur = conn.cursor()
    try:
        rows = [
            (
                model_name, model_version,
                r["class_label"], r["method"], r["bin_index"],
                r["bin_mean_predicted"], r["bin_empirical_freq"], r["bin_n"],
            )
            for r in reliability_rows
        ]
        psycopg2.extras.execute_values(
            cur,
            "INSERT INTO warehouse.ml_calibration ("
            "  model_name, model_version, class_label, method, bin_index,"
            "  bin_mean_predicted, bin_empirical_freq, bin_n"
            ") VALUES %s "
            "ON CONFLICT (model_name, model_version, class_label, method, bin_index) "
            "DO UPDATE SET "
            "  bin_mean_predicted = EXCLUDED.bin_mean_predicted, "
            "  bin_empirical_freq = EXCLUDED.bin_empirical_freq, "
            "  bin_n              = EXCLUDED.bin_n, "
            "  scored_at          = NOW()",
            rows,
            page_size=500,
        )
    finally:
        cur.close()
    log.info(f"  [writers] ml_calibration: {len(rows)} bins upserted ({model_name})")
    return len(rows)


def upsert_backtest_summary(conn, summary_row: tuple) -> None:
    """One row into warehouse.ml_backtest_summary; idempotent on run_id."""
    cur = conn.cursor()
    try:
        cur.execute(
            """
            INSERT INTO warehouse.ml_backtest_summary (
                run_id, model_version,
                n_holdout_posts, n_with_recommendation, n_with_matched_cohort,
                median_actual_er, median_counterfactual_er,
                lift_pp_median, lift_pp_p025, lift_pp_p975,
                analysis_notes
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (run_id) DO UPDATE SET
                model_version            = EXCLUDED.model_version,
                n_holdout_posts          = EXCLUDED.n_holdout_posts,
                n_with_recommendation    = EXCLUDED.n_with_recommendation,
                n_with_matched_cohort    = EXCLUDED.n_with_matched_cohort,
                median_actual_er         = EXCLUDED.median_actual_er,
                median_counterfactual_er = EXCLUDED.median_counterfactual_er,
                lift_pp_median           = EXCLUDED.lift_pp_median,
                lift_pp_p025             = EXCLUDED.lift_pp_p025,
                lift_pp_p975             = EXCLUDED.lift_pp_p975,
                analysis_notes           = EXCLUDED.analysis_notes,
                scored_at                = NOW()
            """,
            summary_row,
        )
    finally:
        cur.close()
    log.info(f"  [writers] ml_backtest_summary: 1 row upserted ({summary_row[0]})")


def upsert_backtest_posts(conn, df: pd.DataFrame) -> int:
    """Per-post backtest rows; composite PK on (run_id, post_id).

    NaN -> NULL conversion is essential here: SQL `AVG()` over `DOUBLE PRECISION`
    propagates NaN (it ignores NULL but not NaN), so Power BI summary queries
    return NaN for any platform with at least one thin-cohort post unless we
    map missing values to NULL.
    """
    if df.empty:
        return 0
    cols = [
        "run_id", "model_version", "post_id",
        "platform", "program", "published_date",
        "actual_day", "actual_hour", "actual_er",
        "recommended_day", "recommended_hour", "predicted_er_at_recommended",
        "counterfactual_er", "lift_pp", "n_matched_cohort",
    ]
    import numpy as np

    def _clean(v):
        if v is None:
            return None
        if isinstance(v, float) and np.isnan(v):
            return None
        return v

    rows = [tuple(_clean(r[c]) for c in cols) for _, r in df.iterrows()]
    cur = conn.cursor()
    try:
        psycopg2.extras.execute_values(
            cur,
            f"INSERT INTO warehouse.ml_backtest_posts ({', '.join(cols)}) VALUES %s "
            "ON CONFLICT (run_id, post_id) DO UPDATE SET "
            "    actual_er                   = EXCLUDED.actual_er, "
            "    counterfactual_er           = EXCLUDED.counterfactual_er, "
            "    lift_pp                     = EXCLUDED.lift_pp, "
            "    recommended_day             = EXCLUDED.recommended_day, "
            "    recommended_hour            = EXCLUDED.recommended_hour, "
            "    predicted_er_at_recommended = EXCLUDED.predicted_er_at_recommended, "
            "    n_matched_cohort            = EXCLUDED.n_matched_cohort, "
            "    scored_at                   = NOW()",
            rows,
            page_size=500,
        )
    finally:
        cur.close()
    log.info(f"  [writers] ml_backtest_posts: {len(rows):,} rows upserted")
    return len(rows)


def record_model_run(
    conn,
    run_id: str,
    model_name: str,
    model_version: str,
    train_n: int,
    holdout_n: int,
    holdout_metrics: dict,
    train_metrics: dict | None = None,
    params: dict | None = None,
    notes: str | None = None,
) -> None:
    """Append one row to warehouse.ml_model_runs per training run."""
    cur = conn.cursor()
    try:
        cur.execute(
            """
            INSERT INTO warehouse.ml_model_runs (
                run_id, model_name, model_version,
                train_n, holdout_n,
                holdout_metrics, train_metrics, params, notes
            ) VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb, %s)
            ON CONFLICT (run_id) DO NOTHING
            """,
            (
                run_id, model_name, model_version,
                train_n, holdout_n,
                json.dumps(_json_safe(holdout_metrics)),
                json.dumps(_json_safe(train_metrics or {})),
                json.dumps(_json_safe(params or {})),
                notes,
            ),
        )
    finally:
        cur.close()
    log.info(f"  [writers] ml_model_runs: recorded {model_name} run {run_id}")


def _json_safe(obj):
    """Recursively coerce numpy / pandas scalars to JSON-serialisable types."""
    import numpy as np

    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, list | tuple):
        return [_json_safe(v) for v in obj]
    if isinstance(obj, np.integer):
        return int(obj)
    if isinstance(obj, np.floating):
        return float(obj)
    if isinstance(obj, np.bool_):
        return bool(obj)
    if isinstance(obj, np.ndarray):
        return obj.tolist()
    if isinstance(obj, pd.Timestamp):
        return obj.isoformat()
    return obj
