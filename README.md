# Minimal News

AP News, CNBC, The Verge, TechCrunch, Hacker News and Top Gear, five times a day, with New York City weather.

![Minimal News](docs/screenshot.png)

- `index.html`: the page (Broadsheet design). Reads saved editions from `data/editions/` and live weather from Open-Meteo.
- `scripts/build_edition.py`: fetches the feeds, ranks them with Claude (rubric v2.3; Hacker News is picked by comment count instead), saves `data/editions/<YYYY-MM-DD-HH00>.json` and `index.json`. Each pick keeps its scores and a one-line reason for auditing.
- `.github/workflows/edition.yml`: runs the script ~10 minutes before 8 AM, 11 AM, 2 PM, 5 PM and 8 PM ET, commits the edition and deploys the page to GitHub Pages.

## Password
Editions are saved encrypted (AES-GCM, key from PBKDF2-SHA256 of `SITE_PASSWORD`). The page asks for the password, derives the key in the browser and remembers it on that device. Changing the password means deleting `data/site.json` and the old editions.

## Setup
1. Add repository secrets `SITE_PASSWORD` and either `CLAUDE_CODE_OAUTH_TOKEN` (from `claude setup-token`, runs on a Pro/Max plan) or `ANTHROPIC_API_KEY` (Settings › Secrets and variables › Actions).
2. Settings › Pages › Source: GitHub Actions.
3. Actions › Edition › Run workflow (tick "force") to build the first edition now.

Without the key, editions still publish with the newest 6 stories per outlet (Hacker News never needs it).

## Sources
- TechCrunch: techcrunch.com/feed/
- The Verge: theverge.com/rss/index.xml
- CNBC: Top News (id 100003114) for hard slots, Make It (id 44877279) for the lighter slot
- AP: Google News RSS for site:apnews.com (links resolved to apnews.com), RSSHub as backup
- Hacker News: the 30 front-page stories (news.ycombinator.com/news) from the official Firebase API, and the 6 with the most comments are shown, each linking to its HN discussion. hnrss.org (which also gives comment counts) and news.ycombinator.com/rss (front-page order, no counts) are backups
- Top Gear: topgear.com has no RSS feed, so the story list on topgear.com/car-news (with dates and standfirsts), then Bing News, then Google News RSS for site:topgear.com
