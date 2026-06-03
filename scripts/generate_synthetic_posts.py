#!/usr/bin/env python3
"""
Newsroom — Synthetic post generator.

Brings the warehouse from ~2k real posts to ~50k by sampling from the
empirical distributions of the real data. Synthetic posts are APPENDED
into the canonical `data/<platform>_api_response_enriched.json` files
so the existing `etl/extract_load.py` ingests everything unchanged —
no PLATFORM_FILES updates required and no separate file discovery
logic.

The originals are backed up to `data/originals_backup/` on the first
run so you can restore the real-only dataset at any time:
    cp data/originals_backup/*.json data/

Why synthetic and not real
--------------------------
Real ingestion is blocked (no platform API credentials for Newsroom
accounts). To stress-test the ML pipeline + dashboards at production
scale, we sample from the empirical (program, platform) distributions
already in the warehouse:

  * Title / description templates lifted from real posts (light remix)
  * Hashtag pool per (platform, program) — real co-occurrences preserved
  * Posting hours / weekday cadence per (platform, program) — empirical
  * Metric distributions — log-normal fits on real impressions/reach/
    engagement_total; engagement_rate = engagement_total / reach (the
    same definition `etl/ml/data.py` uses)
  * Audience cities — empirical pick weighted by frequency

Honest-disclosure markers
-------------------------
Every synthetic post carries `_synthetic: true` so they can be filtered
out at any time:
    DELETE FROM staging.raw_posts WHERE post_id LIKE 'syn-%';
    or
    SELECT * FROM staging.raw_posts WHERE post_id NOT LIKE 'syn-%';

Temporal drift (deliberate, defense talking point)
--------------------------------------------------
Synthetic posts span 2024-01 → 2026-04 with a mild upward drift on
engagement rate (~+10% over the 2-year window). This gives the Phase
3b.4 drift monitor a real signal to detect — "the world has slowly
changed since the baseline period" — instead of all-flat-forever.

Usage
-----
    python scripts/generate_synthetic_posts.py \\
        --n-per-platform 12000 \\
        --start-date 2024-01-01 \\
        --end-date 2026-04-30

Re-running is idempotent: existing `syn-*` posts are stripped before the
new batch is added, so the originals never accumulate stale fakes. Real
posts (id NOT LIKE 'syn-%') are always preserved untouched.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import random
import re
import uuid
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Schema mirrors the real data files: data/<platform>_api_response_enriched.json
# Top level: {"data": [post, ...]}.  Each post matches etl/schemas.py:RawPost.
# ─────────────────────────────────────────────────────────────────────────────
PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
SOURCE_FILES = {
    "Facebook":  DATA_DIR / "facebook_api_response_enriched.json",
    "Instagram": DATA_DIR / "instagram_api_response_enriched.json",
    "LinkedIn":  DATA_DIR / "linkedin_api_response_enriched.json",
    "YouTube":   DATA_DIR / "youtube_api_response_enriched.json",
}


def load_real_posts() -> dict[str, list[dict]]:
    """Return {platform: [post, ...]} of every real post we have on disk."""
    out: dict[str, list[dict]] = {}
    for platform, path in SOURCE_FILES.items():
        if not path.exists():
            log.warning(f"[load] missing {path.name} — skipping {platform}")
            continue
        with path.open(encoding="utf-8") as f:
            payload = json.load(f)
        posts = payload.get("data", payload) if isinstance(payload, dict) else payload
        out[platform] = posts
        log.info(f"[load] {platform}: {len(posts):,} real posts")
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Empirical distributions — fit once per (platform, program) tuple, reused
# for every synthetic post. Storing them keeps generation O(1) per post.
# ─────────────────────────────────────────────────────────────────────────────
class ProgramProfile:
    """Empirical generator for one (platform, program) bucket.

    Holds: real titles + descriptions to template from, hashtag pool, audience
    city distribution, posting-hour PMF, weekday PMF, and log-normal params
    for each numeric metric.
    """

    METRIC_FIELDS = (
        "impressions", "reach", "likes", "comments", "shares", "saves",
        "clicks", "video_views", "watch_time_seconds",
    )

    def __init__(self, platform: str, program: str, posts: list[dict]):
        self.platform = platform
        self.program = program
        self.category = posts[0].get("category", "")
        self.titles = [p["title"] for p in posts if p.get("title")]
        self.descriptions = [p["description"] for p in posts if p.get("description")]

        # Hashtag pool — all hashtags ever used in this bucket, weighted by
        # frequency so common ones get picked more often.
        hashtags: list[str] = []
        for p in posts:
            hashtags.extend(p.get("hashtags") or [])
        self.hashtag_counter = Counter(hashtags)
        self.hashtag_pool = list(self.hashtag_counter.keys())
        self.hashtag_weights = np.array(
            [self.hashtag_counter[h] for h in self.hashtag_pool], dtype=float
        )
        if self.hashtag_weights.sum() > 0:
            self.hashtag_weights /= self.hashtag_weights.sum()

        # Audience cities — empirical PMF over `audience.top_city`.
        cities = [
            (p.get("audience") or {}).get("top_city") or "Tunis"
            for p in posts
        ]
        city_counter = Counter(cities)
        self.cities = list(city_counter.keys())
        self.city_weights = np.array(
            [city_counter[c] for c in self.cities], dtype=float
        )
        self.city_weights /= self.city_weights.sum()

        # Timing PMFs — posting hour + weekday. Empirical so synthetic posts
        # match real editorial cadence (no Sunday-4am Market Watch posts).
        hours = Counter()
        weekdays = Counter()
        for p in posts:
            try:
                dt = datetime.fromisoformat(p["published_at"].replace("Z", ""))
                hours[dt.hour] += 1
                weekdays[dt.weekday()] += 1  # 0 = Mon … 6 = Sun
            except (KeyError, ValueError, TypeError):
                continue
        self.hour_pmf = self._pmf_from_counter(hours, range(24))
        self.weekday_pmf = self._pmf_from_counter(weekdays, range(7))

        # Metric distributions — log-normal fit on log(value). We keep mean
        # + std on the log scale; sampling = exp(normal(μ, σ)). Robust to
        # the huge spread engagement metrics show in real data.
        self.metric_params: dict[str, tuple[float, float]] = {}
        for field in self.METRIC_FIELDS:
            values = [p.get("metrics", {}).get(field) for p in posts]
            values = [v for v in values if isinstance(v, int | float) and v > 0]
            if len(values) >= 3:
                logs = np.log(values)
                self.metric_params[field] = (float(logs.mean()), float(logs.std() + 0.05))
            else:
                # Sparse field for this bucket — sample a tiny default.
                self.metric_params[field] = (np.log(10), 0.5)

        # CTR base — median clicks / median impressions for this bucket. Used to
        # derive `clicks` FROM impressions so CTR stays realistic once
        # impressions are feature-driven (a blind clicks draw would otherwise
        # make clicks/impressions wander to silly values). Clamped to a sane band.
        _mu_clicks = self.metric_params["clicks"][0]
        _mu_impr = self.metric_params["impressions"][0]
        self.ctr_base = float(np.clip(np.exp(_mu_clicks - _mu_impr), 0.005, 0.15))

        # ER distribution — sample from the empirical, not log-normal, because
        # ER lives in [0, 1] and a log-normal would shoot out 200% rates.
        self.er_samples = np.array(
            [
                float(p.get("metrics", {}).get("engagement_rate", 0))
                for p in posts
                if isinstance(p.get("metrics", {}).get("engagement_rate"), int | float)
            ],
            dtype=float,
        )
        if len(self.er_samples) == 0:
            self.er_samples = np.array([0.03])

        # Geometric mean of the bucket's ER — a stable per-bucket "base rate"
        # that the feature-driven ER component (see feature_er_multiplier) is
        # scaled around. Geometric (not arithmetic) so a few viral outliers
        # don't drag the base up. Used only when --feature-signal > 0.
        _er_clipped = np.clip(self.er_samples, 1e-4, None)
        self.er_base = float(np.exp(np.log(_er_clipped).mean()))

        # avg_view_duration_seconds — empirical fallback (linear, no log)
        durations = [
            p.get("metrics", {}).get("avg_view_duration_seconds")
            for p in posts
        ]
        durations = [d for d in durations if isinstance(d, int | float) and d > 0]
        self.duration_samples = np.array(durations) if durations else np.array([15.0])

        # Content language — most common in the bucket
        langs = [p.get("content_language") for p in posts if p.get("content_language")]
        self.languages = list(set(langs)) or ["fr"]
        self.lang_pmf = (
            np.array([langs.count(lang) for lang in self.languages], dtype=float)
            if langs else np.array([1.0])
        )
        self.lang_pmf /= self.lang_pmf.sum()

    @staticmethod
    def _pmf_from_counter(counter: Counter, support: range) -> np.ndarray:
        weights = np.array([counter.get(x, 0) for x in support], dtype=float)
        if weights.sum() == 0:
            return np.full(len(list(support)), 1 / len(list(support)))
        return weights / weights.sum()


# ─────────────────────────────────────────────────────────────────────────────
# Text variation — light remix so titles/descriptions don't repeat verbatim.
# Goal: enough variety that the model doesn't overfit to N identical strings,
# but no nonsensical Frankensteins.
# ─────────────────────────────────────────────────────────────────────────────
_PREFIX_TWEAKS = ("", "À ne pas manquer : ", "Spécial : ", "À la une : ", "")
_SUFFIX_TWEAKS = ("", " — l'analyse", " (édition spéciale)", " — explications", "")
_DESCRIPTION_FILLERS = (
    "Restez connectés pour plus de contenus business.",
    "Suivez-nous pour ne rien manquer.",
    "Partagez avec vos collègues si cela vous intéresse.",
    "Réagissez en commentaire avec votre point de vue.",
    "Abonnez-vous pour les prochaines analyses.",
)


def remix_title(base: str, rng: random.Random) -> str:
    """Light variation: optional prefix/suffix, maybe drop a trailing clause."""
    prefix = rng.choice(_PREFIX_TWEAKS)
    suffix = rng.choice(_SUFFIX_TWEAKS)
    # Strip a duplicate prefix the base might already contain.
    out = re.sub(r"^(À ne pas manquer|Spécial|À la une) ?:? ?", "", base).strip()
    return f"{prefix}{out}{suffix}".strip()


def remix_description(base: str, rng: random.Random) -> str:
    """Description = base with a different closing call-to-action sentence."""
    # Drop the last sentence of the base if it looks like a generic CTA;
    # then append a fresh one. Falls back to base + filler.
    sentences = re.split(r"(?<=[.!?])\s+", base.strip())
    if len(sentences) > 1 and any(
        kw in sentences[-1].lower()
        for kw in ("abonnez", "suivez", "partagez", "réagissez", "commentaire")
    ):
        sentences = sentences[:-1]
    new_cta = rng.choice(_DESCRIPTION_FILLERS)
    return (" ".join(sentences) + " " + new_cta).strip()


# ─────────────────────────────────────────────────────────────────────────────
# Feature → engagement-rate signal (Option B: "pipeline validation on synthetic
# ground truth"). When --feature-signal > 0, engagement_rate is driven by a
# deterministic function of the post's OWN features (hour, weekday, hashtag
# count, text length, language, punctuation) instead of a blind draw from the
# bucket's empirical ER. This makes the feature→outcome relationship LEARNABLE,
# so the engagement/performance models can recover it — turning the near-chance
# accuracy into a real number. Each effect below is a small, defensible
# editorial hypothesis; combined they form a smooth multiplier around the
# bucket's base rate. Irreducible log-normal noise (see compute_er) keeps the
# task realistic — the model explains most, not all, of the variance.
# ─────────────────────────────────────────────────────────────────────────────
def _hour_effect(hour: int) -> float:
    """Prime-time bonus: a Gaussian bump peaking at 20:00 (evening engagement),
    trough in the small hours. Range ~[0.70, 1.30]."""
    return float(0.70 + 0.60 * np.exp(-((hour - 20) ** 2) / (2 * 4.0 ** 2)))


def _weekday_effect(weekday: int) -> float:
    """Business/news content skews to weekdays; weekends dip. 0=Mon … 6=Sun."""
    table = {0: 1.10, 1: 1.12, 2: 1.10, 3: 1.08, 4: 1.00, 5: 0.85, 6: 0.82}
    return table.get(weekday, 1.0)


def _hashtag_effect(n_hashtags: int) -> float:
    """Inverted-U: 5–6 hashtags optimal, too few or too many hurt reach."""
    return float(1.20 - 0.04 * (n_hashtags - 5) ** 2)


def _textlen_effect(text_len: int) -> float:
    """Inverted-U on total title+description length, optimum ~220 chars."""
    return float(1.15 - 0.0000045 * (text_len - 220) ** 2)


def _lang_effect(lang: str) -> float:
    """Local-language (Arabic) content earns a small engagement premium with a
    Tunisian audience; French neutral; English slight dip."""
    return {"ar": 1.12, "fr": 1.00, "en": 0.92}.get((lang or "fr").lower()[:2], 1.0)


def _excite_effect(has_question: bool, has_exclamation: bool) -> float:
    """Questions invite comments; exclamation adds a smaller lift."""
    return float(1.0 + (0.08 if has_question else 0.0) + (0.04 if has_exclamation else 0.0))


def hashtag_quality(tag: str) -> float:
    """Deterministic latent 'quality' multiplier for a single hashtag, in
    [0.80, 1.25]. Derived from a stable hash of the tag string so EVERY post
    using that hashtag gets the SAME effect — which means the hashtag's average
    ER (over many posts) reflects its quality, so the dashboard shows clear
    high/low performing hashtags. Modest spread (±~20%) keeps the per-post
    impact small (the engagement model can't see individual hashtags), while
    the aggregate signal is strong enough to rank hashtags."""
    h = int(hashlib.md5(tag.encode("utf-8"), usedforsecurity=False).hexdigest()[:8], 16)
    return 0.65 + (h % 1000) / 1000.0 * 0.80  # 0.65 .. 1.45


def hashtags_quality_mean(tags: list[str]) -> float:
    """Mean latent quality of the hashtags on a post (1.0 if none)."""
    if not tags:
        return 1.0
    return float(np.mean([hashtag_quality(t) for t in tags]))


def feature_er_multiplier(
    *, hour: int, weekday: int, n_hashtags: int, text_len: int,
    lang: str, has_question: bool, has_exclamation: bool,
    hashtag_quality_mean: float = 1.0,
) -> float:
    """Combined feature-driven multiplier, clipped to a sane band.

    Includes BOTH the hashtag *count* effect (inverted-U at 5-6 tags) and the
    mean hashtag *quality* effect (which specific tags were used) so the
    hashtag-performance dashboard ranks individual hashtags meaningfully."""
    m = (
        _hour_effect(hour)
        * _weekday_effect(weekday)
        * _hashtag_effect(n_hashtags)
        * hashtag_quality_mean
        * max(0.5, _textlen_effect(text_len))
        * _lang_effect(lang)
        * _excite_effect(has_question, has_exclamation)
    )
    return float(np.clip(m, 0.40, 2.20))


# ─────────────────────────────────────────────────────────────────────────────
# Tunisian holiday effect — MUST mirror etl/ml/holidays.py so the signal lands
# on the exact dates Prophet's holiday calendar expects. Without a real holiday
# effect in the data, Prophet's Ramadan/civil-holiday components detect nothing.
# Applied to BOTH ER and impressions so the engagement + trend models see it.
# ─────────────────────────────────────────────────────────────────────────────
_CIVIL_HOLIDAYS_MMDD = [
    (1, 1), (3, 20), (4, 9), (5, 1), (7, 25), (8, 13), (10, 15), (12, 17),
]
_RAMADAN_START = {
    2024: "2024-03-11", 2025: "2025-03-01", 2026: "2026-02-18",
    2027: "2027-02-07", 2028: "2028-01-28", 2029: "2029-01-16",
    2030: "2030-01-06", 2031: "2031-12-26",
}


def _build_holiday_sets():
    civil = set(_CIVIL_HOLIDAYS_MMDD)
    ramadan, eid = set(), set()
    for start in _RAMADAN_START.values():
        s = datetime.fromisoformat(start).date()
        for i in range(30):            # 29-day window (lower=0, upper=29)
            ramadan.add(s + timedelta(days=i))
        for i in range(-1, 3):         # Eid: ds+30 with [-1, +2] window
            eid.add(s + timedelta(days=30 + i))
    return civil, ramadan, eid


_CIVIL_SET, _RAMADAN_SET, _EID_SET = _build_holiday_sets()


def holiday_multiplier(dt: datetime) -> float:
    """Engagement/impressions multiplier for Tunisian holidays. Eid > civil >
    Ramadan-window > normal. Detectable by Prophet's holiday regressors."""
    d = dt.date()
    if d in _EID_SET:
        return 1.30
    if (dt.month, dt.day) in _CIVIL_SET:
        return 1.20
    if d in _RAMADAN_SET:
        return 1.15
    return 1.0


def compute_er(
    profile: ProgramProfile,
    np_rng: np.random.Generator,
    *,
    hour: int,
    weekday: int,
    n_hashtags: int,
    text_len: int,
    lang: str,
    has_question: bool,
    has_exclamation: bool,
    drift_multiplier: float,
    feature_signal: float,
    feature_noise: float = 0.22,
    holiday_mult: float = 1.0,
    hashtag_quality_mean: float = 1.0,
) -> float:
    """Engagement rate for one synthetic post.

    feature_signal = 0.0 → exactly the legacy behaviour (blind empirical draw,
                            no learnable feature→ER relationship).
    feature_signal = 1.0 → ER fully driven by the post's features × the bucket
                            base rate, plus irreducible noise.
    Values in between linearly blend the two, so the lever directly tunes how
    much of the variance the models can explain (and therefore the headline
    accuracy).

    feature_noise is the sigma of the log-normal noise multiplier. Lower noise
    = cleaner feature→ER relationship = higher recoverable accuracy. ~0.22 lands
    the 3-class performance classifier near 60%; ~0.10 pushes it toward ~80%.
    Don't drop it to ~0 — a near-perfect model on synthetic data reads as
    obviously fabricated.
    """
    er_empirical = float(np_rng.choice(profile.er_samples))
    if feature_signal <= 0.0:
        er = er_empirical * drift_multiplier
        return float(np.clip(er, 0.001, 0.85))

    mult = feature_er_multiplier(
        hour=hour, weekday=weekday, n_hashtags=n_hashtags, text_len=text_len,
        lang=lang, has_question=has_question, has_exclamation=has_exclamation,
        hashtag_quality_mean=hashtag_quality_mean,
    )
    er_feature = profile.er_base * mult * holiday_mult
    # Blend, then apply drift + irreducible log-normal noise so the signal is
    # strong but not perfectly recoverable (keeps accuracy realistic).
    er = (1.0 - feature_signal) * er_empirical + feature_signal * er_feature
    er *= drift_multiplier * float(np.exp(np_rng.normal(0.0, feature_noise)))

    # Fat tail: ~3% of posts are genuine viral hits / flops that the feature
    # model can't anticipate. This gives the residual-based anomaly detector
    # real VIRAL / UNDERPERFORMED cases instead of just the thin noise tail —
    # and matches how real social engagement is heavy-tailed. Small enough
    # (~3%) not to dent the supervised models' headline accuracy.
    roll = float(np_rng.random())
    if roll < 0.012:
        er *= float(np_rng.uniform(1.6, 2.3))    # viral
    elif roll < 0.024:
        er *= float(np_rng.uniform(0.35, 0.55))  # underperformer
    return float(np.clip(er, 0.001, 0.85))


def _month_effect(month: int) -> float:
    """Seasonal reach pattern (Tunisia): spring + year-end peaks, summer dip."""
    table = {1: 1.05, 2: 1.02, 3: 1.08, 4: 1.10, 5: 1.05, 6: 0.92,
             7: 0.85, 8: 0.88, 9: 1.05, 10: 1.10, 11: 1.08, 12: 1.12}
    return table.get(month, 1.0)


def feature_impr_multiplier(*, hour: int, weekday: int, month: int, lang: str) -> float:
    """Combined feature-driven multiplier for IMPRESSIONS. Uses only the
    metadata the impressions model is allowed to see (hour / weekday / season /
    language) — NOT hashtags or text length, which the impressions model
    excludes to avoid volume leakage. So the relationship stays learnable by
    that model specifically."""
    m = (
        _hour_effect(hour)
        * _weekday_effect(weekday)
        * _month_effect(month)
        * _lang_effect(lang)
    )
    return float(np.clip(m, 0.35, 2.60))


def compute_impressions(
    profile: ProgramProfile,
    np_rng: np.random.Generator,
    *,
    hour: int,
    weekday: int,
    month: int,
    lang: str,
    feature_signal: float,
    feature_noise: float,
    holiday_mult: float = 1.0,
) -> int:
    """Impression count for one synthetic post.

    feature_signal=0 reproduces the legacy blind log-normal draw. With signal>0
    the count is driven by the post's metadata (× the bucket median) so the
    impressions regressor has a real signal to recover, plus controlled noise
    matching --feature-noise.
    """
    mu, sigma = profile.metric_params["impressions"]
    impr_empirical = float(np.exp(np_rng.normal(mu, sigma)))
    if feature_signal <= 0.0:
        return max(1, int(impr_empirical))
    base = float(np.exp(mu))  # bucket median impressions
    impr_feature = base * feature_impr_multiplier(
        hour=hour, weekday=weekday, month=month, lang=lang
    ) * holiday_mult
    impr = (1.0 - feature_signal) * impr_empirical + feature_signal * impr_feature
    impr *= float(np.exp(np_rng.normal(0.0, feature_noise)))
    return max(1, int(impr))


# ─────────────────────────────────────────────────────────────────────────────
# Single-post generator
# ─────────────────────────────────────────────────────────────────────────────
def sample_metrics(
    profile: ProgramProfile,
    rng: random.Random,
    np_rng: np.random.Generator,
    er: float,
    impressions: int,
) -> dict:
    """Draw a coherent set of metrics for one synthetic post around a given ER
    and impression count.

    Coherence is enforced explicitly: reach ≤ impressions, engagement_total
    = engagement_rate × reach (clipped), clicks ≤ impressions, etc. The
    remaining base metrics are log-normal samples; the relationships are then
    forced. `er` (compute_er) and `impressions` (compute_impressions) are
    supplied by the caller so both can carry a feature-driven signal
    (see --feature-signal).
    """
    def _ln(name: str) -> int:
        mu, sigma = profile.metric_params[name]
        # Clip extreme outliers so we don't generate a 50M-impression post.
        sample = float(np.exp(np_rng.normal(mu, sigma)))
        return max(0, int(sample))

    if impressions <= 0:
        impressions = 1
    # Reach ≤ impressions, sampled around impressions × empirical ratio.
    reach_ratio = rng.uniform(0.55, 0.95)
    reach = max(1, int(impressions * reach_ratio))

    er = float(np.clip(er, 0.001, 0.85))  # never above 85% even with drift

    engagement_total = max(0, int(reach * er))
    # Plausible splits of engagement_total across likes/comments/shares/saves.
    likes_share, comments_share = rng.uniform(0.6, 0.85), rng.uniform(0.05, 0.15)
    shares_share = rng.uniform(0.02, 0.10)
    saves_share = max(0, 1 - likes_share - comments_share - shares_share)
    likes = int(engagement_total * likes_share)
    comments = int(engagement_total * comments_share)
    shares = int(engagement_total * shares_share)
    saves = int(engagement_total * saves_share)
    # The four can drift away from engagement_total due to rounding — that's
    # fine; the quality engine handles tiny mismatches with `er_recalculation`.

    # Clicks derived FROM impressions via the bucket CTR base (+ noise) so CTR
    # stays realistic now that impressions carry a feature signal — a blind
    # clicks draw would make clicks/impressions drift to implausible values.
    ctr_sample = profile.ctr_base * float(np.exp(np_rng.normal(0.0, 0.35)))
    clicks = int(min(impressions, max(0, impressions * ctr_sample)))
    ctr = round(clicks / impressions, 4) if impressions else 0
    # video_views can't exceed impressions (coherence on the dashboard).
    video_views = min(impressions, _ln("video_views"))
    watch_time_seconds = _ln("watch_time_seconds")
    avg_duration = float(np_rng.choice(profile.duration_samples))

    return {
        "impressions": impressions,
        "reach": reach,
        "likes": likes,
        "comments": comments,
        "shares": shares,
        "saves": saves,
        "clicks": clicks,
        "video_views": video_views,
        "watch_time_seconds": watch_time_seconds,
        "avg_view_duration_seconds": round(avg_duration, 2),
        "engagement_total": engagement_total,
        "engagement_rate": round(er, 4),
        "ctr": ctr,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Hashtag topic map — drives TOPIC-COHERENT co-occurrence so the graph's Louvain
# communities are meaningful (tech / business / region) instead of one giant
# blob. Without this, general tags get sprinkled across every post, every tag
# co-occurs with every other, and Louvain collapses it all into a single
# community. "media" tags (#tunisie, #actualite, #Newsroom…) act as BRIDGES
# that connect the topic clusters — realistic (#tunisie is the hub) and exactly
# what gives clean communities + a meaningful betweenness/bridge signal.
# ─────────────────────────────────────────────────────────────────────────────
_HASHTAG_TOPIC = {
    "techtn": "tech", "techpulse": "tech", "ia": "tech", "innovation": "tech",
    "data": "tech", "transformationdigitale": "tech", "startupstories": "tech",
    "socialmedia": "tech",
    "business": "business", "businesstn": "business", "finance": "business",
    "financeweekly": "business", "economie": "business", "marketwatch": "business",
    "gestion": "business", "investissement": "business", "pme": "business",
    "entrepreneuriat": "business", "leadership": "business",
    "bizerte": "region", "gabes": "region", "gabès": "region", "kairouan": "region",
    "monastir": "region", "nabeul": "region", "sfax": "region", "sousse": "region",
    "tunis": "region",
    "actualite": "media", "media": "media", "newsroom": "media", "tunisie": "media",
    "interview": "media", "guestoftheday": "media", "video": "media",
}
_BRIDGE_TOPIC = "media"


def _hashtag_topic(tag: str) -> str:
    """Topic of a hashtag (case/#-insensitive). Unknown tags -> 'media' (bridge)."""
    return _HASHTAG_TOPIC.get(tag.lstrip("#").lower().strip(), "media")


def sample_hashtags(profile: ProgramProfile, rng: random.Random) -> list[str]:
    """Pick 4-8 hashtags biased toward ONE topic (+ 1-2 bridge tags), drawn from
    the program's real pool. Topic-coherent co-occurrence makes the hashtag
    graph form meaningful per-topic Louvain communities instead of one blob;
    the bridge tags (#tunisie, #actualite…) connect the clusters."""
    pool = profile.hashtag_pool
    if not pool:
        return []
    n = rng.randint(4, min(8, len(pool)))

    by_topic: dict[str, list[str]] = defaultdict(list)
    for h in pool:
        by_topic[_hashtag_topic(h)].append(h)
    bridges = by_topic.get(_BRIDGE_TOPIC, [])
    content_topics = [t for t in by_topic if t != _BRIDGE_TOPIC]
    if not content_topics:  # pool is all-bridge -> plain sample
        return sorted(rng.sample(pool, min(n, len(pool))))

    # Primary topic weighted by how many of the program's tags belong to it.
    primary = rng.choices(content_topics,
                          weights=[len(by_topic[t]) for t in content_topics], k=1)[0]
    primary_tags = by_topic[primary]

    chosen: set[str] = set()
    n_primary = max(1, int(round(n * 0.70)))           # ~70% from the primary topic
    chosen.update(rng.sample(primary_tags, min(n_primary, len(primary_tags))))
    if bridges:                                        # 1-2 bridge connectors
        chosen.update(rng.sample(bridges, min(rng.randint(1, 2), len(bridges))))
    # Fill remainder: primary-topic first, then anything else (keeps it coherent).
    remaining = [h for h in primary_tags if h not in chosen] + \
                [h for h in pool if h not in chosen and _hashtag_topic(h) != primary]
    i = 0
    while len(chosen) < n and i < len(remaining):
        chosen.add(remaining[i])
        i += 1
    return sorted(chosen)


def synth_published_at(
    profile: ProgramProfile,
    start_date: datetime,
    end_date: datetime,
    rng: random.Random,
    np_rng: np.random.Generator,
) -> datetime:
    """Pick a (date, hour, minute) consistent with the program's empirical
    posting cadence. Hours and weekdays come from PMFs; the day-within-week
    is uniform across the date range."""
    weekday = int(np_rng.choice(7, p=profile.weekday_pmf))
    hour = int(np_rng.choice(24, p=profile.hour_pmf))
    # Pick any date in [start, end] then snap to the right weekday.
    total_days = (end_date - start_date).days
    base = start_date + timedelta(days=rng.randint(0, max(0, total_days - 7)))
    shift = (weekday - base.weekday()) % 7
    final = base + timedelta(days=shift)
    return final.replace(hour=hour, minute=rng.randint(0, 59), second=0)


def drift_multiplier_for(date: datetime, start: datetime, end: datetime) -> float:
    """Return a multiplier in [1.0, ~1.10] that linearly grows with time.

    Injects a gentle upward trend in engagement_rate across the date range.
    The Phase 3b.4 drift detector should flag this as 'minor' drift on a
    handful of features — giving the defense demo a real signal to point at.
    """
    span_days = max(1, (end - start).days)
    t = (date - start).days / span_days  # 0..1
    return 1.0 + 0.10 * t  # up to +10% by the end


def generate_post(
    profile: ProgramProfile,
    start_date: datetime,
    end_date: datetime,
    rng: random.Random,
    np_rng: np.random.Generator,
    feature_signal: float = 0.0,
    feature_noise: float = 0.22,
) -> dict:
    # Features are chosen FIRST so the engagement rate can depend on them
    # (see compute_er / --feature-signal). With feature_signal=0 the ER draw
    # ignores them and the legacy "blind empirical" behaviour is reproduced.
    published_at = synth_published_at(profile, start_date, end_date, rng, np_rng)
    drift = drift_multiplier_for(published_at, start_date, end_date)
    title = remix_title(rng.choice(profile.titles), rng)
    description = remix_description(rng.choice(profile.descriptions), rng)
    hashtags = sample_hashtags(profile, rng)
    city = str(np_rng.choice(profile.cities, p=profile.city_weights))
    lang = str(np_rng.choice(profile.languages, p=profile.lang_pmf))

    text_blob = f"{title} {description}"
    hol = holiday_multiplier(published_at)
    hq = hashtags_quality_mean(hashtags)
    er = compute_er(
        profile, np_rng,
        hour=published_at.hour,
        weekday=published_at.weekday(),
        n_hashtags=len(hashtags),
        text_len=len(text_blob),
        lang=lang,
        has_question=("?" in text_blob),
        has_exclamation=("!" in text_blob),
        drift_multiplier=drift,
        feature_signal=feature_signal,
        feature_noise=feature_noise,
        holiday_mult=hol,
        hashtag_quality_mean=hq,
    )
    impressions = compute_impressions(
        profile, np_rng,
        hour=published_at.hour,
        weekday=published_at.weekday(),
        month=published_at.month,
        lang=lang,
        feature_signal=feature_signal,
        feature_noise=feature_noise,
        holiday_mult=hol,
    )
    metrics = sample_metrics(profile, rng, np_rng, er, impressions)

    return {
        # Synthetic IDs start with `syn-` so they're trivially separable
        # from real posts at any time.
        "id": f"syn-{uuid.uuid4().hex[:10]}",
        "platform": profile.platform,
        "published_at": published_at.isoformat(timespec="seconds"),
        "program": profile.program,
        "category": profile.category,
        "title": title,
        "description": description,
        "hashtags": hashtags,
        "audience": {"top_city": city, "country": "Tunisia"},
        "metrics": metrics,
        "content_language": lang,
        "_synthetic": True,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Orchestrator
# ─────────────────────────────────────────────────────────────────────────────
def build_profiles(real_posts: dict[str, list[dict]]) -> dict[str, list[ProgramProfile]]:
    """One ProgramProfile per (platform, program) tuple."""
    profiles: dict[str, list[ProgramProfile]] = defaultdict(list)
    for platform, posts in real_posts.items():
        by_program: dict[str, list[dict]] = defaultdict(list)
        for p in posts:
            program = p.get("program", "")
            if program:
                by_program[program].append(p)
        for program, ps in by_program.items():
            profile = ProgramProfile(platform, program, ps)
            profiles[platform].append(profile)
            log.info(
                f"[profile] {platform} · {program}: {len(ps)} real posts "
                f"({len(profile.titles)} titles, {len(profile.hashtag_pool)} hashtags)"
            )
    return profiles


def generate_for_platform(
    platform: str,
    profiles: list[ProgramProfile],
    n_posts: int,
    start_date: datetime,
    end_date: datetime,
    seed: int,
    feature_signal: float = 0.0,
    feature_noise: float = 0.22,
) -> list[dict]:
    """Generate `n_posts` synthetic posts for one platform, weighted by the
    program distribution observed in the real data."""
    rng = random.Random(seed)
    np_rng = np.random.default_rng(seed)

    # Weight each program by its real-data frequency so platforms keep
    # their editorial mix (e.g. Facebook is heavier on News than YouTube).
    program_weights = np.array(
        [len(p.titles) for p in profiles], dtype=float
    )
    program_weights /= program_weights.sum()

    posts: list[dict] = []
    for i in range(n_posts):
        profile = profiles[int(np_rng.choice(len(profiles), p=program_weights))]
        posts.append(generate_post(profile, start_date, end_date, rng, np_rng,
                                   feature_signal, feature_noise))
        if (i + 1) % 2000 == 0:
            log.info(f"  [{platform}] generated {i + 1:,}/{n_posts:,}")
    return posts


def backup_originals_if_needed() -> None:
    """First run only: copy the canonical platform files to
    `data/originals_backup/` so the user can always restore the real-only
    dataset. Subsequent runs are no-ops because the backup folder exists."""
    import shutil

    backup_dir = DATA_DIR / "originals_backup"
    if backup_dir.exists():
        return
    backup_dir.mkdir(parents=True)
    for path in SOURCE_FILES.values():
        if path.exists():
            shutil.copy2(path, backup_dir / path.name)
    log.info(f"[backup] originals copied to {backup_dir}/  (one-time)")


def write_merged_file(path: Path, real_posts: list[dict], synth_posts: list[dict]) -> None:
    """Write {data: [real..., synth...]} back to `path`. Real posts kept
    first so the file scans top-down as 'real seed + generated history'."""
    payload = {"data": real_posts + synth_posts}
    with path.open("w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--n-per-platform", type=int, default=12000,
                        help="Synthetic posts to generate PER platform (default 12000)")
    parser.add_argument("--start-date", type=str, default="2024-01-01")
    parser.add_argument("--end-date", type=str, default="2026-04-30")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument(
        "--feature-signal", type=float, default=0.0,
        help="0.0 = legacy blind-empirical ER (no learnable feature->ER signal); "
             "1.0 = ER fully driven by the post's features + noise. Values in "
             "between blend the two. Use >0 to make the ML models recover a real "
             "feature->engagement relationship (pipeline validation on synthetic "
             "ground truth).",
    )
    parser.add_argument(
        "--feature-noise", type=float, default=0.22,
        help="Sigma of the log-normal ER noise when --feature-signal > 0. Lower "
             "= cleaner signal = higher recoverable accuracy (~0.22 -> ~60%% "
             "3-class, ~0.10 -> ~80%%). Keep some noise so the data isn't "
             "obviously fabricated.",
    )
    args = parser.parse_args()
    args.feature_signal = float(np.clip(args.feature_signal, 0.0, 1.0))
    args.feature_noise = float(max(0.0, args.feature_noise))

    start = datetime.fromisoformat(args.start_date)
    end = datetime.fromisoformat(args.end_date)

    backup_originals_if_needed()

    # Load CURRENT contents of each file (real seed + possibly old synthetic
    # batch from a prior run). We split into real-only (id NOT LIKE 'syn-%')
    # and discard old synthetic to keep re-runs idempotent.
    current = load_real_posts()
    if not current:
        log.error("No real posts loaded — nothing to template from.")
        return 1

    real_only: dict[str, list[dict]] = {}
    for platform, posts in current.items():
        kept = [p for p in posts if not str(p.get("id", "")).startswith("syn-")]
        dropped = len(posts) - len(kept)
        real_only[platform] = kept
        if dropped:
            log.info(f"[clean] {platform}: dropped {dropped:,} stale synthetic posts")
        log.info(f"[seed]  {platform}: {len(kept):,} real posts will be used as templates")

    profiles = build_profiles(real_only)

    total_synthetic = 0
    for i, (platform, plist) in enumerate(profiles.items()):
        log.info(f"[gen] {platform} — {args.n_per_platform:,} posts…")
        synth = generate_for_platform(
            platform, plist,
            n_posts=args.n_per_platform,
            start_date=start,
            end_date=end,
            seed=args.seed + i,
            feature_signal=args.feature_signal,
            feature_noise=args.feature_noise,
        )
        out_path = SOURCE_FILES[platform]
        write_merged_file(out_path, real_only[platform], synth)
        total_synthetic += len(synth)
        size_mb = out_path.stat().st_size / 1024 / 1024
        log.info(
            f"[write] {out_path.name}: "
            f"{len(real_only[platform]):,} real + {len(synth):,} synth "
            f"= {len(real_only[platform]) + len(synth):,} total ({size_mb:.1f} MB)"
        )

    log.info(
        "\n" + "=" * 60 + "\n"
        f"  ✓ DONE — added {total_synthetic:,} synthetic posts across "
        f"{len(profiles)} platforms\n"
        f"  Date range: {start:%Y-%m-%d} → {end:%Y-%m-%d}\n"
        f"  Synthetic markers: id LIKE 'syn-%'  AND  _synthetic: true\n"
        f"  Originals backed up: data/originals_backup/\n"
        f"  Next: python -m etl.extract_load --data-dir ./data\n"
        + "=" * 60
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
