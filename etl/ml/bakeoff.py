"""
Multi-algorithm bake-off framework + multi-criteria winner selection.

Phase 3b "B++" addition.

Why this exists
---------------
The choice between LightGBM / XGBoost / RandomForest for any tree-based
model in the pipeline is rarely defensible on a single metric — small
dataset sizes mean holdout MAE differences are often within noise, and
real production decisions weight inference latency, library maturity,
and interpretability support alongside accuracy.

This module:

  1. Runs each candidate algorithm × N repeats on the same train/holdout
     split, with different random seeds for honest noise estimation.
  2. Logs every run to MLflow with an `algorithm` + `repeat` tag so the
     UI's Compare view shows them side-by-side.
  3. Applies a documented multi-criteria selector to pick a winner:
        a. Drop algorithms whose mean primary metric is outside a noise
           margin of the best (so we don't pick on coin-flip differences).
        b. Apply additional rules in order (inference latency, SHAP
           support, etc.).
  4. Optionally writes the winner to config/active_algorithm.yaml so the
     daily DAG picks it up at training time (--auto-promote-winner).

Long-term framing
-----------------
The bake-off is designed to be re-run as the dataset grows. At 2k posts
today the algorithms are statistically indistinguishable on MAE; at 20k+
posts a clear winner usually emerges. Re-running the bake-off (manually
or scheduled) and letting it write a new active_algorithm.yaml is how
the system self-corrects its algorithm choice over time.
"""

from __future__ import annotations

import logging
import os
import statistics
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

import numpy as np
import pandas as pd
import yaml

from etl.ml import mlflow_setup

log = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Spec + result data classes
# ─────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class BakeoffSpec:
    """Describes one bake-off — what to compare, what metric is primary,
    and how to pick a winner."""

    model_name: str                       # "engagement" | "performance" | "impressions"
    algorithms: list[str]                  # algorithms to compare
    n_repeats: int                         # # random seeds per algorithm
    primary_metric: str                    # e.g. "holdout_mae"
    primary_direction: str                 # "min" or "max"
    noise_margin: float                    # primary metric tolerance for tie-breaking
    selection_rules: list[SelectionRule] # tie-breaker rules in priority order
    config_yaml_key: str                   # key in config/active_algorithm.yaml


@dataclass
class AlgorithmResult:
    """Aggregated metrics for one algorithm across repeats."""

    algorithm: str
    per_repeat_metrics: list[dict]       # raw metric dicts
    mean: dict[str, float]                # mean of each numeric metric
    std: dict[str, float]                 # std of each numeric metric
    inference_ms_mean: float
    inference_ms_std: float


@dataclass
class BakeoffResult:
    spec: BakeoffSpec
    per_algorithm: dict[str, AlgorithmResult]
    winner: str | None = None
    selection_log: list[dict] = field(default_factory=list)


# ─────────────────────────────────────────────────────────────────────────────
# Selection rules (multi-criteria picker — order matters)
# ─────────────────────────────────────────────────────────────────────────────
class SelectionRule(Protocol):
    name: str
    def apply(
        self, candidates: list[str], result: BakeoffResult
    ) -> tuple[list[str], str]:
        """Return (survivors, human-readable rationale)."""


@dataclass(frozen=True)
class NoiseMarginRule:
    """Drop algorithms whose mean primary metric is outside (best ± margin).

    Combats the "auto-pick by coin flip on small datasets" failure mode:
    if the best algorithm beats the second-best by 0.0003 on holdout_mae
    but the std across repeats is 0.0005, there's no real winner — keep
    everyone within margin for the tie-breakers.
    """
    name: str = "noise_margin"

    def apply(self, candidates, result):
        spec = result.spec
        means = {a: result.per_algorithm[a].mean[spec.primary_metric]
                 for a in candidates}
        if spec.primary_direction == "min":
            best = min(means.values())
            survivors = [a for a, v in means.items() if v <= best + spec.noise_margin]
        else:
            best = max(means.values())
            survivors = [a for a, v in means.items() if v >= best - spec.noise_margin]
        rationale = (
            f"best {spec.primary_metric}={best:.4f}, margin={spec.noise_margin}, "
            f"survivors: " + ", ".join(
                f"{a}({means[a]:.4f})" for a in survivors
            )
        )
        return survivors, rationale


@dataclass(frozen=True)
class InferenceLatencyRule:
    """Among candidates, pick the fastest at scoring time."""
    name: str = "inference_latency"

    def apply(self, candidates, result):
        latencies = {
            a: result.per_algorithm[a].inference_ms_mean for a in candidates
        }
        fastest = min(latencies, key=latencies.get)
        rationale = (
            "latencies: "
            + ", ".join(f"{a}={latencies[a]:.2f}ms" for a in candidates)
            + f" -> fastest: {fastest}"
        )
        return [fastest], rationale


@dataclass(frozen=True)
class ShapNativeRule:
    """Prefer algorithms with native TreeSHAP support (no wrapper hop)."""
    name: str = "shap_native"

    NATIVE = frozenset({"lightgbm", "xgboost", "random_forest", "histgb"})

    def apply(self, candidates, result):
        native = [a for a in candidates if a in self.NATIVE]
        rationale = (
            "all tree-based algorithms work with TreeSHAP; no candidates dropped"
        )
        return native or candidates, rationale


# ─────────────────────────────────────────────────────────────────────────────
# Per-model bake-off runners — return per-repeat metrics + inference time
# ─────────────────────────────────────────────────────────────────────────────
def _measure_inference_ms(predict_fn: Callable, X: np.ndarray) -> float:
    """Per-sample inference latency in milliseconds.

    Warms up once (first call usually pays for compiled-kernel init),
    then averages over the next ~1000 samples.
    """
    n = min(len(X), 1000)
    if n == 0:
        return 0.0
    predict_fn(X[:1])  # warm-up
    t0 = time.perf_counter()
    predict_fn(X[:n])
    t1 = time.perf_counter()
    return (t1 - t0) * 1000.0 / n


def _bake_one_engagement(algorithm: str, train_df, test_df, feat_pipe, seed: int) -> dict:
    """One engagement run — train + evaluate + measure inference."""
    from etl.ml.models import engagement
    sc, _base, train_m = engagement.train(
        train_df, feat_pipe, algorithm=algorithm, seed=seed
    )
    holdout_m = engagement.evaluate(test_df, feat_pipe, sc)
    X_test = feat_pipe.transform(test_df)[feat_pipe.all_features].values
    inf_ms = _measure_inference_ms(lambda x: sc.predict_interval(x), X_test)
    return {**train_m, **holdout_m, "inference_ms": inf_ms}


def _bake_one_performance(algorithm: str, train_df, test_df, feat_pipe, seed: int) -> dict:
    from etl.ml.models import performance
    cal, raw, train_m, thresh = performance.train(
        train_df, feat_pipe, algorithm=algorithm, seed=seed
    )
    holdout_m, _reliab = performance.evaluate(test_df, feat_pipe, cal, raw, thresh)
    X_test = feat_pipe.transform(test_df)[feat_pipe.all_features].values
    inf_ms = _measure_inference_ms(cal.predict, X_test)
    return {**train_m, **holdout_m, "inference_ms": inf_ms}


def _bake_one_impressions(algorithm: str, train_df, test_df, feat_pipe, seed: int) -> dict:
    from etl.ml.models import impressions
    model, train_m = impressions.train(
        train_df, feat_pipe, algorithm=algorithm, seed=seed
    )
    holdout_m = impressions.evaluate(test_df, feat_pipe, model)
    X_test = feat_pipe.transform(test_df)[feat_pipe.metadata_features].values
    inf_ms = _measure_inference_ms(model.predict, X_test)
    return {**train_m, **holdout_m, "inference_ms": inf_ms}


_BAKE_DISPATCH = {
    "engagement":  _bake_one_engagement,
    "performance": _bake_one_performance,
    "impressions": _bake_one_impressions,
}


# ─────────────────────────────────────────────────────────────────────────────
# Main entry points
# ─────────────────────────────────────────────────────────────────────────────
def run_bakeoff(
    spec: BakeoffSpec, train_df, test_df, feat_pipe, mlflow_log: bool = True
) -> BakeoffResult:
    """Run the bake-off for one spec; return the aggregated result."""
    if spec.model_name not in _BAKE_DISPATCH:
        raise ValueError(f"No bake-off support for model '{spec.model_name}'")
    bake_fn = _BAKE_DISPATCH[spec.model_name]

    if mlflow_log:
        mlflow_setup.configure()
        import mlflow

    per_algorithm: dict[str, AlgorithmResult] = {}
    for algo in spec.algorithms:
        log.info(f"\n[bakeoff:{spec.model_name}] === {algo} × {spec.n_repeats} repeats ===")
        repeats: list[dict] = []
        for seed in range(spec.n_repeats):
            metrics = bake_fn(algo, train_df, test_df, feat_pipe, seed)
            repeats.append(metrics)
            if mlflow_log:
                try:
                    with mlflow_setup.start_run(
                        run_name=f"bakeoff_{spec.model_name}_{algo}_{seed}",
                        model_version=f"bakeoff_seed{seed}",
                    ):
                        mlflow.log_params({
                            "algorithm": algo,
                            "repeat_seed": seed,
                            "bakeoff_model_name": spec.model_name,
                            "n_repeats": spec.n_repeats,
                        })
                        mlflow.log_metrics({
                            k: float(v) for k, v in metrics.items()
                            if isinstance(v, int | float) and not isinstance(v, bool)
                        })
                        mlflow.set_tags({"bakeoff": "true", "algorithm": algo})
                except Exception as e:
                    log.warning(f"[bakeoff:mlflow] log failed: {e}")
        per_algorithm[algo] = _aggregate(algo, repeats)

    result = BakeoffResult(spec=spec, per_algorithm=per_algorithm)
    winner, log_entries = pick_winner(result)
    result.winner = winner
    result.selection_log = log_entries
    return result


def _aggregate(algorithm: str, repeats: list[dict]) -> AlgorithmResult:
    """Mean + std across repeats for every numeric metric."""
    keys = {k for r in repeats for k, v in r.items()
            if isinstance(v, int | float) and not isinstance(v, bool)}
    mean = {k: float(statistics.fmean(r[k] for r in repeats if k in r))
            for k in keys}
    std = {
        k: float(statistics.pstdev([r[k] for r in repeats if k in r]))
        if len(repeats) > 1 else 0.0
        for k in keys
    }
    inf_vals = [r["inference_ms"] for r in repeats if "inference_ms" in r]
    return AlgorithmResult(
        algorithm=algorithm,
        per_repeat_metrics=repeats,
        mean=mean,
        std=std,
        inference_ms_mean=float(statistics.fmean(inf_vals)) if inf_vals else 0.0,
        inference_ms_std=float(statistics.pstdev(inf_vals)) if len(inf_vals) > 1 else 0.0,
    )


def pick_winner(result: BakeoffResult) -> tuple[str, list[dict]]:
    """Apply spec.selection_rules in order. Returns (winner, log_entries)."""
    candidates = list(result.per_algorithm.keys())
    log_entries: list[dict] = []
    for rule in result.spec.selection_rules:
        new_candidates, rationale = rule.apply(candidates, result)
        log_entries.append({
            "rule": rule.name,
            "candidates_before": candidates,
            "candidates_after": new_candidates,
            "rationale": rationale,
        })
        candidates = new_candidates
        if len(candidates) <= 1:
            break
    if not candidates:
        raise RuntimeError(
            f"No surviving candidates for {result.spec.model_name}. "
            "Check selection_rules — at least one must always be permissive."
        )
    return candidates[0], log_entries


# ─────────────────────────────────────────────────────────────────────────────
# Persistence — config/active_algorithm.yaml
# ─────────────────────────────────────────────────────────────────────────────
CONFIG_PATH = (
    Path(__file__).resolve().parent.parent.parent / "config" / "active_algorithm.yaml"
)


def load_active_algorithms() -> dict[str, str]:
    """Return current config dict (key -> algorithm). Empty dict if file missing."""
    if not CONFIG_PATH.exists():
        return {}
    return yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}


def write_active_algorithm(yaml_key: str, algorithm: str, rationale: str) -> None:
    """Write/update one entry in config/active_algorithm.yaml."""
    current = load_active_algorithms()
    current[yaml_key] = algorithm
    current.setdefault("_rationale", {})
    current["_rationale"][yaml_key] = rationale
    current["_last_updated"] = pd.Timestamp.utcnow().isoformat()
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(
        yaml.safe_dump(current, sort_keys=False), encoding="utf-8"
    )
    log.info(f"[bakeoff] wrote {yaml_key}={algorithm} to {CONFIG_PATH}")


# ─────────────────────────────────────────────────────────────────────────────
# Pretty printing
# ─────────────────────────────────────────────────────────────────────────────
def print_summary(result: BakeoffResult) -> None:
    spec = result.spec
    print(f"\n=== Bake-off: {spec.model_name} ===")
    rows = []
    primary = spec.primary_metric
    for algo, r in result.per_algorithm.items():
        rows.append({
            "algorithm": algo,
            f"{primary} (mean ± std)": f"{r.mean.get(primary, float('nan')):.4f} ± {r.std.get(primary, 0):.4f}",
            "inference_ms": f"{r.inference_ms_mean:.2f} ± {r.inference_ms_std:.2f}",
        })
    df = pd.DataFrame(rows)
    print(df.to_string(index=False))
    print()
    print("=== Selection ===")
    for entry in result.selection_log:
        print(f"  [{entry['rule']}] {entry['rationale']}")
    print()
    print(f"WINNER: {result.winner}")


# ─────────────────────────────────────────────────────────────────────────────
# Airflow / programmatic entry — one callable that does the full sweep.
# ─────────────────────────────────────────────────────────────────────────────
def run_all_bakeoffs(
    auto_promote: bool = True,
    mlflow_log: bool = True,
) -> dict[str, BakeoffResult]:
    """Entry point for the weekly Airflow DAG (and direct programmatic use).

    Loads fact data, fits the feature pipeline ONCE on the training split,
    then runs every spec in `bakeoff_specs.ALL_SPECS`. Each model is wrapped
    in a try/except so one algorithm crash doesn't kill the others — the
    surviving models still get their winners promoted.

    Returns a dict mapping model_name -> BakeoffResult (or None on failure).
    """
    from etl.db import get_conn
    from etl.ml import bakeoff_specs
    from etl.ml.data import load_fact_data
    from etl.ml.features import FeaturePipeline
    from etl.ml.splits import time_based_split

    log.info("=== Weekly bake-off === loading fact data...")
    conn = get_conn()
    try:
        df = load_fact_data(conn)
    finally:
        conn.close()

    train_df, test_df = time_based_split(df, holdout_days=30)
    feat_pipe = FeaturePipeline().fit(train_df)

    results: dict[str, BakeoffResult | None] = {}
    for model_name, spec in bakeoff_specs.ALL_SPECS.items():
        log.info(f"=== Bake-off: {model_name} ===")
        try:
            result = run_bakeoff(
                spec, train_df, test_df, feat_pipe, mlflow_log=mlflow_log
            )
            results[model_name] = result
            print_summary(result)
            if auto_promote and result.winner:
                rationale = "; ".join(
                    f"[{e['rule']}] {e['rationale']}"
                    for e in result.selection_log
                )
                write_active_algorithm(
                    spec.config_yaml_key, result.winner, rationale
                )
        except Exception as exc:
            log.exception(
                f"[bakeoff:{model_name}] failed; other models continue: {exc}"
            )
            results[model_name] = None
    return results


# ─────────────────────────────────────────────────────────────────────────────
# CLI — thin wrapper around run_all_bakeoffs / run_bakeoff so the DAG and
# the command-line surface share the same logic.
# ─────────────────────────────────────────────────────────────────────────────
def main():  # pragma: no cover — CLI entry
    import argparse

    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
    from config.settings import LOG_FORMAT, LOG_LEVEL
    from etl.db import get_conn
    from etl.ml import bakeoff_specs
    from etl.ml.data import load_fact_data
    from etl.ml.features import FeaturePipeline
    from etl.ml.splits import time_based_split

    logging.basicConfig(level=LOG_LEVEL, format=LOG_FORMAT)

    parser = argparse.ArgumentParser(description="Run an algorithm bake-off")
    parser.add_argument(
        "--model", default="all",
        choices=["all", "engagement", "performance", "impressions"],
    )
    parser.add_argument(
        "--auto-promote-winner", action="store_true",
        help="Write the winner to config/active_algorithm.yaml so the DAG "
             "uses it on next training.",
    )
    parser.add_argument(
        "--no-mlflow", action="store_true",
        help="Skip MLflow logging (for quick local dev runs).",
    )
    args = parser.parse_args()

    # All-models path delegates to run_all_bakeoffs so the CLI and the
    # weekly DAG share identical orchestration.
    if args.model == "all":
        run_all_bakeoffs(
            auto_promote=args.auto_promote_winner,
            mlflow_log=not args.no_mlflow,
        )
        return 0

    # Single-model path — direct call so the user gets just that result.
    specs = {
        "engagement":  bakeoff_specs.ENGAGEMENT_BAKEOFF,
        "performance": bakeoff_specs.PERFORMANCE_BAKEOFF,
        "impressions": bakeoff_specs.IMPRESSIONS_BAKEOFF,
    }
    spec = specs[args.model]
    log.info("[bakeoff] loading data from warehouse...")
    conn = get_conn()
    try:
        df = load_fact_data(conn)
    finally:
        conn.close()
    train_df, test_df = time_based_split(df, holdout_days=30)
    feat_pipe = FeaturePipeline().fit(train_df)
    result = run_bakeoff(
        spec, train_df, test_df, feat_pipe, mlflow_log=not args.no_mlflow
    )
    print_summary(result)
    if args.auto_promote_winner and result.winner:
        rationale = "; ".join(
            f"[{e['rule']}] {e['rationale']}" for e in result.selection_log
        )
        write_active_algorithm(spec.config_yaml_key, result.winner, rationale)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
