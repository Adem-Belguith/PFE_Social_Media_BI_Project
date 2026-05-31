"""
Express FM context fetcher — what makes the Gemini prompts SMART.

Every AI call (generate-post, chat) wraps its prompt with a brief
"who is this client" block that summarises the warehouse: which
programs exist, which slots historically win, what's gone viral
recently, which audience cities dominate. Gemini then generates
drafts and answers that align with Express FM's real editorial
reality instead of generic Tunisian-news-suggester output.

The context is computed ONCE per chat/generate request (cached via
a TTL — we don't need millisecond-fresh warehouse stats), and the
total token cost stays under ~1k extra tokens per prompt.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

from etl.db import get_conn

log = logging.getLogger(__name__)

# Cache TTL — warehouse summary doesn't change in seconds.
_CACHE_TTL_SEC = 600  # 10 min
_CACHE: dict[str, tuple[float, object]] = {}


def _cached(key: str, fn):
    now = time.monotonic()
    entry = _CACHE.get(key)
    if entry is not None and (now - entry[0]) < _CACHE_TTL_SEC:
        return entry[1]
    value = fn()
    _CACHE[key] = (now, value)
    return value


@dataclass
class ExpressFMContext:
    """Compact, prompt-injectable snapshot of the Express FM warehouse."""
    programs: list[dict]         # name, category, avg_er
    platforms: list[dict]        # name, avg_er
    top_cities: list[str]
    recent_viral: list[dict]     # title, program, platform, er
    best_slots: list[dict]       # platform, day_of_week, hour, avg_er, n
    model_version: str | None    # what's @production
    model_holdout_mae: float | None
    total_posts: int

    def to_prompt_block(self) -> str:
        """Render as a compact Markdown block to drop into a Gemini prompt.

        Keep it concise — Gemini context windows are huge but every
        thousand-token block costs latency + money.
        """
        lines = [
            "# Editorial context (analytics snapshot)",
            "",
            f"Total posts in warehouse: {self.total_posts:,}",
        ]
        if self.model_version:
            mae = f"{self.model_holdout_mae:.4f}" if self.model_holdout_mae else "n/a"
            lines.append(f"Engagement model: {self.model_version}  (holdout MAE {mae})")
        lines += [
            "",
            "## Programs (avg engagement rate over real posts)",
        ]
        for p in self.programs:
            lines.append(
                f"- **{p['name']}** ({p['category']}) — avg ER {p['avg_er']*100:.2f}%"
            )
        lines += [
            "",
            "## Platforms (avg engagement rate)",
        ]
        for p in self.platforms:
            lines.append(f"- **{p['name']}** — avg ER {p['avg_er']*100:.2f}%")
        if self.top_cities:
            lines += [
                "",
                f"## Top audience cities: {', '.join(self.top_cities[:5])}",
            ]
        if self.best_slots:
            # Group by platform so the LLM can pick the right slot per draft
            # (Facebook draft → use a Facebook slot, not Instagram's).
            by_platform: dict[str, list[dict]] = {}
            for s in self.best_slots:
                by_platform.setdefault(s["platform"], []).append(s)
            lines += [
                "",
                "## Top-performing weekly slots — PER PLATFORM",
                "When suggesting a slot for a draft, use the slots listed under "
                "that draft's platform. Do NOT borrow another platform's slot.",
            ]
            for platform_name in sorted(by_platform.keys()):
                lines.append(f"\n**{platform_name}**")
                for s in by_platform[platform_name]:
                    lines.append(
                        f"- {s['day_of_week']} {s['hour']:02d}:00 → "
                        f"avg ER {s['avg_er']*100:.2f}% (n={s['n']})"
                    )
        if self.recent_viral:
            lines += [
                "",
                "## Recently flagged VIRAL posts (engagement model anomaly detector)",
            ]
            for v in self.recent_viral[:3]:
                lines.append(
                    f"- [{v['platform']} · {v['program']}] {v['title'][:80]} "
                    f"— actual ER {v['er']*100:.2f}%"
                )
        return "\n".join(lines)


def get_context() -> ExpressFMContext:
    """Build the warehouse snapshot — cached for ~10 minutes."""
    return _cached("express_fm_context", _build_context)


def _build_context() -> ExpressFMContext:
    conn = get_conn()
    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT pr.program_name, pr.category,
                   AVG(CASE WHEN f.reach > 0
                            THEN f.engagement_total::float / f.reach
                            ELSE 0 END) AS avg_er
            FROM warehouse.fact_post_metrics f
            JOIN warehouse.dim_program pr ON pr.program_id = f.program_id
            GROUP BY pr.program_name, pr.category
            ORDER BY avg_er DESC
            """
        )
        programs = [
            {"name": r[0], "category": r[1], "avg_er": float(r[2] or 0)}
            for r in cur.fetchall()
        ]

        cur.execute(
            """
            SELECT pl.platform_name,
                   AVG(CASE WHEN f.reach > 0
                            THEN f.engagement_total::float / f.reach
                            ELSE 0 END) AS avg_er
            FROM warehouse.fact_post_metrics f
            JOIN warehouse.dim_platform pl ON pl.platform_id = f.platform_id
            GROUP BY pl.platform_name
            ORDER BY avg_er DESC
            """
        )
        platforms = [
            {"name": r[0], "avg_er": float(r[1] or 0)} for r in cur.fetchall()
        ]

        # Top cities (audience-level)
        cur.execute(
            """
            SELECT city_name, COUNT(*) AS n
            FROM warehouse.fact_post_metrics f
            JOIN warehouse.dim_city c ON c.city_id = f.city_id
            WHERE c.city_name <> 'Unknown'
            GROUP BY city_name
            ORDER BY n DESC
            LIMIT 5
            """
        )
        top_cities = [r[0] for r in cur.fetchall()]

        # Best (platform, day, hour) slots — top 3 PER PLATFORM (window
        # function). Plain `LIMIT 8` over all platforms can be dominated
        # by one platform (e.g. Instagram), leaving Facebook/LinkedIn with
        # no specific slot in the prompt — the LLM then borrows another
        # platform's slot in best_slot_hint. Per-platform partitioning
        # guarantees every active platform contributes its own best slots.
        cur.execute(
            """
            WITH agg AS (
                SELECT pl.platform_name,
                       d.day_of_week,
                       f.published_hour,
                       AVG(CASE WHEN f.reach > 0
                                THEN f.engagement_total::float / f.reach
                                ELSE 0 END) AS avg_er,
                       COUNT(*) AS n
                FROM warehouse.fact_post_metrics f
                JOIN warehouse.dim_platform pl ON pl.platform_id = f.platform_id
                JOIN warehouse.dim_date d ON d.date_id = f.date_id
                GROUP BY pl.platform_name, d.day_of_week, f.published_hour
                HAVING COUNT(*) >= 3
            ),
            ranked AS (
                SELECT platform_name, day_of_week, published_hour, avg_er, n,
                       ROW_NUMBER() OVER (
                           PARTITION BY platform_name ORDER BY avg_er DESC
                       ) AS rk
                FROM agg
            )
            SELECT platform_name, day_of_week, published_hour, avg_er, n
            FROM ranked
            WHERE rk <= 3
            ORDER BY platform_name, avg_er DESC
            """
        )
        best_slots = [
            {
                "platform": r[0], "day_of_week": r[1], "hour": int(r[2]),
                "avg_er": float(r[3]), "n": int(r[4]),
            }
            for r in cur.fetchall()
        ]

        # Recent VIRAL posts (anomaly_category = VIRAL on the latest model_version)
        cur.execute(
            """
            SELECT a.post_id, a.platform, a.program,
                   CASE WHEN f.reach > 0
                        THEN f.engagement_total::float / f.reach
                        ELSE 0 END AS er,
                   sp.title
            FROM warehouse.ml_anomaly_flags a
            JOIN warehouse.fact_post_metrics f ON f.post_id = a.post_id
            JOIN staging.raw_posts sp ON sp.post_id = a.post_id
            WHERE a.model_version = (
                SELECT MAX(model_version) FROM warehouse.ml_anomaly_flags
            )
              AND a.anomaly_category = 'VIRAL'
            ORDER BY a.scored_at DESC
            LIMIT 5
            """
        )
        recent_viral = [
            {
                "post_id": r[0], "platform": r[1], "program": r[2],
                "er": float(r[3]), "title": r[4] or "(no title)",
            }
            for r in cur.fetchall()
        ]

        # Total post count + model version (handy for chat answers)
        cur.execute(
            "SELECT COUNT(*) FROM warehouse.fact_post_metrics"
        )
        total_posts = int(cur.fetchone()[0])

        cur.execute(
            """
            SELECT model_version, (holdout_metrics->>'holdout_mae')::float
            FROM warehouse.ml_model_runs
            WHERE model_name = 'engagement'
            ORDER BY trained_at DESC
            LIMIT 1
            """
        )
        row = cur.fetchone()
        model_version = row[0] if row else None
        model_mae = row[1] if row else None

        cur.close()
    finally:
        conn.close()

    return ExpressFMContext(
        programs=programs,
        platforms=platforms,
        top_cities=top_cities,
        recent_viral=recent_viral,
        best_slots=best_slots,
        model_version=model_version,
        model_holdout_mae=model_mae,
        total_posts=total_posts,
    )
