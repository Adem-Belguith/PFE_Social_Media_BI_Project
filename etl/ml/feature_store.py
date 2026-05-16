"""
Feature store — persists every feature value seen by the ML pipeline.

Lives in `warehouse.features_post` (wide schema, one column per feature).
Called by the runner right after the FeaturePipeline transforms the full
post DataFrame, so the snapshot captures EXACTLY what the model saw.

Why a separate table (vs reading from staging on demand):
  1. Reproducibility — re-train any model on the exact feature values
     used at any historical point in time. Inputs to FeaturePipeline
     can change as the cleaning rules evolve; this table is the contract.
  2. Drift monitoring — etl/ml/drift.py queries this table for baseline
     vs current distributions. Storing raw categoricals (NOT one-hot)
     means new categories don't break the schema.

Schema design notes:
  - Categorical columns are RAW STRINGS, not one-hot. The one-hot encoding
    is a transform artifact done at the model boundary; what drifts is the
    raw category distribution.
  - PCA components ARE stored (even though they're transforms) because
    they're what the engagement model actually sees, and we want semantic
    drift detection on them.
  - feature_set_version = model_version of the run that produced these
    features. Keeping them aligned means feature → prediction provenance
    is a single JOIN.
"""

from __future__ import annotations

import logging

import numpy as np
import pandas as pd

from etl.db import execute_values
from etl.ml.features import DAY_ORDER

log = logging.getLogger(__name__)


# Column order must match the INSERT statement below.
_FEATURE_COLUMNS: tuple[str, ...] = (
    "post_id",
    "feature_set_version",
    # categorical (raw)
    "platform",
    "program",
    "category",
    "season",
    "content_language",
    # time
    "published_hour",
    "day_num",
    "is_weekend",
    # volume
    "impressions",
    "video_views",
    # NLP stats
    "text_length",
    "n_hashtags_in_text",
    "n_emojis",
    "n_uppercase_runs",
    "has_question",
    "has_exclamation",
    "has_url",
    "sentiment_score",
    "sentiment_confidence",
    # PCA embedding components
    "emb_pca_0",
    "emb_pca_1",
    "emb_pca_2",
    "emb_pca_3",
    "emb_pca_4",
)


# Columns we expect on the joined DataFrame (raw_df + nlp + PCA from
# FeaturePipeline). If any are missing they default to NULL — graceful
# rather than KeyError, since e.g. video_views can be absent for image-only
# posts and NLP fields are absent if the NLP step was skipped.
_NUMERIC_INT_COLS = (
    "published_hour", "day_num",
    "impressions", "video_views",
    "text_length", "n_hashtags_in_text", "n_emojis", "n_uppercase_runs",
)
_BOOLEAN_COLS = ("is_weekend", "has_question", "has_exclamation", "has_url")
_FLOAT_COLS = (
    "sentiment_score", "sentiment_confidence",
    "emb_pca_0", "emb_pca_1", "emb_pca_2", "emb_pca_3", "emb_pca_4",
)


def _coerce_row(row: pd.Series, feature_set_version: str) -> tuple:
    """Build a single tuple in _FEATURE_COLUMNS order, handling missing
    columns and NaN -> None for Postgres NULL."""
    out: list = [row.get("post_id"), feature_set_version]

    for col in _FEATURE_COLUMNS[2:]:
        val = row.get(col, None)
        if val is None:
            out.append(None)
            continue
        # Pandas NaN — for both numerics and object types.
        if isinstance(val, float) and np.isnan(val):
            out.append(None)
            continue
        if col in _NUMERIC_INT_COLS:
            try:
                out.append(int(val))
            except (TypeError, ValueError):
                out.append(None)
        elif col in _BOOLEAN_COLS:
            out.append(bool(val))
        elif col in _FLOAT_COLS:
            try:
                out.append(float(val))
            except (TypeError, ValueError):
                out.append(None)
        else:
            # Strings — strip and treat empty as NULL so drift on
            # platform doesn't treat "" as a category.
            s = str(val).strip()
            out.append(s if s else None)

    return tuple(out)


def persist_features(
    conn,
    *,
    raw_df: pd.DataFrame,
    transformed_df: pd.DataFrame,
    feature_set_version: str,
) -> int:
    """Snapshot the feature values for every post in raw_df to
    warehouse.features_post.

    Parameters
    ----------
    conn
        psycopg2 connection (caller owns commit/rollback).
    raw_df
        The DataFrame loaded by data.load_fact_data — has the raw
        categorical strings + NLP stats + identifiers.
    transformed_df
        The FeaturePipeline.transform() output for the same posts —
        provides the PCA columns (emb_pca_0 .. emb_pca_4). Rows must
        be aligned to raw_df by index.
    feature_set_version
        Same as the run's model_version. One snapshot per (post, version).

    Returns
    -------
    int
        Number of feature rows upserted.
    """
    if raw_df is None or len(raw_df) == 0:
        log.info("[feature_store] raw_df is empty — nothing to persist")
        return 0

    # Merge PCA columns from transformed_df onto raw_df by index. We do
    # NOT mutate raw_df — caller may keep using it.
    pca_cols = [c for c in transformed_df.columns if c.startswith("emb_pca_")]
    merged = raw_df.copy()
    for c in pca_cols:
        merged[c] = transformed_df[c].values

    # day_num is derived inside FeaturePipeline._add_derived from the
    # day_of_week string. raw_df doesn't have it, so compute here using
    # the same mapping (DAY_ORDER) so feature_store rows stay aligned
    # with what the model actually saw.
    if "day_num" not in merged.columns and "day_of_week" in merged.columns:
        merged["day_num"] = merged["day_of_week"].map(DAY_ORDER).fillna(0).astype(int)

    rows: list[tuple] = [
        _coerce_row(merged.iloc[i], feature_set_version)
        for i in range(len(merged))
    ]

    sql = f"""
        INSERT INTO warehouse.features_post (
            {', '.join(_FEATURE_COLUMNS)}
        )
        VALUES %s
        ON CONFLICT (post_id, feature_set_version) DO UPDATE SET
            computed_at          = NOW(),
            platform             = EXCLUDED.platform,
            program              = EXCLUDED.program,
            category             = EXCLUDED.category,
            season               = EXCLUDED.season,
            content_language     = EXCLUDED.content_language,
            published_hour       = EXCLUDED.published_hour,
            day_num              = EXCLUDED.day_num,
            is_weekend           = EXCLUDED.is_weekend,
            impressions          = EXCLUDED.impressions,
            video_views          = EXCLUDED.video_views,
            text_length          = EXCLUDED.text_length,
            n_hashtags_in_text   = EXCLUDED.n_hashtags_in_text,
            n_emojis             = EXCLUDED.n_emojis,
            n_uppercase_runs     = EXCLUDED.n_uppercase_runs,
            has_question         = EXCLUDED.has_question,
            has_exclamation      = EXCLUDED.has_exclamation,
            has_url              = EXCLUDED.has_url,
            sentiment_score      = EXCLUDED.sentiment_score,
            sentiment_confidence = EXCLUDED.sentiment_confidence,
            emb_pca_0            = EXCLUDED.emb_pca_0,
            emb_pca_1            = EXCLUDED.emb_pca_1,
            emb_pca_2            = EXCLUDED.emb_pca_2,
            emb_pca_3            = EXCLUDED.emb_pca_3,
            emb_pca_4            = EXCLUDED.emb_pca_4
    """

    execute_values(conn, sql, rows, page_size=500)
    conn.commit()

    log.info(
        f"[feature_store] persisted {len(rows):,} feature rows "
        f"to warehouse.features_post @ feature_set_version={feature_set_version}"
    )
    return len(rows)


def get_baseline_version(conn) -> str | None:
    """Return the EARLIEST feature_set_version in warehouse.features_post.

    The baseline is *fixed* — the first snapshot ever taken is the reference
    distribution forever. Drift is measured against this anchor rather than
    a rolling window, so a slow distribution shift over months still surfaces
    instead of being absorbed by a moving baseline.

    Returns None if features_post is empty (first run — drift check skipped).
    """
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT MIN(feature_set_version) FROM warehouse.features_post"
        )
        result = cur.fetchone()
        return result[0] if result else None
    finally:
        cur.close()


def list_versions(conn) -> list[str]:
    """All feature_set_versions ever persisted, oldest first. Diagnostic."""
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT DISTINCT feature_set_version "
            "FROM warehouse.features_post "
            "ORDER BY feature_set_version"
        )
        return [r[0] for r in cur.fetchall()]
    finally:
        cur.close()
