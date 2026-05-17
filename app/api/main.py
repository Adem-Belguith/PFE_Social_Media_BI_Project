"""
FastAPI application for the Engagement Intelligence scoring demo (Phase 4).

Endpoints
---------
GET  /health       — liveness + dependency status (DB + MLflow + model)
GET  /model-info   — current @production engagement model details
POST /score        — score a draft post: predicted ER + conformal band +
                     SHAP attribution + matched-cohort reference
POST /refresh-model — reload from MLflow (admin endpoint, no auth in MVP)

Startup
-------
The engagement model + extras (FeaturePipeline, SplitConformalRegressor)
are loaded from `models:/newsroom_engagement@production` at app startup.
A failed startup leaves the service in 'degraded' mode — /health surfaces
the issue, /score returns 503 until /refresh-model succeeds.

CORS is open to localhost:3000 (Next.js dev) + the deploy origin. Adjust
ALLOWED_ORIGINS via env var.
"""

from __future__ import annotations

import logging
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

# Ensure the project root is importable so `from etl.* import ...` works
# regardless of whether the API is run from a container (where /opt/app is
# the project root) or from the host (cwd = project root).
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware

from etl.db import test_connection

from . import inference
from .schemas import (
    CategoriesResponse,
    HealthResponse,
    ModelInfoResponse,
    RecommendResponse,
    ScoreRequest,
    ScoreResponse,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
)
log = logging.getLogger(__name__)


ALLOWED_ORIGINS = os.environ.get(
    "ALLOWED_ORIGINS",
    "http://localhost:3000,http://127.0.0.1:3000",
).split(",")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Load the model bundle + warm the NLP pipelines at startup; if
    anything fails, the API stays up in degraded mode so /health and
    /model-info still respond honestly."""
    log.info("[startup] loading engagement @production from MLflow")
    bundle = inference.load_production()
    if bundle is None:
        log.warning("[startup] model bundle NOT loaded — /score will 503")
    else:
        log.info(
            f"[startup] ready — v{bundle.model_version} ({bundle.algorithm}) "
            f"loaded_at={bundle.loaded_at.isoformat()}"
        )

    # Pre-warm NLP — sentence-transformers + XLM-R first call downloads
    # ~500MB and takes 30+ seconds. Doing it once at startup means the
    # first /score request feels snappy (~1s) instead of glacial (~30s).
    # Graceful: failure here is non-fatal — _score_text_nlp falls back
    # to neutral placeholders.
    log.info("[startup] warming NLP models (sentiment + embeddings)…")
    try:
        # Trigger one round-trip so HuggingFace caches everything to
        # ~/.cache/huggingface/ for subsequent fast loads.
        _, _ = inference._score_text_nlp("warmup")
        log.info("[startup] NLP models warm")
    except Exception as exc:
        log.warning(f"[startup] NLP warmup failed (will fall back at request time): {exc}")

    yield
    log.info("[shutdown] bye")


app = FastAPI(
    title="Engagement Intelligence — Inference API",
    description=(
        "Phase 4: scores draft posts using the engagement model "
        "promoted via the weekly bake-off + MLflow @production alias."
    ),
    version="0.1.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)


# ─────────────────────────────────────────────────────────────────────────────
# Endpoints
# ─────────────────────────────────────────────────────────────────────────────
@app.get("/health", response_model=HealthResponse)
def health() -> HealthResponse:
    """Liveness + dependency reachability. Returns 200 even when degraded
    so the front-end can show specific failure modes (DB vs MLflow vs model).
    """
    db_ok = False
    try:
        db_ok = test_connection()
    except Exception as exc:
        log.warning(f"[health] db check raised: {exc}")

    bundle = inference.get_bundle()
    model_loaded = bundle is not None

    # MLflow reachability is implied by successful bundle load; if the
    # bundle never loaded, we don't probe again here (would mask startup
    # failures behind a transient retry).
    mlflow_reachable = model_loaded

    if db_ok and model_loaded:
        status = "healthy"
    elif db_ok or model_loaded:
        status = "degraded"
    else:
        status = "unhealthy"

    return HealthResponse(
        status=status,
        db_reachable=db_ok,
        mlflow_reachable=mlflow_reachable,
        model_loaded=model_loaded,
        details={
            "model_version": f"v{bundle.model_version}" if bundle else None,
            "algorithm": bundle.algorithm if bundle else None,
        },
    )


@app.get("/model-info", response_model=ModelInfoResponse)
def model_info_endpoint() -> ModelInfoResponse:
    if inference.get_bundle() is None:
        raise HTTPException(
            status_code=503,
            detail="Model bundle not loaded — POST /refresh-model to retry.",
        )
    return inference.model_info()


@app.get("/categories", response_model=CategoriesResponse)
def categories_endpoint() -> CategoriesResponse:
    """Return the valid dropdown values for the score form.

    Pulled live from the warehouse — what's available in the data is what
    appears in the UI. The front-end caches the response on mount; reload
    the page after a warehouse refresh to pick up new programs/categories.
    """
    try:
        return inference.list_categories()
    except Exception as exc:
        log.exception("[categories] failed")
        raise HTTPException(
            status_code=500,
            detail=f"Failed to load categories from warehouse: {exc}",
        ) from exc


@app.post("/score", response_model=ScoreResponse)
def score_endpoint(request: ScoreRequest) -> ScoreResponse:
    """Score a draft post.

    Returns a point prediction + conformal 80% interval + top-5 SHAP
    feature contributions + matched-cohort reference. ~50-200ms typical.
    """
    if inference.get_bundle() is None:
        raise HTTPException(
            status_code=503,
            detail="Model bundle not loaded — POST /refresh-model to retry.",
        )
    try:
        return inference.score(request)
    except Exception as exc:
        log.exception("[score] failed")
        raise HTTPException(
            status_code=500,
            detail=f"Scoring failed: {exc.__class__.__name__}: {exc}",
        ) from exc


@app.post("/recommend", response_model=RecommendResponse)
def recommend_endpoint(request: ScoreRequest, top_k: int = 5) -> RecommendResponse:
    """For a draft post, find the top-K (day, hour) slots that maximise
    predicted engagement rate. Returns the full 168-slot grid (for a
    heatmap UI) and the top-K winners enriched with matched-cohort
    historical reference.

    NLP is computed once (post text doesn't change across slots) and the
    168 LightGBM forward passes are batched, so total latency is ~1-2 sec.
    """
    if inference.get_bundle() is None:
        raise HTTPException(
            status_code=503,
            detail="Model bundle not loaded — POST /refresh-model to retry.",
        )
    if not (1 <= top_k <= 24):
        raise HTTPException(
            status_code=400,
            detail="top_k must be between 1 and 24.",
        )
    try:
        return inference.recommend(request, top_k=top_k)
    except Exception as exc:
        log.exception("[recommend] failed")
        raise HTTPException(
            status_code=500,
            detail=f"Recommend failed: {exc.__class__.__name__}: {exc}",
        ) from exc


@app.post("/refresh-model", response_model=ModelInfoResponse)
def refresh_model_endpoint() -> ModelInfoResponse:
    """Reload the model bundle from MLflow. Useful after a weekly bake-off
    promotes a new winner (the daily DAG already picks it up via
    config/active_algorithm.yaml, but the API holds the model in-process).
    """
    bundle = inference.load_production()
    if bundle is None:
        raise HTTPException(
            status_code=503,
            detail="Failed to reload from MLflow — see API logs.",
        )
    return inference.model_info()


@app.get("/")
def root():
    return {
        "service": "Engagement Intelligence — Inference API",
        "docs": "/docs",
        "health": "/health",
    }
