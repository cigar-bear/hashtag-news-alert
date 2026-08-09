import asyncio
import logging
import random
from datetime import datetime, timezone, timedelta

import discord

from utils.discovery import fetch_article_summary
from utils.embeds import build_news_embed, importance_score
from utils.rss import fetch_all_sources

logger = logging.getLogger("premium-news-bot.scheduler")


class NewsScheduler:
    def __init__(self, bot, config: dict, storage, source_manager):
        self.bot = bot
        self.config = config
        self.storage = storage
        self.source_manager = source_manager
        self.task: asyncio.Task | None = None
        self.running = False
        self.next_post_at: datetime | None = None
        # In-memory only — rebuilt from scratch on every restart, which is
        # fine on Railway since sources are simply re-fetched.
        self.last_fetch: dict[str, datetime] = {}

    def start(self):
        if self.task and not self.task.done():
            return
        self.running = True
        self.task = asyncio.create_task(self.run(), name="news-scheduler")

    def stop(self):
        self.running = False
        if self.task and not self.task.done():
            self.task.cancel()
        self.task = None
        self.next_post_at = None

    def is_running(self) -> bool:
        return bool(self.running and self.task and not self.task.done())

    def _due_sources(self) -> list[dict]:
        """Sources that are enabled and past their configured fetch_interval."""
        now = datetime.now(timezone.utc)
        due = []
        for source in self.source_manager.enabled():
            last = self.last_fetch.get(source["name"])
            interval = timedelta(seconds=source.get("fetch_interval", 900))
            if last is None or now - last >= interval:
                due.append(source)
        return due

    async def _gather_candidates(self, sources: list[dict]) -> list[dict]:
        if not sources:
            return []

        max_age = self.config.get("max_article_age_hours", 24)
        articles = await fetch_all_sources(sources, max_age, self.source_manager)

        now = datetime.now(timezone.utc)
        for source in sources:
            self.last_fetch[source["name"]] = now

        candidates = []
        for article in articles:
            if self.storage.is_posted(article["link"], article["title"]):
                continue
            source_cfg = self.source_manager.get(article["source"])
            rate_limit = source_cfg.get("rate_limit", 3) if source_cfg else 3
            if not self.storage.can_post(article["source"], rate_limit):
                continue
            candidates.append(article)
        return candidates

    async def _publish(self, article: dict) -> bool:
        channel_id = int(self.config["news_channel"])
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except Exception:
                logger.exception("Could not fetch news channel %s", channel_id)
                return False

        if not isinstance(channel, discord.TextChannel):
            logger.error("Configured news channel is not a text channel.")
            return False

        # Homepage-scraped articles have no RSS description, so pull a
        # short summary from the article page itself right before we post.
        # Done here (once, for the single article being published) rather
        # than for every scraped candidate, to avoid extra requests per
        # fetch cycle. Any failure here is swallowed — the embed already
        # has a sensible placeholder if this doesn't come back with anything.
        if article.get("scraped") and not article.get("summary"):
            try:
                fetched_summary = await fetch_article_summary(article["link"])
            except Exception:
                fetched_summary = None
            if fetched_summary:
                article["summary"] = fetched_summary

        source_cfg = self.source_manager.get(article["source"])
        category = article.get("category") or (source_cfg.get("category") if source_cfg else None)
        embed, view, breaking = build_news_embed(article, self.config, category)

        content = None
        role_id = self.config.get("breaking_news_role_id")
        if breaking and role_id:
            content = f"<@&{role_id}>"

        await channel.send(
            content=content,
            embed=embed,
            view=view,
            allowed_mentions=discord.AllowedMentions(
                roles=True,
                users=False,
                everyone=False,
            ),
        )

        self.storage.record_post(article)

        delay_minutes = random.randint(
            int(self.config.get("minimum_delay_minutes", 30)),
            int(self.config.get("maximum_delay_minutes", 60)),
        )
        self.next_post_at = datetime.now(timezone.utc) + timedelta(minutes=delay_minutes)

        logger.info(
            "[✓] Posted %s: %s | Next post window in ~%s minutes",
            article["source"],
            article["title"],
            delay_minutes,
        )
        return True

    async def post_next_news(self) -> bool:
        """Immediately post one eligible article, then schedule the normal delay."""
        self.storage.ensure_current_day()
        data = self.storage.get_data()

        if data["total_posts"] >= self.config["daily_limit"]:
            return False

        # For an immediate post, check every enabled source regardless of
        # its fetch_interval so /start always has a fresh pool to pick from.
        sources = self.source_manager.enabled()
        candidates = await self._gather_candidates(sources)
        if not candidates:
            logger.info("No eligible new articles available for immediate post.")
            return False

        candidates.sort(
            key=lambda a: (importance_score(a), a["published_at"].timestamp()),
            reverse=True,
        )
        return await self._publish(candidates[0])

    async def publish_manual(self, article: dict) -> bool:
        """Publish an article supplied directly by an admin (e.g. /news post).

        Unlike the normal flow, this skips candidate discovery, per-source
        rate limits, and dedupe against previously-posted links/titles —
        an admin manually picking a link is an explicit override. The daily
        cap is still enforced by the caller before this is invoked, and the
        normal post-publish delay/cadence bookkeeping still applies so the
        hourly rhythm isn't thrown off by the manual post.
        """
        return await self._publish(article)

    async def run(self):
        logger.info("[✓] Scheduler loop started with %d enabled sources", len(self.source_manager.enabled()))

        while self.running:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Scheduler cycle failed")

            await asyncio.sleep(max(60, int(self.config.get("check_interval", 600))))

    async def tick(self):
        self.storage.ensure_current_day()
        data = self.storage.get_data()

        if data["total_posts"] >= self.config["daily_limit"]:
            return

        if self.next_post_at and datetime.now(timezone.utc) < self.next_post_at:
            return

        last_post = data.get("last_post_time")
        if last_post:
            try:
                last_dt = datetime.fromisoformat(last_post)
                minimum = timedelta(minutes=self.config.get("minimum_delay_minutes", 30))
                if datetime.now(timezone.utc) - last_dt < minimum:
                    return
            except ValueError:
                pass

        sources = self._due_sources()
        if not sources:
            return

        candidates = await self._gather_candidates(sources)
        if not candidates:
            logger.info("No eligible new articles available this cycle.")
            return

        # Importance first, then newest publication time.
        candidates.sort(
            key=lambda a: (importance_score(a), a["published_at"].timestamp()),
            reverse=True,
        )

        await self._publish(candidates[0])
