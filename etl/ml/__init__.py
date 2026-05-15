"""
Express FM — ML package
========================

Replaces the monolithic etl/ml_predictions.py with a properly-structured
ML pipeline:

    etl/ml/
      data.py        — load + filter fact rows from warehouse
      features.py    — FeaturePipeline: fit-once sklearn ColumnTransformer
      splits.py      — time_based_split() — train on past, test on future
      metrics.py     — honest holdout MAE / MAPE / F1 / Brier / calibration
      ddl.py         — ML output table definitions (off the hot path)
      writers.py     — DataFrame -> warehouse helpers
      models/        — one file per model (engagement, impressions, …)
      runner.py      — orchestrator (`run()` entry point)

The original etl/ml_predictions.py is kept as a thin shim importing from
this package so the Airflow DAG and run_pipeline.py continue to work
without changes.

Key methodological upgrades vs the monolithic version:

  • Time-based holdout split (was: shuffled 5-fold k-fold on time-series data)
  • Sklearn Pipeline / ColumnTransformer fit on training data only, reused
    at score time (was: LabelEncoder refit per call — silent train/score
    mismatch on new categories)
  • Honest holdout metrics reported separately from training metrics
    (was: in-sample `prediction_error` written to warehouse as if it were
    test error)
"""

MODEL_VERSION_PREFIX = "v"
