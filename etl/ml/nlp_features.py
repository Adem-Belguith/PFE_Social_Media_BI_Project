"""
Multilingual NLP features for Express FM post text.

Phase 3a step 8.

What this gives you
-------------------
For every (non-deleted) post in `staging.raw_posts`, three families of
features are computed from the `title + description` text:

  Text stats     - length, n_hashtags_in_text, n_emojis, n_uppercase_runs,
                   has_question / has_exclamation / has_url. Pure Python.

  Sentiment      - 3-class (NEGATIVE / NEUTRAL / POSITIVE) via the
                   multilingual XLM-RoBERTa model
                   `cardiffnlp/twitter-xlm-roberta-base-sentiment`. Works
                   on Arabic, French, English in one model — important
                   because Express FM posts mix all three.

  Sentence embedding - 384-dim vector via
                   `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`.
                   Stored raw as a JSONB array in
                   staging.post_nlp_features.embedding. PCA reduction is
                   done at TRAINING time inside the feature pipeline so
                   the projection is fit on training data only — no
                   leakage from holdout into the PCA basis.

Caching design
--------------
Sentiment inference + embedding generation are SLOW on CPU (~1-2 minutes
for 2k posts on a typical laptop). We MD5-hash the (title || '|' ||
description) string and store it alongside the features. On subsequent
runs, posts whose hash is unchanged skip recomputation entirely. New or
edited posts trigger fresh inference. `force_refresh=True` on the entry
point invalidates the cache and recomputes everything (use after
upgrading the NLP_MODEL_VERSION).

Lazy model loading
------------------
The transformer + sentence-transformers models together pull ~700MB from
HuggingFace Hub on first use and add several seconds of import-time
overhead. We import them at module level (so any caller that simply
imports etl.ml.nlp_features doesn't trigger the load) but instantiate
lazily inside getter functions. Tests that don't actually run inference
import fine without downloading anything.

Graceful degradation
--------------------
If torch / transformers / sentence-transformers aren't installed (for
example in a slim Docker image), `NLP_AVAILABLE` is False and
`score_nlp_features()` becomes a no-op. The engagement model handles
missing NLP features via FeaturePipeline's NaN handling — predictions
still work, just without the textual signal.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re

import numpy as np
import psycopg2.extras

log = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Soft dependency on the heavy NLP stack — tests still import this module.
# ─────────────────────────────────────────────────────────────────────────────
try:
    from sentence_transformers import SentenceTransformer
    from transformers import pipeline

    NLP_AVAILABLE = True
except ImportError:  # pragma: no cover — exercised only when libs absent
    NLP_AVAILABLE = False
    log.warning(
        "[nlp] torch/transformers/sentence-transformers not installed — "
        "score_nlp_features() will be a no-op. Install via "
        "`pip install -r requirements.txt` to enable NLP features."
    )


# Bump this when changing models or text preprocessing so the cache invalidates.
NLP_MODEL_VERSION = "v1_xlmr-twitter_minilm-multilingual"

SENTIMENT_MODEL_NAME = "cardiffnlp/twitter-xlm-roberta-base-sentiment"
EMBEDDING_MODEL_NAME = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"

# Compile regexes once. The emoji range covers the BMP supplementary planes
# where most Unicode emoji live; not exhaustive but catches the bulk.
EMOJI_PATTERN = re.compile(
    r"[\U0001F300-\U0001FAFF☀-➿⌀-⏿⬀-⯿]+",
)
URL_PATTERN = re.compile(r"https?://\S+", flags=re.IGNORECASE)
HASHTAG_PATTERN = re.compile(r"#\w+", flags=re.UNICODE)
UPPERCASE_RUN_PATTERN = re.compile(r"[A-Z]{3,}")


# ─────────────────────────────────────────────────────────────────────────────
# Pure-Python feature helpers (testable without ML deps)
# ─────────────────────────────────────────────────────────────────────────────
def text_hash(title: str | None, description: str | None) -> str:
    """MD5 of the concatenated title + '|' + description.

    The separator prevents collisions like ('foo', 'bar') vs ('foobar', '').
    """
    payload = f"{title or ''}|{description or ''}".encode()
    # usedforsecurity=False: this MD5 is a cache key (re-infer NLP only when
    # the post text changes), not a security primitive — see module docstring.
    return hashlib.md5(payload, usedforsecurity=False).hexdigest()


def compute_text_stats(title: str | None, description: str | None) -> dict:
    """Cheap regex-driven stats. Always available — no ML deps required."""
    text = (title or "") + " " + (description or "")
    return {
        "text_length":        len(text),
        "n_hashtags_in_text": len(HASHTAG_PATTERN.findall(text)),
        "n_emojis":           len(EMOJI_PATTERN.findall(text)),
        "n_uppercase_runs":   len(UPPERCASE_RUN_PATTERN.findall(text)),
        "has_question":       "?" in text,
        "has_exclamation":    "!" in text,
        "has_url":            bool(URL_PATTERN.search(text)),
    }


# ─────────────────────────────────────────────────────────────────────────────
# Lazy model loaders
# ─────────────────────────────────────────────────────────────────────────────
_sent_pipeline = None
_emb_model = None


def _get_sentiment_pipeline():
    """Lazily load the multilingual sentiment classifier.

    We construct the tokenizer explicitly with `use_fast=False` to force the
    SentencePiece (slow) path. transformers 5.x has a regression where some
    XLM-R-class models' SentencePiece BPE files are misidentified as tiktoken
    format, and the fast-tokenizer conversion crashes. Slow tokenizer is the
    canonical loader for these models anyway — slightly higher latency, same
    accuracy.
    """
    global _sent_pipeline
    if _sent_pipeline is None:
        if not NLP_AVAILABLE:
            raise RuntimeError("NLP libs not installed — cannot load sentiment model.")
        log.info(f"[nlp] loading sentiment model: {SENTIMENT_MODEL_NAME}")
        from transformers import AutoModelForSequenceClassification, AutoTokenizer

        tokenizer = AutoTokenizer.from_pretrained(
            SENTIMENT_MODEL_NAME, use_fast=False
        )
        model = AutoModelForSequenceClassification.from_pretrained(SENTIMENT_MODEL_NAME)
        _sent_pipeline = pipeline(
            task="text-classification",
            model=model,
            tokenizer=tokenizer,
            top_k=None,
            device=-1,
            truncation=True,
            max_length=512,
        )
    return _sent_pipeline


def _get_embedding_model():
    """Lazily load the multilingual sentence embedder."""
    global _emb_model
    if _emb_model is None:
        if not NLP_AVAILABLE:
            raise RuntimeError("NLP libs not installed — cannot load embedding model.")
        log.info(f"[nlp] loading embedding model: {EMBEDDING_MODEL_NAME}")
        _emb_model = SentenceTransformer(EMBEDDING_MODEL_NAME)
    return _emb_model


# Map the model's labels to our normalised vocabulary. cardiffnlp/twitter-xlm
# returns 'Negative' / 'Neutral' / 'Positive' (titlecase).
_LABEL_MAP = {
    "Negative": "NEGATIVE", "negative": "NEGATIVE", "NEGATIVE": "NEGATIVE",
    "Neutral":  "NEUTRAL",  "neutral":  "NEUTRAL",  "NEUTRAL":  "NEUTRAL",
    "Positive": "POSITIVE", "positive": "POSITIVE", "POSITIVE": "POSITIVE",
    "LABEL_0": "NEGATIVE", "LABEL_1": "NEUTRAL", "LABEL_2": "POSITIVE",
}
_SCORE_MAP = {"NEGATIVE": -1.0, "NEUTRAL": 0.0, "POSITIVE": 1.0}


def compute_sentiment_batch(texts: list[str]) -> list[dict]:
    """Run multilingual sentiment over a batch of texts.

    Returns a list of dicts with the keys `sentiment_label`,
    `sentiment_score` (signed: -1/0/+1), `sentiment_confidence`.

    batch_size=128 was chosen empirically: on CPU, larger batches
    amortise per-batch overhead (tokenisation + tensor allocation) and
    triple throughput vs 32 with comparable RAM. Going past 128 stalls
    on RAM pressure for 47k+ post backfills.
    """
    pipe = _get_sentiment_pipeline()
    raw_results = pipe(texts, batch_size=128)
    out = []
    for result in raw_results:
        # With top_k=None, each result is a list of {label, score} per class.
        top = max(result, key=lambda r: r["score"])
        label = _LABEL_MAP.get(top["label"], "NEUTRAL")
        out.append({
            "sentiment_label":       label,
            "sentiment_score":       _SCORE_MAP.get(label, 0.0),
            "sentiment_confidence":  float(top["score"]),
        })
    return out


def compute_embeddings_batch(texts: list[str]) -> np.ndarray:
    """Encode a batch of texts to 384-dim sentence embeddings.

    show_progress_bar=True so 47k+ post backfills give the operator
    visible feedback instead of looking hung. batch_size=128 matches
    the sentiment pipeline rationale (CPU throughput / RAM trade-off).
    """
    model = _get_embedding_model()
    return model.encode(
        texts,
        batch_size=128,
        show_progress_bar=True,
        convert_to_numpy=True,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Main entry: scan staging.raw_posts, compute features for missing/changed
# rows, upsert into staging.post_nlp_features.
# ─────────────────────────────────────────────────────────────────────────────
def score_nlp_features(conn, force_refresh: bool = False) -> int:
    """Compute NLP features for any post whose text_hash is missing or stale.

    Returns the number of rows upserted. `force_refresh=True` re-runs the
    full corpus (use after bumping NLP_MODEL_VERSION).
    """
    if not NLP_AVAILABLE:
        log.warning("[nlp] NLP libs unavailable — score_nlp_features() is a no-op.")
        return 0

    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT
                p.post_id,
                p.title,
                p.description,
                n.text_hash,
                n.nlp_model_version
            FROM staging.raw_posts p
            LEFT JOIN staging.post_nlp_features n ON n.post_id = p.post_id
            WHERE p.is_deleted = FALSE
        """)
        rows = cur.fetchall()
    finally:
        cur.close()

    todo: list[tuple[str, str, str, str]] = []
    for post_id, title, description, existing_hash, existing_ver in rows:
        current_hash = text_hash(title, description)
        needs_compute = (
            force_refresh
            or existing_hash is None
            or existing_hash != current_hash
            or existing_ver != NLP_MODEL_VERSION
        )
        if needs_compute:
            todo.append((post_id, title or "", description or "", current_hash))

    log.info(
        f"[nlp] {len(rows):,} active posts, "
        f"{len(rows) - len(todo):,} cached, {len(todo):,} to recompute"
    )

    if not todo:
        return 0

    texts = [(t + " " + d).strip() or "(empty)" for _, t, d, _ in todo]

    log.info(f"[nlp] running multilingual sentiment on {len(texts):,} texts...")
    sentiments = compute_sentiment_batch(texts)

    log.info(f"[nlp] computing 384-dim sentence embeddings for {len(texts):,} texts...")
    embeddings = compute_embeddings_batch(texts)

    upsert_rows = []
    for i, (post_id, title, description, current_hash) in enumerate(todo):
        stats = compute_text_stats(title, description)
        sent = sentiments[i]
        emb = embeddings[i].tolist()
        upsert_rows.append((
            post_id, current_hash,
            stats["text_length"], stats["n_hashtags_in_text"], stats["n_emojis"],
            stats["n_uppercase_runs"],
            stats["has_question"], stats["has_exclamation"], stats["has_url"],
            sent["sentiment_label"], sent["sentiment_score"], sent["sentiment_confidence"],
            json.dumps(emb, separators=(",", ":")),
            NLP_MODEL_VERSION,
        ))

    cur = conn.cursor()
    try:
        psycopg2.extras.execute_values(
            cur,
            """
            INSERT INTO staging.post_nlp_features (
                post_id, text_hash,
                text_length, n_hashtags_in_text, n_emojis, n_uppercase_runs,
                has_question, has_exclamation, has_url,
                sentiment_label, sentiment_score, sentiment_confidence,
                embedding, nlp_model_version
            ) VALUES %s
            ON CONFLICT (post_id) DO UPDATE SET
                text_hash            = EXCLUDED.text_hash,
                text_length          = EXCLUDED.text_length,
                n_hashtags_in_text   = EXCLUDED.n_hashtags_in_text,
                n_emojis             = EXCLUDED.n_emojis,
                n_uppercase_runs     = EXCLUDED.n_uppercase_runs,
                has_question         = EXCLUDED.has_question,
                has_exclamation      = EXCLUDED.has_exclamation,
                has_url              = EXCLUDED.has_url,
                sentiment_label      = EXCLUDED.sentiment_label,
                sentiment_score      = EXCLUDED.sentiment_score,
                sentiment_confidence = EXCLUDED.sentiment_confidence,
                embedding            = EXCLUDED.embedding,
                nlp_model_version    = EXCLUDED.nlp_model_version,
                computed_at          = NOW()
            """,
            upsert_rows,
            template="(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s)",
            page_size=200,
        )
    finally:
        cur.close()

    log.info(f"[nlp] upserted {len(upsert_rows):,} rows into staging.post_nlp_features")
    return len(upsert_rows)


# ─────────────────────────────────────────────────────────────────────────────
# CLI entry
# ─────────────────────────────────────────────────────────────────────────────
if __name__ == "__main__":  # pragma: no cover
    import argparse
    import os
    import sys

    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
    from config.settings import LOG_FORMAT, LOG_LEVEL
    from etl.db import get_conn

    logging.basicConfig(level=LOG_LEVEL, format=LOG_FORMAT)

    parser = argparse.ArgumentParser(description="Compute / refresh NLP features.")
    parser.add_argument("--force", action="store_true",
                        help="Recompute even for posts whose text_hash matches.")
    args = parser.parse_args()

    conn = get_conn()
    try:
        n = score_nlp_features(conn, force_refresh=args.force)
        conn.commit()
        log.info(f"Done — {n} rows refreshed.")
    finally:
        conn.close()
