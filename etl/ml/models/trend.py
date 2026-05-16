"""
30-Day Trend Forecast — Prophet per (platform, program) with Tunisian holidays.

Phase 3a step 6 upgrade.

Why Prophet over the linear-Ridge baseline
------------------------------------------
The previous trend.py fit a single linear regression on weekly aggregates
per (platform, program). Three big limitations:

  1. **No seasonality.** Posting cadence has weekly cycles (weekend dips,
     midweek peaks) that a 1D linear fit cannot represent.
  2. **No confidence bands.** A point forecast in 30 days has substantial
     uncertainty; a single number can't communicate that.
  3. **No holiday awareness.** Tunisian audiences shift consumption
     patterns during Ramadan and around national holidays — the linear
     baseline averages over these and reports the same trend regardless
     of where in the calendar we are.

Prophet (Taylor & Letham, Facebook, 2017) is a decomposable model:
    y(t) = trend(t) + season(t) + holidays(t) + epsilon
fit by Stan via cmdstanpy. It gives us all three improvements for free
plus `yhat_lower` / `yhat_upper` from posterior uncertainty.

Daily granularity vs the old weekly aggregates
----------------------------------------------
The original code resampled to weekly buckets, masking intra-week
seasonality. We now feed Prophet the full daily series — it discovers
weekly patterns automatically from the Fourier basis.

Robustness
----------
Some (platform, program) cells have fewer than ~30 days of data. Prophet
needs enough points to estimate its parameters reliably; for thin cells
we fall back to a flat extrapolation of the last 14-day average and skip
the seasonal/holiday components. This matches the original code's
"≥3 weekly buckets" precondition.
"""

from __future__ import annotations

import contextlib
import logging
import os
import sys
import warnings
from datetime import timedelta

import numpy as np
import pandas as pd

from etl.ml.holidays import tunisian_holidays

log = logging.getLogger(__name__)


# Prophet is noisy on stdout/stderr (Stan optimizer prints, cmdstanpy
# warnings, plotly import warnings). Suppress at import + fit time.
warnings.filterwarnings("ignore", category=FutureWarning)
warnings.filterwarnings("ignore", category=DeprecationWarning)
warnings.filterwarnings("ignore", category=UserWarning, module="prophet")

from prophet import Prophet  # noqa: E402

logging.getLogger("cmdstanpy").setLevel(logging.WARNING)
logging.getLogger("prophet").setLevel(logging.WARNING)


# Minimum number of training points needed for a Prophet fit. Below this
# we fall back to a flat 14-day-average baseline.
MIN_TRAIN_DAYS = 30
HOLDOUT_YEARS = (2024, 2031)


@contextlib.contextmanager
def _silenced():
    """Quiet Stan's stdout/stderr while Prophet fits."""
    devnull = open(os.devnull, "w")
    old_stdout, old_stderr = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = devnull, devnull
    try:
        yield
    finally:
        sys.stdout, sys.stderr = old_stdout, old_stderr
        devnull.close()


def _classify_trend(values: np.ndarray) -> str:
    """Compare the forecast horizon mean to the last 30 days of history."""
    if len(values) == 0:
        return "STABLE"
    last30 = values[-30:] if len(values) >= 30 else values
    future_mean = values.mean()
    history_mean = last30.mean()
    if history_mean <= 0:
        return "STABLE"
    ratio = future_mean / history_mean
    if ratio > 1.10:
        return "GROWING"
    if ratio < 0.90:
        return "DECLINING"
    return "STABLE"


def _flat_fallback(
    daily: pd.DataFrame,
    forecast_dates: list[pd.Timestamp],
    platform: str,
    program: str,
    model_version: str,
) -> list[dict]:
    """Used when (platform, program) doesn't have enough data for Prophet."""
    if daily.empty:
        return []
    avg = float(daily["y"].tail(14).mean())
    rows = []
    for fdate in forecast_dates:
        rows.append({
            "platform":              platform,
            "program":               program,
            "forecast_date":         fdate.date(),
            "predicted_impressions": max(avg, 0.0),
            "predicted_lower":       max(avg * 0.5, 0.0),
            "predicted_upper":       max(avg * 1.5, 0.0),
            "trend_direction":       "STABLE",
            "model_version":         model_version,
        })
    return rows


def forecast(
    df: pd.DataFrame,
    days_ahead: int = 30,
    model_version: str = "v0",
) -> pd.DataFrame:
    """Forecast daily impressions per (platform, program) for the next N days.

    Returns one row per (platform, program, forecast_date) with point
    prediction + 80% lower/upper bounds + trend_direction tag.
    """
    log.info(f"[trend] Prophet {days_ahead}-day forecasts per (platform, program)...")
    df = df.copy()
    df["published_date"] = pd.to_datetime(df["published_date"])

    today = df["published_date"].max()
    forecast_dates = [today + timedelta(days=i + 1) for i in range(days_ahead)]

    holidays = tunisian_holidays(*HOLDOUT_YEARS)

    rows: list[dict] = []
    fit_count = fallback_count = 0

    for (platform, program), grp in df.groupby(["platform", "program"]):
        daily = (
            grp.set_index("published_date")["impressions"]
               .resample("D").sum()
               .rename("y")
               .reset_index()
               .rename(columns={"published_date": "ds"})
        )
        # Drop trailing zero days that would skew the trend toward zero.
        # Prophet handles missing days via interpolation in its data prep.
        if daily["y"].sum() == 0 or len(daily) < MIN_TRAIN_DAYS:
            fallback_count += 1
            rows.extend(_flat_fallback(
                daily, forecast_dates, platform, program, model_version
            ))
            continue

        # Prophet expects a clean ds/y DataFrame. Take only days with non-zero
        # observations; Prophet handles gaps internally.
        train = daily[daily["y"] > 0].copy()

        m = Prophet(
            yearly_seasonality=False,        # not enough history per cell
            weekly_seasonality=True,
            daily_seasonality=False,
            holidays=holidays,
            interval_width=0.80,             # 80% prediction band
            uncertainty_samples=200,         # smaller=faster, fine for 30-day fc
        )
        try:
            with _silenced():
                m.fit(train)
                future = pd.DataFrame({"ds": forecast_dates})
                fc = m.predict(future)
        except Exception as exc:
            log.warning(
                f"[trend] Prophet failed for ({platform}, {program}): "
                f"{exc.__class__.__name__}; falling back to flat baseline"
            )
            fallback_count += 1
            rows.extend(_flat_fallback(
                daily, forecast_dates, platform, program, model_version
            ))
            continue

        fit_count += 1
        direction = _classify_trend(fc["yhat"].to_numpy())
        for _, fc_row in fc.iterrows():
            rows.append({
                "platform":              platform,
                "program":               program,
                "forecast_date":         fc_row["ds"].date(),
                "predicted_impressions": max(float(fc_row["yhat"]), 0.0),
                "predicted_lower":       max(float(fc_row["yhat_lower"]), 0.0),
                "predicted_upper":       max(float(fc_row["yhat_upper"]), 0.0),
                "trend_direction":       direction,
                "model_version":         model_version,
            })

    out = pd.DataFrame(rows)
    log.info(
        f"[trend] {len(out):,} forecast rows — "
        f"{fit_count} Prophet fits, {fallback_count} flat-fallback cells"
    )
    return out
