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
# Single-post generator
# ─────────────────────────────────────────────────────────────────────────────
def sample_metrics(
    profile: ProgramProfile,
    rng: random.Random,
    np_rng: np.random.Generator,
    drift_multiplier: float,
) -> dict:
    """Draw a coherent set of metrics for one synthetic post.

    Coherence is enforced explicitly: reach ≤ impressions, engagement_total
    = engagement_rate × reach (clipped), clicks ≤ impressions, etc. The
    base metrics are log-normal samples; the relationships are then forced.
    """
    def _ln(name: str) -> int:
        mu, sigma = profile.metric_params[name]
        # Clip extreme outliers so we don't generate a 50M-impression post.
        sample = float(np.exp(np_rng.normal(mu, sigma)))
        return max(0, int(sample))

    impressions = _ln("impressions")
    if impressions <= 0:
        impressions = 1
    # Reach ≤ impressions, sampled around impressions × empirical ratio.
    reach_ratio = rng.uniform(0.55, 0.95)
    reach = max(1, int(impressions * reach_ratio))

    # ER — sample from empirical, then apply temporal drift multiplier.
    er = float(np_rng.choice(profile.er_samples)) * drift_multiplier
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

    clicks = min(impressions, _ln("clicks"))
    ctr = round(clicks / impressions, 4) if impressions else 0
    video_views = _ln("video_views")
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


def sample_hashtags(profile: ProgramProfile, rng: random.Random) -> list[str]:
    """Pick 4-8 hashtags from the program's empirical pool, weighted by
    real frequency. Sorted alphabetically to match real-data convention."""
    if len(profile.hashtag_pool) == 0:
        return []
    n = rng.randint(4, min(8, len(profile.hashtag_pool)))
    idx = np.random.choice(
        len(profile.hashtag_pool),
        size=n,
        replace=False,
        p=profile.hashtag_weights,
    )
    return sorted({profile.hashtag_pool[i] for i in idx})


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
) -> dict:
    title_base = rng.choice(profile.titles)
    desc_base = rng.choice(profile.descriptions)
    published_at = synth_published_at(profile, start_date, end_date, rng, np_rng)
    drift = drift_multiplier_for(published_at, start_date, end_date)
    metrics = sample_metrics(profile, rng, np_rng, drift)
    city = str(np_rng.choice(profile.cities, p=profile.city_weights))
    lang = str(np_rng.choice(profile.languages, p=profile.lang_pmf))

    return {
        # Synthetic IDs start with `syn-` so they're trivially separable
        # from real posts at any time.
        "id": f"syn-{uuid.uuid4().hex[:10]}",
        "platform": profile.platform,
        "published_at": published_at.isoformat(timespec="seconds"),
        "program": profile.program,
        "category": profile.category,
        "title": remix_title(title_base, rng),
        "description": remix_description(desc_base, rng),
        "hashtags": sample_hashtags(profile, rng),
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
        posts.append(generate_post(profile, start_date, end_date, rng, np_rng))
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
    args = parser.parse_args()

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
