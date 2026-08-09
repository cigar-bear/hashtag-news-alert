import asyncio
import json
import logging
import os
from urllib.parse import urlparse

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

from utils.discovery import discover_rss, fetch_article_summary, fetch_link_metadata
from utils.embeds import build_news_embed
from utils.http import close_session, start_session
from utils.rss import fetch_all_sources
from utils.scheduler import NewsScheduler
from utils.sources import SourceManager
from utils.storage import NewsStorage, utc_now


load_dotenv()

TOKEN = os.getenv("TOKEN")
if not TOKEN:
    raise RuntimeError("TOKEN is missing from the environment. Set it in .env locally, "
                        "or as a Railway environment variable in production.")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
)
logger = logging.getLogger("premium-news-bot")


def load_config() -> dict:
    with open("config.json", "r", encoding="utf-8") as f:
        return json.load(f)


config = load_config()
storage = NewsStorage("news_data.json", config)
source_manager = SourceManager("sources.json")
intents = discord.Intents.default()


class NewsBot(commands.Bot):
    def __init__(self):
        super().__init__(
            command_prefix="!",
            intents=intents,
            help_command=None,
        )
        self.scheduler: NewsScheduler | None = None

    async def setup_hook(self):
        logger.info("[1/5] Configuration loaded (%d general settings)", len(config))

        await start_session()

        sources = source_manager.all()
        with_rss = [s for s in sources if s.get("rss")]
        needs_discovery = [s for s in sources if s.get("enabled") and not s.get("rss")]
        logger.info(
            "[2/5] Loaded %d sources (%d with RSS configured, %d need discovery)",
            len(sources), len(with_rss), len(needs_discovery),
        )

        if needs_discovery:
            logger.info("[3/5] Discovering RSS feeds for %d sources...", len(needs_discovery))
            asyncio.create_task(self._discover_missing_feeds(needs_discovery), name="feed-discovery")
        else:
            logger.info("[3/5] All enabled sources already have RSS configured.")

        logger.info("[4/5] Trending queue will be built on first fetch cycle / /news start.")

        self.scheduler = NewsScheduler(self, config, storage, source_manager)
        await self.tree.sync()
        logger.info("[5/5] Slash commands synced")
        logger.info("[⏸] News Scheduler waiting for /news start")

    async def _discover_missing_feeds(self, sources: list[dict]):
        from utils.discovery import discover_rss

        for source in sources:
            try:
                found = await discover_rss(source["homepage"])
                if found:
                    source_manager.update_rss(source["name"], found)
                else:
                    logger.info(
                        "[i] No RSS found for %s — will fall back to homepage crawling.",
                        source["name"],
                    )
            except Exception:
                logger.exception("RSS discovery failed for %s", source["name"])

    async def on_ready(self):
        logger.info("[✓] Bot Started — logged in as %s (%s)", self.user, self.user.id)
        logger.info("[⏸] News Scheduler is paused until /news start")
        await self._set_presence()

    async def on_resumed(self):
        logger.info("[✓] Discord session resumed")
        await self._set_presence()

    async def _set_presence(self):
        try:
            await self.change_presence(
                activity=discord.Activity(
                    type=discord.ActivityType.watching,
                    name="Hashtag News | /news help",
                ),
                status=discord.Status.online,
            )
        except Exception:
            logger.exception("Failed to set bot presence")

    async def close(self):
        if self.scheduler:
            self.scheduler.stop()
        await close_session()
        await super().close()


bot = NewsBot()

STAFF_ROLE_IDS = {
    1530540672866582679,
    1533497768738426930,
    1530540710938546387,
    1530540772670050427,
    1530541060579921920,
}


def is_staff():
    """App command check: only members holding at least one of the configured
    staff role IDs may use the command. Fails closed for anything that isn't
    a guild member with roles (e.g. a DM), so the bot only ever responds to
    staff inside the server.
    """
    async def predicate(interaction: discord.Interaction) -> bool:
        member = interaction.user
        if not isinstance(member, discord.Member):
            return False
        return any(role.id in STAFF_ROLE_IDS for role in member.roles)

    return app_commands.check(predicate)


news_group = app_commands.Group(name="news", description="Premium automated news controls")


CATEGORY_KEYWORDS: dict[str, tuple[str, ...]] = {
    "Formula 1": ("formula 1", "formula1", " f1", "motorsport", "motogp"),
    "Sports": ("sport", "football", "soccer", "cricket", "espn", "nba", "fifa", "olympic"),
    "Cybersecurity": ("cyber", "infosec", "hacker", "malware", "vulnerability"),
    "Defense": ("defense", "defence", "military", "army", "navy", "warfare"),
    "Politics": ("politics", "political", "election", "parliament", "senate", "policy"),
    "Business": ("business", "finance", "financial", "market", "economy", "economic", "stock"),
    "Bangladesh": ("bangladesh", "dhaka", "bdnews", " bd "),
    "India": ("india", "indian", "delhi", "mumbai"),
    "World": ("world", "global", "international"),
}


def _domain_to_name(url: str) -> str:
    """Turn a bare homepage URL into a human-looking publisher name,
    e.g. 'https://www.theguardian.com/' -> 'Theguardian'. Only used when
    the page itself doesn't expose an og:site_name meta tag."""
    netloc = urlparse(url).netloc.removeprefix("www.")
    base = netloc.split(".")[0]
    return base.replace("-", " ").title() or netloc


def _guess_category(name: str, homepage: str, meta: dict) -> str:
    """Best-effort category guess from the publisher name/URL/meta text.
    Falls back to 'General' if nothing matches — an admin can still
    correct it afterwards with the optional `category` option or by
    removing and re-adding the source."""
    haystack = " ".join([
        name or "", homepage or "", meta.get("title") or "", meta.get("summary") or "",
    ]).lower()
    for category, keywords in CATEGORY_KEYWORDS.items():
        if any(keyword in haystack for keyword in keywords):
            return category
    return "General"


@news_group.command(name="help", description="Show all Hashtag News commands.")
@is_staff()
async def help_command(interaction: discord.Interaction):
    embed = discord.Embed(
        title="📰 Hashtag News — Commands",
        description="Premium automated news platform. All commands are staff-only.",
        color=discord.Color.blurple(),
    )
    embed.add_field(
        name="General",
        value=(
            "`/news help` — Show this command list.\n"
            "`/news status` — Show today's posting status, limits, and per-source breakdown.\n"
            "`/news sources` — List all configured news sources and whether they're active.\n"
            "`/news test` — Post a one-off test embed using the newest article "
            "(doesn't count toward the daily limit)."
        ),
        inline=False,
    )
    embed.add_field(
        name="Posting control",
        value=(
            "`/news start` — Start automatic posting (posts one article immediately, "
            f"then continues roughly every {config.get('minimum_delay_minutes', 60)} minutes "
            f"up to {config.get('daily_limit', 24)}/day).\n"
            "`/news end` — Stop automatic posting.\n"
            "`/news reset` — Reset today's post counters back to zero."
        ),
        inline=False,
    )
    embed.add_field(
        name="Source management",
        value=(
            "`/news add` — Add a new news source from just a link. The bot auto-detects "
            "the name, category, and RSS feed (all optional overrides if you want to fine-tune).\n"
            "`/news remove` — Remove a news source by name.\n"
            "`/news enable` — Enable a disabled source.\n"
            "`/news disable` — Disable a source without removing it.\n"
            "`/news post` — Post a specific article link immediately, bypassing the normal "
            "queue (title/summary/image auto-detected from the page)."
        ),
        inline=False,
    )
    embed.set_footer(text=f"Posting cadence: 1 article every ~{config.get('minimum_delay_minutes', 60)} min • {config.get('daily_limit', 24)} articles/day max")

    await interaction.response.send_message(embed=embed, ephemeral=True)


@news_group.command(name="start", description="Start automatic Hashtag News posting.")
@is_staff()
async def start_news(interaction: discord.Interaction):
    if bot.scheduler is None:
        await interaction.response.send_message(
            "⚠️ Hashtag News is still starting up. Try again in a moment.",
            ephemeral=True,
        )
        return

    if bot.scheduler.is_running():
        await interaction.response.send_message(
            "🟢 **Hashtag News is already running.** Automatic news posting is active.",
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)

    try:
        # Post the first article before starting the background loop, preventing a race
        # where the scheduler could publish a second article at the same time.
        posted = await bot.scheduler.post_next_news()
    except Exception:
        logger.exception("Immediate /start news post failed")
        posted = False

    bot.scheduler.start()

    if posted:
        message = (
            "🟢 **Hashtag News started!**\n"
            "📰 The first news post was sent immediately. "
            "The bot will now continue posting throughout the next 24 hours "
            "within the daily limits."
        )
    else:
        message = (
            "🟢 **Hashtag News started!**\n"
            "⚠️ No eligible article was available for an immediate post. "
            "The scheduler will keep checking sources automatically."
        )

    await interaction.followup.send(message, ephemeral=True)


@start_news.error
async def start_news_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.CheckFailure):
        await interaction.response.send_message(
            "🔒 You need a staff role to use `/news start`.",
            ephemeral=True,
        )
    else:
        raise error


@news_group.command(name="end", description="Stop automatic Hashtag News posting.")
@is_staff()
async def end_news(interaction: discord.Interaction):
    if bot.scheduler is None or not bot.scheduler.is_running():
        await interaction.response.send_message(
            "⏸️ **Hashtag News is already stopped.** No automatic news will be posted.",
            ephemeral=True,
        )
        return

    bot.scheduler.stop()
    await interaction.response.send_message(
        "⏹️ **Hashtag News stopped.** Automatic news posting is now paused.",
        ephemeral=True,
    )


@end_news.error
async def end_news_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.CheckFailure):
        await interaction.response.send_message(
            "🔒 You need a staff role to use `/news end`.",
            ephemeral=True,
        )
    else:
        raise error


@news_group.command(name="test", description="Send a test news embed using the newest available article.")
@is_staff()
async def news_test(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True, thinking=True)

    try:
        sources = source_manager.enabled()
        articles = await fetch_all_sources(sources, config.get("max_article_age_hours", 24), source_manager)
        if not articles:
            await interaction.followup.send(
                "⚠️ I couldn't load any articles right now. Try again shortly.",
                ephemeral=True,
            )
            return

        article = articles[0]
        if article.get("scraped") and not article.get("summary"):
            try:
                fetched_summary = await fetch_article_summary(article["link"])
            except Exception:
                fetched_summary = None
            if fetched_summary:
                article["summary"] = fetched_summary

        source_cfg = source_manager.get(article["source"])
        category = source_cfg.get("category") if source_cfg else None
        embed, view, breaking = build_news_embed(article, config, category)

        await interaction.channel.send(
            embed=embed,
            view=view,
            content=(
                f"<@&{config['breaking_news_role_id']}>"
                if breaking and config.get("breaking_news_role_id")
                else None
            ),
            allowed_mentions=discord.AllowedMentions(
                roles=True,
                users=False,
                everyone=False,
            ),
        )

        await interaction.followup.send(
            "✅ Test news embed sent. It did not count toward today's limit.",
            ephemeral=True,
        )
    except Exception:
        logger.exception("News test command failed")
        await interaction.followup.send(
            "❌ Something went wrong while creating the test embed.",
            ephemeral=True,
        )


@news_group.command(name="post", description="Post a news article from a link immediately.")
@is_staff()
@app_commands.describe(
    link="Full URL of the article to post",
    source="Publisher name to show on the embed (defaults to the page's site name or domain)",
    title="Override the headline (auto-detected from the page if left blank)",
    summary="Override the summary (auto-detected from the page if left blank)",
    category="Category label, e.g. World, Business, Sports (default: General)",
)
async def news_post(
    interaction: discord.Interaction,
    link: str,
    source: str | None = None,
    title: str | None = None,
    summary: str | None = None,
    category: str | None = None,
):
    if not link.startswith(("http://", "https://")):
        await interaction.response.send_message(
            "⚠️ That doesn't look like a valid URL — it must start with `http://` or `https://`.",
            ephemeral=True,
        )
        return

    if bot.scheduler is None:
        await interaction.response.send_message(
            "⚠️ Hashtag News is still starting up. Try again in a moment.",
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)

    data = storage.get_data()
    if data["total_posts"] >= config["daily_limit"]:
        await interaction.followup.send(
            f"⚠️ Today's limit of `{config['daily_limit']}` posts has already been reached. "
            "Use `/news reset` if you really need to post more today.",
            ephemeral=True,
        )
        return

    meta = {}
    if not title or not summary:
        try:
            meta = await fetch_link_metadata(link)
        except Exception:
            logger.exception("Metadata fetch failed for manual post %s", link)
            meta = {}

    resolved_title = title or meta.get("title")
    if not resolved_title:
        await interaction.followup.send(
            "❌ I couldn't automatically detect a headline for that link. "
            "Please supply one with the `title` option and try again.",
            ephemeral=True,
        )
        return

    resolved_source = source or meta.get("site_name") or urlparse(link).netloc.removeprefix("www.")
    source_cfg = source_manager.get(resolved_source)
    resolved_category = category or (source_cfg.get("category") if source_cfg else None) or "General"

    article = {
        "source": resolved_source,
        "emoji": (source_cfg.get("emoji") if source_cfg else None) or "📰",
        "title": resolved_title,
        "summary": summary or meta.get("summary") or "",
        "link": link,
        "published_at": utc_now(),
        "image": meta.get("image"),
        "category": resolved_category,
    }

    try:
        posted = await bot.scheduler.publish_manual(article)
    except Exception:
        logger.exception("Manual post failed for %s", link)
        posted = False

    if posted:
        await interaction.followup.send(
            f"✅ Posted **{resolved_title}** (`{resolved_category}`) to <#{config['news_channel']}>.",
            ephemeral=True,
        )
    else:
        await interaction.followup.send(
            "❌ Something went wrong while posting that article. Check the logs for details.",
            ephemeral=True,
        )


@news_post.error
async def news_post_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.CheckFailure):
        await interaction.response.send_message(
            "🔒 You need a staff role to manually post an article.",
            ephemeral=True,
        )
    else:
        raise error


@news_group.command(name="status", description="Show today's news posting status.")
@is_staff()
async def news_status(interaction: discord.Interaction):
    data = storage.get_data()

    total = data["total_posts"]
    daily_limit = config["daily_limit"]
    last = data.get("last_post_time") or "No posts yet today"

    embed = discord.Embed(
        title="📰 News System Status",
        description="Premium automated news platform status.",
        color=discord.Color.blurple(),
        timestamp=utc_now(),
    )
    scheduler_running = bool(bot.scheduler and bot.scheduler.is_running())
    embed.add_field(
        name="🟢 Bot Status",
        value="Online" if scheduler_running else "⏸️ Posting Paused",
        inline=True,
    )
    embed.add_field(name="📊 Total Today", value=f"`{total}/{daily_limit}`", inline=True)
    embed.add_field(name="📉 Remaining", value=f"`{max(0, daily_limit - total)}`", inline=True)

    source_posts = data.get("source_posts", {})
    top_sources = sorted(source_posts.items(), key=lambda kv: kv[1], reverse=True)[:8]
    if top_sources:
        breakdown = "\n".join(
            f"`{name}` — {count}/{(source_manager.get(name) or {}).get('rate_limit', '?')}"
            for name, count in top_sources
        )
        embed.add_field(name="📡 Posts by source", value=breakdown, inline=False)

    embed.add_field(name="⏰ Last Update", value=f"`{last}`", inline=False)
    embed.set_footer(text="Automated News System")

    await interaction.response.send_message(embed=embed, ephemeral=True)


@news_group.command(name="sources", description="Show configured news sources.")
@is_staff()
async def news_sources(interaction: discord.Interaction):
    sources = source_manager.all()
    if not sources:
        await interaction.response.send_message(
            "No sources are configured. Use `/news add` to add one.", ephemeral=True
        )
        return

    by_category: dict[str, list[str]] = {}
    for source in sources:
        status = "✅ Active" if source.get("enabled") else "⏸️ Disabled"
        feed_status = "RSS" if source.get("rss") else "auto-discover/crawl"
        line = f"{source.get('emoji', '📰')} **{source['name']}** — {status} • {feed_status}"
        by_category.setdefault(source.get("category", "General"), []).append(line)

    embed = discord.Embed(
        title="📡 News Sources",
        description=f"{len(sources)} configured sources.",
        color=discord.Color.green(),
    )
    for category, lines in sorted(by_category.items()):
        embed.add_field(name=category, value="\n".join(lines)[:1024], inline=False)

    embed.set_footer(text="RSS first • auto-discovery • homepage fallback")
    await interaction.response.send_message(embed=embed, ephemeral=True)


@news_group.command(
    name="add",
    description="Add a new news source from a link — the bot figures out the rest.",
)
@is_staff()
@app_commands.describe(
    link="Homepage (or any page) URL of the publisher, e.g. https://www.theguardian.com/",
    name="Override the publisher name (auto-detected from the site if left blank)",
    category="Override the category, e.g. World, Business, Sports (auto-guessed if left blank)",
    rss="RSS feed URL, if known (auto-discovered if left blank)",
    country="Country code or region, e.g. UK, US, Global (default: Global)",
    priority="1 (highest) to 5 (lowest), default 3",
    fetch_interval="Seconds between checks, default 900",
    rate_limit="Max posts per day from this source, default 3",
)
async def news_add(
    interaction: discord.Interaction,
    link: str,
    name: str | None = None,
    category: str | None = None,
    rss: str | None = None,
    country: str | None = None,
    priority: int | None = None,
    fetch_interval: int | None = None,
    rate_limit: int | None = None,
):
    if not link.startswith(("http://", "https://")):
        await interaction.response.send_message(
            "⚠️ That doesn't look like a valid URL — it must start with `http://` or `https://`.",
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)

    parsed = urlparse(link)
    homepage = f"{parsed.scheme}://{parsed.netloc}/"

    try:
        meta = await fetch_link_metadata(homepage)
    except Exception:
        logger.exception("Metadata fetch failed while adding source %s", homepage)
        meta = {}

    resolved_name = name or meta.get("site_name") or _domain_to_name(homepage)
    resolved_category = category or _guess_category(resolved_name, homepage, meta)

    resolved_rss = rss
    if not resolved_rss:
        try:
            resolved_rss = await discover_rss(homepage)
        except Exception:
            logger.exception("RSS discovery failed while adding source %s", homepage)
            resolved_rss = None

    try:
        source = source_manager.add(
            name=resolved_name,
            homepage=homepage,
            rss=resolved_rss,
            category=resolved_category,
            country=country or "Global",
            priority=priority or 3,
            fetch_interval=fetch_interval or 900,
            rate_limit=rate_limit or 3,
        )
        await interaction.followup.send(
            f"✅ **{source['name']}** added to `{source['category']}`. "
            f"{'RSS feed found automatically.' if source['rss'] else 'No RSS found — will fall back to homepage crawling.'}\n"
            f"-# Auto-detected — use `name`/`category`/`rss` options next time to override.",
            ephemeral=True,
        )
    except ValueError as e:
        await interaction.followup.send(f"⚠️ {e}", ephemeral=True)
    except Exception:
        logger.exception("news_add failed")
        await interaction.followup.send("❌ Failed to add source.", ephemeral=True)


@news_add.error
async def news_add_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.CheckFailure):
        await interaction.response.send_message(
            "🔒 You need a staff role to add a source.", ephemeral=True
        )
    else:
        raise error


@news_group.command(name="remove", description="Remove a news source by name.")
@is_staff()
async def news_remove(interaction: discord.Interaction, name: str):
    if source_manager.remove(name):
        await interaction.response.send_message(f"🗑️ Removed **{name}**.", ephemeral=True)
    else:
        await interaction.response.send_message(f"⚠️ No source named '{name}' was found.", ephemeral=True)


@news_remove.error
async def news_remove_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.CheckFailure):
        await interaction.response.send_message(
            "🔒 You need a staff role to remove a source.", ephemeral=True
        )
    else:
        raise error


@news_group.command(name="enable", description="Enable a news source by name.")
@is_staff()
async def news_enable(interaction: discord.Interaction, name: str):
    if source_manager.set_enabled(name, True):
        await interaction.response.send_message(f"✅ **{name}** enabled.", ephemeral=True)
    else:
        await interaction.response.send_message(f"⚠️ No source named '{name}' was found.", ephemeral=True)


@news_enable.error
async def news_enable_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.CheckFailure):
        await interaction.response.send_message(
            "🔒 You need a staff role to enable a source.", ephemeral=True
        )
    else:
        raise error


@news_group.command(name="disable", description="Disable a news source by name.")
@is_staff()
async def news_disable(interaction: discord.Interaction, name: str):
    if source_manager.set_enabled(name, False):
        await interaction.response.send_message(f"⏸️ **{name}** disabled.", ephemeral=True)
    else:
        await interaction.response.send_message(f"⚠️ No source named '{name}' was found.", ephemeral=True)


@news_disable.error
async def news_disable_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.CheckFailure):
        await interaction.response.send_message(
            "🔒 You need a staff role to disable a source.", ephemeral=True
        )
    else:
        raise error


@news_group.command(name="reset", description="Admin-only manual reset of today's counters.")
@is_staff()
async def news_reset(interaction: discord.Interaction):
    storage.reset_today()
    await interaction.response.send_message(
        "🔄 **News counters reset.** Today's per-source and total post counts are now zero.",
        ephemeral=True,
    )


@news_reset.error
async def news_reset_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.CheckFailure):
        if interaction.response.is_done():
            await interaction.followup.send(
                "🔒 You need a staff role to use `/news reset`.",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                "🔒 You need a staff role to use `/news reset`.",
                ephemeral=True,
            )
    else:
        logger.exception("Reset command error", exc_info=error)
        if not interaction.response.is_done():
            await interaction.response.send_message(
                "❌ Reset failed.",
                ephemeral=True,
            )


async def on_tree_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    """Safety net for any command error not already handled by a per-command
    handler above (e.g. an unexpected bug, an expired interaction, or a
    permission check on a command that doesn't define its own .error).
    Per-command handlers still run first and re-raise into this one only if
    they don't recognize the error, so this should rarely fire in practice.
    """
    if isinstance(error, app_commands.CheckFailure):
        message = "🔒 You need a staff role to use this command."
    elif isinstance(error, app_commands.CommandOnCooldown):
        message = f"⏳ Slow down — try again in {error.retry_after:.0f}s."
    else:
        logger.exception("Unhandled app command error", exc_info=error)
        message = "❌ Something went wrong running that command."

    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except discord.HTTPException:
        # Interaction already expired/acknowledged elsewhere — nothing more we can do.
        pass


bot.tree.on_error = on_tree_error

bot.tree.add_command(news_group)


if __name__ == "__main__":
    try:
        bot.run(TOKEN, reconnect=True)
    except KeyboardInterrupt:
        logger.info("Shutdown requested.")
