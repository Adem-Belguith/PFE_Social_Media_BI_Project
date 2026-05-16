"""
ML output table DDL — kept off the hot path.

These statements live here (not in models/*.py) so `scripts/init_db.py` is
the single owner of schema creation. Models import this only to declare
what schema they write to; they never CREATE TABLE themselves.

Migrations are idempotent ALTER statements that add columns as the model
package evolves (e.g. when conformal prediction adds predicted_lower /
predicted_upper to ml_engagement_predictions). Add to ML_MIGRATIONS in
chronological order; never rewrite existing entries.
"""

from __future__ import annotations

ML_DDL_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS warehouse.ml_engagement_predictions (
        post_id                     TEXT,
        platform                    TEXT,
        program                     TEXT,
        published_date              DATE,
        actual_engagement_rate      DOUBLE PRECISION,
        predicted_engagement_rate   DOUBLE PRECISION,
        predicted_lower             DOUBLE PRECISION,  -- conformal 10th pct
        predicted_upper             DOUBLE PRECISION,  -- conformal 90th pct
        conformal_alpha             DOUBLE PRECISION,  -- e.g. 0.2 for 80% interval
        shap_top_features           JSONB,             -- top-K SHAP attributions (step 10)
        prediction_error            DOUBLE PRECISION,
        abs_error_pct               DOUBLE PRECISION,
        split                       TEXT,             -- 'train' or 'holdout'
        model_version               TEXT,
        scored_at                   TIMESTAMPTZ DEFAULT NOW(),
        PRIMARY KEY (post_id, model_version)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS warehouse.ml_impression_forecast (
        forecast_id             BIGSERIAL PRIMARY KEY,
        platform                TEXT,
        program                 TEXT,
        day_of_week             TEXT,
        published_hour          INTEGER,
        predicted_impressions   BIGINT,
        lower_bound             BIGINT,
        upper_bound             BIGINT,
        model_version           TEXT,
        scored_at               TIMESTAMPTZ DEFAULT NOW()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS warehouse.ml_performance_labels (
        post_id                 TEXT,
        platform                TEXT,
        program                 TEXT,
        published_date          DATE,
        impressions             BIGINT,
        engagement_total        BIGINT,
        performance_label       TEXT,
        confidence_score        DOUBLE PRECISION,  -- calibrated max-proba (step 9)
        raw_proba               JSONB,             -- raw RF proba {LOW, MEDIUM, HIGH}
        calibrated_proba        JSONB,             -- isotonic-calibrated proba
        split                   TEXT,
        model_version           TEXT,
        scored_at               TIMESTAMPTZ DEFAULT NOW(),
        PRIMARY KEY (post_id, model_version)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS warehouse.ml_anomaly_flags (
        post_id                 TEXT,
        platform                TEXT,
        program                 TEXT,
        published_date          DATE,
        is_anomaly              BOOLEAN,
        anomaly_score           DOUBLE PRECISION,
        anomaly_reason          TEXT,
        -- Residual-based fields (Phase 3a step 5):
        actual_engagement       DOUBLE PRECISION,  -- observed engagement_rate
        expected_engagement     DOUBLE PRECISION,  -- predicted by the engagement model
        residual                DOUBLE PRECISION,  -- actual - expected
        residual_zscore         DOUBLE PRECISION,  -- (actual - expected) / sigma_train
        anomaly_category        TEXT,              -- NORMAL/VIRAL/UNDERPERFORMED/DATA_QUALITY
        model_version           TEXT,
        scored_at               TIMESTAMPTZ DEFAULT NOW(),
        PRIMARY KEY (post_id, model_version)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS warehouse.ml_trend_forecast (
        forecast_id             BIGSERIAL PRIMARY KEY,
        platform                TEXT,
        program                 TEXT,
        forecast_date           DATE,
        predicted_impressions   DOUBLE PRECISION,
        predicted_lower         DOUBLE PRECISION,  -- Prophet 80% lower band (step 6)
        predicted_upper         DOUBLE PRECISION,  -- Prophet 80% upper band (step 6)
        trend_direction         TEXT,
        model_version           TEXT,
        scored_at               TIMESTAMPTZ DEFAULT NOW()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS warehouse.ml_hashtag_performance (
        hashtag_id              INTEGER REFERENCES warehouse.dim_hashtag(hashtag_id),
        hashtag                 TEXT    NOT NULL,
        total_posts             INTEGER,
        total_impressions       BIGINT,
        total_reach             BIGINT,
        total_engagement        BIGINT,
        avg_engagement_rate     DOUBLE PRECISION,
        total_video_views       BIGINT,
        total_clicks            BIGINT,
        performance_tier        TEXT,
        engagement_lift         DOUBLE PRECISION,
        trend_direction         TEXT,
        posts_last_30d          INTEGER,
        impressions_last_30d    BIGINT,
        top_platform            TEXT,
        top_program             TEXT,
        first_seen_date         DATE,
        last_seen_date          DATE,
        -- Graph features over the hashtag co-occurrence network (step 7):
        pagerank                DOUBLE PRECISION,
        betweenness_centrality  DOUBLE PRECISION,
        community_id            INTEGER,
        community_size          INTEGER,
        community_label         TEXT,
        model_version           TEXT,
        scored_at               TIMESTAMPTZ DEFAULT NOW(),
        PRIMARY KEY (hashtag_id, model_version)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS warehouse.ml_model_runs (
        run_id              TEXT PRIMARY KEY,
        model_name          TEXT NOT NULL,
        model_version       TEXT NOT NULL,
        trained_at          TIMESTAMPTZ DEFAULT NOW(),
        train_n             INTEGER,
        holdout_n           INTEGER,
        holdout_metrics     JSONB,
        train_metrics       JSONB,
        params              JSONB,
        notes               TEXT
    )
    """,
    # ── NLP features per post (step 8) ───────────────────────────────────────
    # One row per post_id holding multilingual sentiment + a 384-dim sentence
    # embedding (JSONB array) + cheap text stats. text_hash drives the cache:
    # if a post's title/description changes, recompute. Lives in staging.* —
    # the silver-layer convention — because it's per-post derived from the
    # cleaned text, not aggregated/projected to the star schema.
    """
    CREATE TABLE IF NOT EXISTS staging.post_nlp_features (
        post_id              TEXT PRIMARY KEY,
        text_hash            TEXT NOT NULL,           -- md5(title || '|' || description)
        -- Cheap text stats
        text_length          INTEGER,
        n_hashtags_in_text   INTEGER,
        n_emojis             INTEGER,
        n_uppercase_runs     INTEGER,                 -- count of [A-Z]{3,} matches
        has_question         BOOLEAN,
        has_exclamation      BOOLEAN,
        has_url              BOOLEAN,
        -- Multilingual sentiment (cardiffnlp/twitter-xlm-roberta-base-sentiment)
        sentiment_label      TEXT,                    -- NEGATIVE / NEUTRAL / POSITIVE
        sentiment_score      DOUBLE PRECISION,        -- signed: -1=NEG, 0=NEU, +1=POS
        sentiment_confidence DOUBLE PRECISION,        -- top softmax proba
        -- Multilingual sentence embedding (paraphrase-multilingual-MiniLM-L12-v2, 384-dim)
        embedding            JSONB,                   -- array of 384 floats
        nlp_model_version    TEXT NOT NULL,
        computed_at          TIMESTAMPTZ DEFAULT NOW()
    )
    """,
    # ── Counterfactual recommendation backtest (step 11) ─────────────────────
    # One row per (model_version, run_id) summarising the analysis.
    # Aggregates a per-post lift table that lives in ml_backtest_posts.
    """
    CREATE TABLE IF NOT EXISTS warehouse.ml_backtest_summary (
        run_id                    TEXT NOT NULL,
        model_version             TEXT NOT NULL,
        n_holdout_posts           INTEGER,
        n_with_recommendation     INTEGER,
        n_with_matched_cohort     INTEGER,
        median_actual_er          DOUBLE PRECISION,
        median_counterfactual_er  DOUBLE PRECISION,
        lift_pp_median            DOUBLE PRECISION,
        lift_pp_p025              DOUBLE PRECISION,
        lift_pp_p975              DOUBLE PRECISION,
        analysis_notes            TEXT,
        scored_at                 TIMESTAMPTZ DEFAULT NOW(),
        PRIMARY KEY (run_id)
    )
    """,
    # Per-post detail for drill-through in Power BI.
    """
    CREATE TABLE IF NOT EXISTS warehouse.ml_backtest_posts (
        run_id                          TEXT NOT NULL,
        model_version                   TEXT NOT NULL,
        post_id                         TEXT NOT NULL,
        platform                        TEXT,
        program                         TEXT,
        published_date                  DATE,
        actual_day                      TEXT,
        actual_hour                     INTEGER,
        actual_er                       DOUBLE PRECISION,
        recommended_day                 TEXT,
        recommended_hour                INTEGER,
        predicted_er_at_recommended     DOUBLE PRECISION,
        counterfactual_er               DOUBLE PRECISION,
        lift_pp                         DOUBLE PRECISION,
        n_matched_cohort                INTEGER,
        scored_at                       TIMESTAMPTZ DEFAULT NOW(),
        PRIMARY KEY (run_id, post_id)
    )
    """,
    # ── Reliability diagram data (step 9) ────────────────────────────────────
    # One row per (model, version, class, bin, method). Power BI plots
    # bin_mean_predicted on X, bin_empirical_freq on Y; perfect calibration
    # is the y=x diagonal. method='raw' vs 'isotonic' lets the dashboard
    # show before/after side by side — the headline screenshot for the
    # thesis chapter on probability calibration.
    """
    CREATE TABLE IF NOT EXISTS warehouse.ml_calibration (
        model_name           TEXT NOT NULL,
        model_version        TEXT NOT NULL,
        class_label          TEXT NOT NULL,  -- e.g. 'HIGH', 'MEDIUM', 'LOW'
        method               TEXT NOT NULL,  -- 'raw' or 'isotonic'
        bin_index            INTEGER NOT NULL,
        bin_mean_predicted   DOUBLE PRECISION,
        bin_empirical_freq   DOUBLE PRECISION,
        bin_n                INTEGER,
        scored_at            TIMESTAMPTZ DEFAULT NOW(),
        PRIMARY KEY (model_name, model_version, class_label, method, bin_index)
    )
    """,
    # ── Feature store (Phase 3b.4) ───────────────────────────────────────────
    # Per-post snapshot of every input feature that went into the model, keyed
    # by (post_id, feature_set_version). Same version key as the daily ML run's
    # model_version, so feature -> prediction provenance is a single JOIN.
    #
    # Two reasons this exists:
    #   1. Reproducibility — re-train any model on the exact feature values
    #      used at any historical point in time without re-running NLP /
    #      feature engineering. The wide schema makes audit trivial in
    #      Power BI (no JSONB unwrapping required).
    #   2. Drift detection — the warehouse.ml_drift_log table queries this
    #      table for baseline vs current distributions. Wide columns mean
    #      PSI/KS can be computed per-column in plain SQL.
    #
    # Categorical columns are stored as raw strings (NOT one-hot) — one-hot
    # is a transform artifact, while the raw category is what drifts.
    # Drift over one-hot would also explode the column count on new categories.
    """
    CREATE TABLE IF NOT EXISTS warehouse.features_post (
        post_id               TEXT NOT NULL,
        feature_set_version   TEXT NOT NULL,
        computed_at           TIMESTAMPTZ DEFAULT NOW(),
        -- Raw categorical (drift via cardinality distribution)
        platform              TEXT,
        program               TEXT,
        category              TEXT,
        season                TEXT,
        content_language      TEXT,
        -- Raw time features (drift via PSI on discrete distributions)
        published_hour        INTEGER,
        day_num               INTEGER,
        is_weekend            BOOLEAN,
        -- Raw volume features (drift signals platform-level changes)
        impressions           BIGINT,
        video_views           BIGINT,
        -- Raw NLP stats (content-shape drift)
        text_length           INTEGER,
        n_hashtags_in_text    INTEGER,
        n_emojis              INTEGER,
        n_uppercase_runs      INTEGER,
        has_question          BOOLEAN,
        has_exclamation       BOOLEAN,
        has_url               BOOLEAN,
        sentiment_score       DOUBLE PRECISION,
        sentiment_confidence  DOUBLE PRECISION,
        -- PCA embedding components (semantic drift)
        emb_pca_0             DOUBLE PRECISION,
        emb_pca_1             DOUBLE PRECISION,
        emb_pca_2             DOUBLE PRECISION,
        emb_pca_3             DOUBLE PRECISION,
        emb_pca_4             DOUBLE PRECISION,
        PRIMARY KEY (post_id, feature_set_version)
    )
    """,
    # ── Drift monitoring log (Phase 3b.4) ────────────────────────────────────
    # One row per (drift_run_id, feature_name). Each daily ML run computes
    # drift for every monitored feature against the fixed baseline (the FIRST
    # feature_set_version persisted to features_post). Severity bands per the
    # standard PSI thresholds: <0.10 stable, 0.10-0.25 minor, >0.25 significant.
    # Categorical features use chi-square instead of PSI/KS — PSI on a fast-
    # moving categorical (e.g. program with new shows added) overstates drift
    # because new categories get binned at zero-baseline.
    """
    CREATE TABLE IF NOT EXISTS warehouse.ml_drift_log (
        drift_run_id          TEXT NOT NULL,        -- UUID per drift check
        computed_at           TIMESTAMPTZ DEFAULT NOW(),
        baseline_version      TEXT NOT NULL,        -- features_post.feature_set_version
        current_version       TEXT NOT NULL,        -- features_post.feature_set_version
        feature_name          TEXT NOT NULL,
        feature_type          TEXT NOT NULL,        -- 'numeric' | 'categorical'
        baseline_n            INTEGER,
        current_n             INTEGER,
        psi                   DOUBLE PRECISION,     -- NULL for categorical
        ks_statistic          DOUBLE PRECISION,     -- NULL for categorical
        ks_pvalue             DOUBLE PRECISION,     -- NULL for categorical
        chi2_statistic        DOUBLE PRECISION,     -- NULL for numeric
        chi2_pvalue           DOUBLE PRECISION,     -- NULL for numeric
        drift_severity        TEXT,                 -- 'stable' | 'minor' | 'significant'
        notes                 JSONB,                -- e.g. {"new_categories": [...]}
        PRIMARY KEY (drift_run_id, feature_name)
    )
    """,
]


# Idempotent ALTERs — append-only. Subsequent commits add columns here.
#
# Migration 1 (2026-05) — composite (post_id, model_version) PK + `split` column
#   The previous etl/ml_predictions.py used `post_id` as a single-column PK and
#   TRUNCATE-d on every run. The new design keeps history: each model_version
#   gets its own row per post, so we can backtest "what did last week's model
#   predict for this post?". The migration:
#     1. Adds `split` column (train / holdout)
#     2. Wipes the (small, in-sample-trained) existing rows — they're invalid
#        anyway because the OLD pipeline scored on the training set
#     3. Replaces the single-column PK with the composite one
#     4. Sets model_version NOT NULL
#   Wrapped in DO blocks that skip if the new schema is already in place.

_MIGRATION_COMPOSITE_PK_TEMPLATE = """
DO $$
BEGIN
    -- Skip if already migrated (composite PK already present)
    IF EXISTS (
        SELECT 1
        FROM pg_constraint c
        JOIN pg_class t ON t.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'warehouse'
          AND t.relname = '{table}'
          AND c.contype = 'p'
          AND array_length(c.conkey, 1) = 2
    ) THEN
        RAISE NOTICE '[migration] {table}: composite PK already present, skipping';
    ELSE
        RAISE NOTICE '[migration] {table}: upgrading to composite (post_id, model_version) PK';
        {pre_alter}
        TRUNCATE TABLE warehouse.{table};
        ALTER TABLE warehouse.{table}
            DROP CONSTRAINT IF EXISTS {table}_pkey;
        ALTER TABLE warehouse.{table}
            ALTER COLUMN model_version SET NOT NULL;
        ALTER TABLE warehouse.{table}
            ADD PRIMARY KEY ({pk_cols});
    END IF;
END $$;
"""

ML_MIGRATIONS: list[str] = [
    # ── ml_engagement_predictions: + split column, composite PK ──────────────
    _MIGRATION_COMPOSITE_PK_TEMPLATE.format(
        table="ml_engagement_predictions",
        pre_alter="ALTER TABLE warehouse.ml_engagement_predictions "
                  "ADD COLUMN IF NOT EXISTS split TEXT;",
        pk_cols="post_id, model_version",
    ),
    # ── ml_engagement_predictions: conformal prediction intervals (step 4) ──
    "ALTER TABLE warehouse.ml_engagement_predictions "
    "ADD COLUMN IF NOT EXISTS predicted_lower DOUBLE PRECISION",
    "ALTER TABLE warehouse.ml_engagement_predictions "
    "ADD COLUMN IF NOT EXISTS predicted_upper DOUBLE PRECISION",
    "ALTER TABLE warehouse.ml_engagement_predictions "
    "ADD COLUMN IF NOT EXISTS conformal_alpha DOUBLE PRECISION",
    # ── ml_engagement_predictions: SHAP top-K features (step 10) ─────────────
    "ALTER TABLE warehouse.ml_engagement_predictions "
    "ADD COLUMN IF NOT EXISTS shap_top_features JSONB",
    # ── ml_trend_forecast: Prophet prediction intervals (step 6) ─────────────
    "ALTER TABLE warehouse.ml_trend_forecast "
    "ADD COLUMN IF NOT EXISTS predicted_lower DOUBLE PRECISION",
    "ALTER TABLE warehouse.ml_trend_forecast "
    "ADD COLUMN IF NOT EXISTS predicted_upper DOUBLE PRECISION",
    # ── ml_performance_labels: + split column, composite PK ──────────────────
    _MIGRATION_COMPOSITE_PK_TEMPLATE.format(
        table="ml_performance_labels",
        pre_alter="ALTER TABLE warehouse.ml_performance_labels "
                  "ADD COLUMN IF NOT EXISTS split TEXT;",
        pk_cols="post_id, model_version",
    ),
    # ── ml_performance_labels: calibrated probabilities (step 9) ─────────────
    "ALTER TABLE warehouse.ml_performance_labels "
    "ADD COLUMN IF NOT EXISTS raw_proba JSONB",
    "ALTER TABLE warehouse.ml_performance_labels "
    "ADD COLUMN IF NOT EXISTS calibrated_proba JSONB",
    # ── ml_anomaly_flags: composite PK only (no new columns yet) ─────────────
    _MIGRATION_COMPOSITE_PK_TEMPLATE.format(
        table="ml_anomaly_flags",
        pre_alter="",
        pk_cols="post_id, model_version",
    ),
    # ── ml_anomaly_flags: residual-based fields (step 5) ─────────────────────
    "ALTER TABLE warehouse.ml_anomaly_flags "
    "ADD COLUMN IF NOT EXISTS actual_engagement DOUBLE PRECISION",
    "ALTER TABLE warehouse.ml_anomaly_flags "
    "ADD COLUMN IF NOT EXISTS expected_engagement DOUBLE PRECISION",
    "ALTER TABLE warehouse.ml_anomaly_flags "
    "ADD COLUMN IF NOT EXISTS residual DOUBLE PRECISION",
    "ALTER TABLE warehouse.ml_anomaly_flags "
    "ADD COLUMN IF NOT EXISTS residual_zscore DOUBLE PRECISION",
    "ALTER TABLE warehouse.ml_anomaly_flags "
    "ADD COLUMN IF NOT EXISTS anomaly_category TEXT",
    # ── ml_hashtag_performance: composite PK on (hashtag_id, model_version) ──
    _MIGRATION_COMPOSITE_PK_TEMPLATE.format(
        table="ml_hashtag_performance",
        pre_alter="",
        pk_cols="hashtag_id, model_version",
    ),
    # ── ml_hashtag_performance: graph features (step 7) ──────────────────────
    "ALTER TABLE warehouse.ml_hashtag_performance "
    "ADD COLUMN IF NOT EXISTS pagerank DOUBLE PRECISION",
    "ALTER TABLE warehouse.ml_hashtag_performance "
    "ADD COLUMN IF NOT EXISTS betweenness_centrality DOUBLE PRECISION",
    "ALTER TABLE warehouse.ml_hashtag_performance "
    "ADD COLUMN IF NOT EXISTS community_id INTEGER",
    "ALTER TABLE warehouse.ml_hashtag_performance "
    "ADD COLUMN IF NOT EXISTS community_size INTEGER",
    "ALTER TABLE warehouse.ml_hashtag_performance "
    "ADD COLUMN IF NOT EXISTS community_label TEXT",
    # ── Drop orphans left over from the pre-Phase-3a monolith ───────────────
    # warehouse.ml_predictions  — was a single combined predictions table.
    #   Phase 3a (commits b0a16f0..54e3729) split it into three separate
    #   tables: ml_engagement_predictions, ml_performance_labels,
    #   ml_anomaly_flags. The old table was never dropped, so it lingers
    #   in pgAdmin / Power BI / schema browsers with 0 rows and confuses
    #   downstream consumers ("why is this table empty?").
    # warehouse.ml_features     — was a pre-computed feature snapshot table.
    #   The Phase 3a FeaturePipeline (etl/ml/features.py) computes features
    #   in-memory on every run; nothing writes to this table anymore.
    #   Last populated with ~49 stale rows from a long-defunct pipeline.
    # Both are safe to drop: no code reads from or writes to them.
    "DROP TABLE IF EXISTS warehouse.ml_predictions",
    "DROP TABLE IF EXISTS warehouse.ml_features",
]


ML_INDEXES = [
    "CREATE INDEX IF NOT EXISTS idx_ml_eng_pred_date    ON warehouse.ml_engagement_predictions(published_date)",
    "CREATE INDEX IF NOT EXISTS idx_ml_eng_pred_version ON warehouse.ml_engagement_predictions(model_version)",
    "CREATE INDEX IF NOT EXISTS idx_ml_perf_date        ON warehouse.ml_performance_labels(published_date)",
    "CREATE INDEX IF NOT EXISTS idx_ml_anom_date        ON warehouse.ml_anomaly_flags(published_date)",
    "CREATE INDEX IF NOT EXISTS idx_ml_trend_fcdate     ON warehouse.ml_trend_forecast(forecast_date)",
    "CREATE INDEX IF NOT EXISTS idx_ml_runs_model       ON warehouse.ml_model_runs(model_name, trained_at)",
    "CREATE INDEX IF NOT EXISTS idx_ml_calib_model      ON warehouse.ml_calibration(model_name, model_version)",
    "CREATE INDEX IF NOT EXISTS idx_nlp_features_hash   ON staging.post_nlp_features(text_hash)",
    "CREATE INDEX IF NOT EXISTS idx_nlp_features_model  ON staging.post_nlp_features(nlp_model_version)",
    "CREATE INDEX IF NOT EXISTS idx_backtest_model      ON warehouse.ml_backtest_summary(model_version)",
    "CREATE INDEX IF NOT EXISTS idx_backtest_posts_run  ON warehouse.ml_backtest_posts(run_id)",
    # Phase 3b.4 — feature store + drift log
    "CREATE INDEX IF NOT EXISTS idx_features_post_version ON warehouse.features_post(feature_set_version)",
    "CREATE INDEX IF NOT EXISTS idx_drift_log_current     ON warehouse.ml_drift_log(current_version)",
    "CREATE INDEX IF NOT EXISTS idx_drift_log_severity    ON warehouse.ml_drift_log(drift_severity)",
]
