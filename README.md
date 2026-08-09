# 📰 Discord News Bot — Multi-Source Edition

A professional, automated multi-source news bot for Discord, built with Python 3.11+ and `discord.py 2.x`.

It ships with **16 pre-configured publishers** across World, Bangladesh, India, Business, Politics,
Defense, Cybersecurity, Sports, and Formula 1 — and administrators can add any future site with a
single `/news add` command, no code edits required.

It uses **only local JSON files** for persistence. No database of any kind.

## Features

- 16 default sources across 9 categories, stored in `sources.json`
- Three-stage fetch pipeline per source: **RSS → auto-discovered RSS → homepage/trending-page crawl**
- `/news add`, `/news remove`, `/news enable`, `/news disable` — manage sources without touching code
- Strict daily total post limit + configurable per-source daily rate limit
- Configurable per-source fetch interval (checked independently, respecting each site's own cadence)
- Automatic UTC midnight reset
- 30–60 minute spacing between automatic posts
- Duplicate link/title protection
- Importance + recency based article selection
- Professional embeds with per-category color coding
- Breaking-news keyword detection with optional role ping
- `/start` / `/end` — admin-only scheduler control
- `/news test`, `/news status`, `/news sources`, `/news reset`
- JSON-only persistence — Railway compatible, no external services
- Automatic reconnect + graceful shutdown handling

## Project structure

```text
Discord-News-Bot/
├── bot.py
├── config.json          # general settings (channel, limits, timing)
├── sources.json          # the news source catalog — edit via /news commands
├── news_data.json        # daily counters + posted-article history
├── requirements.txt
├── .env
├── README.md
└── utils/
    ├── __init__.py
    ├── sources.py        # SourceManager — JSON-backed source catalog
    ├── discovery.py       # RSS auto-discovery + homepage crawl fallback
    ├── http.py            # shared aiohttp session
    ├── rss.py             # fetch pipeline orchestration
    ├── embeds.py
    ├── storage.py
    └── scheduler.py
```

## 1. Create the Discord bot

In the Discord Developer Portal:

1. Create an application.
2. Open **Bot**.
3. Create/reset the bot token.
4. Copy the token.
5. Put it in `.env` locally (or a Railway environment variable in production):

```env
TOKEN=YOUR_DISCORD_BOT_TOKEN
```

Never commit your real token.

## 2. Invite the bot

Invite it with the OAuth2 URL generator.

Scopes:

- `bot`
- `applications.commands`

Recommended bot permissions in the news channel:

- View Channel
- Send Messages
- Embed Links
- Read Message History

The bot does not need Administrator permission for normal news posting.

For breaking-news role pings, configure a role ID in `config.json`.

## 3. Install locally

Python 3.11+ is recommended.

```bash
python -m venv .venv
```

Windows: `.venv\Scripts\activate`
macOS/Linux: `source .venv/bin/activate`

Install dependencies:

```bash
pip install -r requirements.txt
```

Run:

```bash
python bot.py
```

## 4. Configuration

`config.json` holds general, bot-wide settings:

- `news_channel` — Discord channel ID to post into
- `check_interval` — how often (seconds) the scheduler checks whether any source is due
- `minimum_delay_minutes` / `maximum_delay_minutes` — spacing between automatic posts
- `daily_limit` — hard total posts/day across all sources
- `breaking_news_role_id` — optional role to ping for breaking news (`null` disables it)
- `max_article_age_hours` — ignore RSS articles older than this
- `posted_history_limit` — how many posted links/titles to remember for de-duplication

`sources.json` holds the publisher catalog. Each source has:

| Field | Meaning |
|---|---|
| `name` | Display name |
| `homepage` | Site homepage |
| `rss` | RSS/Atom feed URL, or `null` to auto-discover |
| `trending_url` | Trending/most-read page used for the homepage-crawl fallback |
| `category` | Used for grouping and embed color |
| `priority` | 1 (highest) – 5 (lowest), for future tie-breaking |
| `country` / `language` | Metadata, shown in `/news sources` |
| `enabled` | Whether the scheduler considers this source |
| `fetch_interval` | Seconds between checks for this specific source |
| `rate_limit` | Max posts/day from this source |

You never need to edit `sources.json` by hand — use `/news add`, `/news remove`,
`/news enable`, and `/news disable` from Discord.

## 5. How article fetching works

For every enabled source that is due for a check, the bot tries, in order:

1. **Configured RSS feed** — fast path, used whenever `rss` is set and working.
2. **Auto-discovered RSS feed** — if the configured feed is missing or fails, the bot looks for
   `<link rel="alternate">` tags and common feed paths (`/feed`, `/rss`, `/rss.xml`, ...) on the
   homepage. A feed found this way is verified and saved back into `sources.json` so future runs
   skip discovery entirely.
3. **Homepage / trending-page crawl** — if no RSS feed can be found at all, the bot fetches the
   source's homepage (or `trending_url`, if set) and extracts headline, trending, and hero-story
   cards directly from the HTML using heuristics (heading tags, and containers whose class names
   suggest headline/trending/hero/card content). Crawled articles are clearly marked in the embed
   footer ("via homepage extraction") since they have no real publish timestamp.

Any failure at a stage simply falls through to the next one — a source only produces zero articles
if all three strategies fail.

## 6. Adding a new source

```
/news add name:"The Guardian" homepage:https://www.theguardian.com/ category:World
```

- `rss` is optional — leave it blank and the bot will auto-discover it (or fall back to crawling).
- `category`, `country`, `priority`, `fetch_interval`, and `rate_limit` are all optional and take
  sensible defaults.

No restart or code change is required — the source is live on the next scheduler tick.

## 7. Daily limit behavior

- The **total** daily limit (`daily_limit` in `config.json`) is a hard cap across every source.
- Each source additionally has its own `rate_limit` (posts/day) in `sources.json`.
- Counters reset automatically at **00:00 UTC**.
- If a source hits its own limit, only that source is skipped — others keep posting.
- If the total hits `daily_limit`, all automatic posting stops until reset.

## 8. News selection

The scheduler, on each check:

1. Determines which enabled sources are due, based on each source's `fetch_interval`.
2. Fetches those sources via the RSS → discovery → crawl pipeline.
3. Ignores RSS articles older than `max_article_age_hours`.
4. Removes already-posted links/titles.
5. Enforces per-source and total daily limits.
6. Scores remaining candidates by recency and editorial-importance signals.
7. Posts the single strongest eligible article.
8. Waits 30–60 minutes before the next automatic post.

## 9. Railway deployment

Create a new Railway project and deploy this repository.

Set the environment variable:

```text
TOKEN=your_real_discord_bot_token
```

Do **not** put the real token into `config.json`.

Start command:

```bash
python bot.py
```

### JSON persistence on Railway

This project intentionally uses local JSON files only — no database of any kind.
`sources.json` and `news_data.json` persist while the container filesystem persists.
If Railway restarts or redeploys the container, the bot rebuilds its in-memory queue
automatically on startup by reloading `sources.json`/`config.json` and re-fetching from
RSS/discovery/crawl — no persistent volume is required, though one can optionally be
mounted if you want counters to survive a full redeploy.

## 10. Slash commands

### `/start` / `/end`
Administrator-only. Starts (posting one article immediately) or stops automatic posting.

### `/news test`
Sends the newest available article as a test embed. Does not count toward the daily limit.

### `/news status`
Shows online status, total posts today, remaining posts, a per-source breakdown, and last update time.

### `/news sources`
Lists every configured source grouped by category, with active/disabled status and whether it's
using RSS or the discovery/crawl fallback.

### `/news add` (admin)
Adds a new source — see section 6.

### `/news remove` (admin)
Removes a source by name.

### `/news enable` / `/news disable` (admin)
Toggles a source without deleting its configuration.

### `/news reset` (admin)
Manual reset of today's counters.

## 11. Startup sequence

```text
[1/5] Configuration loaded
[2/5] Loaded N sources (X with RSS configured, Y need discovery)
[3/5] Discovering RSS feeds for Y sources...
[4/5] Trending queue will be built on first fetch cycle / /start
[5/5] Slash commands synced
[✓] Bot Started
[⏸] News Scheduler waiting for /start
```

Errors are logged and the scheduler continues running, so temporary network/RSS failures
recover automatically without a restart.

## 12. Security

- Keep `.env` private and never commit it.
- Never share your bot token.
- If the token is exposed, immediately regenerate it in the Discord Developer Portal.
