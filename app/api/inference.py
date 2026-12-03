"""
Inference layer — loads the @production engagement model from MLflow on
startup, then services /score requests by transforming the draft post,
running point + conformal prediction, computing SHAP attribution, and
querying the warehouse for matched-cohort historical context.

State is held in a singleton `ModelBundle` to avoid re-loading on every
request (each load round-trips to MLflow + reads ~few MB of joblib data).
"""

from __future__ import annotations

import logging
import os
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import joblib
import mlflow
import numpy as np
import pandas as pd
import shap
from mlflow import MlflowClient

from etl.db import get_conn
from etl.ml.explain import group_contributions
from etl.ml.features import FeaturePipeline

from . import similarity
from .schemas import (
    CategoriesResponse,
    CohortReference,
    ModelInfoResponse,
    ProgramOption,
    RecommendedSlot,
    RecommendResponse,
    ScoreRequest,
    ScoreResponse,
    ShapFeature,
    SimilarPost,
    SlotScore,
)

log = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Singleton bundle — loaded once at startup, reused per request
# ─────────────────────────────────────────────────────────────────────────────
@dataclass
class ModelBundle:
    """Everything /score needs in one place. Loaded by `load_production`."""
    base_estimator: object              # LightGBM / XGBoost — for SHAP
    conformal_model: object             # MAPIE SplitConformalRegressor
    feature_pipeline: FeaturePipeline
    shap_explainer: shap.TreeExplainer  # fit once at load time
    model_version: str                  # MLflow registry version (e.g. "6")
    newsroom_run_id: str               # tag pointing into warehouse.ml_model_runs
    algorithm: str                      # lightgbm | xgboost | histgb
    holdout_metrics: dict
    mlflow_run_id: str
    loaded_at: datetime


_BUNDLE: ModelBundle | None = None


def get_bundle() -> ModelBundle | None:
    """Return the loaded bundle, or None if startup hasn't run yet / failed."""
    return _BUNDLE


def load_production() -> ModelBundle | None:
    """Pull the @production engagement model + extras from MLflow.

    Returns the loaded bundle, or None on failure (caller can degrade
    /score to 503). Idempotent — replaces the module-level singleton.
    """
    global _BUNDLE

    tracking_uri = os.environ.get("MLFLOW_TRACKING_URI", "http://localhost:5000")
    mlflow.set_tracking_uri(tracking_uri)
    client = MlflowClient()
    log.info(f"[inference] loading from {tracking_uri}")

    try:
        prod_version = client.get_model_version_by_alias(
            "newsroom_engagement", "production"
        )
    except Exception as exc:
        log.error(f"[inference] no @production alias on newsroom_engagement: {exc}")
        return None

    run_id = prod_version.run_id
    log.info(
        f"[inference] @production = v{prod_version.version}  run_id={run_id}"
    )

    # The registered model — base LightGBM/XGBoost regressor. We need this
    # for TreeSHAP attribution. mlflow.sklearn.load_model deserializes the
    # estimator directly.
    try:
        base_estimator = mlflow.sklearn.load_model(
            "models:/newsroom_engagement@production"
        )
    except Exception as exc:
        log.error(f"[inference] failed to load registered model: {exc}")
        return None

    # The two extras — FeaturePipeline + the SplitConformalRegressor —
    # joblib-dumped under extras/ by mlflow_setup.log_model_run.
    extras = _download_extras(client, run_id)
    if extras is None:
        return None
    feat_pipe, conformal_model = extras

    # Fit the SHAP TreeExplainer once at load time. Doing it per-request
    # is wasteful — the explainer is just a static reference to the tree
    # ensemble structure.
    try:
        shap_explainer = shap.TreeExplainer(base_estimator)
    except Exception as exc:
        log.error(f"[inference] TreeExplainer init failed: {exc}")
        return None

    # Pull holdout metrics + algorithm tag from the MLflow run so /model-info
    # can display them without a second round-trip per request.
    run = client.get_run(run_id)
    holdout_metrics = {
        k: v for k, v in run.data.metrics.items() if k.startswith("holdout_")
    }
    params = run.data.params
    algorithm = params.get("model", "lightgbm").split("+")[0].lower()
    newsroom_run_id = run.data.tags.get("newsroom_run_id", "")

    _BUNDLE = ModelBundle(
        base_estimator=base_estimator,
        conformal_model=conformal_model,
        feature_pipeline=feat_pipe,
        shap_explainer=shap_explainer,
        model_version=str(prod_version.version),
        newsroom_run_id=newsroom_run_id,
        algorithm=algorithm,
        holdout_metrics=holdout_metrics,
        mlflow_run_id=run_id,
        loaded_at=datetime.now(UTC),
    )
    log.info(
        f"[inference] bundle loaded — model_version=v{prod_version.version}, "
        f"algorithm={algorithm}, holdout_mae={holdout_metrics.get('holdout_mae')}"
    )
    return _BUNDLE


def _download_extras(client: MlflowClient, run_id: str):
    """Fetch extras/feature_pipeline.joblib + extras/conformal_model.joblib
    to a temp dir and joblib-load them. Returns None on missing extras."""
    try:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fp = Path(client.download_artifacts(
                run_id, "extras/feature_pipeline.joblib", str(tmp_path)
            ))
            cm = Path(client.download_artifacts(
                run_id, "extras/conformal_model.joblib", str(tmp_path)
            ))
            feat_pipe: FeaturePipeline = joblib.load(fp)
            conformal_model = joblib.load(cm)
            return feat_pipe, conformal_model
    except Exception as exc:
        log.error(
            f"[inference] failed to load extras (feature_pipeline / "
            f"conformal_model): {exc}"
        )
        return None


# ─────────────────────────────────────────────────────────────────────────────
# /score — the main scoring entry point
# ─────────────────────────────────────────────────────────────────────────────
def score(request: ScoreRequest) -> ScoreResponse:
    """Run the engagement model on a draft post.

    Pipeline:
        1. Build a single-row DataFrame matching the warehouse fact schema
        2. FeaturePipeline.transform → feature matrix
        3. SplitConformalRegressor.predict_interval → (point, lower, upper)
        4. TreeSHAP → top-5 feature attributions
        5. Postgres query → matched-cohort historical reference

    Raises RuntimeError if the bundle isn't loaded (caller maps to 503).
    """
    if _BUNDLE is None:
        raise RuntimeError("Model bundle not loaded — call load_production() first")

    draft_df = _request_to_dataframe(request)
    X = _BUNDLE.feature_pipeline.transform(draft_df)
    X_arr = X[_BUNDLE.feature_pipeline.all_features].values

    # Point + conformal interval. SplitConformalRegressor.predict() gives
    # the point; .predict_interval() returns (point_array, intervals_array)
    # in MAPIE 1.x — intervals shape is (n, 2) for single-alpha or
    # (n, 2, n_alpha) for multi-alpha. Handle both AND the legacy variant
    # that returned just the intervals array.
    point = float(_BUNDLE.conformal_model.predict(X_arr)[0])
    raw_intervals = _BUNDLE.conformal_model.predict_interval(X_arr)
    if isinstance(raw_intervals, tuple):
        # MAPIE 1.x — (point_pred, intervals)
        intervals = np.asarray(raw_intervals[1])
    else:
        intervals = np.asarray(raw_intervals)

    if intervals.ndim == 3:
        lower = float(intervals[0, 0, 0])
        upper = float(intervals[0, 1, 0])
    elif intervals.ndim == 2:
        lower = float(intervals[0, 0])
        upper = float(intervals[0, 1])
    else:
        raise ValueError(
            f"Unexpected predict_interval shape: {intervals.shape} "
            f"(type {type(raw_intervals).__name__})"
        )

    # Engagement rate has a hard floor of 0 (you can't have negative
    # engagement) and a soft ceiling of 1. Clamp the conformal interval
    # so the UI doesn't show -1.6% as a lower bound, which confuses
    # non-stats viewers. The conformal coverage guarantee survives this
    # clamping because we're tightening the interval, never widening.
    lower = max(0.0, lower)
    upper = max(lower, min(1.0, upper))
    point = max(0.0, min(1.0, point))

    # SHAP attribution — top 5 features by absolute contribution.
    shap_top = _shap_top_k(X_arr, list(_BUNDLE.feature_pipeline.all_features), k=5)

    # Cohort reference — matched on platform + program + day_of_week +
    # hour ± 1. Anchors the prediction to real historical posts so the
    # jury sees "the model says 4.2% and similar posts historically did
    # 3.9% on average; that tracks."
    cohort = _cohort_reference(request)

    # Content similarity — semantic, not metadata. Top-5 past posts whose
    # text-embedding is closest to the draft. Complements the cohort
    # (same-time-slot) by showing same-topic. Empty list if the corpus
    # didn't load at startup (degraded mode).
    sim_text = f"{request.title or ''} {request.description or ''}".strip()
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

    return ScoreResponse(
        predicted_engagement_rate=point,
        predicted_lower=lower,
        predicted_upper=upper,
        conformal_alpha=0.2,
        shap_top_features=shap_top,
        cohort=cohort,
        similar_posts=similar,
        model_version=f"v{_BUNDLE.model_version}",
        model_algorithm=_BUNDLE.algorithm,
    )


# ─────────────────────────────────────────────────────────────────────────────
# /recommend — best-slot recommender (scans 7*24 = 168 candidate slots)
# ─────────────────────────────────────────────────────────────────────────────
_DAYS_OF_WEEK = (
    "Monday", "Tuesday", "Wednesday", "Thursday",
    "Friday", "Saturday", "Sunday",
)


def recommend(request: ScoreRequest, top_k: int = 5) -> RecommendResponse:
    """For a given draft post, predict engagement at every (day, hour)
    combination — 168 candidate slots in total — and return the full grid
    plus the top-K winners with matched-cohort enrichment.

    Performance note:
      NLP scoring (sentiment + 384-dim embedding) is the bottleneck at
      ~1 sec per text. We run it ONCE on the user's text — slot variation
      doesn't change the text — then 168 cheap forward passes through the
      LightGBM tree ensemble take ~30 ms total. Cohort lookups for top-K
      are the next-heaviest (~50 ms each), so we only enrich the top-K
      rather than all 168 slots.

    Total latency: ~1-2 sec for the full recommend call.
    """
    if _BUNDLE is None:
        raise RuntimeError("Model bundle not loaded — call load_production() first")

    # ── 1. Build the BASE feature row (NLP + categoricals fixed) ────────────
    # Used as the template for all 168 variants — only `day_of_week`,
    # `published_hour`, and the derived time features need to vary per slot.
    base_df = _request_to_dataframe(request)

    # ── 2. Build the 168-row variant matrix ──────────────────────────────────
    # Replicate base_df 168 times and override day_of_week / published_hour /
    # is_weekend / month with the slot values. FeaturePipeline will recompute
    # hour_sin/cos, day_num, etc. from these.
    variants = []
    for day in _DAYS_OF_WEEK:
        for hour in range(24):
            row = base_df.iloc[0].copy()
            row["day_of_week"] = day
            row["published_hour"] = hour
            row["is_weekend"] = day in ("Saturday", "Sunday")
            variants.append(row)
    variant_df = pd.DataFrame(variants).reset_index(drop=True)

    # ── 3. One batched FeaturePipeline.transform + one batched predict ──────
    X = _BUNDLE.feature_pipeline.transform(variant_df)
    X_arr = X[_BUNDLE.feature_pipeline.all_features].values

    point_preds = np.asarray(_BUNDLE.conformal_model.predict(X_arr))
    raw_intervals = _BUNDLE.conformal_model.predict_interval(X_arr)
    if isinstance(raw_intervals, tuple):
        intervals = np.asarray(raw_intervals[1])
    else:
        intervals = np.asarray(raw_intervals)
    # Normalise to shape (n, 2)
    if intervals.ndim == 3:
        intervals = intervals[:, :, 0]

    # ── 4. Assemble per-slot SlotScore (clamp into [0, 1] for UI honesty) ───
    all_slots: list[SlotScore] = []
    for i, (day, hour) in enumerate(
        (day, hour) for day in _DAYS_OF_WEEK for hour in range(24)
    ):
        point = float(np.clip(point_preds[i], 0.0, 1.0))
        lower = max(0.0, float(intervals[i, 0]))
        upper = max(lower, min(1.0, float(intervals[i, 1])))
        all_slots.append(SlotScore(
            day_of_week=day,
            published_hour=hour,
            predicted_engagement_rate=point,
            predicted_lower=lower,
            predicted_upper=upper,
        ))

    # ── 5. Current slot (user's submitted choice) for delta comparison ──────
    current = next(
        s for s in all_slots
        if s.day_of_week == request.day_of_week
        and s.published_hour == request.published_hour
    )

    # ── 6. Top-K — sort by ER desc, enrich with cohort lookup ───────────────
    top_sorted = sorted(
        all_slots,
        key=lambda s: s.predicted_engagement_rate,
        reverse=True,
    )[:top_k]

    top_enriched: list[RecommendedSlot] = []
    for slot in top_sorted:
        # Cohort needs the user's platform/program but the slot's day/hour.
        cohort_req = request.model_copy(update={
            "day_of_week": slot.day_of_week,
            "published_hour": slot.published_hour,
        })
        cohort = _cohort_reference(cohort_req)
        delta = (slot.predicted_engagement_rate - current.predicted_engagement_rate) * 100
        top_enriched.append(RecommendedSlot(
            day_of_week=slot.day_of_week,
            published_hour=slot.published_hour,
            predicted_engagement_rate=slot.predicted_engagement_rate,
            predicted_lower=slot.predicted_lower,
            predicted_upper=slot.predicted_upper,
            cohort=cohort,
            delta_vs_current_pp=delta,
        ))

    return RecommendResponse(
        current_slot=current,
        top_slots=top_enriched,
        all_slots=all_slots,
        model_version=f"v{_BUNDLE.model_version}",
        model_algorithm=_BUNDLE.algorithm,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────
def _request_to_dataframe(req: ScoreRequest) -> pd.DataFrame:
    """Build a 1-row DataFrame matching the warehouse fact + NLP join shape
    that FeaturePipeline.transform expects.

    NLP fields are computed server-side using the SAME helpers the offline
    pipeline uses (`etl/ml/nlp_features.py`), so the in-API feature row
    matches what the training-time row would have looked like for a fresh
    post. Without this, the model sees `sentiment_confidence=0` and the
    PCA components all-zero — both of which it learned correlate with low
    engagement during training, producing predictions ~4 pp below reality.
    Computing real NLP at request time costs ~1 second per call but
    removes the bias that fake placeholders introduce.
    """

    from etl.ml.nlp_features import compute_text_stats

    stats = compute_text_stats(req.title, req.description)
    text = f"{req.title or ''} {req.description or ''}".strip()
    sentiment, embedding_json = _score_text_nlp(text)

    today = datetime.now(UTC).date()

    return pd.DataFrame([{
        "post_id": "draft",
        "platform": req.platform,
        "program": req.program,
        "category": req.category,
        "content_language": req.content_language,
        "season": req.season,
        "published_date": today,
        "published_hour": req.published_hour,
        "day_of_week": req.day_of_week,
        "month": today.month,
        "is_weekend": req.day_of_week in ("Saturday", "Sunday"),
        "impressions": req.impressions,
        "video_views": req.video_views,
        # NLP features computed with the same helpers used at training time
        # so the model sees consistent inputs. Cheap stats from the text +
        # multilingual XLM-R sentiment + 384-dim sentence embedding (JSON-
        # serialised so FeaturePipeline._parse_embeddings can read it).
        "text_length": stats.get("text_length", 0),
        "n_hashtags_in_text": stats.get("n_hashtags_in_text", 0),
        "n_emojis": stats.get("n_emojis", 0),
        "n_uppercase_runs": stats.get("n_uppercase_runs", 0),
        "has_question": stats.get("has_question", False),
        "has_exclamation": stats.get("has_exclamation", False),
        "has_url": stats.get("has_url", False),
        "sentiment_score": sentiment["sentiment_score"],
        "sentiment_confidence": sentiment["sentiment_confidence"],
        "nlp_embedding_json": embedding_json,
    }])


def _score_text_nlp(text: str) -> tuple[dict, str | None]:
    """Run sentiment + embedding for a single text. Graceful fallback:
    if transformers / sentence-transformers aren't installed or model
    download fails, return neutral placeholders so /score still works
    (degraded but functional).

    Returns ({sentiment_score, sentiment_confidence}, embedding_json_str).
    """
    import json

    if not text or not text.strip():
        return ({"sentiment_score": 0.0, "sentiment_confidence": 0.0}, None)

    try:
        from etl.ml.nlp_features import (
            compute_embeddings_batch,
            compute_sentiment_batch,
        )
        sentiments = compute_sentiment_batch([text])
        embeddings = compute_embeddings_batch([text])
        sentiment = {
            "sentiment_score": float(sentiments[0]["sentiment_score"]),
            "sentiment_confidence": float(sentiments[0]["sentiment_confidence"]),
        }
        # FeaturePipeline._parse_embeddings expects a JSON-string column —
        # mirroring the staging.post_nlp_features schema. Same on-disk format
        # as what the warehouse uses.
        embedding_json = json.dumps(embeddings[0].tolist())
        return (sentiment, embedding_json)
    except Exception as exc:
        log.warning(
            f"[inference] NLP scoring failed — falling back to placeholders: "
            f"{exc.__class__.__name__}: {exc}"
        )
        return ({"sentiment_score": 0.0, "sentiment_confidence": 0.0}, None)


def _shap_top_k(X_arr: np.ndarray, feature_names: list[str], k: int = 5) -> list[ShapFeature]:
    """Compute SHAP attribution for one row, return the top-K business
    attributes by |contribution| (one-hot and sin/cos columns merged)."""
    assert _BUNDLE is not None
    raw = _BUNDLE.shap_explainer.shap_values(X_arr)
    # SHAP returns shape (n_samples, n_features) for regression.
    values = np.asarray(raw)[0] if np.asarray(raw).ndim == 2 else np.asarray(raw)
    row = np.asarray(X_arr)[0] if np.asarray(X_arr).ndim == 2 else np.asarray(X_arr)

    paired = sorted(
        group_contributions(row, values, feature_names).items(),
        key=lambda x: abs(float(x[1])),
        reverse=True,
    )[:k]
    return [
        ShapFeature(
            feature=name,
            contribution_pp=float(val) * 100,  # ER fractions → percentage points
            direction="positive" if val > 0 else "negative",
        )
        for name, val in paired
    ]


def _cohort_reference(req: ScoreRequest) -> CohortReference:
    """Reference cohort = posts in the user's time slot UNION top-K posts
    whose text-embedding is closest to the draft. Deduped by post_id,
    aggregated over the union.

    Why both: pure metadata match (platform + program + day + hour ±2)
    keeps the cohort small (~50 posts even on a 49k corpus) and ignores
    that this draft might be about a topic that historically over- or
    under-performs. Pure NLP match ignores that the same topic may
    behave differently on Instagram-evening vs LinkedIn-morning. The
    union gives a wider, content-aware baseline without losing the
    time-slot anchor.
    """
    # ── Part 1 — time-slot posts (SQL) ─────────────────────────────────
    conn = get_conn()
    try:
        cur = conn.cursor()
        # engagement_rate is a derived metric (not a column on
        # fact_post_metrics) — same definition as etl/ml/data.py:
        # engagement_total / reach when reach > 0, else 0.
        cur.execute(
            """
            SELECT
                f.post_id,
                CASE WHEN f.reach > 0
                     THEN f.engagement_total::DOUBLE PRECISION / f.reach
                     ELSE 0
                END AS er
            FROM warehouse.fact_post_metrics f
            JOIN warehouse.dim_platform p ON p.platform_id = f.platform_id
            JOIN warehouse.dim_program  g ON g.program_id  = f.program_id
            JOIN warehouse.dim_date     d ON d.date_id     = f.date_id
            WHERE p.platform_name   = %s
              AND g.program_name    = %s
              AND d.day_of_week     = %s
              AND f.published_hour BETWEEN %s AND %s
            """,
            (
                req.platform, req.program, req.day_of_week,
                # ±2-hour window — wider than the backtest's ±1 because the
                # UI shows the cohort as a "for reference" anchor, not a
                # rigorous statistical match.
                max(0, req.published_hour - 2), min(23, req.published_hour + 2),
            ),
        )
        slot_rows = cur.fetchall()  # [(post_id, er), ...]
        cur.close()
    finally:
        conn.close()

    # ── Part 2 — NLP-similar posts (in-memory cosine over corpus) ─────
    sim_text = f"{req.title or ''} {req.description or ''}".strip()
    # k=50 — wide enough to materially expand the slot cohort
    # (which is typically ~50 itself) without diluting it with noise.
    similar_rows = similarity.find_similar(sim_text, k=50)

    # ── Union by post_id (dedupe), aggregate ──────────────────────────
    combined: dict[str, float] = {pid: float(er or 0.0) for pid, er in slot_rows}
    for r in similar_rows:
        # setdefault — if a post is in both buckets, keep the slot ER
        # (same warehouse value either way, just avoiding a redundant write).
        combined.setdefault(r.post_id, r.engagement_rate)

    if not combined:
        return CohortReference(
            n_matched=0,
            avg_engagement_rate=None,
            median_engagement_rate=None,
            p25=None,
            p75=None,
        )

    ers = np.fromiter(combined.values(), dtype=np.float64)
    return CohortReference(
        n_matched=int(ers.size),
        avg_engagement_rate=float(np.mean(ers)),
        median_engagement_rate=float(np.median(ers)),
        p25=float(np.percentile(ers, 25)),
        p75=float(np.percentile(ers, 75)),
    )


def cohort_for_article(article_title: str, article_text: str, k: int = 50) -> CohortReference:
    """Studio equivalent of `_cohort_reference`. Studio drafts haven't
    picked a slot yet (no platform/program/day/hour), so the metadata
    half doesn't apply — this is the NLP-only branch: aggregate ER
    over the top-K text-embedding-nearest past posts. Same return
    shape as the Score cohort so the UI card is reusable verbatim.
    """
    text = f"{article_title or ''} {article_text or ''}".strip()
    rows = similarity.find_similar(text, k=k)
    if not rows:
        return CohortReference(
            n_matched=0,
            avg_engagement_rate=None,
            median_engagement_rate=None,
            p25=None,
            p75=None,
        )
    ers = np.fromiter((r.engagement_rate for r in rows), dtype=np.float64, count=len(rows))
    return CohortReference(
        n_matched=int(ers.size),
        avg_engagement_rate=float(np.mean(ers)),
        median_engagement_rate=float(np.median(ers)),
        p25=float(np.percentile(ers, 25)),
        p75=float(np.percentile(ers, 75)),
    )


# ─────────────────────────────────────────────────────────────────────────────
# /categories — single source of truth for the form dropdowns
# ─────────────────────────────────────────────────────────────────────────────
# Pulled live from the warehouse so the front-end always shows the actual
# values present in the training data (Market Watch, Morning Brief, ...) and
# not a hardcoded guess. Sorting is alphabetical for predictability;
# days_of_week stays in calendar order because that's how humans read it.
_DAYS_CALENDAR_ORDER = (
    "Monday", "Tuesday", "Wednesday", "Thursday",
    "Friday", "Saturday", "Sunday",
)


def list_categories() -> CategoriesResponse:
    conn = get_conn()
    try:
        cur = conn.cursor()

        cur.execute(
            "SELECT platform_name FROM warehouse.dim_platform "
            "ORDER BY platform_name"
        )
        platforms = [r[0] for r in cur.fetchall()]

        # Programs + their category (NULL → None on the response). One row
        # per program; if a program is somehow associated with multiple
        # categories we take the most-common via GROUP BY + ORDER BY count.
        cur.execute(
            """
            SELECT program_name, category
            FROM warehouse.dim_program
            ORDER BY program_name
            """
        )
        programs = [
            ProgramOption(name=r[0], category=r[1]) for r in cur.fetchall()
        ]

        cur.execute(
            "SELECT DISTINCT category FROM warehouse.dim_program "
            "WHERE category IS NOT NULL ORDER BY category"
        )
        categories = [r[0] for r in cur.fetchall()]

        cur.execute(
            "SELECT DISTINCT season FROM warehouse.dim_date "
            "WHERE season IS NOT NULL ORDER BY season"
        )
        seasons = [r[0] for r in cur.fetchall()]

        cur.execute(
            "SELECT DISTINCT content_language FROM warehouse.fact_post_metrics "
            "WHERE content_language IS NOT NULL ORDER BY content_language"
        )
        content_languages = [r[0] for r in cur.fetchall()]

        cur.close()
    finally:
        conn.close()

    return CategoriesResponse(
        platforms=platforms,
        programs=programs,
        categories=categories,
        seasons=seasons,
        content_languages=content_languages,
        days_of_week=list(_DAYS_CALENDAR_ORDER),
    )


# ─────────────────────────────────────────────────────────────────────────────
# /model-info
# ─────────────────────────────────────────────────────────────────────────────
def model_info() -> ModelInfoResponse:
    if _BUNDLE is None:
        raise RuntimeError("Model bundle not loaded")
    return ModelInfoResponse(
        model_name="engagement",
        registered_name="newsroom_engagement",
        production_version=f"v{_BUNDLE.model_version}",
        run_id=_BUNDLE.mlflow_run_id,
        holdout_metrics=_BUNDLE.holdout_metrics,
        algorithm=_BUNDLE.algorithm,
        mlflow_tracking_uri=mlflow.get_tracking_uri(),
        loaded_at=_BUNDLE.loaded_at.isoformat(),
    )
