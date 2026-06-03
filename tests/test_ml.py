"""
Tests for etl/ml/* — the refactored ML package.

No database is required. Each test builds a tiny in-memory DataFrame that
matches the warehouse fact schema and exercises one piece of the pipeline.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import networkx as nx
import numpy as np
import pandas as pd
import pytest

from etl.ml.backtest import _bootstrap_ci, _find_matched_cohort_er
from etl.ml.features import FeaturePipeline
from etl.ml.graph_features import compute_features
from etl.ml.holidays import tunisian_holidays
from etl.ml.metrics import classification_metrics, regression_metrics
from etl.ml.models.anomaly import _categorise
from etl.ml.models.performance import _brier_multiclass, _ece, _reliability_bins
from etl.ml.nlp_features import compute_text_stats, text_hash
from etl.ml.splits import time_based_split, time_series_cv_folds


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────
def _make_df(n: int = 60) -> pd.DataFrame:
    """Tiny synthetic dataset matching the warehouse fact loader schema."""
    rng = np.random.default_rng(42)
    base_date = pd.Timestamp("2026-04-01")
    return pd.DataFrame({
        "post_id":          [f"p{i:03d}" for i in range(n)],
        "platform":         rng.choice(["Facebook", "Instagram", "LinkedIn", "YouTube"], size=n),
        "program":          rng.choice(["Morning Show", "Tech Talk", "Music Mix"], size=n),
        "category":         rng.choice(["news", "entertainment"], size=n),
        "published_date":   [base_date + pd.Timedelta(days=int(i)) for i in range(n)],
        "year":             2026,
        "month":            [(base_date + pd.Timedelta(days=int(i))).month for i in range(n)],
        "week":             [(base_date + pd.Timedelta(days=int(i))).isocalendar().week for i in range(n)],
        "day_of_week":      [(base_date + pd.Timedelta(days=int(i))).day_name() for i in range(n)],
        "is_weekend":       [(base_date + pd.Timedelta(days=int(i))).day_of_week >= 5 for i in range(n)],
        "season":           rng.choice(["Spring", "Summer", "Autumn", "Winter"], size=n),
        "published_hour":   rng.integers(0, 24, size=n),
        "impressions":      rng.integers(1000, 50000, size=n),
        "reach":            rng.integers(500, 30000, size=n),
        "video_views":      rng.integers(0, 10000, size=n),
        "watch_time_seconds": rng.integers(0, 100000, size=n),
        "clicks":           rng.integers(0, 1000, size=n),
        "likes":            rng.integers(0, 500, size=n),
        "comments":         rng.integers(0, 100, size=n),
        "shares":           rng.integers(0, 100, size=n),
        "saves":            rng.integers(0, 50, size=n),
        "engagement_total": rng.integers(0, 1000, size=n),
        "content_language": rng.choice(["fr", "en"], size=n),
        "engagement_rate":  rng.uniform(0, 0.3, size=n),
        "ctr":              rng.uniform(0, 0.05, size=n),
    })


# ─────────────────────────────────────────────────────────────────────────────
# Tests
# ─────────────────────────────────────────────────────────────────────────────
class TestTimeBasedSplit:
    def test_basic_split(self):
        df = _make_df(60)
        train, test = time_based_split(df, holdout_days=15)
        # The last 15 days should be test, earlier should be train.
        assert train["published_date"].max() < test["published_date"].min()
        assert len(train) + len(test) == len(df)

    def test_too_small_raises(self):
        df = _make_df(15)  # holdout=15d → train would be tiny
        with pytest.raises(ValueError, match="too small"):
            time_based_split(df, holdout_days=15)

    def test_empty_raises(self):
        with pytest.raises(ValueError):
            time_based_split(pd.DataFrame(), holdout_days=30)


class TestTimeSeriesCV:
    def test_yields_chronological_folds(self):
        df = _make_df(120).sort_values("published_date").reset_index(drop=True)
        folds = list(time_series_cv_folds(df, n_splits=4))
        assert len(folds) >= 1
        # Each fold's train indices must come strictly before its test indices.
        for train_idx, test_idx in folds:
            assert df.loc[train_idx, "published_date"].max() <= df.loc[test_idx, "published_date"].min()


class TestFeaturePipeline:
    def test_fit_transform_consistency(self):
        """Refit on train, transform on test → encoder must give the same
        columns for both calls. This is the bug the refactor fixed."""
        df = _make_df(60)
        train, test = time_based_split(df, holdout_days=15)

        pipe = FeaturePipeline().fit(train)
        X_train = pipe.transform(train)
        X_test = pipe.transform(test)

        assert list(X_train.columns) == list(X_test.columns)
        assert X_train.shape[1] == X_test.shape[1]

    def test_unknown_category_handled(self):
        """`handle_unknown='ignore'` should produce all-zero one-hot row
        for an unseen category, NOT raise."""
        df = _make_df(60)
        pipe = FeaturePipeline().fit(df)

        # Insert a row with a brand-new platform that the encoder never saw.
        new_row = df.iloc[[0]].copy()
        new_row["platform"] = "MyspaceRevival2026"
        X = pipe.transform(new_row)
        # No exception; the one-hot row exists.
        assert X.shape[0] == 1

    def test_feature_subsets_distinct(self):
        df = _make_df(60)
        pipe = FeaturePipeline().fit(df)
        assert set(pipe.metadata_features).issubset(set(pipe.all_features))
        # all_features should be a strict superset (it adds volume cols).
        assert len(pipe.all_features) > len(pipe.metadata_features)

    def test_transform_before_fit_raises(self):
        pipe = FeaturePipeline()
        with pytest.raises(RuntimeError, match="fit"):
            pipe.transform(_make_df(10))


class TestMetrics:
    def test_regression_metrics_keys(self):
        y_true = np.array([1.0, 2.0, 3.0, 4.0])
        y_pred = np.array([1.1, 2.1, 2.9, 3.9])
        m = regression_metrics(y_true, y_pred, prefix="holdout_")
        assert set(m.keys()) == {"holdout_n", "holdout_mae", "holdout_rmse", "holdout_mape", "holdout_r2"}
        assert m["holdout_mae"] == pytest.approx(0.1, abs=1e-6)

    def test_classification_metrics_keys(self):
        y_true = np.array(["A", "B", "A", "B", "C"])
        y_pred = np.array(["A", "B", "A", "B", "C"])
        m = classification_metrics(y_true, y_pred, prefix="holdout_")
        assert "holdout_f1_macro" in m
        assert m["holdout_f1_macro"] == pytest.approx(1.0)

    def test_regression_metrics_handles_zero_true(self):
        """MAPE should not crash on y_true=0."""
        y_true = np.array([0.0, 1.0, 2.0])
        y_pred = np.array([0.1, 1.1, 2.1])
        m = regression_metrics(y_true, y_pred)
        assert np.isfinite(m["mape"])


class TestAnomalyCategoriser:
    """Phase 3a step 5: residual z-score → business category."""

    def test_normal_within_threshold(self):
        z = np.array([0.0, 1.0, -1.0, 2.0, -2.4])
        cat = _categorise(z)
        assert (cat == "NORMAL").all()

    def test_viral_above_positive_threshold(self):
        z = np.array([2.6, 3.0, 4.99])
        cat = _categorise(z)
        assert (cat == "VIRAL").all()

    def test_underperformed_below_negative_threshold(self):
        z = np.array([-2.6, -3.0, -4.99])
        cat = _categorise(z)
        assert (cat == "UNDERPERFORMED").all()

    def test_data_quality_extreme(self):
        z = np.array([5.0, -5.0, 100.0, -50.0])
        cat = _categorise(z)
        assert (cat == "DATA_QUALITY").all()

    def test_mixed_array(self):
        z = np.array([0.0, 3.0, -3.0, 10.0])
        cat = _categorise(z)
        assert list(cat) == ["NORMAL", "VIRAL", "UNDERPERFORMED", "DATA_QUALITY"]


class TestCalibrationHelpers:
    """Phase 3a step 9: Brier + ECE + reliability bins."""

    def test_brier_perfect_classifier(self):
        """Predicted = one-hot of true → Brier should be 0."""
        y_true_idx = np.array([0, 1, 2, 0])
        proba = np.array([[1, 0, 0], [0, 1, 0], [0, 0, 1], [1, 0, 0]], dtype=float)
        assert _brier_multiclass(y_true_idx, proba, 3) == pytest.approx(0.0)

    def test_brier_uniform_prior(self):
        """Predicted = 1/3 each → Brier per row = (1-1/3)² + 2·(1/3)² = 2/3."""
        y_true_idx = np.array([0, 1, 2, 1])
        proba = np.full((4, 3), 1 / 3)
        # per-row brier = (2/3)² + 2·(1/3)² = 4/9 + 2/9 = 6/9 = 2/3
        assert _brier_multiclass(y_true_idx, proba, 3) == pytest.approx(2 / 3)

    def test_reliability_bins_perfect_calibration(self):
        """Predicted probability exactly matches empirical frequency in each bin."""
        rng = np.random.default_rng(0)
        # Two bins: 100 samples at p=0.2 with 20% positive, 100 samples at p=0.8 with 80% positive
        y_proba = np.concatenate([np.full(100, 0.2), np.full(100, 0.8)])
        y_true = np.concatenate([
            (rng.random(100) < 0.2).astype(int),
            (rng.random(100) < 0.8).astype(int),
        ])
        rows = _reliability_bins(y_true, y_proba, n_bins=10)
        # Should produce 2 non-empty bins; both close to diagonal.
        assert len(rows) == 2
        for r in rows:
            assert abs(r["bin_mean_predicted"] - r["bin_empirical_freq"]) < 0.1

    def test_ece_empty_returns_nan(self):
        result = _ece([])
        assert np.isnan(result)

    def test_ece_perfectly_calibrated(self):
        rows = [
            {"bin_mean_predicted": 0.2, "bin_empirical_freq": 0.2, "bin_n": 100},
            {"bin_mean_predicted": 0.8, "bin_empirical_freq": 0.8, "bin_n": 100},
        ]
        assert _ece(rows) == pytest.approx(0.0)

    def test_ece_constant_gap(self):
        """Every bin off by 0.1 → ECE should equal 0.1."""
        rows = [
            {"bin_mean_predicted": 0.3, "bin_empirical_freq": 0.2, "bin_n": 50},
            {"bin_mean_predicted": 0.9, "bin_empirical_freq": 0.8, "bin_n": 50},
        ]
        assert _ece(rows) == pytest.approx(0.1)


class TestGraphFeatures:
    """Phase 3a step 7: hashtag co-occurrence graph features."""

    def _two_cliques_graph(self) -> nx.Graph:
        """A graph with two tight communities of 3 hashtags each, bridged by
        a single thin edge. Louvain should detect the two communities."""
        g = nx.Graph()
        # Community A: #a1 - #a2 - #a3 (triangle, heavy weights)
        g.add_edge("a1", "a2", weight=10)
        g.add_edge("a2", "a3", weight=10)
        g.add_edge("a1", "a3", weight=10)
        # Community B: #b1 - #b2 - #b3 (triangle, heavy weights)
        g.add_edge("b1", "b2", weight=10)
        g.add_edge("b2", "b3", weight=10)
        g.add_edge("b1", "b3", weight=10)
        # Bridge: thin edge between the two communities
        g.add_edge("a1", "b1", weight=1)
        return g

    def test_features_complete_for_all_nodes(self):
        g = self._two_cliques_graph()
        df = compute_features(g)
        assert set(df["hashtag"]) == set(g.nodes())
        for col in ["pagerank", "betweenness_centrality",
                    "community_id", "community_size", "community_label"]:
            assert col in df.columns

    def test_pagerank_sums_to_one(self):
        g = self._two_cliques_graph()
        df = compute_features(g)
        assert df["pagerank"].sum() == pytest.approx(1.0, abs=1e-6)

    def test_louvain_finds_two_communities(self):
        g = self._two_cliques_graph()
        df = compute_features(g)
        # A1/A2/A3 should land in one community, B1/B2/B3 in the other.
        a_cids = df[df["hashtag"].str.startswith("a")]["community_id"].unique()
        b_cids = df[df["hashtag"].str.startswith("b")]["community_id"].unique()
        assert len(a_cids) == 1
        assert len(b_cids) == 1
        assert a_cids[0] != b_cids[0]

    def test_bridge_node_has_higher_betweenness(self):
        """a1 and b1 are bridge nodes — they should have higher betweenness
        than a2, a3, b2, b3 which are 'interior' to their communities."""
        g = self._two_cliques_graph()
        df = compute_features(g).set_index("hashtag")
        bridge_btw = df.loc[["a1", "b1"], "betweenness_centrality"].mean()
        interior_btw = df.loc[["a2", "a3", "b2", "b3"], "betweenness_centrality"].mean()
        assert bridge_btw > interior_btw

    def test_isolated_node_handled(self):
        """Edgeless graph: every node is its own community, uniform PageRank."""
        g = nx.Graph()
        g.add_node("solo1")
        g.add_node("solo2")
        df = compute_features(g)
        assert len(df) == 2
        assert df["pagerank"].nunique() == 1  # uniform 1/N
        assert df["community_id"].nunique() == 2  # each its own community

    def test_empty_graph_returns_empty_dataframe(self):
        df = compute_features(nx.Graph())
        assert df.empty
        # Schema still present
        for col in ["hashtag", "pagerank", "community_id"]:
            assert col in df.columns


class TestNlpHelpers:
    """Phase 3a step 8: pure-Python NLP helpers (no model loading)."""

    def test_text_hash_deterministic(self):
        assert text_hash("hello", "world") == text_hash("hello", "world")

    def test_text_hash_changes_with_title(self):
        h1 = text_hash("title-a", "same description")
        h2 = text_hash("title-b", "same description")
        assert h1 != h2

    def test_text_hash_changes_with_description(self):
        h1 = text_hash("same title", "desc-a")
        h2 = text_hash("same title", "desc-b")
        assert h1 != h2

    def test_text_hash_separator_collision_protection(self):
        """('foo', 'bar') must not hash like ('foobar', '') — the separator
        '|' between title and description protects against this."""
        assert text_hash("foo", "bar") != text_hash("foobar", "")
        assert text_hash("foo", "bar") != text_hash("", "foobar")

    def test_text_hash_handles_none(self):
        # Should not raise.
        h = text_hash(None, None)
        assert isinstance(h, str)
        assert len(h) == 32  # md5 hex digest

    def test_text_stats_counts(self):
        stats = compute_text_stats(
            "Big news for #tunisia!",
            "Visit https://expressfm.tn for MORE INFO. Are you ready?"
        )
        assert stats["text_length"] > 0
        assert stats["n_hashtags_in_text"] == 1
        assert stats["has_question"] is True
        assert stats["has_exclamation"] is True
        assert stats["has_url"] is True
        # "MORE INFO" -> 2 uppercase runs of >= 3 chars
        assert stats["n_uppercase_runs"] >= 1

    def test_text_stats_no_punctuation(self):
        stats = compute_text_stats("plain text", "no special markers")
        assert stats["has_question"] is False
        assert stats["has_exclamation"] is False
        assert stats["has_url"] is False
        assert stats["n_hashtags_in_text"] == 0

    def test_text_stats_handles_none_inputs(self):
        stats = compute_text_stats(None, None)
        assert stats["text_length"] == 1  # the single space joining the two
        assert stats["n_hashtags_in_text"] == 0
        assert stats["has_url"] is False

    def test_text_stats_multiple_hashtags(self):
        stats = compute_text_stats(
            "Live now: #breaking #news #tunisie #expressfm",
            "Tune in!"
        )
        assert stats["n_hashtags_in_text"] == 4


class TestTunisianHolidays:
    """Phase 3a step 6: Prophet-compatible Tunisian holiday calendar."""

    def test_schema_matches_prophet(self):
        df = tunisian_holidays(2024, 2026)
        assert set(df.columns) == {"holiday", "ds", "lower_window", "upper_window"}
        assert pd.api.types.is_datetime64_any_dtype(df["ds"])

    def test_includes_civil_holidays(self):
        df = tunisian_holidays(2026, 2026)
        names = set(df["holiday"])
        for required in [
            "NewYear", "IndependenceDay", "LabourDay",
            "RepublicDay", "RevolutionDay",
        ]:
            assert required in names

    def test_ramadan_window_covers_29_days(self):
        df = tunisian_holidays(2026, 2026)
        ramadan = df[df["holiday"] == "Ramadan"]
        assert len(ramadan) == 1
        # lower_window=0 + upper_window=29 = 30-day window including start day
        assert ramadan.iloc[0]["lower_window"] == 0
        assert ramadan.iloc[0]["upper_window"] == 29

    def test_eid_follows_ramadan(self):
        df = tunisian_holidays(2026, 2026)
        rmd = df[df["holiday"] == "Ramadan"].iloc[0]
        eid = df[df["holiday"] == "EidAlFitr"].iloc[0]
        gap = (eid["ds"] - rmd["ds"]).days
        # Eid lands ~30 days after Ramadan onset (1-2 days after it ends)
        assert 29 <= gap <= 31

    def test_multi_year_span(self):
        df = tunisian_holidays(2024, 2028)
        # Each year has 8 civil holidays + Ramadan + Eid = 10 entries
        # 5 years × 10 = 50 (some years may differ if Ramadan date missing)
        assert len(df) >= 40

    def test_sorted_by_date(self):
        df = tunisian_holidays(2024, 2028)
        ds_list = df["ds"].tolist()
        assert ds_list == sorted(ds_list)


class TestBacktestHelpers:
    """Phase 3a step 11: bootstrap CI + matched cohort lookup."""

    def test_bootstrap_zero_lift_centered(self):
        """If all observed lifts are 0, median should be 0 and CI tight."""
        median, lo, hi = _bootstrap_ci(np.zeros(100))
        assert median == 0.0
        assert lo == 0.0
        assert hi == 0.0

    def test_bootstrap_constant_positive(self):
        median, lo, hi = _bootstrap_ci(np.full(50, 2.5))
        assert median == pytest.approx(2.5)
        assert lo == pytest.approx(2.5)
        assert hi == pytest.approx(2.5)

    def test_bootstrap_recovers_true_median(self):
        """Bootstrap of N(loc=1.0, scale=0.5) samples should bracket 1.0."""
        rng = np.random.default_rng(0)
        sample = rng.normal(loc=1.0, scale=0.5, size=200)
        median, lo, hi = _bootstrap_ci(sample, n_bootstraps=500, rng=rng)
        assert lo < median < hi
        # The CI should not be wildly off from the true median.
        assert abs(median - 1.0) < 0.2
        assert lo < 1.0 < hi

    def test_bootstrap_empty(self):
        median, lo, hi = _bootstrap_ci(np.array([]))
        assert np.isnan(median)
        assert np.isnan(lo)
        assert np.isnan(hi)

    def test_matched_cohort_finds_exact(self):
        train = pd.DataFrame({
            "platform":      ["Instagram"] * 5,
            "program":       ["Tech Trends TN"] * 5,
            "day_of_week":   ["Friday"] * 5,
            "published_hour": [17, 18, 18, 19, 20],   # hour=20 is OUTSIDE ±1 of 18
            "engagement_rate": [0.04, 0.05, 0.06, 0.07, 0.99],
        })
        median, n = _find_matched_cohort_er(
            train, "Instagram", "Tech Trends TN", "Friday", 18
        )
        # 4 rows in cohort (hours 17/18/18/19); hour=20 excluded.
        # Sorted ERs: [0.04, 0.05, 0.06, 0.07] -> median = 0.055
        assert n == 4
        assert median == pytest.approx(0.055)

    def test_matched_cohort_filters_out_other_platform(self):
        train = pd.DataFrame({
            "platform":      ["Instagram", "LinkedIn", "Instagram"],
            "program":       ["Tech Trends TN"] * 3,
            "day_of_week":   ["Friday"] * 3,
            "published_hour": [18, 18, 18],
            "engagement_rate": [0.05, 0.99, 0.07],
        })
        median, n = _find_matched_cohort_er(
            train, "Instagram", "Tech Trends TN", "Friday", 18
        )
        assert n == 2
        assert median == pytest.approx(0.06)  # median of [0.05, 0.07]

    def test_matched_cohort_no_match_returns_nan(self):
        train = pd.DataFrame({
            "platform":      ["Facebook"],
            "program":       ["Morning Show"],
            "day_of_week":   ["Monday"],
            "published_hour": [9],
            "engagement_rate": [0.05],
        })
        median, n = _find_matched_cohort_er(
            train, "Instagram", "Tech Trends TN", "Friday", 18
        )
        assert n == 0
        assert np.isnan(median)


class TestMlflowSetup:
    """Phase 3b.1: MLflow tracking helpers (no server required)."""

    def test_configure_falls_back_to_local_store(self, monkeypatch, tmp_path):
        """Without MLFLOW_TRACKING_URI, configure() should pick the
        project-local mlruns/ directory."""
        monkeypatch.delenv("MLFLOW_TRACKING_URI", raising=False)
        monkeypatch.delenv("MLFLOW_EXPERIMENT_NAME", raising=False)
        from etl.ml import mlflow_setup
        uri = mlflow_setup.configure()
        # The default-path encoder yields a file:// URI rooted at the project.
        assert uri.startswith("file://")
        assert "mlruns" in uri

    def test_configure_honours_env_override(self, monkeypatch, tmp_path):
        """Setting MLFLOW_TRACKING_URI must take precedence."""
        override = "file:///tmp/custom_mlruns"
        monkeypatch.setenv("MLFLOW_TRACKING_URI", override)
        from etl.ml import mlflow_setup
        uri = mlflow_setup.configure()
        assert uri == override

    def test_start_run_tags_expressfm_run_id(self, monkeypatch, tmp_path):
        """start_run should attach our standard tag set."""
        monkeypatch.setenv("MLFLOW_TRACKING_URI", tmp_path.as_uri())
        monkeypatch.setenv("MLFLOW_EXPERIMENT_NAME", "test-tagging")
        # Suppress benign git-not-on-PATH warning from MLflow.
        monkeypatch.setenv("GIT_PYTHON_REFRESH", "quiet")
        import mlflow

        from etl.ml import mlflow_setup
        with mlflow_setup.start_run("test", expressfm_run_id="ABC123",
                                    model_version="v_test"):
            run_id = mlflow.active_run().info.run_id
        # Re-fetch the run *after* close — Run.data is a snapshot taken at
        # construction time, so tags set inside the context aren't visible
        # via the original handle. mlflow.get_run() returns the current state.
        fresh = mlflow.get_run(run_id)
        tags = fresh.data.tags
        assert tags.get("expressfm_run_id") == "ABC123"
        assert tags.get("model_version") == "v_test"
        assert tags.get("team") == "express-fm"


class TestRegistryPromotion:
    """Phase 3b.2: promote_if_better registry alias logic.

    Uses a SQLite-backed file store so model registry features work
    (they don't on the pure file-system tracking store).
    """

    @pytest.fixture
    def mlflow_env(self, monkeypatch, tmp_path):
        """Spin up an isolated MLflow store + experiment per test."""
        db_path = tmp_path / "mlflow.db"
        monkeypatch.setenv("MLFLOW_TRACKING_URI", f"sqlite:///{db_path}")
        monkeypatch.setenv("MLFLOW_EXPERIMENT_NAME", "test-promotion")
        monkeypatch.setenv("GIT_PYTHON_REFRESH", "quiet")
        from etl.ml import mlflow_setup
        mlflow_setup.configure()
        return mlflow_setup

    def _seed_model_version(self, model_name: str, metric_key: str, metric_value: float):
        """Create a registered-model version with a single logged metric."""
        import mlflow
        from mlflow import sklearn as mlflow_sklearn
        from sklearn.linear_model import LinearRegression

        from etl.ml import mlflow_setup
        registered_name = f"expressfm_{model_name}"
        with mlflow_setup.start_run(model_name):
            mlflow.log_metric(metric_key, metric_value)
            m = LinearRegression()
            m.coef_ = np.array([1.0])
            m.intercept_ = 0.0
            mlflow_sklearn.log_model(
                m, name=model_name, registered_model_name=registered_name
            )
        client = mlflow.MlflowClient()
        versions = client.search_model_versions(
            filter_string=f"name='{registered_name}'"
        )
        return sorted(versions, key=lambda v: int(v.version))[-1].version

    def test_first_version_promoted_with_no_baseline(self, mlflow_env):
        v = self._seed_model_version("toymodel_a", "holdout_mae", 0.05)
        result = mlflow_env.promote_if_better(
            "toymodel_a", new_version_metric=0.05,
            metric_key="holdout_mae", direction="min",
        )
        assert result == "no_baseline"
        import mlflow
        client = mlflow.MlflowClient()
        prod = client.get_model_version_by_alias("expressfm_toymodel_a", "production")
        assert prod.version == v

    def test_better_min_metric_gets_promoted(self, mlflow_env):
        self._seed_model_version("toymodel_b", "holdout_mae", 0.05)
        mlflow_env.promote_if_better(
            "toymodel_b", 0.05, "holdout_mae", direction="min",
        )
        v2 = self._seed_model_version("toymodel_b", "holdout_mae", 0.03)
        result = mlflow_env.promote_if_better(
            "toymodel_b", 0.03, "holdout_mae", direction="min",
        )
        assert result == "promoted"
        import mlflow
        client = mlflow.MlflowClient()
        prod = client.get_model_version_by_alias("expressfm_toymodel_b", "production")
        assert prod.version == v2

    def test_worse_min_metric_kept(self, mlflow_env):
        v1 = self._seed_model_version("toymodel_c", "holdout_mae", 0.03)
        mlflow_env.promote_if_better(
            "toymodel_c", 0.03, "holdout_mae", direction="min",
        )
        self._seed_model_version("toymodel_c", "holdout_mae", 0.05)
        result = mlflow_env.promote_if_better(
            "toymodel_c", 0.05, "holdout_mae", direction="min",
        )
        assert result == "kept"
        import mlflow
        client = mlflow.MlflowClient()
        prod = client.get_model_version_by_alias("expressfm_toymodel_c", "production")
        assert prod.version == v1

    def test_better_max_metric_gets_promoted(self, mlflow_env):
        self._seed_model_version("toymodel_d", "holdout_f1_macro", 0.65)
        mlflow_env.promote_if_better(
            "toymodel_d", 0.65, "holdout_f1_macro", direction="max",
        )
        v2 = self._seed_model_version("toymodel_d", "holdout_f1_macro", 0.78)
        result = mlflow_env.promote_if_better(
            "toymodel_d", 0.78, "holdout_f1_macro", direction="max",
        )
        assert result == "promoted"
        import mlflow
        client = mlflow.MlflowClient()
        prod = client.get_model_version_by_alias("expressfm_toymodel_d", "production")
        assert prod.version == v2


class TestBakeoffFramework:
    """Phase 3b B++: bake-off framework + multi-criteria picker."""

    def _result(self, primary_direction="min", primary_metric="holdout_mae",
                noise_margin=0.001, latencies=None, mean_metrics=None):
        """Build a synthetic BakeoffResult for testing rules."""
        from etl.ml.bakeoff import (
            AlgorithmResult,
            BakeoffResult,
            BakeoffSpec,
        )
        latencies = latencies or {"lightgbm": 1.8, "xgboost": 2.1, "histgb": 1.4}
        mean_metrics = mean_metrics or {
            "lightgbm": {primary_metric: 0.0220},
            "xgboost":  {primary_metric: 0.0222},
            "histgb":   {primary_metric: 0.0240},
        }
        spec = BakeoffSpec(
            model_name="engagement",
            algorithms=list(mean_metrics.keys()),
            n_repeats=5,
            primary_metric=primary_metric,
            primary_direction=primary_direction,
            noise_margin=noise_margin,
            selection_rules=[],
            config_yaml_key="engagement_algorithm",
        )
        per_algo = {
            a: AlgorithmResult(
                algorithm=a,
                per_repeat_metrics=[],
                mean=m,
                std={k: 0.0 for k in m},
                inference_ms_mean=latencies[a],
                inference_ms_std=0.0,
            )
            for a, m in mean_metrics.items()
        }
        return BakeoffResult(spec=spec, per_algorithm=per_algo)

    def test_noise_margin_min_drops_far_candidates(self):
        from etl.ml.bakeoff import NoiseMarginRule
        result = self._result(noise_margin=0.001)
        survivors, _ = NoiseMarginRule().apply(
            ["lightgbm", "xgboost", "histgb"], result
        )
        # histgb (0.0240) is way beyond 0.0220 + 0.001 → dropped
        assert set(survivors) == {"lightgbm", "xgboost"}

    def test_noise_margin_max_direction(self):
        from etl.ml.bakeoff import NoiseMarginRule
        # F1-style metric: higher is better
        result = self._result(
            primary_direction="max",
            primary_metric="holdout_f1_macro",
            noise_margin=0.02,
            mean_metrics={
                "rf":   {"holdout_f1_macro": 0.70},
                "lgbm": {"holdout_f1_macro": 0.71},
                "xgb":  {"holdout_f1_macro": 0.60},  # well below margin
            },
            latencies={"rf": 1.0, "lgbm": 2.0, "xgb": 3.0},
        )
        survivors, _ = NoiseMarginRule().apply(["rf", "lgbm", "xgb"], result)
        assert set(survivors) == {"rf", "lgbm"}

    def test_inference_latency_picks_fastest(self):
        from etl.ml.bakeoff import InferenceLatencyRule
        result = self._result()
        survivors, _ = InferenceLatencyRule().apply(
            ["lightgbm", "xgboost", "histgb"], result
        )
        # histgb at 1.4ms is fastest
        assert survivors == ["histgb"]

    def test_shap_native_keeps_all_tree_algos(self):
        from etl.ml.bakeoff import ShapNativeRule
        result = self._result()
        survivors, _ = ShapNativeRule().apply(
            ["lightgbm", "xgboost", "histgb"], result
        )
        # all three are tree-based — none dropped
        assert set(survivors) == {"lightgbm", "xgboost", "histgb"}

    def test_pick_winner_applies_rules_in_order(self):
        """noise_margin keeps 2; then inference_latency picks 1."""
        from etl.ml.bakeoff import InferenceLatencyRule, NoiseMarginRule, pick_winner
        result = self._result(noise_margin=0.001)
        result.spec.selection_rules.clear()  # frozen dataclass — only safe because list is mutable
        # Build new spec with rules:
        from dataclasses import replace
        result.spec = replace(
            result.spec,
            selection_rules=[NoiseMarginRule(), InferenceLatencyRule()],
        )
        winner, log_entries = pick_winner(result)
        # lightgbm + xgboost survive noise margin; xgboost is slower (2.1 vs 1.8)
        assert winner == "lightgbm"
        assert len(log_entries) == 2

    def test_pick_winner_stops_early_when_one_survivor(self):
        from etl.ml.bakeoff import (
            InferenceLatencyRule,
            NoiseMarginRule,
            ShapNativeRule,
            pick_winner,
        )
        # Tiny noise margin → only the absolute best survives
        result = self._result(noise_margin=0.0001)
        from dataclasses import replace
        result.spec = replace(
            result.spec,
            selection_rules=[
                NoiseMarginRule(),
                ShapNativeRule(),
                InferenceLatencyRule(),
            ],
        )
        winner, log_entries = pick_winner(result)
        # lightgbm is alone after noise margin; no other rules run
        assert winner == "lightgbm"
        assert len(log_entries) == 1


class TestActiveAlgorithmConfig:
    """Phase 3b B++: config/active_algorithm.yaml round-trip."""

    def test_write_then_load(self, monkeypatch, tmp_path):
        from etl.ml import bakeoff
        cfg_path = tmp_path / "active_algorithm.yaml"
        monkeypatch.setattr(bakeoff, "CONFIG_PATH", cfg_path)

        bakeoff.write_active_algorithm(
            "engagement_algorithm", "lightgbm",
            rationale="test rationale",
        )
        bakeoff.write_active_algorithm(
            "performance_algorithm", "random_forest",
            rationale="another rationale",
        )
        loaded = bakeoff.load_active_algorithms()
        assert loaded["engagement_algorithm"] == "lightgbm"
        assert loaded["performance_algorithm"] == "random_forest"
        assert "engagement_algorithm" in loaded["_rationale"]
        assert "_last_updated" in loaded

    def test_load_missing_returns_empty_dict(self, monkeypatch, tmp_path):
        from etl.ml import bakeoff
        cfg_path = tmp_path / "does_not_exist.yaml"
        monkeypatch.setattr(bakeoff, "CONFIG_PATH", cfg_path)
        assert bakeoff.load_active_algorithms() == {}


# ─────────────────────────────────────────────────────────────────────────────
# Phase 3b.4 — Drift detection (PSI / KS / chi-square)
# ─────────────────────────────────────────────────────────────────────────────
class TestDriftPSI:
    """PSI — Population Stability Index. Standard bands: <0.10 stable,
    0.10–0.25 minor, >0.25 significant. Tests cover the canonical
    no-drift, mild-shift, and large-shift cases."""

    def test_identical_distributions_psi_is_zero(self):
        from etl.ml.drift import compute_psi
        rng = np.random.default_rng(0)
        x = rng.normal(0, 1, size=5000)
        # Same draw → PSI is exactly 0 modulo floating-point noise.
        assert compute_psi(x, x.copy()) == pytest.approx(0.0, abs=1e-9)

    def test_small_shift_lands_in_stable_band(self):
        from etl.ml.drift import PSI_STABLE_MAX, compute_psi
        rng = np.random.default_rng(1)
        baseline = rng.normal(0, 1, size=10_000)
        current = rng.normal(0.05, 1, size=10_000)  # tiny mean shift
        psi = compute_psi(baseline, current)
        assert 0 <= psi < PSI_STABLE_MAX

    def test_large_shift_lands_in_significant_band(self):
        from etl.ml.drift import PSI_MINOR_MAX, compute_psi
        rng = np.random.default_rng(2)
        baseline = rng.normal(0, 1, size=5000)
        # ~1.5 sigma mean shift — well into "significant"
        current = rng.normal(1.5, 1, size=5000)
        psi = compute_psi(baseline, current)
        assert psi > PSI_MINOR_MAX

    def test_degenerate_baseline_constant_value(self):
        from etl.ml.drift import compute_psi
        baseline = np.zeros(100)
        # current matches — defined as stable (PSI=0).
        assert compute_psi(baseline, np.zeros(50)) == 0.0
        # current differs — PSI is infinite (undefined band but >> threshold).
        assert compute_psi(baseline, np.ones(50)) == float("inf")

    def test_empty_input_returns_nan(self):
        from etl.ml.drift import compute_psi
        result = compute_psi(np.array([]), np.array([1, 2, 3]))
        assert np.isnan(result)


class TestDriftKS:
    """Kolmogorov-Smirnov 2-sample test."""

    def test_identical_samples_high_pvalue(self):
        from etl.ml.drift import compute_ks
        rng = np.random.default_rng(3)
        x = rng.normal(0, 1, size=500)
        _, pvalue = compute_ks(x, x.copy())
        # Identical samples → KS p-value ~1.
        assert pvalue > 0.99

    def test_different_distributions_low_pvalue(self):
        from etl.ml.drift import compute_ks
        rng = np.random.default_rng(4)
        # N(0,1) vs N(2,1) — same shape, large mean shift.
        a = rng.normal(0, 1, size=500)
        b = rng.normal(2, 1, size=500)
        stat, pvalue = compute_ks(a, b)
        assert pvalue < 0.001
        assert stat > 0.5  # max CDF gap is large


class TestDriftCategorical:
    """Chi-square + new-category detection on categorical features."""

    def test_identical_categorical_distributions(self):
        from etl.ml.drift import compute_categorical_drift
        baseline = ["A", "B", "C"] * 100
        current = ["A", "B", "C"] * 80
        chi2, p, new_cats = compute_categorical_drift(baseline, current)
        assert new_cats == []
        # Same proportions — p-value should be close to 1.
        assert p > 0.9

    def test_new_category_detected(self):
        from etl.ml.drift import compute_categorical_drift
        baseline = ["A", "B"] * 50
        current = ["A", "B", "C", "C", "C"] * 10
        _, _, new_cats = compute_categorical_drift(baseline, current)
        assert new_cats == ["C"]

    def test_proportion_shift_low_pvalue(self):
        from etl.ml.drift import compute_categorical_drift
        # Baseline is 50/50 A/B; current is 90/10 — strong proportion shift.
        baseline = ["A"] * 500 + ["B"] * 500
        current = ["A"] * 900 + ["B"] * 100
        _, p, _ = compute_categorical_drift(baseline, current)
        assert p < 1e-5

    def test_empty_input_returns_nans(self):
        from etl.ml.drift import compute_categorical_drift
        chi2, p, new_cats = compute_categorical_drift([], ["A", "B"])
        assert np.isnan(chi2)
        assert np.isnan(p)
        assert new_cats == []


class TestDriftSeverityClassification:
    """The two private classifiers that map raw metrics to severity bands."""

    def test_numeric_significant_psi_overrides_ks(self):
        from etl.ml.drift import _classify_numeric
        # PSI well past 0.25 → significant regardless of KS p-value.
        assert _classify_numeric(psi=0.30, ks_pvalue=0.99) == "significant"

    def test_numeric_stable_psi_with_strong_ks_promoted_to_minor(self):
        # PSI is borderline-stable (>= half of 0.10) AND KS p-value is
        # very low — secondary signal should bump severity to 'minor'
        # so a same-mean / different-shape distribution doesn't slip through.
        from etl.ml.drift import _classify_numeric
        result = _classify_numeric(psi=0.06, ks_pvalue=0.0001)
        assert result == "minor"

    def test_numeric_stable_psi_and_high_ks_stays_stable(self):
        from etl.ml.drift import _classify_numeric
        assert _classify_numeric(psi=0.05, ks_pvalue=0.8) == "stable"

    def test_categorical_new_categories_alone_minor(self):
        from etl.ml.drift import _classify_categorical
        # Even with a high p-value, the presence of new categories
        # should warrant at least 'minor' so the operator notices.
        assert _classify_categorical(chi2_pvalue=0.9, new_categories=["new"]) == "minor"

    def test_categorical_significant_requires_both_signals(self):
        from etl.ml.drift import _classify_categorical
        # Low p-value alone → minor (not significant) without new categories.
        assert _classify_categorical(chi2_pvalue=0.0001, new_categories=[]) == "minor"
        # Both signals → significant.
        assert _classify_categorical(chi2_pvalue=0.0001, new_categories=["x"]) == "significant"

    def test_categorical_stable_when_no_signal(self):
        from etl.ml.drift import _classify_categorical
        assert _classify_categorical(chi2_pvalue=0.5, new_categories=[]) == "stable"
