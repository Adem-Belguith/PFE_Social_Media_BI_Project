"""
Feature engineering — fit ONCE on training data, reuse at score time.

Why this is a class, not a function
-----------------------------------
The previous monolithic implementation called `engineer_features()` on every
DataFrame independently. Each call built a NEW `LabelEncoder` per categorical
column. So at training time `platform="LinkedIn"` might encode to integer 2,
but at scoring time (different DataFrame, different label set) the same string
could encode to integer 1. The mismatch was silent and produced subtly wrong
predictions.

The fix is to treat feature engineering as a stateful object:

    feat = FeaturePipeline().fit(train_df)
    X_train = feat.transform(train_df)
    X_test  = feat.transform(test_df)   # uses the SAME encoder mappings
    X_all   = feat.transform(full_df)   # for warehouse scoring

We use sklearn's OneHotEncoder with `handle_unknown="ignore"` so a category
unseen at training time (e.g. a new platform appearing after deploy) produces
an all-zero vector rather than a runtime error.

Cyclical encoding (hour_sin / hour_cos, month_sin / month_cos) preserves the
fact that hour 23 is adjacent to hour 0 — critical for "best time to post"
analyses, since otherwise the model treats midnight and 11pm as far apart.
"""

from __future__ import annotations

import logging

import numpy as np
import pandas as pd
from sklearn.preprocessing import OneHotEncoder

log = logging.getLogger(__name__)


DAY_ORDER = {
    "Monday": 0, "Tuesday": 1, "Wednesday": 2, "Thursday": 3,
    "Friday": 4, "Saturday": 5, "Sunday": 6,
}


class FeaturePipeline:
    """Fit-once feature transformer for the engagement / impressions / performance models.

    Output is a pandas DataFrame (NOT a numpy array) so downstream code can
    select columns by name for model-specific feature subsets.

    Three property accessors expose curated feature subsets:
        - `cyclical_features`     time / cyclical encodings only
        - `metadata_features`     cyclical + categorical (no volume leakage)
        - `all_features`          metadata + volume columns
    """

    # Numeric features derived in-line from date/time columns
    CYCLICAL_NUMERIC = [
        "hour_sin", "hour_cos",
        "month_sin", "month_cos",
        "day_num",
        "is_weekend_int",
    ]

    # Volume features — DO NOT use these when predicting volume itself
    VOLUME_NUMERIC = ["impressions", "video_views"]

    # Categorical features (one-hot encoded)
    CATEGORICAL = ["platform", "program", "category", "season", "content_language"]

    def __init__(self) -> None:
        self._encoder = OneHotEncoder(handle_unknown="ignore", sparse_output=False)
        self._cat_columns: list[str] | None = None
        self._fitted = False

    # ── derived columns ──────────────────────────────────────────────────────
    @staticmethod
    def _add_derived(df: pd.DataFrame) -> pd.DataFrame:
        out = df.copy()
        out["hour_sin"] = np.sin(2 * np.pi * out["published_hour"] / 24)
        out["hour_cos"] = np.cos(2 * np.pi * out["published_hour"] / 24)
        out["month_sin"] = np.sin(2 * np.pi * out["month"] / 12)
        out["month_cos"] = np.cos(2 * np.pi * out["month"] / 12)
        out["day_num"] = out["day_of_week"].map(DAY_ORDER).fillna(0).astype(int)
        if "is_weekend" in out.columns:
            out["is_weekend_int"] = out["is_weekend"].astype(int)
        else:
            out["is_weekend_int"] = 0
        return out

    # ── fit / transform API ──────────────────────────────────────────────────
    def fit(self, df: pd.DataFrame) -> FeaturePipeline:
        prepared = self._add_derived(df)
        cat_data = prepared[self.CATEGORICAL].fillna("Unknown").astype(str)
        self._encoder.fit(cat_data)
        self._cat_columns = list(self._encoder.get_feature_names_out(self.CATEGORICAL))
        self._fitted = True
        log.info(
            f"[features] fitted on {len(df):,} rows — "
            f"{len(self._cat_columns)} one-hot columns, "
            f"{len(self.CYCLICAL_NUMERIC) + len(self.VOLUME_NUMERIC)} numeric"
        )
        return self

    def transform(self, df: pd.DataFrame) -> pd.DataFrame:
        if not self._fitted:
            raise RuntimeError("FeaturePipeline.fit() must be called before transform().")

        prepared = self._add_derived(df)

        cat_data = prepared[self.CATEGORICAL].fillna("Unknown").astype(str)
        cat_arr = self._encoder.transform(cat_data)
        cat_df = pd.DataFrame(cat_arr, columns=self._cat_columns, index=prepared.index)

        num_cols = self.CYCLICAL_NUMERIC + self.VOLUME_NUMERIC
        num_df = prepared[num_cols].fillna(0).astype(float)

        return pd.concat([num_df, cat_df], axis=1)

    def fit_transform(self, df: pd.DataFrame) -> pd.DataFrame:
        return self.fit(df).transform(df)

    # ── curated feature subsets ──────────────────────────────────────────────
    @property
    def cyclical_features(self) -> list[str]:
        if not self._fitted:
            raise RuntimeError("FeaturePipeline not fitted yet.")
        return list(self.CYCLICAL_NUMERIC)

    @property
    def metadata_features(self) -> list[str]:
        """Feature columns safe for predicting volume metrics (no leakage)."""
        if not self._fitted:
            raise RuntimeError("FeaturePipeline not fitted yet.")
        return self.CYCLICAL_NUMERIC + list(self._cat_columns)

    @property
    def all_features(self) -> list[str]:
        if not self._fitted:
            raise RuntimeError("FeaturePipeline not fitted yet.")
        return self.CYCLICAL_NUMERIC + self.VOLUME_NUMERIC + list(self._cat_columns)
