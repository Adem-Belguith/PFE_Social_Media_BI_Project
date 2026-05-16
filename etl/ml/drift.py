"""
Drift monitoring — detects when the live feature distribution has shifted
away from the training-time baseline.

Why this matters
----------------
A model trained on 6 months of data starts to silently degrade when the
real-world distribution changes (new platform feature changes the typical
hour_of_post; a viral show shifts the program mix; sentiment baseline
moves). Without drift monitoring, the dashboard keeps showing predictions
that look fine until quarterly performance review catches the gap.

How we measure drift
--------------------
**Numeric features** — two complementary tests:
  - PSI (Population Stability Index) — bins both distributions into N
    quantile bins, then sums  (a_i - b_i) * ln(a_i / b_i)  across bins.
    Industry-standard thresholds: <0.10 stable, 0.10-0.25 minor,
    >0.25 significant. Stable under small N; doesn't require an
    assumption about the underlying distribution.
  - Kolmogorov-Smirnov — non-parametric two-sample test. The D statistic
    is the max gap between the two empirical CDFs; the p-value tells
    you whether that gap is plausibly random. Sensitive to subtle
    shape changes PSI can miss when the means are close.

**Categorical features** — chi-square goodness-of-fit. PSI on a fast-
moving categorical (e.g. program with new shows added) overstates drift
because new categories get binned at zero-baseline. Chi-square handles
this naturally and lets us flag "new categories appeared" separately
in the notes JSON.

The baseline
------------
Fixed. The FIRST feature_set_version ever persisted is the eternal
reference. A rolling baseline absorbs slow drift over months and
defeats the whole point — we want to know when the data has wandered
far from what the model was originally trained on. If the operator
ever wants to "rebaseline" (e.g. after a deliberate platform change),
they delete the early versions from features_post and the next run
picks a new baseline.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable
from dataclasses import dataclass

import numpy as np
import pandas as pd
from scipy import stats

from etl.db import execute_values

log = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Thresholds — industry-standard PSI bands. KS / chi-square p-values are
# advisory (we don't gate on them) since they get tiny with large N even
# for trivial differences.
# ─────────────────────────────────────────────────────────────────────────────
PSI_STABLE_MAX = 0.10
PSI_MINOR_MAX = 0.25
# KS p-value below this counts as 'minor' if PSI happens to be borderline
# (only used as a secondary signal in mark_severity).
KS_PVALUE_SIGNIFICANT = 0.01


# Features we monitor. Categorical columns get chi-square; everything else
# gets PSI + KS. Defined here so it's easy to grow without touching the
# orchestrator below.
MONITORED_NUMERIC: tuple[str, ...] = (
    "published_hour", "day_num",
    "impressions", "video_views",
    "text_length", "n_hashtags_in_text", "n_emojis", "n_uppercase_runs",
    "sentiment_score", "sentiment_confidence",
    "emb_pca_0", "emb_pca_1", "emb_pca_2", "emb_pca_3", "emb_pca_4",
)
MONITORED_CATEGORICAL: tuple[str, ...] = (
    "platform", "program", "category", "season", "content_language",
)


@dataclass(frozen=True)
class DriftResult:
    feature_name: str
    feature_type: str  # 'numeric' | 'categorical'
    baseline_n: int
    current_n: int
    psi: float | None
    ks_statistic: float | None
    ks_pvalue: float | None
    chi2_statistic: float | None
    chi2_pvalue: float | None
    drift_severity: str  # 'stable' | 'minor' | 'significant'
    notes: dict | None  # e.g. {"new_categories": [...]}


# ─────────────────────────────────────────────────────────────────────────────
# Numeric drift — PSI + KS
# ─────────────────────────────────────────────────────────────────────────────
def compute_psi(
    baseline: np.ndarray,
    current: np.ndarray,
    *,
    n_bins: int = 10,
    epsilon: float = 1e-6,
) -> float:
    """Population Stability Index between two numeric samples.

    Bins are quantile-based on the baseline so each bin contains ~1/N of
    the baseline mass. epsilon prevents log(0) when a bin is empty in
    one distribution.

    Returns NaN if the baseline is degenerate (all the same value) — PSI
    is undefined in that case.
    """
    baseline = np.asarray(baseline, dtype=float)
    current = np.asarray(current, dtype=float)
    baseline = baseline[~np.isnan(baseline)]
    current = current[~np.isnan(current)]

    if len(baseline) == 0 or len(current) == 0:
        return float("nan")
    if np.all(baseline == baseline[0]):
        # Degenerate baseline — can't define bins. Fall back to a
        # single-bin trivial case: stable iff current is also constant
        # at the same value.
        same = np.all(current == baseline[0])
        return 0.0 if same else float("inf")

    # Quantile-based bin edges from the baseline. np.quantile dedup the
    # edges (multiple percentiles can land on the same value with
    # discrete data like published_hour) — we filter that out.
    edges = np.quantile(baseline, np.linspace(0, 1, n_bins + 1))
    edges = np.unique(edges)
    if len(edges) < 2:
        return float("nan")

    # np.histogram includes lower edge but excludes upper edge except in
    # the LAST bin. Pad the extremes so out-of-range current values land
    # in the boundary bins instead of being silently dropped.
    edges[0] = -np.inf
    edges[-1] = np.inf

    b_counts, _ = np.histogram(baseline, bins=edges)
    c_counts, _ = np.histogram(current, bins=edges)
    b_pct = b_counts / b_counts.sum()
    c_pct = c_counts / c_counts.sum()

    # Smooth zeros so log is finite. Adds a tiny pseudo-count to both.
    b_pct = np.where(b_pct == 0, epsilon, b_pct)
    c_pct = np.where(c_pct == 0, epsilon, c_pct)

    return float(np.sum((c_pct - b_pct) * np.log(c_pct / b_pct)))


def compute_ks(baseline: np.ndarray, current: np.ndarray) -> tuple[float, float]:
    """Two-sample Kolmogorov-Smirnov test.

    Returns (D, pvalue). NaN/NaN if either sample is empty.
    """
    baseline = np.asarray(baseline, dtype=float)
    current = np.asarray(current, dtype=float)
    baseline = baseline[~np.isnan(baseline)]
    current = current[~np.isnan(current)]
    if len(baseline) == 0 or len(current) == 0:
        return (float("nan"), float("nan"))
    result = stats.ks_2samp(baseline, current)
    return (float(result.statistic), float(result.pvalue))


def _classify_numeric(psi: float | None, ks_pvalue: float | None) -> str:
    """Band a numeric drift result by the standard PSI thresholds, with
    a KS-pvalue tiebreaker when PSI is borderline (just below 0.10)."""
    if psi is None or np.isnan(psi):
        return "stable"
    if psi > PSI_MINOR_MAX:
        return "significant"
    if psi > PSI_STABLE_MAX:
        return "minor"
    # Borderline-stable PSI — upgrade to minor if KS strongly disagrees.
    # Without this, two distributions with identical means but very
    # different shapes can score PSI ~0 and slip through.
    if (
        psi >= PSI_STABLE_MAX * 0.5
        and ks_pvalue is not None
        and not np.isnan(ks_pvalue)
        and ks_pvalue < KS_PVALUE_SIGNIFICANT
    ):
        return "minor"
    return "stable"


# ─────────────────────────────────────────────────────────────────────────────
# Categorical drift — chi-square
# ─────────────────────────────────────────────────────────────────────────────
def compute_categorical_drift(
    baseline: Iterable,
    current: Iterable,
) -> tuple[float, float, list[str]]:
    """Chi-square goodness-of-fit between two categorical samples.

    Returns (chi2_statistic, pvalue, new_categories). new_categories is
    the list of values that appear in `current` but not in `baseline` —
    these are the most actionable signal of categorical drift.

    If either sample has zero variability or fewer than 2 categories,
    chi-square is undefined — returns (NaN, NaN, new_categories).
    """
    b_series = pd.Series(list(baseline)).dropna().astype(str)
    c_series = pd.Series(list(current)).dropna().astype(str)
    if len(b_series) == 0 or len(c_series) == 0:
        return (float("nan"), float("nan"), [])

    b_counts = b_series.value_counts()
    c_counts = c_series.value_counts()
    all_categories = sorted(set(b_counts.index) | set(c_counts.index))
    new_categories = sorted(set(c_counts.index) - set(b_counts.index))

    # Align both vectors to the same category index, fill 0 for missing.
    b_aligned = b_counts.reindex(all_categories, fill_value=0).to_numpy(dtype=float)
    c_aligned = c_counts.reindex(all_categories, fill_value=0).to_numpy(dtype=float)

    # Expected = baseline proportions scaled to current's total.
    b_total = b_aligned.sum()
    c_total = c_aligned.sum()
    if b_total == 0 or c_total == 0 or len(all_categories) < 2:
        return (float("nan"), float("nan"), new_categories)
    expected = (b_aligned / b_total) * c_total
    # Smooth zeros so chi-square has a valid expected count everywhere
    # (new categories have expected=0). After smoothing, rescale so the
    # total matches the observed total — scipy.chisquare enforces this
    # invariant to ~1e-8 relative tolerance and will raise otherwise.
    expected = np.where(expected == 0, 0.5, expected)
    expected *= c_total / expected.sum()

    chi2, pvalue = stats.chisquare(f_obs=c_aligned, f_exp=expected)
    return (float(chi2), float(pvalue), new_categories)


def _classify_categorical(
    chi2_pvalue: float | None,
    new_categories: list[str],
) -> str:
    """Categorical drift severity:
        - significant: chi-square p-value < 0.001 AND new categories appeared
        - minor:       chi-square p-value < 0.05 OR new categories appeared
        - stable:      otherwise
    """
    has_new = bool(new_categories)
    p = chi2_pvalue if chi2_pvalue is not None and not np.isnan(chi2_pvalue) else 1.0
    if p < 0.001 and has_new:
        return "significant"
    if p < 0.05 or has_new:
        return "minor"
    return "stable"


# ─────────────────────────────────────────────────────────────────────────────
# Orchestrator — load baseline + current from features_post, compute every
# monitored feature, persist to ml_drift_log, return summary.
# ─────────────────────────────────────────────────────────────────────────────
def run_drift_check(
    conn,
    *,
    current_version: str,
    baseline_version: str | None = None,
) -> dict:
    """Run drift detection for one feature_set_version against the baseline.

    If `baseline_version` is None, uses the EARLIEST version in
    features_post (the fixed reference). If `baseline_version` equals
    `current_version`, this is the very first run — returns an empty
    summary without writing anything (drift against yourself is 0 by
    definition; no point logging a row).

    Returns a summary dict suitable for XCom push:
        {
            "drift_run_id": <uuid>,
            "baseline_version": str,
            "current_version": str,
            "n_features_checked": int,
            "n_stable": int,
            "n_minor": int,
            "n_significant": int,
            "significant_features": [str, ...]
        }
    """
    from etl.ml.feature_store import get_baseline_version

    if baseline_version is None:
        baseline_version = get_baseline_version(conn)
    if baseline_version is None:
        log.info("[drift] features_post is empty — skipping drift check")
        return {
            "drift_run_id": None, "baseline_version": None,
            "current_version": current_version,
            "n_features_checked": 0, "n_stable": 0, "n_minor": 0,
            "n_significant": 0, "significant_features": [],
        }
    if baseline_version == current_version:
        log.info(
            f"[drift] baseline_version == current_version ({baseline_version}) — "
            "first run, no drift to compute"
        )
        return {
            "drift_run_id": None, "baseline_version": baseline_version,
            "current_version": current_version,
            "n_features_checked": 0, "n_stable": 0, "n_minor": 0,
            "n_significant": 0, "significant_features": [],
        }

    log.info(
        f"[drift] computing drift: baseline={baseline_version} vs "
        f"current={current_version}"
    )

    # Pull both snapshots in one SELECT each, separated by version.
    # features_post is small (1 row/post * a few versions), so a full
    # SELECT is fine — no need for batched scrolling.
    cur = conn.cursor()
    try:
        cols = list(MONITORED_NUMERIC) + list(MONITORED_CATEGORICAL)
        col_list = ", ".join(cols)
        cur.execute(
            f"SELECT {col_list} FROM warehouse.features_post "
            f"WHERE feature_set_version = %s",
            (baseline_version,),
        )
        baseline_df = pd.DataFrame(cur.fetchall(), columns=cols)
        cur.execute(
            f"SELECT {col_list} FROM warehouse.features_post "
            f"WHERE feature_set_version = %s",
            (current_version,),
        )
        current_df = pd.DataFrame(cur.fetchall(), columns=cols)
    finally:
        cur.close()

    if len(baseline_df) == 0 or len(current_df) == 0:
        log.warning(
            f"[drift] one side empty (baseline={len(baseline_df)}, "
            f"current={len(current_df)}) — skipping"
        )
        return {
            "drift_run_id": None, "baseline_version": baseline_version,
            "current_version": current_version,
            "n_features_checked": 0, "n_stable": 0, "n_minor": 0,
            "n_significant": 0, "significant_features": [],
        }

    drift_run_id = str(uuid.uuid4())
    results: list[DriftResult] = []

    # Numeric drift
    for col in MONITORED_NUMERIC:
        b = baseline_df[col].to_numpy(dtype=float)
        c = current_df[col].to_numpy(dtype=float)
        psi_val = compute_psi(b, c)
        ks_stat, ks_p = compute_ks(b, c)
        severity = _classify_numeric(psi_val, ks_p)
        results.append(DriftResult(
            feature_name=col, feature_type="numeric",
            baseline_n=len(b), current_n=len(c),
            psi=None if np.isnan(psi_val) else psi_val,
            ks_statistic=None if np.isnan(ks_stat) else ks_stat,
            ks_pvalue=None if np.isnan(ks_p) else ks_p,
            chi2_statistic=None, chi2_pvalue=None,
            drift_severity=severity,
            notes=None,
        ))

    # Categorical drift
    for col in MONITORED_CATEGORICAL:
        b = baseline_df[col].tolist()
        c = current_df[col].tolist()
        chi2, p, new_cats = compute_categorical_drift(b, c)
        severity = _classify_categorical(p, new_cats)
        notes = {"new_categories": new_cats} if new_cats else None
        results.append(DriftResult(
            feature_name=col, feature_type="categorical",
            baseline_n=len([x for x in b if x is not None]),
            current_n=len([x for x in c if x is not None]),
            psi=None, ks_statistic=None, ks_pvalue=None,
            chi2_statistic=None if np.isnan(chi2) else chi2,
            chi2_pvalue=None if np.isnan(p) else p,
            drift_severity=severity,
            notes=notes,
        ))

    # Persist
    _persist_results(conn, drift_run_id, baseline_version, current_version, results)

    n_stable = sum(1 for r in results if r.drift_severity == "stable")
    n_minor = sum(1 for r in results if r.drift_severity == "minor")
    n_significant = sum(1 for r in results if r.drift_severity == "significant")
    significant_features = [r.feature_name for r in results if r.drift_severity == "significant"]

    log.info(
        f"[drift] {len(results)} features checked — "
        f"stable={n_stable}  minor={n_minor}  significant={n_significant}"
    )
    if significant_features:
        log.warning(f"[drift] SIGNIFICANT drift on: {', '.join(significant_features)}")

    return {
        "drift_run_id": drift_run_id,
        "baseline_version": baseline_version,
        "current_version": current_version,
        "n_features_checked": len(results),
        "n_stable": n_stable,
        "n_minor": n_minor,
        "n_significant": n_significant,
        "significant_features": significant_features,
    }


def _persist_results(
    conn,
    drift_run_id: str,
    baseline_version: str,
    current_version: str,
    results: list[DriftResult],
) -> None:
    import json
    rows = [
        (
            drift_run_id, baseline_version, current_version,
            r.feature_name, r.feature_type,
            r.baseline_n, r.current_n,
            r.psi, r.ks_statistic, r.ks_pvalue,
            r.chi2_statistic, r.chi2_pvalue,
            r.drift_severity,
            json.dumps(r.notes) if r.notes is not None else None,
        )
        for r in results
    ]
    sql = """
        INSERT INTO warehouse.ml_drift_log (
            drift_run_id, baseline_version, current_version,
            feature_name, feature_type,
            baseline_n, current_n,
            psi, ks_statistic, ks_pvalue,
            chi2_statistic, chi2_pvalue,
            drift_severity, notes
        )
        VALUES %s
        ON CONFLICT (drift_run_id, feature_name) DO UPDATE SET
            psi             = EXCLUDED.psi,
            ks_statistic    = EXCLUDED.ks_statistic,
            ks_pvalue       = EXCLUDED.ks_pvalue,
            chi2_statistic  = EXCLUDED.chi2_statistic,
            chi2_pvalue     = EXCLUDED.chi2_pvalue,
            drift_severity  = EXCLUDED.drift_severity,
            notes           = EXCLUDED.notes,
            computed_at     = NOW()
    """
    execute_values(conn, sql, rows, page_size=100)
    conn.commit()
