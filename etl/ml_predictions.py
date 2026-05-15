"""
Express FM — ML Predictions (back-compatibility shim)
=====================================================

The substantive ML code lives in :mod:`etl.ml`. This module is a thin
re-export so existing callers — `run_pipeline.py` and the Airflow DAG —
keep working without modification.

If you are looking for the model implementations, see:

    etl/ml/runner.py       — `run()` / `main()` orchestrator
    etl/ml/features.py     — fit-once feature pipeline
    etl/ml/splits.py       — time-based train/holdout split
    etl/ml/models/         — one file per model
"""

from __future__ import annotations

from etl.ml.runner import main, run

__all__ = ["main", "run"]


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Express FM — ML Predictions")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Train + evaluate but do not write to the warehouse.",
    )
    args = parser.parse_args()
    run(dry_run=args.dry_run)
