import re
import zlib
from datetime import datetime, timezone

import discord


CATEGORY_COLORS = {
    "World": (0, 125, 190),
    "Bangladesh": (0, 106, 78),
    "India": (255, 103, 31),
    "Business": (212, 175, 55),
    "Politics": (98, 0, 234),
    "Defense": (85, 85, 85),
    "Cybersecurity": (0, 200, 150),
    "Sports": (220, 20, 60),
    "Formula 1": (225, 6, 0),
    "General": (99, 132, 246),
}


def source_color(source: str, category: str | None) -> discord.Color:
    if category and category in CATEGORY_COLORS:
        return discord.Color.from_rgb(*CATEGORY_COLORS[category])
    # Stable color per-source so the same publisher always renders the same way.
    seed = zlib.crc32(source.encode("utf-8"))
    return discord.Color.from_rgb(seed % 200 + 30, (seed >> 8) % 200 + 30, (seed >> 16) % 200 + 30)


BREAKING_KEYWORDS = {
    "earthquake",
    "war",
    "emergency",
    "breaking",
    "disaster",
    "major event",
}


def is_breaking_news(article: dict) -> bool:
    text = f"{article['title']} {article.get('summary', '')}".lower()
    return any(re.search(rf"\b{re.escape(keyword)}\b", text) for keyword in BREAKING_KEYWORDS)


def importance_score(article: dict) -> int:
    title = article["title"].lower()
    summary = article.get("summary", "").lower()
    text = f"{title} {summary}"

    score = 0

    # Recency matters most.
    age_minutes = max(
        0,
        (datetime.now(timezone.utc) - article["published_at"]).total_seconds() / 60,
    )
    score += max(0, 240 - int(age_minutes))

    # Strong editorial/alert signals.
    high_value = [
        "breaking", "war", "earthquake", "emergency", "disaster",
        "election", "president", "prime minister", "attack",
        "crisis", "major", "death", "resigns", "resignation",
        "ceasefire", "peace deal", "storm", "flood",
    ]
    score += sum(80 for word in high_value if word in text)

    # Avoid obvious low-value spam/roundups.
    low_value = ["live updates", "watch:", "quiz", "explainer", "in pictures"]
    score -= sum(25 for word in low_value if word in title)

    return score


# Discord's hard embed limits (violating these gets the whole send() rejected
# by the API with a 400, not caught by discord.py locally).
MAX_TITLE = 256
MAX_DESCRIPTION = 4096
MAX_AUTHOR_NAME = 256


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def build_news_embed(article: dict, config: dict, category: str | None = None):
    breaking = is_breaking_news(article)
    source = article["source"]
    color = source_color(source, category)

    title_prefix = "🚨 BREAKING • " if breaking else ""
    full_title = _truncate(f"{title_prefix}{article['title']}", MAX_TITLE)
    if article.get("scraped"):
        default_summary = "No summary available — this article was picked up from the homepage/trending page rather than an RSS feed."
    else:
        default_summary = "No summary was provided by the RSS feed."
    description = _truncate(article.get("summary") or default_summary, MAX_DESCRIPTION)

    embed = discord.Embed(
        title=full_title,
        description=description,
        url=article["link"],
        color=color,
        timestamp=datetime.now(timezone.utc),
    )

    embed.set_author(
        name=_truncate(f"{article['emoji']} {source}", MAX_AUTHOR_NAME),
    )

    embed.add_field(
        name="📰 Source",
        value=source,
        inline=True,
    )

    embed.add_field(
        name="🏷️ Category",
        value=category or "General",
        inline=True,
    )

    if article.get("scraped"):
        embed.add_field(name="⏰ Published", value="Currently trending", inline=True)
    else:
        published = article["published_at"].astimezone(timezone.utc).strftime(
            "%d %b %Y • %H:%M UTC"
        )
        embed.add_field(name="⏰ Published", value=published, inline=True)

    embed.add_field(
        name="🔗 Read Full Article",
        value=f"[Open article ↗]({article['link']})",
        inline=False,
    )

    if article.get("image"):
        embed.set_thumbnail(url=article["image"])

    footer = "Automated News System"
    if article.get("scraped"):
        footer += " • via homepage extraction"
    embed.set_footer(text=footer)

    view = discord.ui.View(timeout=None)
    view.add_item(
        discord.ui.Button(
            label="Read Full Article",
            style=discord.ButtonStyle.link,
            url=article["link"],
            emoji="🔗",
        )
    )

    return embed, view, breaking
