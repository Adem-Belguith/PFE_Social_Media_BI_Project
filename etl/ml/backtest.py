"""
Counterfactual recommendation backtest — the thesis-defining analysis chapter.

Phase 3a step 11.

What this answers
-----------------
For every post Express FM published in the holdout window (last 30 days),
ask the engagement model:

    "What (day_of_week, hour) slot would have maximised predicted
     engagement for THIS post, holding all other features constant?"

Then look up historically similar training posts that DID post at that
recommended slot, take their median observed engagement rate, and use
THAT as a (matched-cohort) counterfactual for "what could this post
have achieved?". The lift is

    counterfactual_er - actual_er    (in engagement-rate units; we
                                      report it in percentage points)

Aggregated across all holdout posts with a 95% bootstrap confidence
interval, this gives Express FM (and the thesis viva) a directly
defensible number: "Following the model's recommendations would have
shifted the median post by X percentage points of engagement rate".

Why matched cohort and not "model predicts the recommended slot"
----------------------------------------------------------------
Pure model-vs-model comparison is circular: the model just picks the
slot it thinks is best, which by definition gives a higher predicted
ER than the actual slot, so the "lift" is always positive and means
nothing.

The fix is the standard observational-study trick: anchor the
counterfactual in OBSERVED outcomes from comparable historical posts.
We find training-set posts on the same (platform, program), posted at
the recommended (day_of_week, hour-band) slot, and use their median
actual engagement rate. The lift then represents:

    "If a post like this one had been published at the recommended
     slot — based on what we observe similar posts actually achieved
     at that slot — how much more engagement would it have got?"

It's no longer a tautology because the comparison uses real data.

What the analysis can't do
--------------------------
- Causal inference. Posts that did happen at slot X may have been
  selected for slot X because of editorial judgement about the post's
  content (e.g. evening posts skew towards different topics). Without
  a randomised experiment, we can't claim causation.
- Network effects. Audience attention is finite; if Express FM
  reshuffled ALL posts to the recommended slots, the global engagement
  pie wouldn't necessarily scale linearly.

These caveats belong in the thesis. The number we report is "lift
against a matched historical baseline" — strong evidence but not
proof.

Output
------
Two tables:

  warehouse.ml_backtest_summary  — one row per (model_version, run_id)
      median_lift_pp + 95% bootstrap CI + sample sizes + caveats.

  warehouse.ml_backtest_posts    — one row per holdout post:
      post_id, actual_slot, recommended_slot, actual_er,
      counterfactual_er, lift_pp, n_matched_cohort.
"""

from __future__ import annotations

import json
import logging

import numpy as np
import pandas as pd

from etl.ml.features import FeaturePipeline

log = logging.getLogger(__name__)


# Grid we search over. Keep the same set the impressions model uses so
# Power BI's "best time to post" visual aligns with the backtest result.
DAYS_OF_WEEK = [
    "Monday", "Tuesday", "Wednesday", "Thursday",
    "Friday", "Saturday", "Sunday",
]
HOURS = list(range(24))

# Matched-cohort hour tolerance. Exact-hour matches are too sparse on a
# 2k-post corpus; loosening to +/-1 still preserves the "similar slot"
# semantics while finding 5-10x more comparators.
HOUR_BAND = 1

# Minimum cohort size for the counterfactual to be considered reliable.
MIN_COHORT_SIZE = 3

# Bootstrap config.
N_BOOTSTRAPS = 1000
CI_ALPHA = 0.05  # 95% CI


def _recommend_slot_batched(
    holdout_df: pd.DataFrame,
    feat_pipe: FeaturePipeline,
    eng_model,
) -> pd.DataFrame:
    """For each holdout post, find the (day, hour) slot maximising predicted ER.

    Implementation note: we vectorise across (post × slot) — build a giant
    DataFrame where each row is one (post, hypothetical slot) candidate,
    transform via FeaturePipeline once, predict once, then argmax per post.
    98 holdout posts × 168 slots = ~16k predictions. Sub-second on LightGBM.
    """
    rows = []
    for _, post in holdout_df.iterrows():
        for day in DAYS_OF_WEEK:
            for hour in HOURS:
                # Copy the post's row, mutate only the time fields.
                rec = post.copy()
                rec["day_of_week"] = day
                rec["published_hour"] = hour
                rec["is_weekend"] = day in ("Saturday", "Sunday")
                rec["_post_id"] = post["post_id"]
                rec["_cand_day"] = day
                rec["_cand_hour"] = hour
                rows.append(rec)
    cand_df = pd.DataFrame(rows).reset_index(drop=True)

    X = feat_pipe.transform(cand_df)[feat_pipe.all_features].values
    y_pred, _ = eng_model.predict_interval(X)
    y_pred = np.asarray(y_pred).reshape(-1).clip(0, 1)
    cand_df["_pred_er"] = y_pred

    # For each post, pick the slot with highest predicted ER.
    best = (
        cand_df.sort_values("_pred_er", ascending=False)
        .drop_duplicates(subset="_post_id", keep="first")
        [["_post_id", "_cand_day", "_cand_hour", "_pred_er"]]
        .rename(columns={
            "_post_id": "post_id",
            "_cand_day": "recommended_day",
            "_cand_hour": "recommended_hour",
            "_pred_er": "predicted_er_at_recommended",
        })
    )
    return best.reset_index(drop=True)


def _find_matched_cohort_er(
    train_df: pd.DataFrame,
    platform: str,
    program: str,
    day_of_week: str,
    hour: int,
) -> tuple[float, int]:
    """Return (median actual engagement_rate, cohort_size) for matching posts."""
    mask = (
        (train_df["platform"] == platform)
        & (train_df["program"] == program)
        & (train_df["day_of_week"] == day_of_week)
        & (train_df["published_hour"].between(hour - HOUR_BAND, hour + HOUR_BAND))
    )
    cohort = train_df.loc[mask, "engagement_rate"]
    return float(cohort.median()) if len(cohort) else float("nan"), int(len(cohort))


def _bootstrap_ci(
    values: np.ndarray,
    n_bootstraps: int = N_BOOTSTRAPS,
    alpha: float = CI_ALPHA,
    rng: np.random.Generator | None = None,
) -> tuple[float, float, float]:
    """Percentile bootstrap (median + lower + upper)."""
    rng = rng or np.random.default_rng(42)
    n = len(values)
    if n == 0:
        return float("nan"), float("nan"), float("nan")
    if n == 1:
        v = float(values[0])
        return v, v, v
    medians = np.empty(n_bootstraps)
    for i in range(n_bootstraps):
        sample = rng.choice(values, size=n, replace=True)
        medians[i] = float(np.median(sample))
    median = float(np.median(values))
    lo = float(np.quantile(medians, alpha / 2))
    hi = float(np.quantile(medians, 1 - alpha / 2))
    return median, lo, hi


def compute_backtest(
    train_df: pd.DataFrame,
    test_df: pd.DataFrame,
    feat_pipe: FeaturePipeline,
    eng_model,
    model_version: str,
    run_id: str,
) -> tuple[dict, pd.DataFrame]:
    """Run the full counterfactual backtest.

    Returns
    -------
    summary  : dict with overall statistics (one row's worth for
               warehouse.ml_backtest_summary).
    per_post : DataFrame with one row per holdout post for
               warehouse.ml_backtest_posts.
    """
    if test_df.empty or train_df.empty:
        log.warning("[backtest] insufficient data — train or test set is empty")
        return {}, pd.DataFrame()

    log.info(
        f"[backtest] searching {len(DAYS_OF_WEEK) * len(HOURS)} slots × "
        f"{len(test_df)} holdout posts..."
    )
    recommendations = _recommend_slot_batched(test_df, feat_pipe, eng_model)

    # Build the per-post result table.
    test_indexed = test_df.set_index("post_id")
    rows = []
    for _, rec in recommendations.iterrows():
        pid = rec["post_id"]
        post = test_indexed.loc[pid]
        actual_er = float(post["engagement_rate"])
        actual_day = str(post["day_of_week"])
        actual_hour = int(post["published_hour"])

        rec_day = rec["recommended_day"]
        rec_hour = int(rec["recommended_hour"])

        cf_er, cohort_n = _find_matched_cohort_er(
            train_df, str(post["platform"]), str(post["program"]),
            rec_day, rec_hour,
        )

        # Skip thin-cohort cases for the aggregate but still emit per-post.
        usable = cohort_n >= MIN_COHORT_SIZE
        lift = (cf_er - actual_er) if (usable and not np.isnan(cf_er)) else float("nan")

        rows.append({
            "post_id":            str(pid),
            "platform":           str(post["platform"]),
            "program":            str(post["program"]),
            "published_date":     pd.to_datetime(post["published_date"]).date(),
            "actual_day":         actual_day,
            "actual_hour":        actual_hour,
            "actual_er":          actual_er,
            "recommended_day":    rec_day,
            "recommended_hour":   rec_hour,
            "predicted_er_at_recommended": float(rec["predicted_er_at_recommended"]),
            "counterfactual_er":  cf_er if not np.isnan(cf_er) else None,
            "lift_pp":            (lift * 100) if not np.isnan(lift) else None,
            "n_matched_cohort":   cohort_n,
            "model_version":      model_version,
            "run_id":             run_id,
        })

    per_post = pd.DataFrame(rows)

    # ── Aggregate ─────────────────────────────────────────────────────────
    usable_mask = per_post["lift_pp"].notna()
    n_total = len(per_post)
    n_with_recommendation = int(
        (
            (per_post["actual_day"] != per_post["recommended_day"])
            | (per_post["actual_hour"] != per_post["recommended_hour"])
        ).sum()
    )
    n_usable = int(usable_mask.sum())

    if n_usable > 0:
        lifts = per_post.loc[usable_mask, "lift_pp"].to_numpy()
        median_lift, lo_lift, hi_lift = _bootstrap_ci(lifts)
        median_actual_er = float(per_post.loc[usable_mask, "actual_er"].median())
        median_cf_er = float(per_post.loc[usable_mask, "counterfactual_er"].median())
    else:
        median_lift = lo_lift = hi_lift = float("nan")
        median_actual_er = float(per_post["actual_er"].median())
        median_cf_er = float("nan")

    notes = (
        "Lift is (counterfactual_er - actual_er) in percentage points. "
        "Counterfactual is the median engagement_rate of training posts "
        f"matching (platform, program, day_of_week, hour±{HOUR_BAND}h). "
        f"Cohort threshold = {MIN_COHORT_SIZE}, bootstrap CI samples = "
        f"{N_BOOTSTRAPS}. Caveats: observational only — selection bias "
        "(posts that DID occur at recommended slots may have been chosen "
        "for content fit) is not adjusted for."
    )

    summary = {
        "run_id":                  run_id,
        "model_version":           model_version,
        "n_holdout_posts":         n_total,
        "n_with_recommendation":   n_with_recommendation,
        "n_with_matched_cohort":   n_usable,
        "median_actual_er":        median_actual_er,
        "median_counterfactual_er": median_cf_er,
        "lift_pp_median":          median_lift,
        "lift_pp_p025":            lo_lift,
        "lift_pp_p975":            hi_lift,
        "analysis_notes":          notes,
    }

    log.info(
        f"[backtest] {n_total} holdout posts | "
        f"{n_with_recommendation} got different recommendations | "
        f"{n_usable} had usable matched cohort"
    )
    if not np.isnan(median_lift):
        log.info(
            f"[backtest] median lift = {median_lift:+.2f}pp "
            f"95% CI [{lo_lift:+.2f}, {hi_lift:+.2f}] "
            f"(actual ER median {median_actual_er:.4f} -> counterfactual {median_cf_er:.4f})"
        )

    return summary, per_post


# ─────────────────────────────────────────────────────────────────────────────
# Helper for writers (kept here so writers.py doesn't need to know the schema)
# ─────────────────────────────────────────────────────────────────────────────
def summary_to_row_tuple(summary: dict) -> tuple:
    """Order matches the INSERT in writers.upsert_backtest_summary."""
    return (
        summary["run_id"],
        summary["model_version"],
        int(summary["n_holdout_posts"]),
        int(summary["n_with_recommendation"]),
        int(summary["n_with_matched_cohort"]),
        float(summary["median_actual_er"]) if not np.isnan(summary["median_actual_er"]) else None,
        float(summary["median_counterfactual_er"]) if not np.isnan(summary["median_counterfactual_er"]) else None,
        float(summary["lift_pp_median"]) if not np.isnan(summary["lift_pp_median"]) else None,
        float(summary["lift_pp_p025"]) if not np.isnan(summary["lift_pp_p025"]) else None,
        float(summary["lift_pp_p975"]) if not np.isnan(summary["lift_pp_p975"]) else None,
        summary["analysis_notes"],
    )


def summary_as_jsonb(summary: dict) -> str:
    """JSON for the ml_model_runs.holdout_metrics enrichment (optional use)."""
    out = {k: (v if not (isinstance(v, float) and np.isnan(v)) else None)
           for k, v in summary.items()}
    return json.dumps(out)
