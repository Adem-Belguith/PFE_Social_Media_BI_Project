#!/usr/bin/env python3
"""
Express FM — Run Pipeline Standalone
======================================
Execute the ETL pipeline outside of Airflow.
Useful for testing, one-off runs, or manual execution.

Usage:
    python run_pipeline.py               # ETL only
    python run_pipeline.py --with-ml    # ETL + ML Predictions
"""

import argparse
import logging
import sys
from pathlib import Path

# Setup paths
PROJECT_ROOT = Path(__file__).parent
sys.path.insert(0, str(PROJECT_ROOT))

from config.settings import DATA_DIR, LOG_FORMAT, LOG_LEVEL
from etl.extract_load import run as el_run
from etl.ml_predictions import run as ml_run
from etl.transform import run as t_run

logging.basicConfig(level=LOG_LEVEL, format=LOG_FORMAT)
log = logging.getLogger(__name__)


def main(with_ml: bool = False):
    """Run the complete ETL pipeline and optionally ML predictions."""
    try:
        log.info("=" * 70)
        log.info("EXPRESS FM — ETL PIPELINE START")
        log.info("=" * 70)

        # Stage 1: Extract & Load
        log.info("\n[STAGE 1/3] Extract & Load (Staging)")
        log.info("-" * 70)
        report = el_run(Path(DATA_DIR))
        log.info(
            f"✓ Extract & Load complete — "
            f"input={report.total_input} output={report.total_output} dropped={report.dropped}"
        )

        # Stage 2: Transform
        log.info("\n[STAGE 2/3] Transform (Warehouse)")
        log.info("-" * 70)
        t_run()
        log.info("✓ Transform complete")

        # Stage 3: ML Predictions (optional)
        if with_ml:
            log.info("\n[STAGE 3/3] ML Predictions")
            log.info("-" * 70)
            ml_run(dry_run=False)
            log.info("✓ ML Predictions complete")

        log.info("\n" + "=" * 70)
        log.info("✓ PIPELINE COMPLETED SUCCESSFULLY")
        log.info("=" * 70)
        return 0

    except Exception as e:
        log.error(f"\n✗ PIPELINE FAILED: {e}", exc_info=True)
        log.info("=" * 70)
        return 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Express FM ETL Pipeline"
    )
    parser.add_argument(
        "--with-ml", action="store_true",
        help="Include ML Predictions stage (requires ≥50 fact rows)"
    )
    args = parser.parse_args()

    exit_code = main(with_ml=args.with_ml)
    sys.exit(exit_code)
