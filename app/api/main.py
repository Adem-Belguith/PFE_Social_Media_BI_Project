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
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

# Load .env from the project root so secrets like GOOGLE_API_KEY are
# available to the Gemini client. Imported and called at module top so
# every os.environ.get() in any imported submodule sees the loaded vars.
# `override=False` means real shell env vars beat .env values — useful
# when overriding per-deploy in docker-compose. Failure is non-fatal:
# if python-dotenv isn't installed (e.g. CI), the API still starts and
# only the AI endpoints degrade (returning a clear 503 with a setup hint).
try:
    from dotenv import load_dotenv
    load_dotenv(PROJECT_ROOT / ".env", override=False)
except ImportError:
    pass

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware

from etl.db import get_conn, test_connection

from . import inference, metrics, similarity
from .auth.routes import router as auth_router
from .auth.schema import ensure_auth_schema
from .schemas import (
    CategoriesResponse,
    ChatRequest,
    ChatResponse,
    FetchBodyRequest,
    FetchBodyResponse,
    GeneratePostRequest,
    GeneratePostResponse,
    HealthResponse,
    ModelInfoResponse,
    NewsResponse,
    RecommendResponse,
    ScoreRequest,
    ScoreResponse,
    SimilarPost,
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
    # Auth schema first — schema is required for ANY request that hits
    # an authenticated endpoint, and we want to bootstrap the admin user
    # before serving traffic. Failure here is fatal (the API is unusable
    # without auth tables once we gate routes behind login).
    log.info("[startup] ensuring auth schema + bootstrap admin")
    try:
        conn = get_conn()
        try:
            ensure_auth_schema(conn)
        finally:
            conn.close()
    except Exception as exc:
        log.exception(f"[startup] auth schema setup failed: {exc}")

    # Best-effort: ensure the dedicated read-only role the chat data agent uses
    # for its SQL tool (no-op unless PG_READONLY_USER/PASSWORD are set).
    try:
        from etl.db import ensure_readonly_role
        ensure_readonly_role()
    except Exception as exc:
        log.warning(f"[startup] read-only role ensure skipped: {exc}")

    log.info("[startup] loading engagement @production from MLflow")
    bundle = inference.load_production()
    if bundle is None:
        log.warning("[startup] model bundle NOT loaded — /score will 503")
        metrics.record_model_load("failure")
    else:
        log.info(
            f"[startup] ready — v{bundle.model_version} ({bundle.algorithm}) "
            f"loaded_at={bundle.loaded_at.isoformat()}"
        )
        metrics.record_model_load("success")
        metrics.set_active_model(str(bundle.model_version), bundle.algorithm)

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

    # Load the content-similarity corpus (~49k embeddings into a numpy
    # matrix in process memory). Done AFTER NLP warmup so model load
    # time doesn't get charged to similarity. Non-fatal: if it fails,
    # find_similar() returns [] and the UI hides the card.
    log.info("[startup] loading similarity corpus…")
    n = similarity.load_corpus()
    if n > 0:
        log.info(f"[startup] similarity corpus ready: {n} posts")
    else:
        log.warning("[startup] similarity corpus empty — similar-posts card will be hidden")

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
    allow_methods=["GET", "POST", "DELETE", "PUT", "PATCH"],
    allow_headers=["*"],
)

# Auth router — /auth/signup, /login, /logout, /me, /admin/pending,
# /admin/approve/:id, /admin/reject/:id. Mounted before the product
# endpoints so the dependency-injected current_user resolver is
# registered first.
app.include_router(auth_router)

# Prometheus /metrics — must be installed AFTER routes are declared on
# some FastAPI versions, but the instrumentator handles either order. Doing
# it here (after CORS, before route handlers) is the safe default.
metrics.install(app)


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
        response = inference.score(request)
        metrics.record_prediction("score")
        return response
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
        response = inference.recommend(request, top_k=top_k)
        metrics.record_prediction("recommend")
        return response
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
        metrics.record_model_load("failure")
        raise HTTPException(
            status_code=503,
            detail="Failed to reload from MLflow — see API logs.",
        )
    metrics.record_model_load("success")
    metrics.set_active_model(str(bundle.model_version), bundle.algorithm)
    return inference.model_info()


# ─────────────────────────────────────────────────────────────────────────────
# AI assistant endpoints (Phase 4.7 — Gemini-powered content studio + chat)
# ─────────────────────────────────────────────────────────────────────────────
@app.get("/news", response_model=NewsResponse)
async def news_endpoint(source: str | None = None) -> NewsResponse:
    """Aggregate latest Tunisian news articles from public RSS feeds.

    Optional `source` query param scopes to one publication; otherwise
    returns articles from all configured feeds (currently 4 sources).
    """
    from .ai.news import RSS_FEEDS, fetch_all_news

    with metrics.news_fetch_seconds.labels(endpoint="news").time():
        try:
            articles = await fetch_all_news(source)
        except Exception as exc:
            log.exception("[news] aggregation failed")
            raise HTTPException(status_code=500, detail=f"News fetch failed: {exc}") from exc

    return NewsResponse(
        articles=articles,
        total=len(articles),
        sources=([source] if source else list(RSS_FEEDS.keys())),
    )


@app.post("/news/article", response_model=FetchBodyResponse)
async def fetch_article_body_endpoint(req: FetchBodyRequest) -> FetchBodyResponse:
    """Scrape the full article body from its URL — used by the studio
    page when the user picks an article from the news list."""
    from .ai.news import fetch_article_body

    with metrics.news_fetch_seconds.labels(endpoint="news_article").time():
        body = await fetch_article_body(req.url)
    return FetchBodyResponse(body=body)


@app.post("/generate-post", response_model=GeneratePostResponse)
def generate_post_endpoint(req: GeneratePostRequest) -> GeneratePostResponse:
    """Generate platform-tuned social media drafts + a long-form article
    from a news article. Every prompt is enriched with Newsroom's
    own warehouse context (top programs, best slots, recent viral
    posts) so the output matches the client's editorial voice, not
    generic 'social media' output.
    """
    from .ai.context import get_context
    from .ai.gemini_client import generate_json
    from .ai.prompts import build_generate_prompt

    try:
        context = get_context()
    except Exception as exc:
        log.exception("[generate-post] context fetch failed")
        raise HTTPException(
            status_code=500,
            detail=f"Failed to load Newsroom context: {exc}",
        ) from exc

    prompt = build_generate_prompt(
        context=context,
        article_title=req.article_title,
        article_source=req.article_source,
        article_text=req.article_text,
        platforms=req.platforms,
        languages=req.languages,
        tone=req.tone,
        program_hint=req.program_hint,
    )
    try:
        raw = generate_json(prompt, temperature=0.5)
        metrics.record_gemini_call("generate_post", "success")
    except RuntimeError as exc:
        # GOOGLE_API_KEY missing
        metrics.record_gemini_call("generate_post", "api_key_missing")
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        metrics.record_gemini_call("generate_post", "malformed")
        raise HTTPException(
            status_code=502,
            detail=f"Gemini returned malformed output: {exc}",
        ) from exc
    except Exception as exc:
        metrics.record_gemini_call("generate_post", "upstream_error")
        log.exception("[generate-post] Gemini call failed")
        raise HTTPException(status_code=500, detail=f"Gemini error: {exc}") from exc

    # Gemini sometimes returns a 200 with an empty/parsed-but-contentless body
    # (typically when rate-limited on the free tier). Treat "no drafts" as an
    # upstream failure so callers (and n8n's retry-on-fail) can retry, instead
    # of silently emitting a blank card.
    if not raw.get("drafts"):
        metrics.record_gemini_call("generate_post", "malformed")
        raise HTTPException(
            status_code=502,
            detail="Gemini returned no drafts (likely rate-limited — retry shortly).",
        )

    # Content similarity for the Studio cohort card — aggregate ER stats
    # over the top-K past posts whose text-embedding is closest to the
    # article. Same card UI as Score's "Similar past posts", but the
    # metadata half doesn't apply here (no slot picked yet). similar_posts
    # is kept as a returned-but-unused field for future re-enablement.
    sim_text = f"{req.article_title} {req.article_text or ''}".strip()
    similar = [
        SimilarPost(
            post_id=row.post_id,
            title=row.title,
            platform=row.platform,
            program=row.program,
            engagement_rate=row.engagement_rate,
            similarity=row.similarity,
        )
        for row in similarity.find_similar(sim_text, k=5)
    ]
    cohort = inference.cohort_for_article(req.article_title, req.article_text or "")

    return GeneratePostResponse(
        program_suggestion=raw.get("program_suggestion", ""),
        rationale=raw.get("rationale", ""),
        expected_traction=raw.get("expected_traction", "") or "",
        long_form_title=raw.get("long_form_title", ""),
        long_form_article=raw.get("long_form_article", ""),
        drafts=raw.get("drafts", []),
        similar_posts=similar,
        cohort=cohort,
    )


@app.post("/chat", response_model=ChatResponse)
def chat_endpoint(req: ChatRequest) -> ChatResponse:
    """Conversational AI grounded in (1) Newsroom's warehouse and
    (2) loaded news articles. Answers questions like "which program
    fits this article?" or "what's our best LinkedIn slot?".
    """
    from .ai import data_agent
    from .ai.context import get_context
    from .ai.gemini_client import generate
    from .ai.prompts import build_chat_prompt

    try:
        context = get_context()
    except Exception as exc:
        log.exception("[chat] context fetch failed")
        raise HTTPException(
            status_code=500,
            detail=f"Failed to load Newsroom context: {exc}",
        ) from exc

    history = [m.model_dump() for m in req.history]
    agent_queries: list[str] = []
    agent_charts: list = []
    agent_followups: list[str] = []

    # Primary path: agentic data assistant — Gemini can run safe, read-only SQL
    # against the warehouse, draw charts, find similar posts, and score drafts
    # (function calling) to answer ANY question, not just the fixed snapshot.
    # Falls back to the snapshot-only prompt if the tool-calling path errors
    # (SDK/transient issues), so chat never hard-fails on the new capability.
    try:
        result = data_agent.answer(
            context_block=context.to_prompt_block(),
            user_message=req.message,
            history=history,
            articles=req.articles,
        )
        response = result.text
        agent_queries = result.queries
        agent_charts = result.charts
        agent_followups = result.followups
        metrics.record_gemini_call("chat", "success")
    except RuntimeError as exc:  # GOOGLE_API_KEY missing — no point falling back
        metrics.record_gemini_call("chat", "api_key_missing")
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as agent_exc:
        log.warning(f"[chat] data-agent path failed ({agent_exc}); "
                    f"falling back to snapshot prompt")
        prompt = build_chat_prompt(
            context=context, user_message=req.message,
            history=history, articles=req.articles,
        )
        try:
            response = generate(prompt, temperature=0.6)
            metrics.record_gemini_call("chat", "success")
        except RuntimeError as exc:
            metrics.record_gemini_call("chat", "api_key_missing")
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except Exception as exc:
            metrics.record_gemini_call("chat", "upstream_error")
            log.exception("[chat] Gemini call failed")
            raise HTTPException(status_code=500, detail=f"Gemini error: {exc}") from exc

    return ChatResponse(response=response, queries=agent_queries,
                        charts=agent_charts, followups=agent_followups)


@app.post("/chat/stream")
def chat_stream_endpoint(req: ChatRequest):
    """Streaming variant of /chat (Server-Sent Events). Emits incremental
    answer text, then a final `meta` event with queries + charts + followups.
    The client falls back to /chat if the stream errors."""
    import json as _json

    from fastapi.responses import StreamingResponse

    from .ai import data_agent
    from .ai.context import get_context

    try:
        context_block = get_context().to_prompt_block()
    except Exception as exc:
        raise HTTPException(status_code=500,
                            detail=f"Failed to load context: {exc}") from exc

    history = [m.model_dump() for m in req.history]

    def event_gen():
        try:
            for evt in data_agent.answer_stream(
                context_block=context_block,
                user_message=req.message,
                history=history,
                articles=req.articles,
            ):
                yield f"data: {_json.dumps(evt)}\n\n"
            metrics.record_gemini_call("chat", "success")
        except Exception as exc:  # noqa: BLE001 — stream is already 200; signal via event
            metrics.record_gemini_call("chat", "upstream_error")
            log.warning(f"[chat/stream] failed: {exc}")
            yield f"data: {_json.dumps({'type': 'error', 'detail': str(exc)[:300]})}\n\n"

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/")
def root():
    return {
        "service": "Engagement Intelligence — Inference API",
        "docs": "/docs",
        "health": "/health",
    }
