import asyncio
import html
import logging
import re
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
from typing import Any

import feedparser

from utils.discovery import crawl_homepage, discover_rss
from utils.http import fetch_text

logger = logging.getLogger("premium-news-bot.rss")


def clean_html(value: str) -> str:
    value = html.unescape(value or "")
    value = re.sub(r"<[^>]+>", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def parse_datetime(entry: Any) -> datetime | None:
    raw = entry.get("published") or entry.get("updated") or entry.get("created")
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")

    if parsed:
        try:
            import calendar
            return datetime.fromtimestamp(calendar.timegm(parsed), tz=timezone.utc)
        except Exception:
            pass

    if raw:
        try:
            dt = parsedate_to_datetime(raw)
            return dt.astimezone(timezone.utc)
        except Exception:
            pass

    return None


def extract_image(entry: Any) -> str | None:
    for key in ("media_content", "media_thumbnail"):
        values = entry.get(key) or []
        if isinstance(values, dict):
            values = [values]
        for item in values:
            url = item.get("url")
            if url:
                return url

    enclosures = entry.get("enclosures") or []
    for enclosure in enclosures:
        url = enclosure.get("href") or enclosure.get("url")
        mime = enclosure.get("type", "")
        if url and (mime.startswith("image/") or not mime):
            return url

    # Some feeds place the image in the HTML content.
    content = entry.get("summary") or entry.get("description") or ""
    match = re.search(r'<img[^>]+src=["\']([^"\']+)["\']', content, re.I)
    return match.group(1) if match else None


def _articles_from_feed_text(source: dict, feed_text: str, max_age_hours: int) -> list[dict]:
    parsed = feedparser.parse(feed_text)

    if getattr(parsed, "bozo", False) and not parsed.entries:
        raise RuntimeError(f"RSS parsing failed for {source['name']}")

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=max_age_hours)
    articles = []

    for entry in parsed.entries:
        published_at = parse_datetime(entry)
        if not published_at or published_at < cutoff or published_at > now + timedelta(minutes=5):
            continue

        title = clean_html(entry.get("title", "")).strip()
        link = entry.get("link", "").strip()
        summary = clean_html(entry.get("summary") or entry.get("description") or "")
        image = extract_image(entry)

        if not title or not link:
            continue

        articles.append({
            "source": source["name"],
            "emoji": source.get("emoji", "📰"),
            "title": title,
            "summary": summary[:900],
            "link": link,
            "published_at": published_at,
            "image": image,
            "scraped": False,
        })

    return articles


async def _fetch_via_rss(source: dict, rss_url: str, max_age_hours: int) -> list[dict]:
    feed_text = await fetch_text(rss_url)
    if not feed_text:
        return []
    try:
        return await asyncio.to_thread(_articles_from_feed_text, source, feed_text, max_age_hours)
    except Exception:
        logger.debug("RSS parse failed for %s at %s", source["name"], rss_url, exc_info=True)
        return []


async def fetch_source(
    source: dict,
    max_age_hours: int = 24,
    source_manager=None,
) -> list[dict]:
    """Fetch articles for a single source using the full fallback chain:

    1. Configured RSS feed.
    2. Auto-discovered RSS feed (persisted back to sources.json if found).
    3. Homepage / trending-page crawl for headline, trending, and hero cards.
    """
    name = source["name"]

    # 1. Configured RSS feed.
    rss_url = source.get("rss")
    if rss_url:
        try:
            articles = await _fetch_via_rss(source, rss_url, max_age_hours)
            if articles:
                return articles
        except Exception:
            logger.warning("Configured RSS failed for %s, falling back.", name)

    # 2. Auto-discover a feed from the homepage.
    try:
        discovered = await discover_rss(source["homepage"])
    except Exception:
        discovered = None

    if discovered:
        if source_manager is not None:
            source_manager.update_rss(name, discovered)
        try:
            articles = await _fetch_via_rss(source, discovered, max_age_hours)
            if articles:
                return articles
        except Exception:
            logger.warning("Discovered RSS failed for %s, falling back to crawl.", name)

    # 3. Crawl the homepage / trending page for headline cards.
    try:
        return await crawl_homepage(source)
    except Exception:
        logger.exception("All fetch strategies failed for %s", name)
        return []


async def fetch_all_sources(
    sources: list[dict],
    max_age_hours: int = 24,
    source_manager=None,
) -> list[dict]:
    results = await asyncio.gather(
        *(fetch_source(s, max_age_hours, source_manager) for s in sources)
    )
    articles = [article for group in results for article in group]
    return sorted(articles, key=lambda x: x["published_at"], reverse=True)
