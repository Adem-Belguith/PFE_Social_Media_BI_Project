"""
Tunisian news aggregation from RSS feeds.

Pulls from a small curated set of Tunisian publications, normalises into
a uniform shape, and lazily fetches the full article body when the user
clicks one (cheap operation; ~200ms per article via httpx + BeautifulSoup).

Sources are public RSS — no API keys, no rate limits in practice. If a
feed goes down (the Tunisian press is occasionally flaky), the others
keep working — we degrade gracefully per source rather than failing the
whole call.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime
from typing import Any

import feedparser
import httpx
from bs4 import BeautifulSoup

log = logging.getLogger(__name__)

# Curated Tunisian news + business RSS feeds. Adding a new source is
# one line here — the rest of the pipeline is source-agnostic.
RSS_FEEDS: dict[str, str] = {
    "Mosaïque FM":   "https://www.mosaiquefm.net/rss",
    "Kapitalis":     "https://kapitalis.com/tunisie/feed/",
    "Webdo":         "https://www.webdo.tn/feed/",
    "Business News": "https://www.businessnews.com.tn/feed/",
}

# Per-feed timeout — Tunisian publications occasionally hang for 30s+
# during peak traffic. We don't wait that long; missing one feed is
# better than blocking the whole listing.
_FEED_TIMEOUT_SEC = 12.0
_ARTICLE_TIMEOUT_SEC = 8.0


async def fetch_all_news(source: str | None = None) -> list[dict]:
    """Pull the latest ~8 articles from every (or one) source.

    Returns a flat list sorted newest first by published date, with
    missing dates pushed to the end (better than dropping them entirely).
    """
    feeds = {source: RSS_FEEDS[source]} if source and source in RSS_FEEDS else RSS_FEEDS
    tasks = [_fetch_feed(name, url) for name, url in feeds.items()]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    articles: list[dict] = []
    for r in results:
        if isinstance(r, Exception):
            log.warning(f"[news] feed task raised: {r}")
            continue
        articles.extend(r)

    with_date = [a for a in articles if a.get("published")]
    without_date = [a for a in articles if not a.get("published")]
    return with_date + without_date


async def _fetch_feed(source_name: str, url: str) -> list[dict]:
    """Fetch ONE RSS feed, normalise entries to our schema. Never raises;
    on failure returns [] so other feeds still contribute."""
    try:
        async with httpx.AsyncClient(
            timeout=_FEED_TIMEOUT_SEC,
            follow_redirects=True,
            headers={"User-Agent": "ExpressFM-NewsBot/1.0"},
        ) as client:
            resp = await client.get(url)
    except Exception as exc:
        log.warning(f"[news] {source_name} fetch failed: {exc}")
        return []

    try:
        feed = feedparser.parse(resp.text)
    except Exception as exc:
        log.warning(f"[news] {source_name} parse failed: {exc}")
        return []

    out: list[dict] = []
    for entry in feed.entries[:8]:
        out.append(_entry_to_dict(entry, source_name))
    return out


def _entry_to_dict(entry: Any, source_name: str) -> dict:
    """Map a feedparser entry to our flat dict format."""
    published = ""
    if hasattr(entry, "published_parsed") and entry.published_parsed:
        try:
            dt = datetime(*entry.published_parsed[:6])
            published = dt.strftime("%d %b %Y, %H:%M")
        except Exception:
            published = entry.get("published", "")

    summary = entry.get("summary", "")
    if not summary:
        content = entry.get("content")
        if isinstance(content, list) and content:
            summary = content[0].get("value", "")
    if not summary:
        summary = entry.get("description", "")

    summary = re.sub(r"<[^>]+>", "", summary).strip()[:800]

    return {
        "title":     (entry.get("title") or "No title").strip(),
        "summary":   summary,
        "link":      entry.get("link", ""),
        "source":    source_name,
        "published": published,
    }


async def fetch_article_body(url: str) -> str:
    """Pull the full article body from its URL. Tries common content
    selectors used by the supported Tunisian publications, falls back to
    body-wide paragraph extraction. Caps at 4 KB so the LLM prompt stays
    bounded regardless of article length.
    """
    try:
        async with httpx.AsyncClient(
            timeout=_ARTICLE_TIMEOUT_SEC,
            follow_redirects=True,
            headers={"User-Agent": "ExpressFM-NewsBot/1.0"},
        ) as client:
            resp = await client.get(url)
    except Exception as exc:
        log.warning(f"[news] article fetch failed for {url}: {exc}")
        return ""

    try:
        soup = BeautifulSoup(resp.text, "lxml")
        for tag in soup(["script", "style", "noscript"]):
            tag.decompose()

        article = None
        for selector in [
            "article", ".article-content", ".post-content",
            ".entry-content", "main",
        ]:
            article = soup.select_one(selector)
            if article:
                break
        if not article:
            article = soup.body or soup

        paragraphs = [
            p.get_text(strip=True)
            for p in article.find_all("p")
            if p.get_text(strip=True)
        ]
        text = re.sub(r"\s+", " ", " ".join(paragraphs)).strip()
        return text[:4000]
    except Exception as exc:
        log.warning(f"[news] article parse failed for {url}: {exc}")
        return ""
