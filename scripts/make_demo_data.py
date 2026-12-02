#!/usr/bin/env python3
"""
Demo dataset generator.

The original project ran on a client's social media exports, which are
confidential and are not part of this repository. This script writes a
fully invented dataset in exactly the same format, so the whole pipeline
(ETL -> warehouse -> ML -> API -> dashboards) can run end to end:

    data/facebook_api_response_enriched.json
    data/instagram_api_response_enriched.json
    data/linkedin_api_response_enriched.json
    data/youtube_api_response_enriched.json
    data/top_programs_performance.csv
    data/hashtag_performance.csv

Nothing here is derived from real data: programmes, titles and every
metric are generated from simple hand-written rules (platform, programme,
hour and weekday effects plus noise), so the models still have patterns
to find. Deterministic: same seed, same files.

Usage:
    python scripts/make_demo_data.py [--posts-per-platform 500] [--seed 42]
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import random
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent.parent / "data"

PLATFORMS = {
    # platform: (log-mean impressions, base engagement rate, video share of reach)
    "Facebook": (10.9, 0.080, 0.85),
    "Instagram": (10.6, 0.090, 0.80),
    "LinkedIn": (9.8, 0.060, 0.45),
    "YouTube": (10.5, 0.070, 0.95),
}
FILES = {p: f"{p.lower()}_api_response_enriched.json" for p in PLATFORMS}

PROGRAMS = {
    # programme: (category, engagement multiplier, preferred hours)
    "Morning Brief": ("News", 1.00, [7, 8, 9]),
    "Finance Weekly": ("Finance", 1.08, [12, 13, 18]),
    "Market Watch": ("Economy", 0.95, [10, 11, 17]),
    "Startup Stories": ("Entrepreneurship", 1.12, [18, 19, 20]),
    "Tech Pulse": ("Technology", 1.05, [19, 20, 21]),
    "Guest of the Day": ("Interview", 0.92, [9, 10, 16]),
}

TITLES = {
    "News": [
        "Les 5 infos à retenir ce matin",
        "L'essentiel de l'actualité en 3 minutes",
        "Ce qu'il faut savoir aujourd'hui",
        "Le point sur l'actualité économique",
    ],
    "Finance": [
        "Comprendre les chiffres clés",
        "Épargne : les bons réflexes",
        "Budget : 3 erreurs à éviter",
        "Taux, inflation : ce qui change pour vous",
    ],
    "Economy": [
        "Les tendances du marché cette semaine",
        "Exportations : le point",
        "Ce que disent les indicateurs",
        "Commerce : les secteurs qui progressent",
    ],
    "Entrepreneurship": [
        "De l'idée au lancement",
        "Financer sa startup : mode d'emploi",
        "Trois fondateurs racontent leurs débuts",
        "Recruter ses premiers talents",
    ],
    "Technology": [
        "L'IA au quotidien",
        "Cybersécurité : les bases",
        "Les outils qui changent le travail",
        "Data : par où commencer ?",
    ],
    "Interview": [
        "Rencontre avec une dirigeante",
        "Le grand entretien de la semaine",
        "Parcours : de l'école à l'entreprise",
        "Questions à un expert",
    ],
}
DESCRIPTIONS = [
    "Format court pour comprendre l'essentiel. Audience ciblée : {city}, Tunisie.",
    "Analyse et conseils pratiques. Audience ciblée : {city}, Tunisie. Donnez votre avis en commentaire.",
    "Un sujet expliqué simplement. Audience ciblée : {city}, Tunisie. Abonnez-vous pour la suite.",
]
CATEGORY_TAGS = {
    "News": ["#Actu", "#Info"],
    "Finance": ["#Finance", "#Epargne"],
    "Economy": ["#Economie", "#Marche"],
    "Entrepreneurship": ["#Startup", "#Entrepreneuriat"],
    "Technology": ["#Tech", "#IA"],
    "Interview": ["#Interview", "#Leadership"],
}
CITIES = ["Tunis", "Sfax", "Sousse", "Nabeul", "Bizerte", "Monastir", "Kairouan", "Gabès"]
CITY_WEIGHTS = [30, 15, 13, 9, 8, 8, 9, 8]
HOUR_EFFECT = {h: 0.85 for h in range(24)} | {
    7: 1.05,
    8: 1.12,
    12: 1.10,
    13: 1.05,
    18: 1.12,
    19: 1.18,
    20: 1.15,
    21: 1.05,
}
WEEKDAY_EFFECT = [1.00, 1.03, 1.04, 1.02, 0.98, 0.90, 0.88]  # Mon..Sun


def make_post(rng: random.Random, platform: str, start: datetime, days: int) -> dict:
    log_mu, base_er, video_share = PLATFORMS[platform]
    program = rng.choice(list(PROGRAMS))
    category, prog_mult, hours = PROGRAMS[program]
    hour = rng.choice(hours) if rng.random() < 0.7 else rng.randint(6, 23)
    day = start + timedelta(days=rng.randrange(days))
    published = day.replace(hour=hour, minute=rng.randrange(60))
    city = rng.choices(CITIES, CITY_WEIGHTS)[0]

    mult = prog_mult * HOUR_EFFECT[hour] * WEEKDAY_EFFECT[published.weekday()]
    impressions = max(500, int(rng.lognormvariate(log_mu + math.log(mult), 0.45)))
    reach = int(impressions * rng.uniform(0.72, 0.84))
    er = min(0.30, max(0.01, rng.gauss(base_er * mult, 0.012)))
    engagement = max(1, round(reach * er))
    comments = int(engagement * rng.uniform(0.08, 0.15))
    shares = int(engagement * rng.uniform(0.01, 0.05))
    saves = int(engagement * rng.uniform(0.02, 0.06))
    likes = engagement - comments - shares - saves
    clicks = int(impressions * rng.uniform(0.05, 0.11))
    video_views = int(reach * video_share * rng.uniform(0.8, 1.0))
    watch_time = int(video_views * rng.uniform(15, 60))

    prog_tag = "#" + program.replace(" ", "")
    tags = sorted({prog_tag, *CATEGORY_TAGS[category], f"#{city.replace('è', 'e')}", "#Tunisie", "#Media"})
    return {
        "id": f"{rng.getrandbits(32):08x}-{rng.getrandbits(12):03x}",
        "platform": platform,
        "published_at": published.strftime("%Y-%m-%dT%H:%M:00"),
        "program": program,
        "category": category,
        "title": f"{program} : {rng.choice(TITLES[category])}",
        "description": rng.choice(DESCRIPTIONS).format(city=city),
        "hashtags": tags,
        "audience": {"top_city": city, "country": "Tunisia"},
        "metrics": {
            "impressions": impressions,
            "reach": reach,
            "likes": likes,
            "comments": comments,
            "shares": shares,
            "saves": saves,
            "clicks": clicks,
            "video_views": video_views,
            "watch_time_seconds": watch_time,
            "avg_view_duration_seconds": round(watch_time / video_views, 2) if video_views else 0.0,
            "engagement_total": engagement,
            "engagement_rate": round(engagement / reach, 4),
            "ctr": round(clicks / impressions, 4),
        },
    }


def write_csvs(posts: list[dict]) -> None:
    prog = defaultdict(lambda: defaultdict(float))
    tags = defaultdict(lambda: defaultdict(float))
    for p in posts:
        m = p["metrics"]
        for bucket in [prog[(p["program"], p["category"])]] + [tags[t.lower()] for t in p["hashtags"]]:
            bucket["posts"] += 1
            bucket["impressions"] += m["impressions"]
            bucket["reach"] += m["reach"]
            bucket["engagement"] += m["engagement_total"]
            bucket["video_views"] += m["video_views"]
            bucket["watch_time"] += m["watch_time_seconds"]
            bucket["clicks"] += m["clicks"]
            bucket["er_sum"] += m["engagement_rate"]

    with open(DATA_DIR / "top_programs_performance.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(
            [
                "program",
                "category",
                "posts",
                "total_impressions",
                "total_reach",
                "total_engagement",
                "avg_engagement_rate",
                "total_video_views",
                "total_watch_time",
                "total_clicks",
            ]
        )
        for (name, cat), b in sorted(prog.items(), key=lambda kv: -kv[1]["impressions"]):
            w.writerow(
                [
                    name,
                    cat,
                    int(b["posts"]),
                    int(b["impressions"]),
                    int(b["reach"]),
                    int(b["engagement"]),
                    round(b["er_sum"] / b["posts"], 7),
                    int(b["video_views"]),
                    int(b["watch_time"]),
                    int(b["clicks"]),
                ]
            )

    with open(DATA_DIR / "hashtag_performance.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(
            [
                "hashtag",
                "posts",
                "total_impressions",
                "total_reach",
                "total_engagement",
                "avg_engagement_rate",
                "total_video_views",
                "total_clicks",
            ]
        )
        for tag, b in sorted(tags.items(), key=lambda kv: -kv[1]["impressions"]):
            w.writerow(
                [
                    tag,
                    int(b["posts"]),
                    int(b["impressions"]),
                    int(b["reach"]),
                    int(b["engagement"]),
                    round(b["er_sum"] / b["posts"], 7),
                    int(b["video_views"]),
                    int(b["clicks"]),
                ]
            )


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--posts-per-platform", type=int, default=500)
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args()

    rng = random.Random(args.seed)
    start, days = datetime(2025, 6, 1), 365
    DATA_DIR.mkdir(exist_ok=True)
    everything: list[dict] = []
    for platform, filename in FILES.items():
        posts = sorted(
            (make_post(rng, platform, start, days) for _ in range(args.posts_per_platform)),
            key=lambda p: p["published_at"],
        )
        (DATA_DIR / filename).write_text(
            json.dumps({"data": posts}, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        everything.extend(posts)
        print(f"  {filename}: {len(posts)} posts")
    write_csvs(everything)
    print(f"Demo dataset written to {DATA_DIR} ({len(everything)} posts, all invented).")


if __name__ == "__main__":
    main()
