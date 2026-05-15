# config/settings.py
"""
Express FM — Central Configuration
====================================
All tuneable parameters in one place.
Environment variables override defaults where marked.
"""

import logging
import os
from pathlib import Path

# ─────────────────────────────────────────────────────────────────────────────
# Paths
# ─────────────────────────────────────────────────────────────────────────────
ROOT_DIR    = Path(__file__).parent.parent
DATA_DIR    = Path(os.getenv("DATA_DIR", str(ROOT_DIR / "data")))
REPORTS_DIR = Path(os.getenv("REPORTS_DIR", str(ROOT_DIR / "reports")))

# ─────────────────────────────────────────────────────────────────────────────
# PostgreSQL connection
# ─────────────────────────────────────────────────────────────────────────────
def pg_kwargs() -> dict:
    """Return psycopg2 connection kwargs, reading from env vars."""
    host = os.getenv("PG_HOST", "localhost")
    port = int(os.getenv("PG_PORT", "5432"))
    db = os.getenv("PG_DB", "expressfm")
    user = os.getenv("PG_USER", "postgres")
    pwd = os.getenv("PG_PASSWORD", "password")

    # Debug output
    import logging
    logging.basicConfig()
    logger = logging.getLogger("config.settings")
    logger.debug(f"PG_HOST env var: {host} (from: {os.getenv('PG_HOST', 'NOT SET')})")

    return {
        "host":     host,
        "port":     port,
        "dbname":   db,
        "user":     user,
        "password": pwd,
        "connect_timeout": 10,
    }

# ─────────────────────────────────────────────────────────────────────────────
# Source files
# ─────────────────────────────────────────────────────────────────────────────
PLATFORM_FILES = {
    "Facebook":  "facebook_api_response_enriched.json",
    "Instagram": "instagram_api_response_enriched.json",
    "LinkedIn":  "linkedin_api_response_enriched.json",
    "YouTube":   "youtube_api_response_enriched.json",
}

CSV_FILES = {
    "top_programs_performance": "top_programs_performance.csv",
    "hashtag_performance":      "hashtag_performance.csv",
}

# ─────────────────────────────────────────────────────────────────────────────
# Validation parameters
# ─────────────────────────────────────────────────────────────────────────────
VALID_PLATFORMS = {"Facebook", "Instagram", "LinkedIn", "YouTube"}

DATE_MIN = os.getenv("DATE_MIN", "2020-01-01")
DATE_MAX = os.getenv("DATE_MAX", "2030-12-31")

METRIC_RANGES = {
    "impressions":               (0, 50_000_000),
    "reach":                     (0, 50_000_000),
    "likes":                     (0, 2_000_000),
    "comments":                  (0, 500_000),
    "shares":                    (0, 500_000),
    "saves":                     (0, 500_000),
    "clicks":                    (0, 2_000_000),
    "video_views":               (0, 50_000_000),
    "watch_time_seconds":        (0, 500_000_000),
    "avg_view_duration_seconds": (0, 7200),
    "engagement_total":          (0, 5_000_000),
    "engagement_rate":           (0.0, 1.0),
    "ctr":                       (0.0, 1.0),
}

ZERO_FLAG_METRICS     = ["shares", "saves", "clicks", "comments", "video_views"]
OUTLIER_IQR_MULTIPLIER = float(os.getenv("OUTLIER_IQR_MULTIPLIER", "3.0"))
OUTLIER_METRICS       = ["watch_time_seconds", "impressions", "engagement_total"]
OUTLIER_ACTION        = os.getenv("OUTLIER_ACTION", "cap")   # "cap" | "flag"
DEDUP_STRATEGY        = "keep_highest_impressions"

# ─────────────────────────────────────────────────────────────────────────────
# Fallback city — used when top_city is missing/empty
# This is the KEY FIX for the Power BI (Blank) issue:
# Instead of silently dropping rows that have no city, we assign a
# known sentinel so the warehouse JOIN always succeeds.
# ─────────────────────────────────────────────────────────────────────────────
FALLBACK_CITY    = os.getenv("FALLBACK_CITY",    "Unknown")
FALLBACK_COUNTRY = os.getenv("FALLBACK_COUNTRY", "Tunisia")

# ─────────────────────────────────────────────────────────────────────────────
# Logging
# ─────────────────────────────────────────────────────────────────────────────
LOG_LEVEL  = getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO)
LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s — %(message)s"
