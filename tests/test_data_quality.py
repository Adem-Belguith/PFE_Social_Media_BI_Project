# tests/test_data_quality.py
"""
Express FM — Test suite for data_quality.py
Pure Python — no database dependency, works identically for DuckDB and PostgreSQL editions.

Run:  pytest tests/ -v --tb=short
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "etl"))

import pytest

from etl.data_quality import (
    QualityReport,
    clean_and_validate,
    pass_deduplication,
    pass_er_recalculation,
    pass_hashtag_cleaning,
    pass_logical_checks,
    pass_outlier_detection,
    pass_range_clamp,
    pass_required_fields,
    pass_schema_fix,
    pass_string_normalisation,
    pass_type_coercion,
)

# Note: higher-level KPIs (reach_rate, virality_rate, content_score, …) are
# computed in the Power BI DAX layer, not in this engine. Only the recomputed
# rates from pass_er_recalculation (er_by_reach, er_by_impressions,
# ctr_computed) are tested below.


def make_post(post_id="post-001", **metric_overrides) -> dict:
    base = {
        "id": post_id,
        "platform": "Facebook",
        "published_at": "2025-10-15T10:00:00",
        "program": "Tech Trends TN",
        "category": "Technology",
        "title": "Innovation en Tunisie : les startups de demain",
        "description": "Un regard sur les jeunes entreprises. Audience ciblée : Tunis, Tunisie.",
        "hashtags": ["#Tunisie", "#Tech", "#Innovation"],
        "audience": {"top_city": "Tunis", "country": "Tunisia"},
        "metrics": {
            "impressions": 50000, "reach": 40000, "likes": 2000,
            "comments": 300, "shares": 100, "saves": 150, "clicks": 2500,
            "video_views": 35000, "watch_time_seconds": 500000,
            "avg_view_duration_seconds": 14.3,
            "engagement_total": 2550,
            "engagement_rate": 0.06375,
            "ctr": 0.05,
            **metric_overrides,
        },
    }
    return base


def prep(post_id="post-001", **overrides) -> dict:
    r = make_post(post_id, **overrides)
    r["post_id"] = r.pop("id")
    return r


class TestPassSchemaFix:
    def test_renames_id_to_post_id(self):
        r = make_post(); rpt = QualityReport()
        out = pass_schema_fix(r, rpt)
        assert "post_id" in out and "id" not in out

    def test_passthrough_when_post_id_exists(self):
        r = make_post(); r["post_id"] = r.pop("id"); rpt = QualityReport()
        assert pass_schema_fix(r, rpt) is not None

    def test_drops_record_with_no_id(self):
        r = {"platform": "Facebook"}; rpt = QualityReport()
        assert pass_schema_fix(r, rpt) is None


class TestPassRequiredFields:
    @pytest.mark.parametrize("platform", ["TikTok", "twitter", "", "FACEBOOK"])
    def test_invalid_platform_dropped(self, platform):
        r = prep(); r["platform"] = platform; rpt = QualityReport()
        assert pass_required_fields(r, rpt) is None

    def test_null_date_dropped(self):
        r = prep(); r["published_at"] = None; rpt = QualityReport()
        assert pass_required_fields(r, rpt) is None

    def test_bad_date_dropped(self):
        r = prep(); r["published_at"] = "15/10/2025"; rpt = QualityReport()
        assert pass_required_fields(r, rpt) is None

    def test_missing_metrics_dropped(self):
        r = prep(); del r["metrics"]; rpt = QualityReport()
        assert pass_required_fields(r, rpt) is None

    def test_valid_passes(self):
        assert pass_required_fields(prep(), QualityReport()) is not None


class TestPassTypeCoercion:
    def test_float_to_int(self):
        r = prep(impressions=50000.9); rpt = QualityReport()
        out = pass_type_coercion(r, rpt)
        assert isinstance(out["metrics"]["impressions"], int)

    def test_string_coerced(self):
        r = prep(); r["metrics"]["likes"] = "2000"; rpt = QualityReport()
        assert pass_type_coercion(r, rpt)["metrics"]["likes"] == 2000

    def test_unparseable_becomes_zero(self):
        r = prep(); r["metrics"]["shares"] = "N/A"; rpt = QualityReport()
        assert pass_type_coercion(r, rpt)["metrics"]["shares"] == 0


class TestPassRangeClamp:
    def test_negative_clamped(self):
        r = prep(likes=-100); rpt = QualityReport()
        out = pass_range_clamp(r, rpt)
        assert out["metrics"]["likes"] == 0
        assert "below_min_likes" in out["quality_flags"]

    def test_er_above_1_clamped(self):
        r = prep(engagement_rate=1.5); rpt = QualityReport()
        assert pass_range_clamp(r, rpt)["metrics"]["engagement_rate"] == 1.0

    def test_zero_shares_flagged(self):
        r = prep(shares=0); rpt = QualityReport()
        assert "zero_shares" in pass_range_clamp(r, rpt)["quality_flags"]


class TestPassLogicalChecks:
    def test_reach_capped_to_impressions(self):
        r = prep(reach=60000, impressions=50000); rpt = QualityReport()
        out = pass_logical_checks(r, rpt)
        assert out["metrics"]["reach"] == 50000

    def test_engagement_gt_reach_flagged(self):
        r = prep(engagement_total=45000, reach=40000); rpt = QualityReport()
        out = pass_logical_checks(r, rpt)
        assert "engagement_exceeds_reach" in out["quality_flags"]

    def test_watch_time_no_views_patched(self):
        r = prep(watch_time_seconds=100000, video_views=0); rpt = QualityReport()
        assert pass_logical_checks(r, rpt)["metrics"]["video_views"] >= 1


class TestPassHashtagCleaning:
    def test_deduplicates(self):
        r = prep(); r["hashtags"] = ["#Tunisie", "#tunisie", "#TUNISIE"]; rpt = QualityReport()
        out = pass_hashtag_cleaning(r, rpt)
        assert len(out["hashtags"]) == 1

    def test_lowercases(self):
        r = prep(); r["hashtags"] = ["#Tech"]; rpt = QualityReport()
        assert "#tech" in pass_hashtag_cleaning(r, rpt)["hashtags"]

    def test_removes_empty(self):
        r = prep(); r["hashtags"] = ["#Tech", "", None]; rpt = QualityReport()
        out = pass_hashtag_cleaning(r, rpt)
        assert None not in out["hashtags"] and "" not in out["hashtags"]


class TestPassERRecalculation:
    def test_er_by_reach(self):
        r = prep(engagement_total=2550, reach=40000); rpt = QualityReport()
        out = pass_er_recalculation(r, rpt)
        assert abs(out["metrics"]["er_by_reach"] - 2550/40000) < 1e-6

    def test_zero_safe(self):
        r = prep(reach=0, impressions=0); rpt = QualityReport()
        out = pass_er_recalculation(r, rpt)
        assert out["metrics"]["er_by_reach"] == 0.0


class TestPassDeduplication:
    def _pair(self, imp_high=60000, imp_low=20000):
        r1 = prep("post-high"); r1["metrics"]["impressions"] = imp_high
        r1["published_at"] = "2025-11-01T10:00:00"
        r2 = prep("post-low");  r2["metrics"]["impressions"] = imp_low
        r2["published_at"] = "2025-11-01T18:00:00"
        return [r1, r2]

    def test_keeps_highest_impressions(self):
        rpt = QualityReport()
        result = pass_deduplication(self._pair(), rpt)
        assert len(result) == 1 and result[0]["post_id"] == "post-high"

    def test_unique_posts_unchanged(self):
        r1 = prep("a"); r1["title"] = "Post A"
        r2 = prep("b"); r2["title"] = "Post B"
        result = pass_deduplication([r1, r2], QualityReport())
        assert len(result) == 2


class TestPassOutlierDetection:
    def _records(self, n=20, extreme=None):
        import random
        rng = random.Random(42)
        records = [prep(f"p{i}", watch_time_seconds=rng.randint(100_000, 900_000)) for i in range(n)]
        for r in records:
            r["metrics"]["er_by_reach"] = 0.08
            r["metrics"]["ctr_computed"] = 0.05
        if extreme is not None:
            ex = prep("extreme", watch_time_seconds=extreme)
            ex["metrics"]["er_by_reach"] = 0.08; ex["metrics"]["ctr_computed"] = 0.05
            records.append(ex)
        return records

    def test_extreme_capped(self):
        rpt = QualityReport()
        result = pass_outlier_detection(self._records(extreme=99_999_999), rpt)
        ex = next(r for r in result if r["post_id"] == "extreme")
        assert ex["metrics"]["watch_time_seconds"] < 99_999_999

    def test_normal_untouched(self):
        records = self._records()
        orig = {r["post_id"]: r["metrics"]["watch_time_seconds"] for r in records}
        result = pass_outlier_detection(records, QualityReport())
        for r in result:
            assert r["metrics"]["watch_time_seconds"] == orig[r["post_id"]]


class TestFullPipeline:
    def _batch(self, n=5):
        records = [make_post(f"p{i}") for i in range(n)]
        for i, r in enumerate(records):
            r["title"] = f"Unique title {i}"
        return records

    def test_clean_batch_passes(self):
        clean, report = clean_and_validate(self._batch())
        assert len(clean) == 5 and report.dropped == 0

    def test_id_renamed(self):
        clean, _ = clean_and_validate(self._batch(1))
        assert "post_id" in clean[0] and "id" not in clean[0]

    def test_recomputed_rates_present(self):
        """Pass 8 (er_recalculation) writes these three rates into metrics.
        Higher-level KPIs are computed in Power BI (DAX), not here."""
        clean, _ = clean_and_validate(self._batch(1))
        m = clean[0]["metrics"]
        for rate in ("er_by_reach", "er_by_impressions", "ctr_computed"):
            assert rate in m, f"Missing recomputed rate: {rate}"

    def test_invalid_platform_dropped(self):
        records = self._batch(3); records[1]["platform"] = "TikTok"
        clean, report = clean_and_validate(records)
        assert len(clean) == 2 and report.dropped == 1

    def test_near_dup_resolved(self):
        r1 = make_post("d1"); r1["metrics"]["impressions"] = 60000
        r1["published_at"] = "2025-11-01T09:00:00"
        r2 = make_post("d2"); r2["metrics"]["impressions"] = 20000
        r2["published_at"] = "2025-11-01T21:00:00"
        clean, _ = clean_and_validate([r1, r2])
        assert len(clean) == 1 and clean[0]["metrics"]["impressions"] == 60000

    def test_er_recomputed_matches_definition(self):
        """High-eng post should have a higher er_by_reach than a low-eng one."""
        r_hi = make_post("hi"); r_hi["title"] = "High eng"
        r_hi["metrics"].update({"engagement_total": 8000, "reach": 40000,
                                "clicks": 5000, "impressions": 50000,
                                "engagement_rate": 0.2, "ctr": 0.1})
        r_lo = make_post("lo"); r_lo["title"] = "Low eng"
        r_lo["metrics"].update({"engagement_total": 200, "reach": 40000,
                                "clicks": 100, "impressions": 50000,
                                "engagement_rate": 0.005, "ctr": 0.002})
        clean, _ = clean_and_validate([r_hi, r_lo])
        rates = {r["post_id"]: r["metrics"]["er_by_reach"] for r in clean}
        assert rates["hi"] > rates["lo"]
