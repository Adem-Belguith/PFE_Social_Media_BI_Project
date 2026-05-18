"""
Prometheus metrics for the Express FM inference API.

The third-party `prometheus_fastapi_instrumentator` gives us the standard
HTTP metrics for free (request count, latency histograms, status codes,
in-progress). On top of that we register a small set of CUSTOM counters
+ a gauge specific to this project — the ones a generic dashboard
wouldn't surface:

  - expressfm_predictions_total{endpoint}      counter — every /score or
    /recommend call that produced predictions (200 only — failures are
    already captured by the standard 5xx counter)
  - expressfm_model_loads_total{outcome}       counter — startup +
    /refresh-model events, with success / failure
  - expressfm_active_model_version_info{...}   gauge   — always 1; the
    labels carry the current production model_version + algorithm so the
    dashboard can show "production = v17 (lightgbm)" without parsing.
  - expressfm_news_fetch_seconds               histogram — wall-clock for
    /news + /news/article. RSS sources go down occasionally; this is the
    fastest signal.
  - expressfm_gemini_calls_total{endpoint,outcome}  counter — /chat and
    /generate-post; outcome = success | api_key_missing | malformed |
    upstream_error. Tracks our LLM dependency separately from internal
    failures.

The metrics module owns the registration, not the routes — routes call
`record_prediction("score")` etc. so the wiring is one line per call
site and easy to grep.
"""

from __future__ import annotations

import logging

from prometheus_client import Counter, Gauge, Histogram
from prometheus_fastapi_instrumentator import Instrumentator

log = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Custom metrics — all live in the default registry that the instrumentator
# also writes to, so they end up exposed at /metrics alongside the standard
# http_request_* series.
# ─────────────────────────────────────────────────────────────────────────────
predictions_total = Counter(
    "expressfm_predictions_total",
    "Number of successful prediction responses, broken down by endpoint.",
    ["endpoint"],   # score | recommend
)

model_loads_total = Counter(
    "expressfm_model_loads_total",
    "MLflow @production model load attempts (startup + /refresh-model).",
    ["outcome"],    # success | failure
)

active_model_version = Gauge(
    "expressfm_active_model_version_info",
    "Always 1; labels carry the currently loaded model version + algorithm.",
    ["model_version", "algorithm"],
)

news_fetch_seconds = Histogram(
    "expressfm_news_fetch_seconds",
    "Wall-clock for /news aggregation and /news/article body fetches.",
    ["endpoint"],   # news | news_article
    # Reasonable RSS scrape buckets — anything past 30s is "the source is
    # down and we should know about it."
    buckets=(0.5, 1, 2, 5, 10, 20, 30, 60),
)

gemini_calls_total = Counter(
    "expressfm_gemini_calls_total",
    "Calls into the Gemini SDK from /chat or /generate-post.",
    ["endpoint", "outcome"],   # outcomes: success | api_key_missing | malformed | upstream_error
)


# ─────────────────────────────────────────────────────────────────────────────
# Convenience recorders — routes import these one-liners, the metric
# objects themselves stay private to this module.
# ─────────────────────────────────────────────────────────────────────────────
def record_prediction(endpoint: str) -> None:
    predictions_total.labels(endpoint=endpoint).inc()


def record_model_load(outcome: str) -> None:
    model_loads_total.labels(outcome=outcome).inc()


def set_active_model(model_version: str | None, algorithm: str | None) -> None:
    """Set the active-model gauge. Clears any previous labels so we never
    have two `expressfm_active_model_version_info` series with value=1
    after a model swap."""
    # Wipe previous labels — there should only ever be ONE active model.
    active_model_version.clear()
    active_model_version.labels(
        model_version=str(model_version or "unknown"),
        algorithm=str(algorithm or "unknown"),
    ).set(1)


def record_gemini_call(endpoint: str, outcome: str) -> None:
    gemini_calls_total.labels(endpoint=endpoint, outcome=outcome).inc()


# ─────────────────────────────────────────────────────────────────────────────
# Instrumentator setup — called once from app/api/main.py at module load.
# ─────────────────────────────────────────────────────────────────────────────
def install(app) -> None:
    """Attach the prometheus_fastapi_instrumentator to the FastAPI app and
    expose /metrics. Called once from main.py after the app is built."""
    Instrumentator(
        # Don't track the /metrics endpoint itself — would inflate its own
        # numbers every scrape.
        excluded_handlers=["/metrics", "/health"],
        # Group small status-code variations into one series (2xx, 4xx, 5xx).
        # Reduces cardinality and the dashboard is more readable.
        should_group_status_codes=True,
        # Default `True` includes the templated path like "/score" — exactly
        # what we want. Disable instance label since we have one API
        # process and the instance is implicit in the scrape target.
        should_instrument_requests_inprogress=True,
        inprogress_name="http_requests_inprogress",
        inprogress_labels=True,
    ).instrument(app).expose(
        app,
        endpoint="/metrics",
        # Include in OpenAPI so the docs page lists it.
        include_in_schema=True,
        tags=["observability"],
    )
    log.info("[metrics] Prometheus instrumentation enabled at /metrics")
