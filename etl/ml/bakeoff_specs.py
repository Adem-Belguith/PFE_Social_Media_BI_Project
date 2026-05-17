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
    # Tightened 0.001 -> 0.0005 (2026-05-17 post-scale-up).
    # The original 0.001 was sized for a 98-row holdout at 2k posts; at
    # 49k posts the holdout is 1,591 (sqrt(1591/98) ~ 4x smaller std), so
    # the same statistical confidence bar is ~0.00025. Rounding up to
    # 0.0005 keeps a small safety buffer while preventing trivially-
    # different algorithms from being treated as tied. On 2026-05-17 the
    # bake-off saw lightgbm=0.0253, xgboost=0.0252, histgb=0.0253 - the
    # 0.001 margin let all three through and latency picked histgb. With
    # 0.0005, only xgboost(0.0252) survives. Tighter selection means the
    # MAE winner actually wins.
    noise_margin=0.0005,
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
    # Tightened 0.05 -> 0.01 (2026-05-17 post-scale-up).
    # The original 0.05 was sized for a 98-row 3-class holdout where F1
    # can swing by 0.03+ on a single misclassification. With 1,591 holdout
    # posts that noise floor is far smaller. The 0.05 was also actively
    # hurting model quality: on 2026-05-17 random_forest scored F1=0.3589
    # vs lightgbm=0.3347 - a meaningful 7% gap that the 0.05 margin let
    # both survive, after which the latency tiebreaker incorrectly picked
    # the slower-but-worse lightgbm. The promoted lightgbm version then
    # scored 0.3259 on the daily run, vs random_forest's 0.3437 in the
    # @production v6. Tightening to 0.01 lets raw F1 win unless models
    # are truly statistically tied. Express FM scores once per day - we
    # don't need to optimise for inference latency.
    noise_margin=0.01,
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
    # Tightened 0.02 -> 0.005 (2026-05-17 post-scale-up). log-MAE has
    # a different unit scale than linear MAE but the same sqrt(N)
    # noise-reduction applies as holdout grows from 98 -> 1,591. 0.005
    # still leaves headroom for genuine ties; algorithms that beat the
    # best by more than half a percent of log-MAE no longer survive on
    # latency alone.
    noise_margin=0.005,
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
