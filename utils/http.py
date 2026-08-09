"""Shared async HTTP session used for RSS discovery and homepage crawling.

Keeping one long-lived session avoids reconnecting a new TCP/TLS session for
every fetch, which matters on a resource-constrained Railway instance.
"""

import logging

import aiohttp

logger = logging.getLogger("premium-news-bot.http")

_session: aiohttp.ClientSession | None = None

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (compatible; DiscordNewsBot/1.0; "
        "+https://github.com/) NewsAggregator/1.0"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}


async def start_session():
    global _session
    if _session is None or _session.closed:
        timeout = aiohttp.ClientTimeout(total=15)
        _session = aiohttp.ClientSession(headers=DEFAULT_HEADERS, timeout=timeout)
    return _session


async def close_session():
    global _session
    if _session is not None and not _session.closed:
        await _session.close()
    _session = None


def get_session() -> aiohttp.ClientSession:
    if _session is None or _session.closed:
        raise RuntimeError("HTTP session is not started. Call start_session() first.")
    return _session


async def fetch_text(url: str) -> str | None:
    """Fetch a URL and return decoded text, or None on any failure."""
    try:
        session = get_session()
        async with session.get(url, allow_redirects=True) as resp:
            if resp.status >= 400:
                logger.debug("HTTP %s for %s", resp.status, url)
                return None
            return await resp.text(errors="ignore")
    except Exception:
        logger.debug("Fetch failed for %s", url, exc_info=True)
        return None
