"""Content-similarity lookup over the warehouse's 49k post embeddings.

Loaded once at API startup: pulls every (post_id, title, platform, program,
engagement_rate, embedding) row from `staging.post_nlp_features` joined to
the warehouse fact, materialises the embeddings as a single L2-normalised
numpy matrix in process memory (~75 MB for 49k × 384 float32), then serves
per-request queries by embedding the draft text once and dotting against the
matrix — cosine similarity on unit vectors is just a dot product.

Why in-memory and not pgvector: zero schema changes, no extension install,
no migration; the matrix fits comfortably in the api container's RAM budget
and ANN over 49k rows in numpy is ~10 ms, well under the "feels instant"
threshold. If the corpus grows past ~500k, swap this module for a pgvector
HNSW index without touching the call sites.

Graceful degradation: any failure (DB down at startup, NLP model missing,
empty corpus) leaves `is_loaded()` returning False and `find_similar`
returning an empty list — the /score endpoint stays up, the UI just hides
the similar-posts card.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass

import numpy as np

from etl.db import get_conn

log = logging.getLogger(__name__)


@dataclass
class SimilarPostRow:
    post_id: str
    title: str
    platform: str
    program: str
    engagement_rate: float
    similarity: float  # 0–1, cosine on L2-normalised vectors


# Module-level cache. None until load_corpus() succeeds.
_EMBEDDINGS: np.ndarray | None = None   # shape (N, 384), L2-normalised, float32
_META: list[dict] | None = None         # parallel list of post metadata


def is_loaded() -> bool:
    return _EMBEDDINGS is not None and _META is not None and len(_META) > 0


def corpus_size() -> int:
    return 0 if _META is None else len(_META)


def load_corpus() -> int:
    """Build the in-memory embedding matrix. Returns the number of rows
    loaded (0 on any failure — caller doesn't need to handle exceptions).
    Safe to call repeatedly; replaces the cache atomically on success.
    """
    global _EMBEDDINGS, _META
    try:
        conn = get_conn()
        try:
            cur = conn.cursor()
            # JOIN keeps only posts that have BOTH an embedding AND a warehouse
            # fact row — these are the only posts we can show as a similarity
            # result (we need the title for the card, the ER for the stat,
            # and the embedding for the match). Soft-deleted staging rows are
            # already excluded from fact_post_metrics by the transform.
            cur.execute(
                """
                SELECT
                    n.post_id,
                    COALESCE(sp.title, '(no title)') AS title,
                    pl.platform_name,
                    pr.program_name,
                    CASE WHEN f.reach > 0
                         THEN f.engagement_total::DOUBLE PRECISION / f.reach
                         ELSE 0
                    END AS er,
                    n.embedding
                FROM staging.post_nlp_features n
                JOIN warehouse.fact_post_metrics f ON f.post_id = n.post_id
                JOIN warehouse.dim_platform pl     ON pl.platform_id = f.platform_id
                JOIN warehouse.dim_program  pr     ON pr.program_id  = f.program_id
                LEFT JOIN staging.raw_posts sp     ON sp.post_id = n.post_id
                WHERE n.embedding IS NOT NULL
                """
            )
            rows = cur.fetchall()
            cur.close()
        finally:
            conn.close()
    except Exception as exc:
        log.warning(f"[similarity] corpus load failed: {exc!r} — similar-posts disabled")
        return 0

    if not rows:
        log.warning("[similarity] no embeddings found in staging.post_nlp_features — similar-posts disabled")
        return 0

    meta: list[dict] = []
    vectors: list[np.ndarray] = []
    for post_id, title, platform, program, er, emb_json in rows:
        try:
            # JSONB columns come back from psycopg2 as Python lists already
            # (registered JSON adapter), but defensively handle the string case.
            vec = emb_json if isinstance(emb_json, list) else json.loads(emb_json)
            v = np.asarray(vec, dtype=np.float32)
            if v.ndim != 1 or v.size == 0:
                continue
        except Exception:
            continue
        meta.append({
            "post_id": post_id,
            "title": title,
            "platform": platform,
            "program": program,
            "engagement_rate": float(er or 0.0),
        })
        vectors.append(v)

    if not vectors:
        log.warning("[similarity] all embeddings failed to parse — similar-posts disabled")
        return 0

    matrix = np.stack(vectors, axis=0)
    # L2-normalise so cosine similarity == dot product.
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    matrix = matrix / norms

    _EMBEDDINGS = matrix.astype(np.float32, copy=False)
    _META = meta
    log.info(
        f"[similarity] corpus loaded: {len(_META)} posts, "
        f"embedding dim={matrix.shape[1]}, "
        f"matrix size={matrix.nbytes / 1024 / 1024:.1f} MB"
    )
    return len(_META)


def find_similar(text: str, k: int = 5) -> list[SimilarPostRow]:
    """Return the top-K posts most similar to `text` by cosine on
    sentence-embedding space. Empty list if the corpus isn't loaded or
    the text fails to embed."""
    if not is_loaded() or not text or not text.strip():
        return []

    try:
        from etl.ml.nlp_features import compute_embeddings_batch
        query_emb = compute_embeddings_batch([text])[0]
    except Exception as exc:
        log.warning(f"[similarity] embed failed for query: {exc!r}")
        return []

    q = np.asarray(query_emb, dtype=np.float32)
    qn = float(np.linalg.norm(q))
    if qn == 0:
        return []
    q = q / qn

    assert _EMBEDDINGS is not None and _META is not None
    # Cosine similarity = dot product on L2-normalised vectors. argpartition
    # is O(N) for top-K vs O(N log N) for a full sort.
    scores = _EMBEDDINGS @ q  # shape (N,)
    if k >= len(scores):
        order = np.argsort(-scores)
    else:
        # Top-K by score (descending). argpartition gives unsorted top-K, then
        # sort just those K for stable ordering in the UI.
        idx = np.argpartition(-scores, k)[:k]
        order = idx[np.argsort(-scores[idx])]

    return [
        SimilarPostRow(
            post_id=_META[i]["post_id"],
            title=_META[i]["title"],
            platform=_META[i]["platform"],
            program=_META[i]["program"],
            engagement_rate=_META[i]["engagement_rate"],
            similarity=float(scores[i]),
        )
        for i in order
    ]
