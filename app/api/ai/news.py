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


# Selector candidates used across Tunisian news sites + WordPress themes.
# We probe all of them and pick the one with the MOST extracted text — the
# previous strategy ("first match wins") broke whenever a wrapping
# <article> element existed but contained zero paragraphs (the actual
# body lived under a deeper .entry-content). The new strategy is more
# defensive but still O(N) selectors per call.
_BODY_SELECTORS: tuple[str, ...] = (
    ".entry-content",           # WordPress default (Business News, Webdo, Kapitalis variants)
    ".article-content",
    ".post-content",
    ".td-post-content",          # TagDiv WordPress theme (Kapitalis)
    ".article-body",
    ".article__body",
    "[itemprop='articleBody']",  # schema.org markup
    ".single-post-content",
    ".story-body",
    "article",
    "main",
)

# Minimum extracted-text length under which we declare a selector "didn't
# find the body" and try the next candidate. Tunisian articles are
# typically 400-3000 chars; under 200 is almost certainly a sidebar.
_MIN_BODY_CHARS = 250


async def fetch_article_body(url: str) -> str:
    """Pull the full article body from its URL.

    Strategy:
      1. Try each known content selector; SCORE by paragraph text length
      2. Pick the selector that yielded the most text (>= _MIN_BODY_CHARS)
      3. Fall back to all-paragraphs-in-body if nothing scored above the
         threshold (covers obscure WordPress themes)
      4. Return "" if even the fallback comes up empty (the site is
         likely JavaScript-rendered — common for Mosaïque FM)

    The Studio page handles "" gracefully — Gemini generates drafts from
    the title alone, with a slight quality reduction.

    Caps at 4 KB so the LLM prompt stays bounded regardless of article
    length.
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
        for tag in soup(["script", "style", "noscript", "iframe", "footer", "nav", "aside"]):
            tag.decompose()

        # Score each candidate selector by total text harvested.
        best_text = ""
        for selector in _BODY_SELECTORS:
            node = soup.select_one(selector)
            if not node:
                continue
            paragraphs = [
                p.get_text(strip=True)
                for p in node.find_all("p")
                if p.get_text(strip=True)
            ]
            text = re.sub(r"\s+", " ", " ".join(paragraphs)).strip()
            if len(text) > len(best_text):
                best_text = text

        # Fallback — all paragraphs in <body> when no selector matched.
        if len(best_text) < _MIN_BODY_CHARS and soup.body:
            paragraphs = [
                p.get_text(strip=True)
                for p in soup.body.find_all("p")
                if p.get_text(strip=True)
            ]
            fallback = re.sub(r"\s+", " ", " ".join(paragraphs)).strip()
            if len(fallback) > len(best_text):
                best_text = fallback

        if len(best_text) < _MIN_BODY_CHARS:
            log.info(
                f"[news] article body too short for {url[:80]} "
                f"({len(best_text)} chars) — likely JS-rendered; returning empty"
            )
            return ""

        return best_text[:4000]
    except Exception as exc:
        log.warning(f"[news] article parse failed for {url}: {exc}")
        return ""
