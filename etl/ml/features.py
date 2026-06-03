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

NLP features (step 8)
---------------------
When `staging.post_nlp_features` is populated, the loader exposes:
    - text stats (text_length, n_hashtags_in_text, ...)
    - sentiment (sentiment_score, sentiment_confidence)
    - the raw 384-dim multilingual sentence embedding as a JSON string

We fit a PCA(n_components=5) on the TRAINING embeddings only and project
all rows down to 5 numeric columns (emb_pca_0..4). Fitting PCA on train
only prevents holdout leakage into the projection basis. Rows with a
NULL embedding (post never NLP-scored) get a zero vector — the engagement
model treats this as "no NLP signal" rather than crashing.
"""

from __future__ import annotations

import json
import logging

import numpy as np
import pandas as pd
from sklearn.decomposition import PCA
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

    Property accessors expose curated feature subsets:
        - `cyclical_features`     time / cyclical encodings only
        - `metadata_features`     cyclical + categorical (no volume leakage)
        - `nlp_features`          NLP-derived numeric (stats + sentiment + PCA)
        - `all_features`          metadata + volume + NLP
    """

    # Numeric features derived in-line from date/time columns
    # (A recency `time_index` feature was trialled 2026-06 to let the model see
    # the linear drift; it barely moved performance (+0.3pp) but tanked the
    # regressors — impressions R² 0.74->0.53 — because the future test months
    # fall beyond the training range and trees can't extrapolate. Reverted.)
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

    # NLP features — present when staging.post_nlp_features has rows for the
    # post. Cheap stats + sentiment + a few PCA components of the multilingual
    # sentence embedding. NaNs handled via fillna(0) at transform time.
    NLP_NUMERIC_STATS = [
        "text_length", "n_hashtags_in_text", "n_emojis", "n_uppercase_runs",
        "has_question_int", "has_exclamation_int", "has_url_int",
        "sentiment_score", "sentiment_confidence",
    ]
    NLP_PCA_DIM = 5
    EMBEDDING_DIM = 384  # paraphrase-multilingual-MiniLM-L12-v2

    def __init__(self) -> None:
        self._encoder = OneHotEncoder(handle_unknown="ignore", sparse_output=False)
        self._cat_columns: list[str] | None = None
        self._pca: PCA | None = None
        self._has_nlp: bool = False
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
        # NLP booleans -> int (0/1). Defaults to 0 if missing.
        for src, dst in [("has_question", "has_question_int"),
                         ("has_exclamation", "has_exclamation_int"),
                         ("has_url", "has_url_int")]:
            if src in out.columns:
                out[dst] = out[src].fillna(False).astype(int)
            else:
                out[dst] = 0
        return out

    @classmethod
    def _parse_embeddings(cls, df: pd.DataFrame) -> np.ndarray:
        """JSON-string column -> (n, 384) float matrix. Missing rows -> zeros."""
        if "nlp_embedding_json" not in df.columns:
            return np.zeros((len(df), cls.EMBEDDING_DIM), dtype=float)
        out = np.zeros((len(df), cls.EMBEDDING_DIM), dtype=float)
        for i, raw in enumerate(df["nlp_embedding_json"].to_numpy()):
            if raw is None or (isinstance(raw, float) and np.isnan(raw)):
                continue
            try:
                vec = json.loads(raw) if isinstance(raw, str) else raw
                arr = np.asarray(vec, dtype=float)
                if arr.shape == (cls.EMBEDDING_DIM,):
                    out[i] = arr
            except (json.JSONDecodeError, TypeError, ValueError):
                # Malformed embedding for this row -> leave as zeros.
                pass
        return out

    # ── fit / transform API ──────────────────────────────────────────────────
    def fit(self, df: pd.DataFrame) -> FeaturePipeline:
        prepared = self._add_derived(df)
        cat_data = prepared[self.CATEGORICAL].fillna("Unknown").astype(str)
        self._encoder.fit(cat_data)
        self._cat_columns = list(self._encoder.get_feature_names_out(self.CATEGORICAL))

        # NLP PCA — fit only if at least one row in the training set has a
        # non-zero embedding. Zero-row training (e.g. tests) skips PCA.
        emb_matrix = self._parse_embeddings(prepared)
        non_zero_rows = (np.abs(emb_matrix).sum(axis=1) > 0)
        if non_zero_rows.sum() >= self.NLP_PCA_DIM + 1:
            self._pca = PCA(n_components=self.NLP_PCA_DIM, random_state=42)
            self._pca.fit(emb_matrix[non_zero_rows])
            self._has_nlp = True
            ev = self._pca.explained_variance_ratio_
            log.info(
                f"[features] PCA({self.NLP_PCA_DIM}) fit on {int(non_zero_rows.sum()):,} "
                f"embeddings — explained variance ratio = "
                f"[{', '.join(f'{v:.3f}' for v in ev)}], total {ev.sum():.3f}"
            )
        else:
            self._pca = None
            self._has_nlp = False
            log.info("[features] no NLP embeddings in training data — PCA skipped")

        self._fitted = True
        log.info(
            f"[features] fitted on {len(df):,} rows — "
            f"{len(self._cat_columns)} one-hot columns, "
            f"{len(self.CYCLICAL_NUMERIC) + len(self.VOLUME_NUMERIC)} numeric, "
            f"{len(self.NLP_NUMERIC_STATS) + (self.NLP_PCA_DIM if self._has_nlp else 0)} NLP"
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

        # NLP stats (always emit, fill missing with 0).
        nlp_stats_data = {}
        for col in self.NLP_NUMERIC_STATS:
            if col in prepared.columns:
                nlp_stats_data[col] = prepared[col].fillna(0).astype(float).to_numpy()
            else:
                nlp_stats_data[col] = np.zeros(len(prepared), dtype=float)
        nlp_stats_df = pd.DataFrame(nlp_stats_data, index=prepared.index)

        # NLP PCA — apply fitted PCA, or zeros if no PCA was fit.
        if self._has_nlp and self._pca is not None:
            emb_matrix = self._parse_embeddings(prepared)
            pca_arr = self._pca.transform(emb_matrix)
            pca_cols = [f"emb_pca_{i}" for i in range(self.NLP_PCA_DIM)]
            pca_df = pd.DataFrame(pca_arr, columns=pca_cols, index=prepared.index)
        else:
            pca_cols = [f"emb_pca_{i}" for i in range(self.NLP_PCA_DIM)]
            pca_df = pd.DataFrame(
                np.zeros((len(prepared), self.NLP_PCA_DIM)),
                columns=pca_cols, index=prepared.index,
            )

        return pd.concat([num_df, cat_df, nlp_stats_df, pca_df], axis=1)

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
        """Feature columns safe for predicting volume metrics (no leakage).

        Excludes volume columns AND NLP features — NLP could leak indirectly
        if you're predicting impressions and viral posts have distinctive text.
        Keep this subset conservative.
        """
        if not self._fitted:
            raise RuntimeError("FeaturePipeline not fitted yet.")
        return self.CYCLICAL_NUMERIC + list(self._cat_columns)

    @property
    def nlp_features(self) -> list[str]:
        """NLP-derived numeric columns (stats + sentiment + PCA components)."""
        if not self._fitted:
            raise RuntimeError("FeaturePipeline not fitted yet.")
        pca_cols = [f"emb_pca_{i}" for i in range(self.NLP_PCA_DIM)]
        return list(self.NLP_NUMERIC_STATS) + pca_cols

    @property
    def all_features(self) -> list[str]:
        if not self._fitted:
            raise RuntimeError("FeaturePipeline not fitted yet.")
        pca_cols = [f"emb_pca_{i}" for i in range(self.NLP_PCA_DIM)]
        return (
            self.CYCLICAL_NUMERIC
            + self.VOLUME_NUMERIC
            + list(self._cat_columns)
            + list(self.NLP_NUMERIC_STATS)
            + pca_cols
        )
