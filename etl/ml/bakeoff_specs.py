"""
Bake-off specifications — one per supervised model.

Each spec declares:
  - which algorithms to compare
  - the primary metric + direction
  - the noise margin (one ~mean std typically)
  - the tie-breaker rules in priority order
  - the config/active_algorithm.yaml key the winner is written to

When a model's algorithm choice needs to be re-validated as the dataset
grows, this is the only file to update (e.g. add a new algorithm to the
list, tighten the noise margin once dataset is larger).
"""

from __future__ import annotations

from etl.ml.bakeoff import (
    BakeoffSpec,
    InferenceLatencyRule,
    NoiseMarginRule,
    ShapNativeRule,
)

# ─────────────────────────────────────────────────────────────────────────────
# ENGAGEMENT — regression on engagement_rate, wrapped with Split-Conformal +
# TreeSHAP downstream. Headline model.
# ─────────────────────────────────────────────────────────────────────────────
ENGAGEMENT_BAKEOFF = BakeoffSpec(
    model_name="engagement",
    algorithms=["lightgbm", "xgboost", "histgb"],
    n_repeats=5,
    primary_metric="holdout_mae",
    primary_direction="min",
    noise_margin=0.001,  # ~ typical std on 98-row holdout at 2k posts
    selection_rules=[
        NoiseMarginRule(),
        ShapNativeRule(),
        InferenceLatencyRule(),
    ],
    config_yaml_key="engagement_algorithm",
)


# ─────────────────────────────────────────────────────────────────────────────
# PERFORMANCE — 3-class classifier, wrapped with isotonic calibration.
# ─────────────────────────────────────────────────────────────────────────────
PERFORMANCE_BAKEOFF = BakeoffSpec(
    model_name="performance",
    algorithms=["random_forest", "lightgbm", "xgboost"],
    n_repeats=5,
    primary_metric="holdout_f1_macro",
    primary_direction="max",
    noise_margin=0.05,  # F1 noisy on 98-row holdout with 3 classes
    selection_rules=[
        NoiseMarginRule(),
        ShapNativeRule(),
        InferenceLatencyRule(),
    ],
    config_yaml_key="performance_algorithm",
)


# ─────────────────────────────────────────────────────────────────────────────
# IMPRESSIONS — regression on log1p(impressions), metadata-only features.
# Tighter scope: only 2 algorithms because the score_grid() path uses
# RandomForest-specific `estimators_` attribute for per-tree quantile bounds
# — swapping to LightGBM here means the grid scoring loses its uncertainty
# bands until score_grid() is rewritten with quantile-aware logic.
# Keep RF as the safe default until that work is done.
# ─────────────────────────────────────────────────────────────────────────────
IMPRESSIONS_BAKEOFF = BakeoffSpec(
    model_name="impressions",
    algorithms=["random_forest", "lightgbm", "histgb"],
    n_repeats=5,
    primary_metric="holdout_log_mae",
    primary_direction="min",
    noise_margin=0.02,  # log-MAE — larger noise than linear MAE
    selection_rules=[
        NoiseMarginRule(),
        ShapNativeRule(),
        InferenceLatencyRule(),
    ],
    config_yaml_key="impressions_algorithm",
)


ALL_SPECS = {
    "engagement":  ENGAGEMENT_BAKEOFF,
    "performance": PERFORMANCE_BAKEOFF,
    "impressions": IMPRESSIONS_BAKEOFF,
}
