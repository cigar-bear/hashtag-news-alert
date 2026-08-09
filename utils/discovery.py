"""Fallback pipeline used when a source has no working RSS feed.

Order of operations, per source:
  1. Try the configured RSS feed (handled in utils.rss).
  2. Auto-discover an RSS/Atom feed from the homepage's <link> tags or
     common feed paths (this module).
  3. Crawl the homepage and extract headline / trending / hero cards
     directly from the HTML (this module).

Everything here is best-effort and defensive: a failure at any stage simply
falls through to the next one, and total failure returns an empty list
rather than raising.
"""

import logging
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlparse

import feedparser
from bs4 import BeautifulSoup

from utils.http import fetch_text

logger = logging.getLogger("premium-news-bot.discovery")

COMMON_FEED_PATHS = ("/feed", "/feed/", "/rss", "/rss.xml", "/feed.xml", "/atom.xml")

HEADLINE_HINTS = re.compile(
    r"headline|teaser|trending|most-read|most_read|top-story|top-stories|"
    r"hero|card|promo|article|story",
    re.I,
)


async def discover_rss(homepage: str) -> str | None:
    """Try to find a working RSS/Atom feed URL for a homepage."""
    html = await fetch_text(homepage)
    candidates: list[str] = []

    if html:
        soup = BeautifulSoup(html, "html.parser")
        for link in soup.find_all("link", rel=lambda v: v and "alternate" in v):
            type_ = (link.get("type") or "").lower()
            if "rss" in type_ or "atom" in type_:
                href = link.get("href")
                if href:
                    candidates.append(urljoin(homepage, href))

    parsed = urlparse(homepage)
    base = f"{parsed.scheme}://{parsed.netloc}"
    for path in COMMON_FEED_PATHS:
        candidates.append(urljoin(base, path))

    seen = set()
    for url in candidates:
        if url in seen:
            continue
        seen.add(url)
        if await _feed_has_entries(url):
            return url

    return None


async def _feed_has_entries(url: str) -> bool:
    text = await fetch_text(url)
    if not text:
        return False
    try:
        parsed = feedparser.parse(text)
        return bool(parsed.entries)
    except Exception:
        return False


ANCESTOR_SEARCH_DEPTH = 6
NON_CONTENT_SCHEMES = ("javascript:", "mailto:", "tel:", "#")


def _ancestor_hint_text(tag) -> str:
    """Concatenate class/id names of every ancestor up to a fixed depth.

    A "Trending Now" or "Most Read" widget almost always wraps its links in
    several layers (e.g. <section class="trending"><ol><li><a>...), so only
    checking the nearest container misses the hint entirely. Walking further
    up the tree is what makes trending-section detection actually work.
    """
    parts = []
    node = tag.parent
    depth = 0
    while node is not None and getattr(node, "name", None) and depth < ANCESTOR_SEARCH_DEPTH:
        parts.append(" ".join(node.get("class", [])))
        parts.append(node.get("id", "") or "")
        node = node.parent
        depth += 1
    return " ".join(parts)


HIDDEN_CLASS_HINTS = re.compile(
    r"sr-only|screen-?reader|visually-?hidden|visuallyhidden|hidden|a11y",
    re.I,
)
LABEL_CLASS_HINTS = re.compile(
    r"kicker|eyebrow|label|badge|tag|section-?name|category",
    re.I,
)
HEADLINE_ELEMENT_HINTS = re.compile(r"headline|title", re.I)


def _is_hidden(node) -> bool:
    classes = " ".join(node.get("class", []))
    style = (node.get("style") or "").replace(" ", "").lower()
    if HIDDEN_CLASS_HINTS.search(classes):
        return True
    if "display:none" in style or "visibility:hidden" in style:
        return True
    if node.get("aria-hidden") == "true":
        return True
    return False


def _clean_title(text: str) -> str:
    # Collapse whitespace and strip stray separator bullets left over from
    # kicker/badge elements that sit next to the headline in the markup.
    text = re.sub(r"[•·|]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip(" -–—:")
    return text.strip()


def _extract_card_title(tag) -> str:
    """Pull a clean headline out of a card link.

    Real headline links often bundle a kicker/category label (sometimes
    duplicated in a visually-hidden span for screen readers), the headline
    itself, and occasionally a deck/subheading, all inside the same <a>.
    Concatenating every text node verbatim glues them together with no
    separators and repeats the label. To avoid that:
      1. Drop visually-hidden / screen-reader-only nodes entirely.
      2. Prefer a child element that specifically looks like the headline
         (an h1-h4, or a class containing "headline"/"title").
      3. Drop kicker/label/badge-classed siblings before falling back to
         the whole link's text.
    """
    working = BeautifulSoup(str(tag), "html.parser")
    root = working.find(tag.name)

    for hidden in root.find_all(True):
        if _is_hidden(hidden):
            hidden.decompose()

    heading = root.find(["h1", "h2", "h3", "h4"])
    if heading and heading.get_text(strip=True):
        return _clean_title(heading.get_text(separator=" ", strip=True))

    headline_el = root.find(
        lambda t: t.name in ("span", "div", "p")
        and HEADLINE_ELEMENT_HINTS.search(" ".join(t.get("class", [])))
    )
    if headline_el and headline_el.get_text(strip=True):
        return _clean_title(headline_el.get_text(separator=" ", strip=True))

    for label in root.find_all(
        lambda t: t.name in ("span", "div") and LABEL_CLASS_HINTS.search(" ".join(t.get("class", [])))
    ):
        label.decompose()

    return _clean_title(root.get_text(separator=" ", strip=True))


def _nearest_container(tag):
    return tag.find_parent(["article", "div", "section", "li"])


def _extract_headline_cards(soup: BeautifulSoup, homepage: str) -> list[dict]:
    """Heuristic extraction of headline / trending / most-read / hero cards."""
    found: dict[str, dict] = {}
    homepage_netloc = urlparse(homepage).netloc

    for tag in soup.find_all(["a"], href=True):
        raw_href = tag["href"].strip()
        if not raw_href or raw_href.lower().startswith(NON_CONTENT_SCHEMES):
            continue

        raw_text = tag.get_text(strip=True)
        if not raw_text or len(raw_text) < 20:
            continue

        own_classes = " ".join(tag.get("class", []))
        ancestor_hints = _ancestor_hint_text(tag)

        # Only keep links that look like an article headline / trending /
        # hero card, not nav or footer chrome. The hint can live on the
        # link itself or on any ancestor container up the tree.
        looks_relevant = bool(HEADLINE_HINTS.search(own_classes + " " + ancestor_hints))
        is_heading_tag = tag.find(["h1", "h2", "h3"]) is not None
        if not (looks_relevant or is_heading_tag):
            continue

        href = urljoin(homepage, raw_href)
        if urlparse(href).netloc != homepage_netloc:
            continue

        if href in found:
            continue

        title = _extract_card_title(tag)
        if not title or len(title) < 12:
            continue

        parent = _nearest_container(tag)
        image = None
        img_tag = (parent or tag).find("img")
        if img_tag:
            image = img_tag.get("src") or img_tag.get("data-src")
            if image:
                image = urljoin(homepage, image)

        found[href] = {
            "title": title[:250],
            "link": href,
            "summary": "",
            "image": image,
        }

        if len(found) >= 15:
            break

    return list(found.values())


META_DESCRIPTION_ATTRS = (
    ("property", "og:description"),
    ("name", "twitter:description"),
    ("name", "description"),
)

SUMMARY_MAX_CHARS = 280


def _clean_summary_text(text: str) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    if len(text) <= SUMMARY_MAX_CHARS:
        return text
    # Cut at the nearest sentence boundary within the limit, falling back to
    # a word boundary so we never chop a word in half.
    clipped = text[:SUMMARY_MAX_CHARS]
    for stop in (". ", "! ", "? "):
        idx = clipped.rfind(stop)
        if idx > 40:
            return clipped[: idx + 1].strip()
    idx = clipped.rfind(" ")
    if idx > 40:
        clipped = clipped[:idx]
    return clipped.rstrip(",;: -–—") + "…"


def _extract_meta_summary(soup: BeautifulSoup) -> str | None:
    for attr, value in META_DESCRIPTION_ATTRS:
        tag = soup.find("meta", attrs={attr: value})
        content = tag.get("content") if tag else None
        if content and content.strip():
            return content.strip()
    return None


def _extract_paragraph_summary(soup: BeautifulSoup) -> str | None:
    container = soup.find("article") or soup.find("main") or soup
    for p in container.find_all("p"):
        if _is_hidden(p):
            continue
        text = p.get_text(separator=" ", strip=True)
        # Skip boilerplate/short fragments (bylines, captions, cookie notices).
        if len(text) >= 60:
            return text
    return None


async def fetch_article_summary(url: str) -> str | None:
    """Best-effort 2-3 line summary pulled from an article page itself.

    Used as a fallback for homepage-scraped articles, which have no RSS
    description to draw from. Tries the page's meta description first (most
    publishers set one deliberately for link previews), then falls back to
    the first substantial paragraph of body text. Returns None on any
    failure so callers can fall back to the generic placeholder text.
    """
    try:
        html_text = await fetch_text(url)
        if not html_text:
            return None

        soup = BeautifulSoup(html_text, "html.parser")
        summary = _extract_meta_summary(soup) or _extract_paragraph_summary(soup)
        if not summary:
            return None

        cleaned = _clean_summary_text(summary)
        return cleaned or None
    except Exception:
        logger.debug("Article summary extraction failed for %s", url, exc_info=True)
        return None


META_TITLE_ATTRS = (("property", "og:title"), ("name", "twitter:title"))
META_IMAGE_ATTRS = (("property", "og:image"), ("name", "twitter:image"))


def _extract_meta_title(soup: BeautifulSoup) -> str | None:
    for attr, value in META_TITLE_ATTRS:
        tag = soup.find("meta", attrs={attr: value})
        content = tag.get("content") if tag else None
        if content and content.strip():
            return content.strip()
    if soup.title and soup.title.get_text(strip=True):
        return soup.title.get_text(strip=True)
    return None


def _extract_meta_image(soup: BeautifulSoup) -> str | None:
    for attr, value in META_IMAGE_ATTRS:
        tag = soup.find("meta", attrs={attr: value})
        content = tag.get("content") if tag else None
        if content and content.strip():
            return content.strip()
    return None


def _extract_site_name(soup: BeautifulSoup) -> str | None:
    tag = soup.find("meta", attrs={"property": "og:site_name"})
    content = tag.get("content") if tag else None
    return content.strip() if content else None


async def fetch_link_metadata(url: str) -> dict:
    """Best-effort title/summary/image/site-name extraction for a link that was
    supplied directly by an admin (via /news post) rather than discovered from
    a feed. Returns whatever it could find; any missing field is simply absent
    from the dict so callers can fall back to their own defaults. Never raises.
    """
    try:
        html_text = await fetch_text(url)
        if not html_text:
            return {}

        soup = BeautifulSoup(html_text, "html.parser")
        result = {
            "title": _extract_meta_title(soup),
            "summary": _extract_meta_summary(soup) or _extract_paragraph_summary(soup),
            "image": _extract_meta_image(soup),
            "site_name": _extract_site_name(soup),
        }
        if result["summary"]:
            result["summary"] = _clean_summary_text(result["summary"])
        return {k: v for k, v in result.items() if v}
    except Exception:
        logger.debug("Link metadata extraction failed for %s", url, exc_info=True)
        return {}


async def crawl_homepage(source: dict) -> list[dict]:
    """Last-resort extraction of articles directly from a source's homepage."""
    homepage = source.get("trending_url") or source["homepage"]
    html = await fetch_text(homepage)
    if not html:
        return []

    try:
        soup = BeautifulSoup(html, "html.parser")
        cards = _extract_headline_cards(soup, homepage)
    except Exception:
        logger.exception("Homepage crawl failed for %s", source["name"])
        return []

    now = datetime.now(timezone.utc)
    articles = []
    for position, card in enumerate(cards):
        # No real publish timestamp is available from a scraped card, so
        # articles are ordered by position on the page (top = most recent)
        # using a synthetic, strictly-decreasing timestamp.
        articles.append({
            "source": source["name"],
            "emoji": source.get("emoji", "📰"),
            "title": card["title"],
            "summary": card["summary"],
            "link": card["link"],
            "published_at": now - timedelta(seconds=position),
            "position": position,
            "image": card["image"],
            "scraped": True,
        })

    return articles
