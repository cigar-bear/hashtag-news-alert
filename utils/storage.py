import json
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger("premium-news-bot.storage")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_date() -> str:
    return utc_now().date().isoformat()


class NewsStorage:
    """Small JSON-backed persistence layer. No database is required.

    Per-source post counts are stored generically (keyed by source name) so
    any number of sources can be added or removed via sources.json without
    touching this file.
    """

    def __init__(self, path: str, config: dict):
        self.path = Path(path)
        self.config = config
        self.lock = threading.RLock()
        self._ensure_file()
        self.ensure_current_day()

    def _default(self) -> dict:
        return {
            "date": utc_date(),
            "source_posts": {},
            "total_posts": 0,
            "last_post_time": None,
            "posted_articles": [],
            "posted_titles": [],
        }

    def _ensure_file(self):
        with self.lock:
            if not self.path.exists():
                self._write(self._default())
            else:
                try:
                    data = self._read()
                    changed = False
                    for key, value in self._default().items():
                        if key not in data:
                            data[key] = value
                            changed = True
                    # Migrate legacy per-source fields (bbc_posts / aljazeera_posts)
                    # from earlier versions of this bot into source_posts.
                    legacy_map = {"bbc_posts": "BBC News", "aljazeera_posts": "Al Jazeera"}
                    for legacy_key, source_name in legacy_map.items():
                        if legacy_key in data:
                            data.setdefault("source_posts", {})
                            data["source_posts"][source_name] = data["source_posts"].get(
                                source_name, 0
                            ) + data.pop(legacy_key)
                            changed = True
                    if changed:
                        self._write(data)
                except Exception:
                    logger.exception("news_data.json was invalid; rebuilding it.")
                    self._write(self._default())

    def _read(self) -> dict:
        with self.path.open("r", encoding="utf-8") as f:
            return json.load(f)

    def _write(self, data: dict):
        temp = self.path.with_suffix(".tmp")
        with temp.open("w", encoding="utf-8") as f:
            json.dump(data, f, indent=4, ensure_ascii=False)
        temp.replace(self.path)

    def ensure_current_day(self):
        with self.lock:
            data = self._read()
            if data.get("date") != utc_date():
                data = self._default()
                self._write(data)

    def get_data(self) -> dict:
        self.ensure_current_day()
        with self.lock:
            return self._read()

    def reset_today(self):
        with self.lock:
            self._write(self._default())

    def source_posts_today(self, source_name: str) -> int:
        data = self.get_data()
        return data.get("source_posts", {}).get(source_name, 0)

    def can_post(self, source_name: str, source_rate_limit: int) -> bool:
        data = self.get_data()
        posted = data.get("source_posts", {}).get(source_name, 0)
        return (
            data["total_posts"] < self.config["daily_limit"]
            and posted < source_rate_limit
        )

    def record_post(self, article: dict):
        with self.lock:
            data = self.get_data()
            source_name = article["source"]

            data.setdefault("source_posts", {})
            data["source_posts"][source_name] = data["source_posts"].get(source_name, 0) + 1
            data["total_posts"] += 1
            data["last_post_time"] = utc_now().isoformat()

            link = article["link"]
            title = article["title"]

            if link not in data["posted_articles"]:
                data["posted_articles"].append(link)
            if title not in data["posted_titles"]:
                data["posted_titles"].append(title)

            limit = self.config.get("posted_history_limit", 1000)
            data["posted_articles"] = data["posted_articles"][-limit:]
            data["posted_titles"] = data["posted_titles"][-limit:]

            self._write(data)

    def is_posted(self, link: str, title: str) -> bool:
        data = self.get_data()
        return link in data["posted_articles"] or title in data["posted_titles"]
