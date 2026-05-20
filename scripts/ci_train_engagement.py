#!/usr/bin/env python3
"""
CI-only — train the engagement model on whatever data is in the warehouse,
emit a compact metrics report consumable by CML.

This is NOT used by Airflow or run_pipeline.py — the daily DAG already
trains all six models with full bake-off and MLflow logging. This script
exists so that on a PR touching `etl/ml/**`, we can run a single fast
training pass and post the holdout metrics back to the PR as a comment.

Pre-requisites
--------------
- Postgres reachable on PG_HOST / PG_PORT (env-driven; defaults to localhost:5432)
- Schemas + tables initialised (scripts/init_db.py)
- Staging + warehouse populated (etl.extract_load → etl.transform)

Outputs
-------
- `metrics.json` next to this script — machine-readable metrics dict
- `report.md`    next to this script — CML-friendly Markdown summary

Both filenames are stable so the GitHub Actions workflow can find them
without parameterisation.
"""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from etl.db import get_conn  # noqa: E402
from etl.ml.data import load_fact_data  # noqa: E402
from etl.ml.features import FeaturePipeline  # noqa: E402
from etl.ml.models import engagement  # noqa: E402
from etl.ml.splits import time_based_split  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("ci_train_engagement")

METRICS_PATH = Path("metrics.json")
REPORT_PATH = Path("report.md")


def main() -> int:
    conn = get_conn()
    try:
        # Real-only matches the daily DAG's regression discipline — synthetic
        # posts have feature/outcome independence by construction, so they
        # inflate MAE for regression models. See data.load_fact_data's
        # docstring for the full reasoning.
        df = load_fact_data(conn, real_only=True)
    finally:
        conn.close()

    if len(df) < 50:
        log.error(
            f"only {len(df)} rows in warehouse — engagement training needs >=50. "
            f"Did extract_load + transform run?"
        )
        return 1

    log.info(f"loaded {len(df):,} rows from warehouse")

    train_df, test_df = time_based_split(df, holdout_days=30)
    log.info(f"split: train={len(train_df):,}  test={len(test_df):,}")

    feat_pipe = FeaturePipeline()
    feat_pipe.fit(train_df)

    sc_model, base_lgbm, train_metrics = engagement.train(
        train_df,
        feat_pipe,
        # Fewer trees in CI than prod (400) — keeps the run under 60s on
        # GitHub's default runners. Holdout MAE moves by ~0.001 vs 400 on
        # the current dataset, so still meaningful for PR review.
        n_estimators=200,
    )
    holdout_metrics = engagement.evaluate(test_df, feat_pipe, sc_model)

    # Merge train + holdout for the JSON dump. Keep them prefixed so CML
    # consumers can grep cleanly.
    metrics = {**train_metrics, **holdout_metrics}
    METRICS_PATH.write_text(json.dumps(metrics, indent=2, default=str))
    log.info(f"wrote {METRICS_PATH}")

    # Markdown report rendered for the CML comment. Keep it short — PR
    # readers shouldn't have to scroll.
    coverage = holdout_metrics.get("holdout_coverage", 0.0)
    nominal = holdout_metrics.get("holdout_coverage_nominal", 0.8)
    coverage_gap = holdout_metrics.get("holdout_coverage_gap_pp", 0.0)
    coverage_emoji = "OK" if abs(coverage_gap) < 5 else "GAP"

    report = f"""## Engagement model report

| Metric | Value |
| --- | ---: |
| Holdout MAE | `{holdout_metrics.get('holdout_mae', 0):.4f}` |
| Holdout MAPE | `{holdout_metrics.get('holdout_mape', 0):.2%}` |
| Holdout R² | `{holdout_metrics.get('holdout_r2', 0):.3f}` |
| Conformal coverage | `{coverage:.1%}` (nominal `{nominal:.0%}`, gap `{coverage_gap:+.1f}pp` {coverage_emoji}) |
| Mean interval width | `{holdout_metrics.get('holdout_interval_width_mean', 0):.4f}` |
| Train rows | `{train_metrics.get('train_n', len(train_df)):,}` |
| Holdout rows | `{holdout_metrics.get('holdout_n', len(test_df)):,}` |

<details>
<summary>Full metrics dict</summary>

```json
{json.dumps(metrics, indent=2, default=str)}
```
</details>

*Trained on the dataset checked into the repo under `data/` (real posts
only — `load_fact_data(real_only=True)`), loaded into a throwaway Postgres
for this run. The daily Airflow DAG retrains on the live warehouse with full
hyperparameters (400 trees vs 200 here) and the production winner from the
weekly bake-off.*
"""
    REPORT_PATH.write_text(report)
    log.info(f"wrote {REPORT_PATH}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
