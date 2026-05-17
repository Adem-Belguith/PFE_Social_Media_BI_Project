"""
Pydantic request / response schemas for the Phase 4 API.

Mirror the shape of the Express FM warehouse so the front-end form fields
map 1:1 to what FeaturePipeline.transform expects. Categorical fields use
Literal[] so the OpenAPI schema renders proper dropdowns in /docs and
shadcn/ui can render Select components without an extra fetch.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


# ── /categories response ────────────────────────────────────────────────────
# The front-end fetches this once on mount and populates the form dropdowns
# from REAL warehouse values, not hard-coded strings. Two benefits:
#   1. As Express FM adds programs / categories, the UI auto-updates on
#      the next page load — no code change.
#   2. The values match exactly what the model saw at training time, so
#      the matched-cohort lookup returns real rows instead of zeros.
# Stored as plain str lists; the front-end renders them in <option> tags.
class ProgramOption(BaseModel):
    """A program plus the category most commonly associated with it.
    Lets the front-end auto-fill category when the user picks a program."""
    name: str
    category: str | None


class CategoriesResponse(BaseModel):
    platforms: list[str]
    programs: list[ProgramOption]
    categories: list[str]
    seasons: list[str]
    content_languages: list[str]
    days_of_week: list[str]


# ── /score request ──────────────────────────────────────────────────────────
class ScoreRequest(BaseModel):
    """A draft post the user wants the engagement model to score.

    Categorical fields are plain `str` (not Literal) because the valid
    domains come from the warehouse and grow over time. Values not seen
    at training time get a zero one-hot vector from
    `OneHotEncoder(handle_unknown="ignore")` so the model still scores;
    that signal is just absent — graceful degradation.
    """
    title: str = Field(..., min_length=1, max_length=500)
    description: str = Field("", max_length=5000)
    platform: str
    program: str
    category: str
    content_language: str = "fr"
    season: str = "Spring"
    day_of_week: str
    published_hour: int = Field(..., ge=0, le=23)
    # Volume features are optional inputs — only relevant if the user has
    # historical context (e.g. typical reach for this program). Default 0
    # so a brand-new draft still scores.
    impressions: int = Field(0, ge=0)
    video_views: int = Field(0, ge=0)


# ── /score response ─────────────────────────────────────────────────────────
class ShapFeature(BaseModel):
    """One feature's contribution to the prediction (TreeSHAP attribution)."""
    feature: str
    contribution_pp: float  # in percentage points of engagement rate
    direction: Literal["positive", "negative"]


class CohortReference(BaseModel):
    """Historical posts that matched the draft on platform + program + day +
    hour ± 1. Anchors the prediction in observed reality."""
    n_matched: int
    avg_engagement_rate: float | None
    median_engagement_rate: float | None
    p25: float | None
    p75: float | None


class ScoreResponse(BaseModel):
    predicted_engagement_rate: float = Field(..., description="Point prediction (0-1)")
    predicted_lower: float = Field(..., description="Conformal 10th percentile")
    predicted_upper: float = Field(..., description="Conformal 90th percentile")
    conformal_alpha: float = Field(0.2, description="Miscoverage rate (1 - coverage)")
    shap_top_features: list[ShapFeature]
    cohort: CohortReference
    model_version: str
    model_algorithm: str


# ── /model-info ─────────────────────────────────────────────────────────────
class ModelInfoResponse(BaseModel):
    model_name: str
    registered_name: str
    production_version: str
    run_id: str
    holdout_metrics: dict
    algorithm: str
    mlflow_tracking_uri: str
    loaded_at: str  # ISO timestamp


# ── /health ─────────────────────────────────────────────────────────────────
class HealthResponse(BaseModel):
    status: Literal["healthy", "degraded", "unhealthy"]
    db_reachable: bool
    mlflow_reachable: bool
    model_loaded: bool
    details: dict
