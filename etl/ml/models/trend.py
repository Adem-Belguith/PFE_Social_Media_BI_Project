"""
30-Day Trend Forecast — per (platform, program) linear baseline.

Faithful refactor of the original linear-Ridge-on-weekly-aggregates approach.
Phase 3a step 6 replaces this with Prophet, which adds:
    - built-in weekly / yearly seasonality
    - confidence bands (Prophet returns yhat_lower / yhat_upper)
    - a Tunisian Ramadan holiday calendar — engagement patterns shift during
      Ramadan and the linear model can't capture that.
"""

from __future__ import annotations

import logging
from datetime import timedelta

import numpy as np
import pandas as pd
from sklearn.linear_model import Ridge
from sklearn.preprocessing import StandardScaler

log = logging.getLogger(__name__)


def forecast(
    df: pd.DataFrame,
    days_ahead: int = 30,
    model_version: str = "v0",
) -> pd.DataFrame:
    """One row per (platform, program, forecast_date) for the next N days.

    Groups with fewer than 3 weekly buckets are skipped — the linear fit
    is unreliable below that.
    """
    log.info(f"[trend] computing {days_ahead}-day forecasts...")
    df = df.copy()
    df["published_date"] = pd.to_datetime(df["published_date"])

    today = df["published_date"].max()
    forecast_dates = [today + timedelta(days=i + 1) for i in range(days_ahead)]
    rows: list[dict] = []

    for (platform, program), grp in df.groupby(["platform", "program"]):
        weekly = (
            grp.set_index("published_date")["impressions"]
               .resample("W").sum()
               .reset_index()
        )
        if len(weekly) < 3:
            continue

        weekly["t"] = np.arange(len(weekly))
        X = weekly["t"].values.reshape(-1, 1)
        y = weekly["impressions"].values.astype(float)

        scaler = StandardScaler()
        X_sc = scaler.fit_transform(X)
        ridge = Ridge(alpha=1.0)
        ridge.fit(X_sc, y)

        slope = float(ridge.coef_[0])
        mean_y = float(y.mean()) if len(y) else 0.0
        if mean_y > 0 and slope > 0.05 * mean_y:
            direction = "GROWING"
        elif mean_y > 0 and slope < -0.05 * mean_y:
            direction = "DECLINING"
        else:
            direction = "STABLE"

        last_t = weekly["t"].max()
        for i, fdate in enumerate(forecast_dates):
            t_new = np.array([[last_t + (i + 1) / 7]])
            t_sc = scaler.transform(t_new)
            # Forecast is weekly aggregate → divide by 7 for daily
            pred = max(float(ridge.predict(t_sc)[0]) / 7, 0.0)
            rows.append({
                "platform": platform,
                "program": program,
                "forecast_date": fdate.date(),
                "predicted_impressions": pred,
                "trend_direction": direction,
                "model_version": model_version,
            })

    out = pd.DataFrame(rows)
    log.info(f"[trend] generated {len(out):,} forecast rows")
    return out
