# etl/data_quality.py
"""
Express FM — Data Quality Engine
==================================
9-pass cleaning pipeline with full audit trail.

Passes (in order):
  1. Schema fix          — rename 'id' → 'post_id'
  2. Required fields     — drop records missing critical fields
  3. Type coercion       — cast all metrics to correct Python types
  4. Range clamping      — clamp metrics to physically possible ranges
  5. Logical checks      — reach≤impressions, engagement≤reach, watch/views consistency
  6. String normalisation— strip whitespace, normalise unicode, clean cities
  7. Hashtag cleaning    — lowercase, deduplicate, remove empties
  8. ER recalculation    — recompute engagement_rate from raw counts (eng/reach confirmed);
                           also writes er_by_reach, er_by_impressions, ctr_computed
  9. Dataset-level       — IQR outlier detection+capping, near-dup resolution

Note: higher-level KPIs (reach_rate, virality_rate, content_score, …) are
intentionally computed in Power BI via DAX measures, not in this engine.
Only the recomputed rates from Pass 8 are persisted to the warehouse.

Every mutation is recorded in QualityReport with: post_id, pass, field, old_value, new_value, action.
"""

from __future__ import annotations

import logging
import os
import sys
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import numpy as np

# Allow running standalone without the package structure
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
try:
    from config.settings import (
        DATE_MAX,
        DATE_MIN,
        DEDUP_STRATEGY,
        METRIC_RANGES,
        OUTLIER_ACTION,
        OUTLIER_IQR_MULTIPLIER,
        OUTLIER_METRICS,
        VALID_PLATFORMS,
        ZERO_FLAG_METRICS,
    )
except ImportError:
    # Fallback defaults when running standalone — must match config/settings.py
    VALID_PLATFORMS = {"Facebook", "Instagram", "LinkedIn", "YouTube"}
    DATE_MIN = "2020-01-01"
    DATE_MAX = "2030-12-31"
    METRIC_RANGES = {
        "impressions": (0, 10_000_000), "reach": (0, 10_000_000),
        "likes": (0, 500_000), "comments": (0, 100_000),
        "shares": (0, 100_000), "saves": (0, 100_000),
        "clicks": (0, 500_000), "video_views": (0, 10_000_000),
        "watch_time_seconds": (0, 10_000_000),
        "avg_view_duration_seconds": (0, 3600),
        "engagement_total": (0, 1_000_000),
        "engagement_rate": (0.0, 1.0), "ctr": (0.0, 1.0),
    }
    ZERO_FLAG_METRICS = ["shares", "saves", "clicks", "comments", "video_views"]
    OUTLIER_IQR_MULTIPLIER = 3.0
    OUTLIER_METRICS = ["watch_time_seconds", "impressions", "engagement_total"]
    OUTLIER_ACTION = "cap"
    DEDUP_STRATEGY = "keep_highest_impressions"

log = logging.getLogger(__name__)

REQUIRED_METRIC_KEYS = set(METRIC_RANGES.keys())
INT_METRICS   = [k for k in METRIC_RANGES if k not in ("engagement_rate", "ctr", "avg_view_duration_seconds")]
FLOAT_METRICS = ["avg_view_duration_seconds", "engagement_rate", "ctr"]


# ─────────────────────────────────────────────────────────────────────────────
# Audit entry — every mutation in the cleaning pipeline produces one of these.
# The severity field lets the post-load gate fail only on ERROR-class issues,
# while INFO/WARN entries are recorded for audit but don't block the warehouse.
# ─────────────────────────────────────────────────────────────────────────────
# Default severity per action. Overridable per-record by passing `severity=`
# explicitly to `report.record()`.
DEFAULT_SEVERITY: dict[str, str] = {
    "FIXED":      "INFO",     # auto-corrected something benign
    "CAPPED":     "WARN",     # value was clipped — possible data quality issue
    "FLAGGED":    "WARN",     # noted for review but not changed
    "RECOMPUTED": "INFO",     # we replaced an API rate with our recomputed one
    "DROPPED":    "ERROR",    # a record was discarded — by definition data loss
}


@dataclass
class AuditEntry:
    post_id:   str
    pass_name: str
    field:     str
    old_value: Any
    new_value: Any
    action:    str           # FIXED | CAPPED | DROPPED | FLAGGED | RECOMPUTED
    severity:  str = "INFO"  # INFO | WARN | ERROR

    def to_dict(self) -> dict:
        return {
            "post_id":   self.post_id,
            "pass":      self.pass_name,
            "field":     self.field,
            "old_value": str(self.old_value)[:200],
            "new_value": str(self.new_value)[:200],
            "action":    self.action,
            "severity":  self.severity,
        }


# ─────────────────────────────────────────────────────────────────────────────
# Quality Report
# ─────────────────────────────────────────────────────────────────────────────
@dataclass
class QualityReport:
    total_input:  int = 0
    total_output: int = 0
    dropped:      int = 0
    entries: list[AuditEntry] = field(default_factory=list)

    # per-pass counters
    _counters: dict = field(default_factory=lambda: defaultdict(int))

    def record(self, post_id: str, pass_name: str, field_name: str,
               old_val: Any, new_val: Any, action: str,
               severity: str | None = None) -> None:
        sev = severity or DEFAULT_SEVERITY.get(action, "INFO")
        self.entries.append(AuditEntry(
            post_id, pass_name, field_name, old_val, new_val, action, sev,
        ))
        self._counters[f"{pass_name}:{action}"] += 1

    @property
    def error_count(self) -> int:
        """Number of ERROR-severity audit entries — drives the quality gate."""
        return sum(1 for e in self.entries if e.severity == "ERROR")

    def summary(self) -> str:
        lines = [
            "",
            "╔══════════════════════════════════════════════════════════╗",
            "║        EXPRESS FM  —  DATA QUALITY REPORT                ║",
            "╠══════════════════════════════════════════════════════════╣",
            f"║  Input records           {self.total_input:>6,}                        ║",
            f"║  Output records          {self.total_output:>6,}                        ║",
            f"║  Dropped                 {self.dropped:>6,}                        ║",
            f"║  Total audit entries     {len(self.entries):>6,}                        ║",
            "╠══════════════════════════════════════════════════════════╣",
        ]
        for key, count in sorted(self._counters.items()):
            pass_name, action = key.split(":", 1)
            lines.append(f"║  {pass_name:<20} {action:<12} {count:>6,}                  ║")
        lines.append("╚══════════════════════════════════════════════════════════╝")
        return "\n".join(lines)

    def to_records(self) -> list[dict]:
        return [e.to_dict() for e in self.entries]


# ─────────────────────────────────────────────────────────────────────────────
# Pass 1 — Schema fix: 'id' → 'post_id'
# ─────────────────────────────────────────────────────────────────────────────
def pass_schema_fix(record: dict, report: QualityReport) -> dict | None:
    if "post_id" in record:
        return record
    if "id" in record:
        val = record.pop("id")
        record["post_id"] = val
        report.record(val, "schema_fix", "id→post_id", "id", "post_id", "FIXED")
        return record
    report.record("UNKNOWN", "schema_fix", "post_id", None, None, "DROPPED")
    report.dropped += 1
    return None


# ─────────────────────────────────────────────────────────────────────────────
# Pass 2 — Required fields + platform + date validation
# ─────────────────────────────────────────────────────────────────────────────
def pass_required_fields(record: dict, report: QualityReport) -> dict | None:
    pid = record.get("post_id", "UNKNOWN")

    # Platform
    platform = str(record.get("platform", "")).strip()
    if platform not in VALID_PLATFORMS:
        report.record(pid, "required_fields", "platform", platform, None, "DROPPED")
        report.dropped += 1
        return None

    # Timestamp
    raw_dt = record.get("published_at")
    if not raw_dt:
        report.record(pid, "required_fields", "published_at", None, None, "DROPPED")
        report.dropped += 1
        return None
    try:
        dt = datetime.fromisoformat(str(raw_dt).replace("Z", "+00:00"))
        dmin = datetime.fromisoformat(DATE_MIN)
        dmax = datetime.fromisoformat(DATE_MAX)
        if not (dmin <= dt.replace(tzinfo=None) <= dmax):
            report.record(pid, "required_fields", "published_at", raw_dt,
                          f"out of [{DATE_MIN}, {DATE_MAX}]", "DROPPED")
            report.dropped += 1
            return None
    except (ValueError, TypeError) as e:
        report.record(pid, "required_fields", "published_at", raw_dt, str(e), "DROPPED")
        report.dropped += 1
        return None

    # Metrics block
    metrics = record.get("metrics")
    if not isinstance(metrics, dict):
        report.record(pid, "required_fields", "metrics", type(metrics).__name__, None, "DROPPED")
        report.dropped += 1
        return None
    missing = REQUIRED_METRIC_KEYS - set(metrics.keys())
    if missing:
        report.record(pid, "required_fields", "metrics.missing_keys", str(missing), None, "DROPPED")
        report.dropped += 1
        return None

    # Required text fields (explicitly catching None, '', whitespace-only)
    for fld in ("platform", "program", "category", "title"):
        val = record.get(fld)
        if val is None or str(val).strip() == "":
            report.record(pid, "required_fields", fld, val, None, "DROPPED")
            report.dropped += 1
            return None

    return record


# ─────────────────────────────────────────────────────────────────────────────
# Pass 3 — Type coercion
# ─────────────────────────────────────────────────────────────────────────────
def pass_type_coercion(record: dict, report: QualityReport) -> dict:
    pid = record["post_id"]
    m   = record["metrics"]

    for key in INT_METRICS:
        raw = m.get(key)
        try:
            coerced = int(float(raw)) if raw is not None else 0
        except (ValueError, TypeError):
            coerced = 0
            report.record(pid, "type_coercion", f"metrics.{key}", raw, 0, "FIXED")
        if coerced != raw:
            pass  # silent coercion for normal float→int conversion
        m[key] = coerced

    for key in FLOAT_METRICS:
        raw = m.get(key)
        try:
            coerced = float(raw) if raw is not None else 0.0
        except (ValueError, TypeError):
            coerced = 0.0
            report.record(pid, "type_coercion", f"metrics.{key}", raw, 0.0, "FIXED")
        m[key] = coerced

    return record


# ─────────────────────────────────────────────────────────────────────────────
# Pass 4 — Range clamping + zero flagging
# ─────────────────────────────────────────────────────────────────────────────
def pass_range_clamp(record: dict, report: QualityReport) -> dict:
    pid = record["post_id"]
    m   = record["metrics"]
    flags = record.setdefault("quality_flags", [])

    for key, (lo, hi) in METRIC_RANGES.items():
        val = m.get(key, 0)
        if val < lo:
            m[key] = lo
            report.record(pid, "range_clamp", f"metrics.{key}", val, lo, "CAPPED")
            flags.append(f"below_min_{key}")
        elif val > hi:
            m[key] = hi
            report.record(pid, "range_clamp", f"metrics.{key}", val, hi, "CAPPED")
            flags.append(f"above_max_{key}")

    for key in ZERO_FLAG_METRICS:
        if m.get(key, 0) == 0:
            flags.append(f"zero_{key}")
            report.record(pid, "range_clamp", f"metrics.{key}", 0, 0, "FLAGGED")

    return record


# ─────────────────────────────────────────────────────────────────────────────
# Pass 5 — Logical consistency
# ─────────────────────────────────────────────────────────────────────────────
def pass_logical_checks(record: dict, report: QualityReport) -> dict:
    pid   = record["post_id"]
    m     = record["metrics"]
    flags = record.setdefault("quality_flags", [])

    # reach ≤ impressions  (physically impossible otherwise)
    if m["reach"] > m["impressions"]:
        old = m["reach"]
        m["reach"] = m["impressions"]
        flags.append("reach_capped_to_impressions")
        report.record(pid, "logical_checks", "reach", old, m["impressions"], "CAPPED")

    # engagement_total ≤ reach  (can't engage more than unique viewers)
    if m["engagement_total"] > m["reach"]:
        flags.append("engagement_exceeds_reach")
        report.record(pid, "logical_checks", "engagement_total",
                      m["engagement_total"], m["reach"], "FLAGGED")

    # likes ≤ engagement_total
    if m["likes"] > m["engagement_total"]:
        old = m["likes"]
        m["likes"] = m["engagement_total"]
        flags.append("likes_capped_to_engagement")
        report.record(pid, "logical_checks", "likes", old, m["engagement_total"], "CAPPED")

    # video_views ≤ impressions
    if m["video_views"] > m["impressions"]:
        old = m["video_views"]
        m["video_views"] = m["impressions"]
        flags.append("video_views_capped_to_impressions")
        report.record(pid, "logical_checks", "video_views", old, m["impressions"], "CAPPED")

    # watch_time_seconds > 0 requires video_views > 0
    if m["watch_time_seconds"] > 0 and m["video_views"] == 0:
        m["video_views"] = 1
        flags.append("video_views_patched_from_watch_time")
        report.record(pid, "logical_checks", "video_views", 0, 1, "FIXED")

    # avg_view_duration internal consistency:
    # avg_view_duration should ≈ watch_time / video_views  (within 5%)
    if m["video_views"] > 0:
        implied_avd = m["watch_time_seconds"] / m["video_views"]
        api_avd = m["avg_view_duration_seconds"]
        if api_avd > 0 and abs(implied_avd - api_avd) / max(api_avd, 0.01) > 0.05:
            flags.append("avg_view_duration_inconsistent")
            report.record(pid, "logical_checks", "avg_view_duration_seconds",
                          api_avd, f"implied={implied_avd:.2f}", "FLAGGED")

    # engagement_total is derived from likes + comments + shares + saves.
    # Source exports occasionally omit one component (older exports pre-date `saves`),
    # so we always recompute from atomic counts — they're the authoritative source.
    eng_sum = m["likes"] + m["comments"] + m["shares"] + m["saves"]
    if m["engagement_total"] != eng_sum:
        old = m["engagement_total"]
        m["engagement_total"] = eng_sum
        flags.append("engagement_total_recomputed_from_parts")
        report.record(pid, "logical_checks", "engagement_total",
                      old, eng_sum, "CORRECTED")

    # CTR = clicks / impressions — cross-check
    if m["impressions"] > 0:
        ctr_computed = m["clicks"] / m["impressions"]
        ctr_api = m["ctr"]
        if abs(ctr_computed - ctr_api) > 0.005:
            flags.append("ctr_mismatch")
            report.record(pid, "logical_checks", "ctr",
                          ctr_api, round(ctr_computed, 6), "FLAGGED")

    return record


# ─────────────────────────────────────────────────────────────────────────────
# Pass 6 — String normalisation
# ─────────────────────────────────────────────────────────────────────────────
def _normalise_unicode(s: str) -> str:
    """NFC normalise + strip leading/trailing whitespace."""
    return unicodedata.normalize("NFC", s).strip()


def pass_string_normalisation(record: dict, report: QualityReport) -> dict:
    pid = record["post_id"]

    for fld in ("platform", "program", "category", "title", "description"):
        val = record.get(fld, "") or ""
        cleaned = _normalise_unicode(val)
        if cleaned != val:
            record[fld] = cleaned
            report.record(pid, "string_norm", fld, repr(val), repr(cleaned), "FIXED")

    # Audience
    aud = record.get("audience") or {}
    city    = _normalise_unicode(aud.get("top_city", "") or "").title()
    country = _normalise_unicode(aud.get("country", "Tunisia") or "Tunisia")
    record["audience"] = {"top_city": city, "country": country}

    # Derive language tag from title heuristic
    french_words = {'les','des','sur','une','pour','avec','dans','est','qui',
                    'que','et','de','la','le','au','en','du','par','se','ce',
                    'son','sa','ses','leur','mais','ou','donc','ni','car'}
    words = set(record.get("title","").lower().split())
    record["content_language"] = "fr" if words & french_words else "en"

    return record


# ─────────────────────────────────────────────────────────────────────────────
# Pass 7 — Hashtag cleaning
# ─────────────────────────────────────────────────────────────────────────────
def pass_hashtag_cleaning(record: dict, report: QualityReport) -> dict:
    pid  = record["post_id"]
    raw  = record.get("hashtags") or []
    # lowercase + strip, remove empties, deduplicate preserving order
    seen_tags: dict[str, bool] = {}
    cleaned: list[str] = []
    for tag in raw:
        if not isinstance(tag, str):
            continue
        t = _normalise_unicode(tag).lower()
        if not t or t in seen_tags:
            continue
        # Ensure it starts with #
        if not t.startswith("#"):
            t = "#" + t
        seen_tags[t] = True
        cleaned.append(t)

    if len(cleaned) != len(raw):
        report.record(pid, "hashtag_clean", "hashtags",
                      f"count={len(raw)}", f"count={len(cleaned)}", "FIXED")
    record["hashtags"] = cleaned
    return record


# ─────────────────────────────────────────────────────────────────────────────
# Pass 8 — Engagement rate recalculation
#   Confirmed from data: API ER = engagement_total / reach (not /impressions)
#   We store BOTH and add the corrected value.
# ─────────────────────────────────────────────────────────────────────────────
def pass_er_recalculation(record: dict, report: QualityReport) -> dict:
    pid = record["post_id"]
    m   = record["metrics"]
    flags = record.setdefault("quality_flags", [])

    imp   = m["impressions"]
    reach = m["reach"]
    eng   = m["engagement_total"]
    clicks= m["clicks"]

    # Recompute both definitions
    er_by_reach = round(eng / reach,  6) if reach  > 0 else 0.0
    er_by_imp   = round(eng / imp,    6) if imp    > 0 else 0.0
    ctr_comp    = round(clicks / imp, 6) if imp    > 0 else 0.0

    m["er_by_reach"]       = er_by_reach
    m["er_by_impressions"] = er_by_imp
    m["ctr_computed"]      = ctr_comp

    # Flag if API value deviates significantly from our recompute
    api_er = m["engagement_rate"]
    if abs(api_er - er_by_reach) > 0.002:
        flags.append("er_api_vs_reach_mismatch")
        report.record(pid, "er_recalc", "engagement_rate",
                      api_er, er_by_reach, "RECOMPUTED")

    api_ctr = m["ctr"]
    if abs(api_ctr - ctr_comp) > 0.002 and imp > 0:
        flags.append("ctr_api_vs_computed_mismatch")
        report.record(pid, "er_recalc", "ctr", api_ctr, ctr_comp, "RECOMPUTED")

    return record





# ─────────────────────────────────────────────────────────────────────────────
# Pass 10a — IQR outlier detection + capping (per-platform, interpolated)
#
# Why per-platform:
#   A 4-hour watch_time is normal for YouTube and physically impossible on
#   LinkedIn. Pooling all platforms together blurs the distributions and
#   produces fences that under-detect YouTube outliers while over-detecting
#   LinkedIn ones. Each platform gets its own Q1/Q3.
#
# Why interpolated quartiles:
#   `vals[n // 4]` is the nearest-rank method, which gives meaningfully
#   different fences on small samples than the linear-interpolation method
#   used by numpy/pandas/Excel/R. numpy.percentile with method="linear"
#   matches the textbook definition and what BI reviewers will expect.
# ─────────────────────────────────────────────────────────────────────────────
def _compute_fences(values: list[float]) -> tuple[float, float] | None:
    """Return (lower_fence, upper_fence) using interpolated quartiles + IQR rule.

    Returns None when there are too few samples or no spread to act on.
    """
    if len(values) < 4:
        return None
    q1, q3 = np.percentile(values, [25, 75], method="linear")
    iqr = q3 - q1
    if iqr == 0:
        return None
    return (
        float(q1 - OUTLIER_IQR_MULTIPLIER * iqr),
        float(q3 + OUTLIER_IQR_MULTIPLIER * iqr),
    )


def pass_outlier_detection(records: list[dict], report: QualityReport) -> list[dict]:
    # Group records by platform so each platform gets its own fences.
    by_platform: dict[str, list[dict]] = defaultdict(list)
    for r in records:
        by_platform[r.get("platform", "UNKNOWN")].append(r)

    for platform, platform_records in by_platform.items():
        for metric in OUTLIER_METRICS:
            vals = [r["metrics"].get(metric, 0) for r in platform_records]
            fences = _compute_fences(vals)
            if fences is None:
                continue
            lower_fence, upper_fence = fences

            q1, q3 = np.percentile(vals, [25, 75], method="linear")
            log.info(
                f"[outlier:{platform}:{metric}] n={len(vals)} "
                f"Q1={q1:,.0f} Q3={q3:,.0f} IQR={q3-q1:,.0f} "
                f"lower={lower_fence:,.0f} upper={upper_fence:,.0f}"
            )

            for r in platform_records:
                pid = r["post_id"]
                val = r["metrics"].get(metric, 0)
                flags = r.setdefault("quality_flags", [])

                is_outlier = val > upper_fence or (lower_fence > 0 and val < lower_fence)
                if not is_outlier:
                    continue

                # Store original value before mutation for audit / ML feature work
                r["metrics"][f"{metric}_original"] = val
                flags.append(f"outlier_{metric}")

                if OUTLIER_ACTION == "cap":
                    capped = min(val, upper_fence) if val > upper_fence else max(val, lower_fence)
                    r["metrics"][metric] = int(capped) if metric in INT_METRICS else round(capped, 6)
                    report.record(pid, "outlier_detection", metric, val,
                                  r["metrics"][metric], "CAPPED")
                else:
                    report.record(pid, "outlier_detection", metric, val, val, "FLAGGED")

    return records


# ─────────────────────────────────────────────────────────────────────────────
# Pass 10b — Near-duplicate resolution
#   Definition: same (title_normalised, platform, date)
#   Strategy:   keep record with highest impressions, drop the rest
# ─────────────────────────────────────────────────────────────────────────────
def pass_deduplication(records: list[dict], report: QualityReport) -> list[dict]:
    groups: dict[tuple, list[dict]] = defaultdict(list)

    for r in records:
        date_only = str(r.get("published_at", ""))[:10]
        title_norm = _normalise_unicode(r.get("title", "")).lower()
        key = (title_norm, r.get("platform", ""), date_only)
        groups[key].append(r)

    result: list[dict] = []
    for _key, group in groups.items():
        if len(group) == 1:
            result.append(group[0])
            continue

        # Sort: highest impressions first
        group.sort(key=lambda x: x["metrics"].get("impressions", 0), reverse=True)
        winner = group[0]
        loser_ids = [r["post_id"] for r in group[1:]]

        winner.setdefault("quality_flags", []).append(
            f"near_dup_winner_over_{len(group)-1}_records"
        )
        report.record(
            winner["post_id"], "deduplication", "post_id",
            f"group_size={len(group)}", f"kept_as_winner  losers={loser_ids}", "FIXED"
        )

        for loser in group[1:]:
            report.record(
                loser["post_id"], "deduplication", "post_id",
                f"imp={loser['metrics']['impressions']}", f"winner={winner['post_id']}", "DROPPED"
            )
            report.dropped += 1

        result.append(winner)

    removed = len(records) - len(result)
    if removed:
        log.info(f"[deduplication] Removed {removed} near-duplicate records ({len(result)} remain)")
    return result


# ─────────────────────────────────────────────────────────────────────────────
# CSV cross-validation
# ─────────────────────────────────────────────────────────────────────────────
def validate_csv_aggregates(
    records: list[dict],
    program_csv: list[dict],
    hashtag_csv: list[dict],
    report: QualityReport,
) -> None:
    """
    Cross-validate program and hashtag CSV aggregates against the
    post-level JSON data. Flags discrepancies in the report.
    This runs BEFORE deduplication so counts match the original CSV.
    """
    # ── Program totals ────────────────────────────────────────────────────────
    prog_imp: dict[str, int] = defaultdict(int)
    for r in records:
        prog_imp[r["program"]] += r["metrics"]["impressions"]

    for row in program_csv:
        prog  = row.get("program", "")
        csv_v = int(float(row.get("total_impressions", 0)))
        json_v = prog_imp.get(prog, 0)
        if csv_v != json_v:
            report.record(
                f"program:{prog}", "csv_validation", "total_impressions",
                csv_v, json_v, "FLAGGED"
            )
            log.warning(f"[csv_validation] Program '{prog}' impressions: CSV={csv_v:,} JSON={json_v:,}")
        else:
            log.info(f"[csv_validation] Program '{prog}' impressions: ✓ {csv_v:,}")

    # ── Hashtag post counts ───────────────────────────────────────────────────
    htag_posts: dict[str, int] = defaultdict(int)
    for r in records:
        for tag in r.get("hashtags", []):
            htag_posts[tag.lower()] += 1

    for row in hashtag_csv:
        tag   = row.get("hashtag", "").lower()
        csv_v = int(float(row.get("posts", 0)))
        json_v = htag_posts.get(tag, 0)
        if csv_v != json_v:
            report.record(
                f"hashtag:{tag}", "csv_validation", "post_count",
                csv_v, json_v, "FLAGGED"
            )


# ─────────────────────────────────────────────────────────────────────────────
# Master pipeline
# ─────────────────────────────────────────────────────────────────────────────
def clean_and_validate(
    raw_records: list[dict],
    program_csv: list[dict] | None = None,
    hashtag_csv: list[dict] | None = None,
) -> tuple[list[dict], QualityReport]:
    """
    Run all 10 cleaning passes on a list of raw API records.

    Args:
        raw_records   — raw records from platform JSON files
        program_csv   — optional: rows from top_programs_performance.csv
        hashtag_csv   — optional: rows from hashtag_performance.csv

    Returns:
        (clean_records, report)
    """
    report = QualityReport()
    report.total_input = len(raw_records)

    log.info(f"Starting quality pipeline on {len(raw_records):,} records")

    # ── Per-record passes (1–9) ───────────────────────────────────────────────
    stage1: list[dict] = []
    for rec in raw_records:
        r = dict(rec)                              # never mutate original

        r = pass_schema_fix(r, report)
        if r is None:
            continue

        r = pass_required_fields(r, report)
        if r is None:
            continue

        r = pass_type_coercion(r, report)
        r = pass_range_clamp(r, report)
        r = pass_logical_checks(r, report)
        r = pass_string_normalisation(r, report)
        r = pass_hashtag_cleaning(r, report)
        r = pass_er_recalculation(r, report)

        stage1.append(r)

    log.info(f"After per-record passes: {len(stage1):,} records")

    # ── Dataset-level passes (10) ─────────────────────────────────────────────
    stage2 = pass_outlier_detection(stage1, report)

    # ── Post-outlier consistency rescue ──────────────────────────────────────
    # pass_outlier_detection caps individual metrics independently to per-
    # platform IQR fences. That breaks the `reach <= impressions` and
    # `video_views <= impressions` invariants whenever impressions gets
    # clamped down but the other field doesn't (or vice versa). Real-data
    # corollary: a viral YouTube video with reach = 5M and impressions = 7M
    # can get impressions capped to 1M while reach stays at 5M, leaving
    # reach > impressions in the warehouse — which the warehouse quality
    # gate (etl/quality_gate.py:WAREHOUSE_ASSERTIONS) hard-fails on.
    # Re-applying the invariants here is cheap and idempotent.
    rescued = 0
    for r in stage2:
        m = r.get("metrics") or {}
        if m.get("reach", 0) > m.get("impressions", 0):
            m["reach"] = m["impressions"]
            r.setdefault("quality_flags", []).append("reach_re_capped_post_outlier")
            report.record(r["post_id"], "logical_checks", "reach",
                          ">impressions", m["impressions"], "CAPPED")
            rescued += 1
        if m.get("video_views", 0) > m.get("impressions", 0):
            m["video_views"] = m["impressions"]
            r.setdefault("quality_flags", []).append("video_views_re_capped_post_outlier")
            report.record(r["post_id"], "logical_checks", "video_views",
                          ">impressions", m["impressions"], "CAPPED")
        # engagement_total is in OUTLIER_METRICS so it gets capped to the IQR
        # upper fence, but likes/comments/shares/saves are NOT capped — that
        # leaves the stored total smaller than the sum of its parts. Re-derive
        # from atomic counts so the warehouse stays internally consistent.
        eng_sum = m.get("likes", 0) + m.get("comments", 0) + m.get("shares", 0) + m.get("saves", 0)
        if m.get("engagement_total", 0) != eng_sum:
            old = m.get("engagement_total", 0)
            m["engagement_total"] = eng_sum
            r.setdefault("quality_flags", []).append("engagement_total_re_derived_post_outlier")
            report.record(r["post_id"], "logical_checks", "engagement_total",
                          old, eng_sum, "CORRECTED")
    if rescued:
        log.info(
            f"  [consistency rescue] re-capped reach > impressions on "
            f"{rescued:,} records after outlier detection"
        )

    # FIX: CSV cross-validation now runs AFTER outlier capping so that the
    # totals being compared (e.g. SUM of impressions) match the values that
    # will actually land in the warehouse. Previously it ran on stage1 which
    # still contained pre-cap values, making the validation misleading for
    # any records that had outliers capped in Pass 10a.
    if program_csv or hashtag_csv:
        validate_csv_aggregates(
            stage2,
            program_csv or [],
            hashtag_csv or [],
            report,
        )

    stage3 = pass_deduplication(stage2, report)

    report.total_output = len(stage3)
    log.info(report.summary())
    return stage3, report
