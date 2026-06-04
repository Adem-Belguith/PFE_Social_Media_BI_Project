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


class SimilarPost(BaseModel):
    """One historical post returned by content-similarity lookup
    (cosine over multilingual sentence embeddings — NOT metadata matching).
    The cohort field above is for time-slot matching; this is for text."""
    post_id: str
    title: str
    platform: str
    program: str
    engagement_rate: float
    similarity: float = Field(..., description="Cosine similarity, 0–1")


class ScoreResponse(BaseModel):
    predicted_engagement_rate: float = Field(..., description="Point prediction (0-1)")
    predicted_lower: float = Field(..., description="Conformal 10th percentile")
    predicted_upper: float = Field(..., description="Conformal 90th percentile")
    conformal_alpha: float = Field(0.2, description="Miscoverage rate (1 - coverage)")
    shap_top_features: list[ShapFeature]
    cohort: CohortReference
    similar_posts: list[SimilarPost] = Field(
        default_factory=list,
        description="Top-5 most semantically similar past posts (by sentence embedding cosine).",
    )
    model_version: str
    model_algorithm: str


# ── /recommend response — best-slot recommender (Phase 4.6) ─────────────────
# Scans 7 days * 24 hours = 168 candidate (day, hour) slots for the user's
# draft post, scoring each with the engagement model. Returns the full grid
# (for the heatmap UI) AND the top-K winners (with cohort enrichment, since
# those are the slots the operator will actually consider).
class SlotScore(BaseModel):
    """One (day, hour) candidate slot's prediction."""
    day_of_week: str
    published_hour: int = Field(..., ge=0, le=23)
    predicted_engagement_rate: float
    predicted_lower: float
    predicted_upper: float


class RecommendedSlot(SlotScore):
    """Slot in the top-K — enriched with matched-cohort historical reference."""
    cohort: CohortReference
    delta_vs_current_pp: float = Field(
        ...,
        description=(
            "Predicted ER at this slot minus predicted ER at the user's "
            "current slot, in percentage points. Positive = better than now."
        ),
    )


class RecommendResponse(BaseModel):
    """All 168 slot scores (for the heatmap) + top-K (for the table)."""
    current_slot: SlotScore = Field(
        ...,
        description="The slot the user submitted — for delta_vs_current_pp comparison.",
    )
    top_slots: list[RecommendedSlot]
    all_slots: list[SlotScore] = Field(
        ...,
        description="Full 7x24 grid in (day, hour) order for the heatmap.",
    )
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


# ── AI assistant (Phase 4.7) ────────────────────────────────────────────────
# News listing
class NewsArticle(BaseModel):
    title: str
    summary: str = ""
    link: str = ""
    source: str
    published: str = ""

class NewsResponse(BaseModel):
    articles: list[NewsArticle]
    total: int
    sources: list[str]

class FetchBodyRequest(BaseModel):
    url: str = Field(..., description="Full article URL to scrape body from")

class FetchBodyResponse(BaseModel):
    body: str = Field("", description="Extracted article text (capped at 4 KB)")

# Generate post
class GeneratePostRequest(BaseModel):
    article_title: str = Field(..., min_length=1)
    article_source: str
    article_text: str = ""
    platforms: list[str] = ["Facebook", "Instagram", "LinkedIn"]
    languages: list[str] = ["French", "Arabic"]
    tone: str = "informative"
    program_hint: str | None = None

class GeneratedDraft(BaseModel):
    platform: str
    language: str
    headline: str = ""
    body: str
    hashtags: list[str] = []
    best_slot_hint: str = ""
    why_this_works: str = ""

class GeneratePostResponse(BaseModel):
    program_suggestion: str = ""
    rationale: str = ""
    expected_traction: Literal["low", "medium", "high", ""] = ""
    long_form_title: str = ""
    long_form_article: str = ""
    drafts: list[GeneratedDraft] = []
    similar_posts: list[SimilarPost] = Field(
        default_factory=list,
        description="Top-5 past posts whose content most resembles this article (cosine on embeddings).",
    )
    cohort: CohortReference | None = Field(
        default=None,
        description=(
            "Studio cohort — aggregate engagement stats over past posts whose "
            "content is closest to this article (NLP-only, since no slot is "
            "picked yet). Same shape as the Score cohort so the UI is reusable."
        ),
    )

# Chat
class ChatMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str

class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1)
    history: list[ChatMessage] = []
    articles: list[dict] = Field(
        default_factory=list,
        description="Optional: news articles loaded in the UI to ground the answer",
    )

class ChartSpec(BaseModel):
    """A chart the assistant chose to draw, rendered by the web client."""
    title: str
    type: Literal["bar", "line", "pie"]
    labels: list[str]
    values: list[float]

class ChatResponse(BaseModel):
    response: str
    # Executed SQL (the "how I got this" toggle) and any charts the agent drew.
    queries: list[str] = Field(default_factory=list)
    charts: list[ChartSpec] = Field(default_factory=list)
    followups: list[str] = Field(default_factory=list)
