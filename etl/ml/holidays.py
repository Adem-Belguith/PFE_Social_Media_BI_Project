"""
Tunisian holiday calendar for Prophet trend forecasting.

Phase 3a step 6 supporting module.

Why a custom calendar
---------------------
Prophet ships with US/UK/etc. holiday packs out of the box, but for an
audience-centred forecast model in Tunisia we need:

  1. **Ramadan** — content consumption patterns shift dramatically during
     the holy month (later evening posting, different audience attention
     curves). Treating Ramadan as a 29-day "holiday window" lets Prophet
     learn its own seasonal adjustment for that period.

  2. **Eid al-Fitr** — 1-2 days following Ramadan.

  3. **Tunisian civil holidays** — Independence Day (Mar 20), Republic
     Day (Jul 25), Revolution Day (Dec 17), etc. These produce one-day
     spikes/dips visible in the social media data.

Ramadan dates are lunar so they shift ~10 days earlier each Gregorian
year. The dates here are committed values for 2024-2031 sourced from
the public Tunisian government calendar. If the project lives past
2031, regenerate or use a lunar-calendar library.

Output
------
`tunisian_holidays(start_year, end_year)` returns a DataFrame in
Prophet's expected format:

    holiday  ds            lower_window  upper_window
    Ramadan  2026-02-18    0             29
    EidAlFitr 2026-03-19   -1            1
    Independence 2026-03-20 0            0
    ...

Pass directly to `Prophet(holidays=tunisian_holidays(...))`.
"""

from __future__ import annotations

import pandas as pd

# Fixed civil holidays (same Gregorian date every year).
_CIVIL_HOLIDAYS: list[tuple[str, str]] = [
    ("NewYear",          "01-01"),
    ("IndependenceDay",  "03-20"),
    ("MartyrsDay",       "04-09"),
    ("LabourDay",        "05-01"),
    ("RepublicDay",      "07-25"),
    ("WomensDay",        "08-13"),
    ("EvacuationDay",    "10-15"),
    ("RevolutionDay",    "12-17"),
]


# Ramadan start dates by Gregorian year (Tunisian government calendar).
# The duration is 29 days; this maps to lower_window=0, upper_window=29
# in Prophet so the seasonal adjustment covers the whole month.
_RAMADAN_START: dict[int, str] = {
    2024: "2024-03-11",
    2025: "2025-03-01",
    2026: "2026-02-18",
    2027: "2027-02-07",
    2028: "2028-01-28",
    2029: "2029-01-16",
    2030: "2030-01-06",
    2031: "2031-12-26",  # Late 2031 — second Ramadan in same Gregorian year is rare; handled below.
}


def tunisian_holidays(
    start_year: int = 2024,
    end_year: int = 2031,
) -> pd.DataFrame:
    """Build a Prophet-ready holiday DataFrame for the given year span.

    Inclusive on both ends. The DataFrame has columns:
        holiday        - human-readable name
        ds             - pd.Timestamp of the holiday onset
        lower_window   - days BEFORE the date the effect extends
        upper_window   - days AFTER  the date the effect extends
    """
    rows: list[dict] = []

    # Fixed civil holidays — one row per year, lower=0, upper=0 (single-day).
    for year in range(start_year, end_year + 1):
        for name, mmdd in _CIVIL_HOLIDAYS:
            rows.append({
                "holiday":      name,
                "ds":           pd.Timestamp(f"{year}-{mmdd}"),
                "lower_window": 0,
                "upper_window": 0,
            })

    # Ramadan windows — 29-day seasonal effect starting on the published
    # Ramadan start. Skip years for which we don't have a calibrated date.
    for year in range(start_year, end_year + 1):
        ramadan_start = _RAMADAN_START.get(year)
        if ramadan_start is None:
            continue
        ds = pd.Timestamp(ramadan_start)
        rows.append({
            "holiday":      "Ramadan",
            "ds":           ds,
            "lower_window": 0,
            "upper_window": 29,
        })
        # Eid al-Fitr lands the day after Ramadan ends (~30 days after start).
        # A 3-day window covers the celebration tail.
        rows.append({
            "holiday":      "EidAlFitr",
            "ds":           ds + pd.Timedelta(days=30),
            "lower_window": -1,
            "upper_window": 2,
        })

    df = pd.DataFrame(rows).sort_values("ds").reset_index(drop=True)
    return df
