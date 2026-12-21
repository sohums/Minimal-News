"""Build one Minimal News edition: fetch feeds, rank with Claude, save JSON.

Runs from GitHub Actions a few minutes before each edition time
(8 AM, 11 AM, 2 PM, 5 PM, 8 PM America/New_York). Writes
data/editions/<id>.json and updates data/editions/index.json.

Env:
  CLAUDE_CODE_OAUTH_TOKEN  ranking on a Claude Pro/Max plan, via the Claude
                     Code CLI (`claude setup-token` makes the token)
  ANTHROPIC_API_KEY  ranking billed to API credits, used when there is no
                     plan token. With neither, or on any ranking error, the
                     edition falls back to the newest 6 per outlet
  SITE_PASSWORD      password for the page; editions are saved encrypted
                     with it (AES-GCM, key from PBKDF2-SHA256)
  FORCE=1            rebuild the current slot even if it already exists
"""
from __future__ import annotations

import html
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import base64

import feedparser
import requests

ET = ZoneInfo("America/New_York")
SLOTS = [8, 11, 14, 17, 20]
EARLY = timedelta(minutes=15)  # a run this close before a slot builds that slot
# An edition built early is saved and deployed right away, but its "publish_at"
# is the slot time itself: the page keeps it hidden until then.
STALE = timedelta(hours=2, minutes=30)  # scheduled runs later than this skip
MODEL = "claude-opus-5-5"
ROOT = Path(__file__).resolve().parent.parent
ED_DIR = ROOT / "data" / "editions"
INDEX = ED_DIR / "index.json"
MAX_INDEX = 300  # about two months of editions
UA = "Mozilla/5.0 (compatible; MinimalNews/1.0; +https://github.com)"

OUTLETS = {
    "ap": "AP News",
    "cnbc": "CNBC",
    "verge": "The Verge",
    "techcrunch": "TechCrunch",
    "hn": "Hacker News",
    "topgear": "Top Gear",
}

# Outlets whose feed order is their own ranking (Hacker News front page):
# candidates keep that order instead of being sorted newest first.
KEEP_ORDER = {"hn"}

# Outlets picked by comment count instead of by Claude: the 6 front-page
# stories with the most comments (front-page order when counts are missing).
BY_COMMENTS = {"hn"}

# Outlets read through news aggregators (Google News, Bing): only items from
# the outlet's own domain are kept, and the " - Outlet" title suffix is cut.
SITE_ONLY = {
    "ap": (r"(^|[./])apnews\.com$", r"AP News|The Associated Press|AP"),
    "topgear": (r"(^|[./])topgear\.com$", r"Top Gear|BBC Top Gear|TopGear"),
}

# Each outlet: list of (pool, [candidate urls tried in order]).
# pool "main" feeds hard-news slots; pool "lighter" only feeds the lighter slot.
FEEDS = {
    "techcrunch": [("main", ["https://techcrunch.com/feed/"])],
    "verge": [("main", ["https://www.theverge.com/rss/index.xml"])],
    "cnbc": [
        ("main", [
            "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=100003114",
            "https://www.cnbc.com/id/100003114/device/rss/rss.html",
        ]),
        # CNBC Make It: its feed id is found from the section page at run time
        # (see discover_make_it); Small Business is the backup.
        ("lighter", [
            "discover:make-it",
            "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=44877279",
        ]),
    ],
    "ap": [
        ("main", [
            "https://news.google.com/rss/search?q=site:apnews.com+when:1d&hl=en-US&gl=US&ceid=US:en",
            "https://news.google.com/rss/search?q=site:apnews.com&hl=en-US&gl=US&ceid=US:en",
            "https://www.bing.com/news/search?q=site%3aapnews.com&format=rss",
            "scrape:ap",
            "https://rsshub.app/apnews/topics/apf-topnews",
        ]),
    ],
    # Front page (the 30 stories on news.ycombinator.com/news), in rank order.
    # The Firebase API first, since it carries comment counts; then hnrss.org's
    # mirror (counts in its description); then the official RSS (no counts).
    "hn": [
        ("main", [
            "api:hn",
            "https://hnrss.org/frontpage?count=30",
            "https://news.ycombinator.com/rss",
        ]),
    ],
    # Top Gear (topgear.com) has no RSS feed of its own: its car news page
    # first (the story list the page is built from), then Bing News, then
    # Google News, whose items for the site are often untitled.
    "topgear": [
        ("main", [
            "scrape:topgear",
            "https://www.bing.com/news/search?q=site%3atopgear.com&format=rss",
            "https://news.google.com/rss/search?q=site:topgear.com+when:3d&hl=en-GB&gl=GB&ceid=GB:en",
        ]),
    ],
}
MAIN_WINDOW = 25
HN_FRONT_PAGE = 30  # stories on news.ycombinator.com/news
LIGHTER_WINDOW = 12
LIGHTER_MAX_AGE = timedelta(days=4)  # lighter-slot candidates older than this are dropped
SOURCES_USED: dict[str, str] = {}


def log(*a):
    print(*a, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- slots

def slot_for(now_et: datetime) -> datetime:
    """Latest slot whose time minus EARLY has passed."""
    t = now_et + EARLY
    for day in (0, 1):
        d = (t - timedelta(days=day)).date()
        for h in reversed(SLOTS):
            s = datetime(d.year, d.month, d.day, h, tzinfo=ET)
            if s <= t:
                return s
    raise RuntimeError("no slot")


def slot_id(s: datetime) -> str:
    return s.strftime("%Y-%m-%d-%H00")


def slot_label(s: datetime) -> str:
    h = s.hour % 12 or 12
    return f"{h} {'AM' if s.hour < 12 else 'PM'}"


# ---------------------------------------------------------------- feeds

def clean(text: str, n: int = 220) -> str:
    text = html.unescape(re.sub(r"<[^>]+>", " ", text or ""))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:n]


BROWSER_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")


def get(url: str) -> requests.Response:
    """GET with one retry; some sites refuse the first request from a cloud runner."""
    last = None
    for attempt, ua in enumerate((UA, BROWSER_UA)):
        try:
            r = requests.get(url, headers={"User-Agent": ua, "Accept-Language": "en-US,en;q=0.9"}, timeout=20)
            r.raise_for_status()
            return r
        except Exception as e:  # noqa: BLE001
            last = e
            log(f"  attempt {attempt + 1} failed for {url}: {e}")
            time.sleep(4)
    raise last


def scrape_ap() -> feedparser.FeedParserDict | None:
    """Headlines straight from AP's top-news hub page, when no feed works."""
    try:
        page = get("https://apnews.com/hub/ap-top-news").text
    except Exception as e:  # noqa: BLE001
        log(f"  AP hub page failed: {e}")
        return None
    entries, seen = [], set()
    for m in re.finditer(r'<a[^>]+href="(https://apnews\.com/article/[^"#?]+)"[^>]*>(.*?)</a>', page, re.S):
        link, title = m.group(1), clean(m.group(2), 300)
        if link in seen or len(title) < 25:
            continue
        seen.add(link)
        entries.append(feedparser.FeedParserDict(title=title, link=link, summary=""))
    if not entries:
        log("  AP hub page had no headlines")
        return None
    log(f"  ok {len(entries)} headlines scraped from the AP hub page")
    return feedparser.FeedParserDict(entries=entries, feed={"title": "AP hub page"})


def fetch_hn_api() -> feedparser.FeedParserDict | None:
    """Hacker News front page from its Firebase API, in rank order, with comment counts."""
    from concurrent.futures import ThreadPoolExecutor
    try:
        ids = get("https://hacker-news.firebaseio.com/v0/topstories.json").json()[:HN_FRONT_PAGE]
    except Exception as e:  # noqa: BLE001
        log(f"  HN API failed: {e}")
        return None

    def item(i):
        try:
            return requests.get(f"https://hacker-news.firebaseio.com/v0/item/{i}.json",
                                headers={"User-Agent": UA}, timeout=10).json() or {}
        except Exception:  # noqa: BLE001
            return {}

    with ThreadPoolExecutor(8) as pool:
        stories = list(pool.map(item, ids))
    entries = []
    for i, it in zip(ids, stories):
        if it.get("type") != "story" or it.get("dead") or it.get("deleted") or not it.get("title"):
            continue
        t = time.gmtime(it["time"]) if it.get("time") else None
        entries.append(feedparser.FeedParserDict(
            title=it["title"], link=f"https://news.ycombinator.com/item?id={i}",
            summary="", published_parsed=t, comment_count=it.get("descendants"),
            story_url=it.get("url") or "", story_text=it.get("text") or ""))
    if not entries:
        log("  HN API had no stories")
        return None
    log(f"  ok {len(entries)} stories from the HN API")
    return feedparser.FeedParserDict(entries=entries, feed={"title": "HN API"})


def scrape_topgear() -> feedparser.FeedParserDict | None:
    """Stories from Top Gear's car news page, which has no RSS feed.

    The page carries its story list as JSON (Next.js __NEXT_DATA__), with
    titles, dates and standfirsts; plain links on the page are the backup."""
    try:
        page = get("https://www.topgear.com/car-news").text
    except Exception as e:  # noqa: BLE001
        log(f"  Top Gear page failed: {e}")
        return None
    entries, seen = [], set()
    try:
        nd = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page, re.S)
        results = json.loads(nd.group(1))["props"]["pageProps"]["newsResults"]["results"]
    except Exception as e:  # noqa: BLE001
        results = []
        log(f"  Top Gear story list not found ({type(e).__name__}); reading links instead")
    for r in results:
        try:
            if r.get("sponsored") or not r.get("title") or not r.get("path"):
                continue
            ts = r.get("created") or r.get("changed")
            entries.append(feedparser.FeedParserDict(
                title=r["title"].strip(), link="https://www.topgear.com" + r["path"],
                summary=r.get("description") or "",
                published_parsed=datetime.fromisoformat(ts).astimezone(timezone.utc).timetuple() if ts else None))
        except Exception as e:  # noqa: BLE001
            log(f"  skipped a Top Gear story ({type(e).__name__})")
    if entries:
        log(f"  ok {len(entries)} stories from the Top Gear car news page")
        return feedparser.FeedParserDict(entries=entries, feed={"title": "Top Gear car news page"})
    for m in re.finditer(r'<a[^>]+href="((?:https://www\.topgear\.com)?/car-news/[^/"#?]+(?:/[^/"#?]+)?)"[^>]*>(.*?)</a>', page, re.S):
        link = m.group(1)
        if link.startswith("/"):
            link = "https://www.topgear.com" + link
        title = clean(m.group(2), 300)
        if link in seen or len(title) < 25:
            continue
        seen.add(link)
        entries.append(feedparser.FeedParserDict(title=title, link=link, summary=""))
    if not entries:
        log("  Top Gear page had no headlines")
        return None
    log(f"  ok {len(entries)} headlines scraped from the Top Gear car news page")
    return feedparser.FeedParserDict(entries=entries, feed={"title": "Top Gear car news page"})


SPEC_PAGE = re.compile(r"topgear\.com/car-reviews/(\d+/|.*/specs?/?$)")  # Top Gear spec sheets, not stories

# ---------------------------------------------------------------- article text

ART_DIR = ROOT / "data" / "articles"
MIN_TEXT = 400  # shorter extractions are teasers or paywall stubs
MAX_TEXT = 40_000


def paragraphs_from_html(fragment: str) -> list[str]:
    """HN self-post text (HTML with <p> breaks) as paragraphs."""
    parts = re.split(r"<p>|</p>|<br\s*/?>", fragment or "")
    return [p for p in (clean(x, 5000) for x in parts) if p]


def fetch_text(url: str) -> tuple[list[str], str]:
    """Main text of an article page as paragraphs, and its byline from the
    page's metadata. Paragraphs are [] when the text can't be read; the
    byline is kept whenever the page itself loaded."""
    import trafilatura
    page = None
    for ua in (BROWSER_UA, UA):
        try:
            r = requests.get(url, headers={"User-Agent": ua, "Accept-Language": "en-US,en;q=0.9",
                                           "Accept": "text/html,application/xhtml+xml"}, timeout=15)
            if r.ok and "html" in r.headers.get("content-type", "html"):
                page = r.text
                break
            log(f"  article {r.status_code}: {url}")
        except Exception as e:  # noqa: BLE001
            log(f"  article failed {url}: {type(e).__name__}")
    if not page:
        return [], ""
    try:
        author = trafilatura.extract_metadata(page, default_url=url).author or ""
    except Exception:  # noqa: BLE001
        author = ""
    text = trafilatura.extract(page, url=url, include_comments=False, include_tables=False,
                               favor_precision=True, deduplicate=True) or ""
    if len(text) < MIN_TEXT:
        log(f"  article too short ({len(text)} chars): {url}")
        return [], author
    paras, size = [], 0
    for line in text.split("\n"):
        line = line.strip()
        if not line:
            continue
        paras.append(line)
        size += len(line)
        if size > MAX_TEXT:
            break
    return paras, author


# Bylines that name the outlet or a wire desk rather than a person
NOT_AUTHORS = re.compile(r"^(staff|admin|editor(ial)?s?|news ?desk|wire|the associated press|associated press|ap|"
                         r"cnbc( staff)?|the verge|techcrunch|top ?gear|bbc|reuters|unknown|none|anonymous)$", re.I)

ROLE = re.compile(r"\b(editor|reporter|correspondent|writer|contributor|columnist|staff|updated|photographer)s?\b", re.I)
SUFFIX = re.compile(r"^(jr|sr|ii|iii|iv|md|m\.d|phd|ph\.d)\.?$", re.I)


def clean_author(raw: str, outlet: str = "") -> str:
    """A byline as names: "By Jane Doe, John Roe" -> "Jane Doe and John Roe".
    Drops e-mail addresses, the outlet's own name and wire-desk credits;
    "" when nothing that looks like a person is left."""
    raw = html.unescape(re.sub(r"<[^>]+>", " ", raw or ""))
    raw = re.sub(r"\S+@\S+\s*\(([^)]*)\)", r"\1", raw)  # "mail@x.com (Jane Doe)"
    raw = re.sub(r"\S+@\S+", " ", raw)
    raw = re.sub(r"^\s*by\s+", "", raw.strip(), flags=re.I)
    names = []
    for part in re.split(r"\s*(?:;|,|\||\band\b|&)\s*", raw):
        part = re.sub(r"\s+", " ", part).strip(" -–—")
        if SUFFIX.match(part):
            if names:
                names[-1] += ", " + part  # "Alex Smith, Jr." is one person
            continue
        part = part.rstrip(".") if not re.search(r"\b[A-Z]\.$", part) else part
        if (not part or len(part) > 60 or NOT_AUTHORS.match(part) or ROLE.search(part)
                or part.lower() == OUTLETS.get(outlet, "").lower()):
            continue
        if part.lower() not in (n.lower() for n in names):
            names.append(part)
    if not names:
        return ""
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def article_for(outlet: str, c: dict) -> dict:
    """Text for the reader page: the article's own text, else the feed summary,
    with the author's name when the feed or the page gives one."""
    if outlet == "hn":
        url = c.get("story_url") or ""
        paras = paragraphs_from_html(c.get("story_text", "")) if c.get("story_text") else []
        author = ""
        if url and not paras:
            paras, author = fetch_text(url)
        kind = "full" if paras else "none"
        return {"kind": kind, "paras": paras, "story_url": url, "comments": c.get("comments"),
                "author": clean_author(author)}
    paras, page_author = fetch_text(c["link"])
    author = clean_author(c.get("author", ""), outlet) or clean_author(page_author, outlet)
    if paras:
        return {"kind": "full", "paras": paras, "author": author}
    summ = c.get("full_summary") or c.get("summary") or ""
    norm = lambda t: re.sub(r"[^a-z0-9]+", " ", t.lower()).strip()
    if norm(summ).startswith(norm(c["title"])):
        summ = ""  # aggregator items (Google News) repeat the headline as the summary
    return {"kind": "summary" if summ else "none", "paras": [summ] if summ else [], "author": author}


def gather_articles(chosen_by: dict[str, list[dict]]) -> dict[str, list[dict]]:
    from concurrent.futures import ThreadPoolExecutor
    jobs = [(k, i, c) for k, cs in chosen_by.items() for i, c in enumerate(cs)]
    out = {k: [None] * len(cs) for k, cs in chosen_by.items()}

    def run(job):
        k, i, c = job
        try:
            return k, i, article_for(k, c)
        except Exception as e:  # noqa: BLE001
            log(f"  article error {c.get('link')}: {type(e).__name__}")
            return k, i, {"kind": "none", "paras": [], "author": ""}

    with ThreadPoolExecutor(8) as pool:
        for k, i, a in pool.map(run, jobs):
            out[k][i] = a
    for k, arts in out.items():
        n = len(arts)
        full = sum(a["kind"] == "full" for a in arts)
        summ = sum(a["kind"] == "summary" for a in arts)
        log(f"  article text {k}: {full}/{n} full, {summ} summary only, {n - full - summ} none")
    return out


SPECIAL = {"scrape:ap": scrape_ap, "scrape:topgear": scrape_topgear, "api:hn": fetch_hn_api}


def fetch(url: str) -> feedparser.FeedParserDict | None:
    try:
        r = get(url)
        f = feedparser.parse(r.content)
        if not f.entries:
            log(f"  empty feed: {url}")
            return None
        log(f"  ok {len(f.entries)} items, title={f.feed.get('title')!r}: {url}")
        return f
    except Exception as e:  # noqa: BLE001
        log(f"  failed {url}: {e}")
        return None


def discover_make_it() -> str | None:
    """Find the CNBC Make It RSS feed from its section page."""
    try:
        r = requests.get("https://www.cnbc.com/make-it/", headers={"User-Agent": UA}, timeout=20)
        r.raise_for_status()
        page = r.text
    except Exception as e:  # noqa: BLE001
        log(f"  make-it page failed: {e}")
        return None
    m = re.search(r'<link[^>]+type="application/rss\+xml"[^>]+href="([^"]+)"', page)
    if m and "44877279" not in m.group(1):
        return html.unescape(m.group(1))
    # section metadata carries the numeric node id
    for pat in (r'"pageName":"Make It"[^{}]*?"id":"?(\d{6,})', r'"id":"?(\d{6,})"?[^{}]*?"(?:title|pageName|name)":"Make It"',
                r'"sectionId":"?(\d{6,})', r'data-node-id="(\d{6,})"'):
        m = re.search(pat, page)
        if m:
            return f"https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id={m.group(1)}"
    log("  could not find the Make It feed id on its page")
    return None


def entry_time(e) -> str | None:
    for k in ("published_parsed", "updated_parsed"):
        v = e.get(k)
        if v:
            return datetime(*v[:6], tzinfo=timezone.utc).isoformat()
    return None


def on_site(url: str, outlet: str) -> bool:
    from urllib.parse import urlparse
    return bool(re.search(SITE_ONLY[outlet][0], urlparse(url).hostname or ""))


def site_title(e, outlet: str) -> str | None:
    """Google News items: keep only the outlet's own, strip the ' - Outlet' suffix."""
    src = e.get("source") or {}
    href = (src.get("href") or "") if isinstance(src, dict) else ""
    title = e.get("title", "")
    if "news.google.com" in e.get("link", ""):
        if href and not on_site(href, outlet):
            return None
        title = re.sub(rf"\s*-\s+({SITE_ONLY[outlet][1]})$", "", title)
    return title


def gather(outlet: str) -> tuple[list[dict], list[str]]:
    items, errors = [], []
    for pool, urls in FEEDS[outlet]:
        feed = None
        for u in urls:
            if u == "discover:make-it":
                u = discover_make_it()
                if not u:
                    continue
            feed = SPECIAL[u]() if u in SPECIAL else fetch(u)
            if feed:
                SOURCES_USED[f"{outlet}/{pool}"] = u
                break
        if not feed:
            errors.append(f"{outlet}/{pool}: all sources failed")
            continue
        window = (HN_FRONT_PAGE if outlet in BY_COMMENTS
                  else MAIN_WINDOW if pool == "main" else LIGHTER_WINDOW)
        entries = (list(feed.entries) if outlet in KEEP_ORDER
                   else sorted(feed.entries, key=lambda e: entry_time(e) or "", reverse=True))
        for e in entries:
            if len([i for i in items if i["pool"] == pool]) >= window:
                break
            title = site_title(e, outlet) if outlet in SITE_ONLY else e.get("title", "")
            title = html.unescape((title or "").strip())
            link = e.get("link", "").strip()
            story_url = e.get("story_url", "")
            if outlet == "hn" and e.get("comments"):
                story_url = link  # hnrss/official RSS: the link is the story
                link = e["comments"].strip()  # the HN discussion, not the article
            if "bing.com/news/apiclick" in link:  # Bing wraps the article URL
                from urllib.parse import parse_qs, urlparse
                link = parse_qs(urlparse(link).query).get("url", [link])[0]
            if outlet in SITE_ONLY and not on_site(link, outlet) and "news.google.com" not in link:
                continue
            if not title or not link:
                continue
            if SPEC_PAGE.search(link):
                continue  # Top Gear spec-sheet pages, not stories
            if re.search(r"\bsponsored\b", title, re.I):
                continue
            ts = entry_time(e)
            if pool == "lighter" and ts and datetime.fromisoformat(ts) < datetime.now(timezone.utc) - LIGHTER_MAX_AGE:
                continue
            if any(i["link"] == link or i["title"] == title for i in items):
                continue  # same story in both CNBC pools
            items.append({
                "id": f"{outlet}-{len(items)}",
                "pool": pool,
                "title": title,
                "link": link,
                "published": entry_time(e),
                "summary": clean(e.get("summary", "")),
                "full_summary": clean(e.get("summary", ""), 1200),
                "story_url": story_url,
                "story_text": e.get("story_text", ""),
                "comments": comment_count(e),
                "author": e.get("author", "") if outlet != "hn" else "",
            })
    if outlet in BY_COMMENTS:  # most comments first; ties keep front-page order
        items.sort(key=lambda i: -(i["comments"] or 0))
    return items, errors


def comment_count(e) -> int | None:
    """Comments on an HN story: from the API, or hnrss.org's '# Comments: N'."""
    n = e.get("comment_count")
    if n is None:
        m = re.search(r"Comments:\s*(\d+)", e.get("summary", "") or "")
        n = m.group(1) if m else None
    return int(n) if n is not None else None


def resolve_google_links(items: list[dict]) -> None:
    gn = [i for i in items if "news.google.com" in i["link"]]
    if not gn:
        return
    try:
        from googlenewsdecoder import gnewsdecoder
        res = gnewsdecoder([i["link"] for i in gn], interval=1)
        for i, r in zip(gn, res):
            if r.get("success") and r.get("decoded_url"):
                i["link"] = r["decoded_url"]
            else:
                log(f"  could not resolve {i['link']}: {r.get('message')}")
    except Exception as e:  # noqa: BLE001
        log(f"  google link resolve failed: {e}  (links still redirect)")


# ---------------------------------------------------------------- ranking

RUBRIC = """You pick headlines for Minimal News, a calm news page that shows 6 headlines from each of its outlets. You rank five of them: AP News, CNBC, The Verge, TechCrunch, Top Gear (Hacker News is picked by comment count, not by you). Rank using rubric v2.3.

Score each candidate 1-5 on:
- Significance (x3): how much the story matters to a general reader: consequences, scale, how many people it touches.
- Recency (x2): Newness and Timeliness folded into one: the average of the two, rounded up. Newness: 5 = since the previous edition, 4 = earlier today, 3 = yesterday, 2 = two days ago, 1 = older or already shown in the previous edition. Timeliness: 5 for a story still developing, down to 1 for evergreen.
- Substance (x2): reported news high, analysis = 4. Opinion, listicles, deals, gift guides, product roundups and live blogs score low. Sponsored posts are excluded outright. For Top Gear, first drives and car reviews count as substance.
- Fit with publication (x2): how much the story reflects what the outlet is known for (startups and VC for TechCrunch, markets and business for CNBC, consumer tech and culture for The Verge, hard national and world news for AP, and cars, motoring news, new models and car culture for Top Gear).
Total = 3*S + 2*R + 2*Sub + 2*F (max 45).

After scoring:
- Same-event rule: if two stories in one outlet cover the same event, keep only the higher-scoring one.
- Diversity: at most 2 stories on one topic per outlet, and the same event should not lead every column.
- Each outlet gets 5 hard-news picks plus 1 lighter pick. The lighter pick is the best-scoring clearly upbeat or quirky story: no accidents, crime, deaths or bad news, and no deals or gift guides. For CNBC, the lighter pick must come from candidates marked pool=lighter (CNBC Make It); hard picks for CNBC must come from pool=main. If an outlet has no qualifying lighter story, set lighter=false and use the next hard story instead.
- Pick only from the candidate ids given. Never invent or edit headlines.
- Give each pick a one-line reason (under 20 words) explaining why it made the cut.
Return exactly 6 picks per outlet (fewer only if an outlet has fewer than 6 candidates), hard picks ordered by total descending, the lighter pick last."""


def ranking_model():
    from pydantic import BaseModel

    class Pick(BaseModel):
        id: str
        lighter: bool
        significance: int
        recency: int
        substance: int
        fit: int
        reason: str

    class OutletPicks(BaseModel):
        outlet: str
        picks: list[Pick]

    class Ranking(BaseModel):
        outlets: list[OutletPicks]

    return Ranking


def rank_prompt(pools, prev_titles, now_et) -> str:
    lines = [f"Now: {now_et.strftime('%A %B %d %Y, %I:%M %p')} ET.", ""]
    for key, items in pools.items():
        lines.append(f"## outlet={key} ({OUTLETS[key]})")
        if prev_titles.get(key):
            lines.append("Shown in the previous edition: " + " | ".join(prev_titles[key]))
        for i in items:
            lines.append(json.dumps({k: i[k] for k in ("id", "pool", "title", "published", "summary")}, ensure_ascii=False))
        lines.append("")
    return "\n".join(lines)


def rank_cli(prompt: str):
    """Rank through the Claude Code CLI, which runs on a Pro/Max plan token."""
    import subprocess
    Ranking = ranking_model()
    cmd = ["claude", "-p", "--model", MODEL, "--output-format", "json",
           "--json-schema", json.dumps(Ranking.model_json_schema()),
           "--system-prompt", RUBRIC, "--tools", ""]
    r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=600)
    try:
        out = json.loads(r.stdout)
    except json.JSONDecodeError:
        raise RuntimeError(f"claude CLI gave no JSON (rc={r.returncode}): {r.stderr[-300:]}")
    if out.get("is_error"):
        raise RuntimeError(f"claude CLI error: {str(out.get('result'))[:300]}")
    data = out.get("structured_output")
    if data is None:
        text = out.get("result") or ""
        m = re.search(r"\{.*\}", text, re.S)
        data = json.loads(m.group(0)) if m else None
    log(f"  claude CLI cost: {out.get('total_cost_usd')}")
    return Ranking.model_validate(data)


def rank_api(prompt: str):
    import anthropic
    Ranking = ranking_model()
    client = anthropic.Anthropic()
    resp = client.messages.parse(
        model=MODEL,
        max_tokens=16000,
        output_config={"effort": "medium"},
        system=RUBRIC,
        messages=[{"role": "user", "content": prompt}],
        output_format=Ranking,
    )
    if resp.stop_reason == "refusal":
        raise RuntimeError("ranking refused")
    log(f"  usage: in={resp.usage.input_tokens} out={resp.usage.output_tokens}")
    return resp.parsed_output


def total(p) -> int:
    return 3 * p["significance"] + 2 * p["recency"] + 2 * p["substance"] + 2 * p["fit"]


def finalize(key: str, items: list[dict], picks: list[dict] | None) -> list[dict]:
    """Validate the model's picks; fill gaps with the newest unused main items."""
    by_id = {i["id"]: i for i in items}
    out, used = [], set()
    if picks:
        hard = [p for p in picks if not p["lighter"]]
        light = [p for p in picks if p["lighter"]][:1]
        for p in hard + light:
            it = by_id.get(p["id"])
            if not it or it["id"] in used:
                continue
            if key == "cnbc" and not p["lighter"] and it["pool"] != "main":
                continue
            used.add(it["id"])
            scores = {k: max(1, min(5, int(p[k]))) for k in ("significance", "recency", "substance", "fit")}
            out.append({**it, "lighter": bool(p["lighter"]), "scores": scores,
                        "total": total(scores), "reason": p["reason"].strip()})
    hard_out = [o for o in out if not o["lighter"]][:5]
    light_out = [o for o in out if o["lighter"]][:1]
    out = hard_out + light_out
    newest = [i for i in items if i["pool"] == "main" and i["id"] not in used]
    if key not in KEEP_ORDER:  # front-page order already is the ranking
        newest.sort(key=lambda i: i["published"] or "", reverse=True)
    kind = "top" if key in KEEP_ORDER else "newest"
    while len(out) < 6 and newest:
        it = newest.pop(0)
        filler = {**it, "lighter": False, "scores": None, "total": None,
                  "reason": (f"Fallback: {kind} story" if picks is None else f"Filled: next {kind} story")}
        # keep the lighter pick last
        if out and out[-1]["lighter"]:
            out.insert(len(out) - 1, filler)
        else:
            out.append(filler)
    return out[:6]


# ---------------------------------------------------------------- encryption

SITE = ROOT / "data" / "site.json"
KDF_ITER = 250_000


def b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


class Vault:
    """Encrypts edition files so only someone with the password can read them."""

    def __init__(self, password: str):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

        site = load_json(SITE, None)
        if not site:
            site = {"v": 1, "kdf": "PBKDF2-SHA256", "iter": KDF_ITER, "salt": b64(os.urandom(16))}
        salt = base64.b64decode(site["salt"])
        kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=site["iter"])
        self.aes = AESGCM(kdf.derive(password.encode()))
        if "check" in site:
            self.decrypt(site["check"])  # raises if the password changed
        else:
            site["check"] = self.encrypt({"ok": True})
            SITE.parent.mkdir(parents=True, exist_ok=True)
            SITE.write_text(json.dumps(site, indent=1))

    def encrypt(self, obj) -> dict:
        iv = os.urandom(12)
        ct = self.aes.encrypt(iv, json.dumps(obj, ensure_ascii=False).encode(), None)
        return {"v": 1, "iv": b64(iv), "ct": b64(ct)}

    def decrypt(self, box: dict):
        if "ct" not in box:
            return box  # plaintext (older file)
        pt = self.aes.decrypt(base64.b64decode(box["iv"]), base64.b64decode(box["ct"]), None)
        return json.loads(pt)


# ---------------------------------------------------------------- main

def load_json(p: Path, default):
    try:
        return json.loads(p.read_text())
    except Exception:  # noqa: BLE001
        return default


def due() -> tuple[bool, str]:
    """Whether an edition should be built now, and why."""
    now_et = datetime.now(ET)
    slot = slot_for(now_et)
    sid = slot_id(slot)
    if os.environ.get("FORCE") == "1":
        return True, f"forced rebuild of {sid}"
    if (ED_DIR / f"{sid}.json").exists():
        return False, f"edition {sid} already exists"
    if now_et - slot > STALE:
        return False, f"last slot {sid} is too far past"
    return True, f"edition {sid} is due"


def main() -> int:
    ok, why = due()
    if len(sys.argv) > 1 and sys.argv[1] == "--due":
        print("true" if ok else "false")
        log(why)
        return 0
    if not ok:
        log(f"{why}; nothing to do")
        return 0
    now_et = datetime.now(ET)
    slot = slot_for(now_et)
    sid = slot_id(slot)
    path = ED_DIR / f"{sid}.json"
    log(f"building edition {sid} ({slot_label(slot)} ET)")

    ED_DIR.mkdir(parents=True, exist_ok=True)
    password = os.environ.get("SITE_PASSWORD", "")
    if not password:
        log("SITE_PASSWORD is not set; refusing to save headlines unencrypted")
        return 1
    vault = Vault(password)
    index = load_json(INDEX, {"editions": []})
    prev = None
    for e in index["editions"]:
        if e["id"] != sid:
            box = load_json(ED_DIR / f"{e['id']}.json", None)
            try:
                prev = vault.decrypt(box) if box else None
            except Exception as ex:  # noqa: BLE001
                log(f"could not read previous edition: {ex}")
            break

    pools, errors = {}, []
    for key in OUTLETS:
        log(f"fetching {key}")
        items, errs = gather(key)
        pools[key] = items
        errors += errs

    if not any(pools.values()):
        log("every feed failed; not saving an empty edition")
        return 1

    prev_titles = {k: [i["title"] for i in prev["outlets"][k]["items"]]
                   for k in OUTLETS if prev and k in prev.get("outlets", {})}

    ranked_by, picks_by = MODEL, {}
    live = {k: v for k, v in pools.items() if v and k not in BY_COMMENTS}
    use_plan = bool(os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"))
    if live and (use_plan or os.environ.get("ANTHROPIC_API_KEY")):
        try:
            prompt = rank_prompt(live, prev_titles, now_et)
            r = rank_cli(prompt) if use_plan else rank_api(prompt)
            for o in r.outlets:
                k = o.outlet.strip().lower()
                k = next((kk for kk, nn in OUTLETS.items() if k in (kk, nn.lower())), k)
                picks_by[k] = [p.model_dump() for p in o.picks]
        except Exception as e:  # noqa: BLE001
            log(f"ranking failed: {e}")
            errors.append(f"ranking failed: {type(e).__name__}")
            ranked_by = "fallback-newest"
    else:
        ranked_by = "fallback-newest"
        if live:
            errors.append("no CLAUDE_CODE_OAUTH_TOKEN or ANTHROPIC_API_KEY: newest 6 shown")

    outlets, chosen_by = {}, {}
    for key, name in OUTLETS.items():
        items = pools[key]
        if not items:
            carried = prev["outlets"][key]["items"] if prev and key in prev.get("outlets", {}) else []
            outlets[key] = {"name": name, "items": carried, "carried_over": bool(carried)}
            continue
        if key in BY_COMMENTS:
            chosen = [{**i, "lighter": False, "scores": None, "total": None,
                       "reason": f"{i['comments']} comments" if i["comments"] is not None
                       else "Front-page order (no comment counts)"} for i in items[:6]]
        else:
            picks = picks_by.get(key) if ranked_by == MODEL else None
            chosen = finalize(key, items, picks)
        if key in SITE_ONLY:
            resolve_google_links(chosen)
            # Google links are only known once resolved: drop spec sheets then
            chosen = [c for c in chosen if not SPEC_PAGE.search(c["link"])]
        chosen_by[key] = chosen
        outlets[key] = {"name": name, "items": [
            {k: c[k] for k in ("title", "link", "published", "lighter", "scores", "total", "reason")}
            # HN headlines open the linked story itself, so the page needs its URL
            | ({"story_url": c["story_url"]} if key == "hn" and c.get("story_url") else {})
            for c in chosen]}

    edition = {
        "id": sid,
        "slot": slot.isoformat(),
        "label": slot_label(slot),
        "publish_at": slot.isoformat(),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "ranked_by": ranked_by,
        "outlets": outlets,
        "errors": errors,
        "candidates": {k: len(v) for k, v in pools.items()},
        "sources": SOURCES_USED,
    }
    log("fetching article text")
    try:
        arts = gather_articles(chosen_by)
        ART_DIR.mkdir(parents=True, exist_ok=True)
        (ART_DIR / f"{sid}.json").write_text(json.dumps(vault.encrypt({"id": sid, "outlets": arts})))
        edition["articles"] = True
    except Exception as e:  # noqa: BLE001
        log(f"article text failed: {e}")
        errors.append(f"article text failed: {type(e).__name__}")
    path.write_text(json.dumps(vault.encrypt(edition)))
    entries = [e for e in index["editions"] if e["id"] != sid]
    entries.insert(0, {"id": sid, "slot": slot.isoformat(), "label": slot_label(slot),
                       "publish_at": slot.isoformat()})
    entries.sort(key=lambda e: e["slot"], reverse=True)
    INDEX.write_text(json.dumps({"editions": entries[:MAX_INDEX]}, indent=1))
    log(f"saved {path.name}; errors: {errors or 'none'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
