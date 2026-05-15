"""
Time-based train/test splitting for time-series data.

Why this exists
---------------
The original ml_predictions.py used `cross_val_score(..., cv=5)` everywhere.
Default KFold shuffles rows — for time-series data that means training on
December posts to predict November ones. The reported CV MAE is therefore
optimistically biased: any examiner who reruns with TimeSeriesSplit will
get a worse number.

Time-based holdout is the correct evaluation protocol for forecasting /
temporal prediction problems:

    train = rows with date < (max_date - holdout_days)
    test  = rows with date in the last `holdout_days`

This mirrors deployment: the model is trained on history and asked to
predict the future. No information leakage.
"""

from __future__ import annotations

import logging

import pandas as pd

log = logging.getLogger(__name__)


def time_based_split(
    df: pd.DataFrame,
    holdout_days: int = 30,
    date_col: str = "published_date",
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Split `df` into (train, test) by date, last `holdout_days` going to test.

    Returns
    -------
    train_df : rows with date strictly before the cutoff
    test_df  : rows with date on or after the cutoff (the most recent
               `holdout_days` window)

    Raises
    ------
    ValueError if either side has fewer than 10 rows — the split would be
    too small to evaluate meaningfully.
    """
    if df.empty:
        raise ValueError("Cannot split an empty DataFrame.")

    dates = pd.to_datetime(df[date_col])
    max_date = dates.max()
    cutoff = max_date - pd.Timedelta(days=holdout_days)

    train_mask = dates < cutoff
    test_mask = dates >= cutoff

    train_df = df.loc[train_mask].copy()
    test_df = df.loc[test_mask].copy()

    if len(train_df) < 10 or len(test_df) < 10:
        raise ValueError(
            f"Holdout split too small: train={len(train_df)} test={len(test_df)} "
            f"(date range {dates.min().date()} → {max_date.date()}, "
            f"cutoff {cutoff.date()}). "
            "Reduce holdout_days or load more data."
        )

    log.info(
        f"[split] train={len(train_df):,} ({dates.min().date()} → {cutoff.date()})  "
        f"test={len(test_df):,} ({cutoff.date()} → {max_date.date()})"
    )
    return train_df, test_df


def time_series_cv_folds(
    df: pd.DataFrame,
    n_splits: int = 5,
    date_col: str = "published_date",
):
    """Yield (train_idx, test_idx) for rolling-origin time-series CV.

    Each fold's training window grows; the test window slides forward.
    Use this instead of sklearn KFold for in-training validation when
    selecting hyperparameters or reporting CV-MAE.
    """
    df_sorted = df.sort_values(date_col).reset_index(drop=False)
    n = len(df_sorted)
    fold_size = n // (n_splits + 1)
    if fold_size < 10:
        log.warning(
            f"[ts-cv] Only {n} rows — folds would be tiny. "
            "Returning a single holdout fold instead."
        )
        yield df_sorted["index"].iloc[:-fold_size].to_numpy(), \
              df_sorted["index"].iloc[-fold_size:].to_numpy()
        return

    for i in range(n_splits):
        train_end = fold_size * (i + 1)
        test_end = train_end + fold_size
        train_idx = df_sorted["index"].iloc[:train_end].to_numpy()
        test_idx = df_sorted["index"].iloc[train_end:test_end].to_numpy()
        yield train_idx, test_idx
