"""JSON-backed news source catalog.

Administrators manage sources entirely through Discord commands
(`/news add`, `/news remove`, `/news enable`, `/news disable`) — no Python
code edits are ever required. Everything is persisted to sources.json.
"""

import json
import logging
import threading
from pathlib import Path
from typing import Any

logger = logging.getLogger("premium-news-bot.sources")

REQUIRED_FIELDS = ("name", "homepage")

FIELD_DEFAULTS = {
    "emoji": "📰",
    "rss": None,
    "trending_url": None,
    "category": "General",
    "priority": 3,
    "country": "Global",
    "language": "en",
    "enabled": True,
    "fetch_interval": 900,
    "rate_limit": 3,
}


class SourceManager:
    """Small JSON-backed source registry. No database is required."""

    def __init__(self, path: str = "sources.json"):
        self.path = Path(path)
        self.lock = threading.RLock()
        self._sources: list[dict[str, Any]] = []
        self._load()

    # -- persistence -------------------------------------------------

    def _load(self):
        with self.lock:
            if not self.path.exists():
                logger.warning("%s not found; starting with an empty source list.", self.path)
                self._sources = []
                return
            try:
                with self.path.open("r", encoding="utf-8") as f:
                    raw = json.load(f)
                self._sources = [self._normalize(s) for s in raw]
            except Exception:
                logger.exception("sources.json was invalid; starting with an empty source list.")
                self._sources = []

    def _save(self):
        with self.lock:
            temp = self.path.with_suffix(".tmp")
            with temp.open("w", encoding="utf-8") as f:
                json.dump(self._sources, f, indent=4, ensure_ascii=False)
            temp.replace(self.path)

    @staticmethod
    def _normalize(source: dict) -> dict:
        merged = {**FIELD_DEFAULTS, **source}
        merged["fetch_interval"] = int(merged.get("fetch_interval") or 900)
        merged["rate_limit"] = int(merged.get("rate_limit") or 3)
        merged["priority"] = int(merged.get("priority") or 3)
        merged["enabled"] = bool(merged.get("enabled", True))
        return merged

    # -- reads ---------------------------------------------------------

    def all(self) -> list[dict]:
        with self.lock:
            return list(self._sources)

    def enabled(self) -> list[dict]:
        with self.lock:
            return [s for s in self._sources if s.get("enabled", True)]

    def get(self, name: str) -> dict | None:
        with self.lock:
            for s in self._sources:
                if s["name"].lower() == name.lower():
                    return s
        return None

    # -- writes ----------------------------------------------------------

    def add(self, **fields) -> dict:
        for required in REQUIRED_FIELDS:
            if not fields.get(required):
                raise ValueError(f"'{required}' is required to add a source.")

        with self.lock:
            if self.get(fields["name"]):
                raise ValueError(f"A source named '{fields['name']}' already exists.")

            source = self._normalize(fields)
            self._sources.append(source)
            self._save()
            logger.info("[+] Source added: %s", source["name"])
            return source

    def remove(self, name: str) -> bool:
        with self.lock:
            before = len(self._sources)
            self._sources = [s for s in self._sources if s["name"].lower() != name.lower()]
            changed = len(self._sources) != before
            if changed:
                self._save()
                logger.info("[-] Source removed: %s", name)
            return changed

    def set_enabled(self, name: str, enabled: bool) -> bool:
        with self.lock:
            source = self.get(name)
            if not source:
                return False
            source["enabled"] = enabled
            self._save()
            logger.info("[%s] Source %s", "✓" if enabled else "⏸", name)
            return True

    def update_rss(self, name: str, rss_url: str):
        """Persist an auto-discovered RSS URL so future runs skip discovery."""
        with self.lock:
            source = self.get(name)
            if source and source.get("rss") != rss_url:
                source["rss"] = rss_url
                self._save()
                logger.info("[✓] Discovered RSS for %s: %s", name, rss_url)
