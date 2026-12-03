"""
SHAP per-prediction explanations.

Phase 3a step 10.

What this gives you
-------------------
For every scored post, a `shap_top_features` JSONB blob shaped like:

    {
      "base_value": 0.0419,
      "top_features": [
        {"name": "platform_Instagram", "value": 1.0, "shap":  0.0152},
        {"name": "day_num",            "value": 4.0, "shap": -0.0081},
        {"name": "program_TechTalk",   "value": 1.0, "shap":  0.0053},
        ...
      ]
    }

Read as:
  "The model's average prediction across the training set was 0.0419.
   For this post, posting on Instagram pushed the prediction up by
   0.0152, posting on a Friday (day_num=4) pulled it down by 0.0081, ..."

That single payload turns "the model predicted 0.07" into a paragraph
of business reasoning. Power BI renders it as a per-post bar chart on
the drill-through page; the thesis chapter on model interpretability
writes itself.

Why TreeSHAP
------------
Standard SHAP via Kernel/Sampling explainers is O(2^n_features) and
therefore prohibitive on the 30-column engineered feature space across
~2k posts. TreeSHAP is the polynomial-time exact algorithm published by
Lundberg et al. (2018) specifically for additive tree ensembles
(LightGBM/XGBoost/sklearn RF). On a fitted LightGBM with ~400 trees and
~30 features, the full SHAP matrix for 2k posts computes in well under
a second.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import numpy as np
import shap

log = logging.getLogger(__name__)

# One-hot prefixes produced by the FeaturePipeline: each is one business
# attribute (the post's platform, programme...) spread over one column per value.
ONE_HOT_PREFIXES = ("platform_", "program_", "category_", "season_", "content_language_")
# Cyclical encodings split one attribute over a sin and a cos column.
PAIRED_COLUMNS = {"hour_cos": "hour_sin", "month_cos": "month_sin"}


def group_contributions(row: np.ndarray, shap_row: np.ndarray, feature_names: list[str]) -> dict[str, float]:
    """Merge one row's per-column SHAP values into one value per business attribute.

    Without this, a LinkedIn post could list "platform_Instagram" as a driver:
    the model's credit for the post *not* being on Instagram, which reads as if
    it were. SHAP values are additive, so summing a group's columns is exact.
    A merged one-hot group is named after the column that is set for this post
    (e.g. "platform_LinkedIn"), or the bare attribute if none is set; a sin/cos
    pair is named after its sin column.
    """
    active: dict[str, str] = {}
    for name, x in zip(feature_names, row, strict=True):
        for prefix in ONE_HOT_PREFIXES:
            if name.startswith(prefix) and float(x) == 1.0:
                active[prefix] = name
    grouped: dict[str, float] = {}
    for name, val in zip(feature_names, shap_row, strict=True):
        key = PAIRED_COLUMNS.get(name, name)
        for prefix in ONE_HOT_PREFIXES:
            if name.startswith(prefix):
                key = active.get(prefix, prefix.rstrip("_"))
                break
        grouped[key] = grouped.get(key, 0.0) + float(val)
    return grouped


def compute_shap_top_features(
    base_model: Any,
    X: np.ndarray,
    feature_names: list[str],
    top_k: int = 5,
) -> list[str]:
    """Return one JSON string per row in X, holding base_value + top_k features.

    The returned strings are JSON-serialised so they can be inserted into
    a JSONB column directly. Top-K features are ranked by |shap_value|
    descending; sign of shap is preserved so the dashboard knows direction.
    """
    explainer = shap.TreeExplainer(base_model)
    shap_values = explainer.shap_values(X)

    # TreeExplainer.expected_value is a scalar for single-output regression.
    base_value = float(np.asarray(explainer.expected_value).item())

    n_samples = X.shape[0]
    col = {name: j for j, name in enumerate(feature_names)}
    out: list[str] = []
    for i in range(n_samples):
        grouped = group_contributions(X[i], shap_values[i], feature_names)
        top = sorted(grouped.items(), key=lambda kv: abs(kv[1]), reverse=True)[:top_k]
        payload = {
            "base_value": base_value,
            "top_features": [
                {
                    "name": name,
                    # the named column's own value (1.0 for the post's one-hot value);
                    # None for an attribute whose value was not seen in training
                    "value": float(X[i, col[name]]) if name in col else None,
                    "shap": shap_sum,
                }
                for name, shap_sum in top
            ],
        }
        out.append(json.dumps(payload, separators=(",", ":")))
    log.info(
        f"[shap] computed top-{top_k} features for {n_samples:,} predictions "
        f"({len(feature_names)} feature columns)"
    )
    return out
