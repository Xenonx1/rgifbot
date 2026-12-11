import asyncio
import hashlib
import logging
import os
import re
import signal
import time
from collections import Counter, deque
from functools import wraps

import aiohttp
from aiohttp import web
from telegram import (
    BotCommand,
    BotCommandScopeChat,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultGif,
    InlineQueryResultMpeg4Gif,
    InputFile,
    Update,
)
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    InlineQueryHandler,
)

import convert
from generic import (
    build_url,
    detail_links,
    extract_media,
    find_next_link,
    host_of,
    is_safe_url,
    make_template,
    media_id,
    page_title,
    title_from_url,
)
from gifreels import SITE, media_url, parse_listing
from settings import DNS_PRESETS, Settings, parse_dns

# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
BOT_TOKEN = os.environ["BOT_TOKEN"]
PORT = int(os.getenv("PORT", "10000"))
RENDER_URL = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")

# Telegram user IDs allowed to manage sources / DNS (comma separated). Send /myid to the bot to see yours.
ADMIN_IDS = {
    int(x) for x in re.split(r"[,\s]+", os.getenv("ADMIN_IDS", "")) if x.strip().lstrip("-").isdigit()
}
SETTINGS_FILE = os.getenv(
    "SETTINGS_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot_settings.json")
)

# Built-in "gifreels" source: where to look for results. {slug} = "big-tits", {q} = url-encoded query.
GIFREELS_TEMPLATES = [
    t for t in (
        os.getenv("GIFREELS_SEARCH_URL"),
        f"{SITE}/tag/{{slug}}",
        f"{SITE}/search?q={{q}}",
    ) if t
]
EXPAND_BATCH = 6                # gifreels: GIF pages opened per growth step ("Related" lists)
DETAIL_BATCH = 10               # generic sources: detail pages opened per step
MIN_DIRECT = 4                  # generic sources: open detail pages if the listing has fewer direct files
MAX_PAGES = int(os.getenv("MAX_PAGES", "200"))          # generic sources: stop after this many listing pages
FEED_ITEMS_MAX = int(os.getenv("FEED_ITEMS_MAX", "2000"))  # one search never grows beyond this many results
PREFETCH = os.getenv("PREFETCH", "1") != "0"           # load the next batch in the background (smoother scrolling)
PREFETCH_BUDGET = 10.0
CONVERT_PREFETCH = 8             # webp/webm results converted ahead of time per batch
CONVERT_PAGE_CAP = 40            # webp/webm candidates checked per listing page (most .webp are still images)
INLINE_CHUNK = 30               # results per inline batch (Telegram max 50)
FEED_TTL = 1800
FEED_MAX = 100

SMALL_BYTES = 1024 * 1024        # Telegram's documented inline preview size (1 MB): smaller files are listed first
TELEGRAM_UPLOAD_MAX = 50 * 1024 * 1024   # the most a bot can upload
# Biggest file accepted. Default = the Telegram maximum (50 MB); MAX_GIF_MB can only lower it.
MAX_BYTES = min(int(float(os.getenv("MAX_GIF_MB", "50")) * 1024 * 1024), TELEGRAM_UPLOAD_MAX)
URL_SEND_LIMIT = 20 * 1024 * 1024        # Telegram fetches URLs up to 20 MB itself; bigger files are uploaded
DOWNLOAD_LIMIT = MAX_BYTES

VERIFY_CONCURRENCY = 20
VERIFY_TIMEOUT = 4
PAGE_TIMEOUT = 8
INLINE_BUDGET = 8.0
SEARCH_BUDGET = 15.0
PAGE_SIZE = 10
KEEP_ALIVE = os.getenv("KEEP_ALIVE", "1") != "0"

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
TELEGRAM_UA = "TelegramBot (like TwitterBot)"

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("gifreels-bot")

SETTINGS = Settings(SETTINGS_FILE)
SITE_SEM = asyncio.Semaphore(4)
FEEDS: dict[str, "Feed"] = {}
BACKGROUND: set[asyncio.Task] = set()


# --------------------------------------------------------------------------- #
# HTTP client (rebuilt when the DNS servers change)
# --------------------------------------------------------------------------- #
class Net:
    """Holds the shared aiohttp session. Swapping DNS servers = swapping the session."""

    def __init__(self) -> None:
        self.session: aiohttp.ClientSession | None = None
        self.dns: list[str] = []

    @staticmethod
    def _make(dns: list[str]) -> aiohttp.ClientSession:
        kwargs = {}
        if dns:
            # Needs the aiodns package (requirements.txt); raises RuntimeError without it.
            kwargs["resolver"] = aiohttp.AsyncResolver(nameservers=dns)
        return aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=VERIFY_TIMEOUT),
            connector=aiohttp.TCPConnector(limit=60, ttl_dns_cache=300, **kwargs),
            headers={"User-Agent": TELEGRAM_UA},
        )

    async def start(self, dns: list[str]) -> None:
        try:
            self.session, self.dns = self._make(dns), list(dns)
        except Exception as exc:
            log.warning("Custom DNS %s could not be used (%s); using the system DNS", dns, exc)
            self.session, self.dns = self._make([]), []

    async def use_dns(self, dns: list[str]) -> None:
        """Raises if the new resolver can't be created; nothing changes in that case."""
        new = self._make(dns)
        old, self.session, self.dns = self.session, new, list(dns)
        if old is not None:
            task = asyncio.create_task(_close_later(old))
            BACKGROUND.add(task)
            task.add_done_callback(BACKGROUND.discard)

    async def close(self) -> None:
        if self.session is not None:
            await self.session.close()


async def _close_later(session: aiohttp.ClientSession) -> None:
    await asyncio.sleep(60)  # let requests that are still running on the old session finish
    await session.close()


NET = Net()


# --------------------------------------------------------------------------- #
# Fetching pages
# --------------------------------------------------------------------------- #
def fetch_timeout(deadline: float) -> aiohttp.ClientTimeout:
    left = deadline - asyncio.get_running_loop().time()
    return aiohttp.ClientTimeout(total=max(1.5, min(PAGE_TIMEOUT, left)))


async def fetch_listing(session, url: str, fails: Counter, deadline: float):
    """Returns (html or None, status or error text)."""
    try:
        async with SITE_SEM:
            async with session.get(url, headers=BROWSER_HEADERS, timeout=fetch_timeout(deadline)) as resp:
                if resp.status != 200:
                    fails[f"page_http_{resp.status}"] += 1
                    return None, resp.status
                return await resp.text(errors="ignore"), 200
    except asyncio.TimeoutError:
        fails["page_timeout"] += 1
        return None, "timeout"
    except aiohttp.ClientError as exc:
        fails["page_connection_error"] += 1
        return None, type(exc).__name__


# --------------------------------------------------------------------------- #
# Check that each media file really exists and is small enough for Telegram
# --------------------------------------------------------------------------- #
async def verify_media(session, sem, cand: dict, fails: Counter) -> dict | None:
    """Check the ORIGINAL file (src_url / src_kind). Converted candidates (webp/webm) are served as MP4 later."""
    src_url = cand.get("src_url", cand["media_url"])
    src_kind = cand.get("src_kind", cand["kind"])
    try:
        async with sem:
            async with session.get(
                src_url,
                headers={"User-Agent": TELEGRAM_UA, "Range": "bytes=0-1023", "Accept": "*/*"},
                max_redirects=3,
            ) as resp:
                if resp.status not in (200, 206):
                    fails[f"media_http_{resp.status}"] += 1
                    return None
                try:
                    head = await resp.content.readexactly(32)
                except asyncio.IncompleteReadError as exc:
                    head = exc.partial
                if len(head) < 12:
                    fails["media_empty"] += 1
                    return None
                if src_kind == "gif":
                    if head[:4] != b"GIF8":
                        fails["media_not_gif"] += 1
                        return None
                elif src_kind == "webp":
                    if convert.sniff(head) != "webp":
                        fails["media_not_webp"] += 1
                        return None
                    if not convert.webp_is_animated(head):
                        fails["webp_not_animated"] += 1     # a normal still picture / thumbnail
                        return None
                elif src_kind == "webm":
                    if convert.sniff(head) != "webm":
                        fails["media_not_webm"] += 1
                        return None
                elif head[4:8] != b"ftyp":
                    fails["media_not_mp4"] += 1
                    return None

                size = None
                if resp.status == 206:
                    match = re.search(r"/(\d+)\s*$", resp.headers.get("Content-Range", ""))
                    if match:
                        size = int(match.group(1))
                elif resp.content_length is not None:
                    size = resp.content_length

                limit = convert.MAX_SRC_BYTES if cand.get("convert") else MAX_BYTES
                if size is not None and size > limit:
                    fails["media_too_big"] += 1
                    return None
                if cand.get("convert"):
                    rank = 1                                 # final size unknown until converted
                else:
                    rank = 1 if size is None else (0 if size <= SMALL_BYTES else 2)
                return {**cand, "size": size, "rank": rank}
    except asyncio.TimeoutError:
        fails["media_timeout"] += 1
    except aiohttp.ClientError:
        fails["media_connection_error"] += 1
    except Exception:
        fails["media_other_error"] += 1
    return None


async def verify_many(session, cands, deadline, target, fails) -> list[dict]:
    loop = asyncio.get_running_loop()
    sem = asyncio.Semaphore(VERIFY_CONCURRENCY)
    tasks = [asyncio.create_task(verify_media(session, sem, c, fails)) for c in cands]
    found: list[dict] = []
    pending = set(tasks)
    try:
        while pending and len(found) < target:
            timeout = deadline - loop.time()
            if timeout <= 0:
                break
            done, pending = await asyncio.wait(
                pending, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                if task.result():
                    found.append(task.result())
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    return found


# --------------------------------------------------------------------------- #
# Feeds: everything found so far for one search word, across ALL enabled sources
# --------------------------------------------------------------------------- #
class SrcState:
    """Progress of one source inside one feed."""

    def __init__(self, src: dict) -> None:
        self.name: str = src["name"]
        self.type: str = src["type"]
        self.url: str = src["url"]
        self.started = False
        self.exhausted = False
        self.queue: deque[str] = deque()   # gifreels: GIF pages we can still open for "Related"
        self.opened: set[str] = set()      # generic: detail pages already opened
        self.queued: set[str] = set()      # generic: detail pages ever put in `pending`
        self.pending: deque[dict] = deque()  # generic: thumbnail cards found but not opened yet
        self.visited: set[str] = set()     # generic: listing pages already fetched
        self.next_url: str | None = None   # generic without {page}: the site's own "next" link
        self.page = 0                      # generic: listing pages fetched so far
        self.fail = 0                      # consecutive failed page loads
        self.stale = 0                     # consecutive listing pages that had nothing new


class Feed:
    """Grows on demand = endless scrolling."""

    def __init__(self, sources: list[dict]) -> None:
        self.items: list[dict] = []        # verified GIFs in display order
        self.seen: set[str] = set()        # every media URL discovered
        self.states = [SrcState(s) for s in sources]
        self.exhausted = not self.states
        self.lock = asyncio.Lock()
        self.prefetching = False
        self.created = time.monotonic()


def interleave(lists: list[list[dict]]) -> list[dict]:
    """[[a1,a2],[b1,b2,b3]] -> [a1,b1,a2,b2,b3] so every source shows up near the top."""
    out: list[dict] = []
    for i in range(max((len(x) for x in lists), default=0)):
        out.extend(x[i] for x in lists if i < len(x))
    return out


async def gifreels_first_page(session, query, fails, stats, deadline, src) -> list[dict]:
    """The site's own listing for the query (tag page / search page)."""
    for template in GIFREELS_TEMPLATES:
        url = build_url(template, query)
        html, status = await fetch_listing(session, url, fails, deadline)
        items = parse_listing(html) if html else []
        stats.append({"kind": "fetch", "source": src, "url": url, "status": status, "links": len(items)})
        if items:
            return items
    return []


async def gifreels_related(session, gif_id, fails, stats, deadline, src) -> list[dict]:
    """The 'Related' GIFs listed on a gif's own page (this is how we keep loading more)."""
    url = f"{SITE}/gif/{gif_id}"
    html, status = await fetch_listing(session, url, fails, deadline)
    items = parse_listing(html) if html else []
    stats.append({"kind": "fetch", "source": src, "url": url, "status": status, "links": len(items)})
    return items


async def grow_gifreels(session, query, st: SrcState, feed: Feed, deadline, fails, stats) -> list[dict]:
    found: list[dict] = []
    if not st.started:
        st.started = True
        items = await gifreels_first_page(session, query, fails, stats, deadline, st.name)
    else:
        batch = [st.queue.popleft() for _ in range(min(EXPAND_BATCH, len(st.queue)))]
        items = []
        for related in await asyncio.gather(
            *(gifreels_related(session, g, fails, stats, deadline, st.name) for g in batch)
        ):
            items.extend(related)
    for item in items:
        key = media_url(item["id"])
        if key not in feed.seen:
            feed.seen.add(key)
            found.append(item)

    cands = [
        {"id": i["id"], "title": i["title"], "media_url": media_url(i["id"]),
         "kind": "mp4", "source": st.name, "order": n}
        for n, i in enumerate(found)
    ]
    verified = await verify_many(session, cands, deadline, len(cands), fails)
    verified.sort(key=lambda v: (v["rank"], v["order"]))
    st.queue.extend(c["id"] for c in cands)
    if not st.queue:
        st.exhausted = True
    return verified


async def grow_generic(session, query, st: SrcState, feed: Feed, deadline, fails, stats) -> list[dict]:
    """One step for a generic source = (a new listing page, if no thumbnail cards are waiting) + one batch of cards.

    Endless scrolling: pages come from the {page} placeholder or, without one, from the site's own "next" link.
    Cards found on a page are queued, so none is lost when a page has more than DETAIL_BATCH of them.
    """
    loop = asyncio.get_running_loop()
    converting = convert.ready()
    paged = "{page}" in st.url
    cands: list[dict] = []
    convert_budget = CONVERT_PAGE_CAP

    def add(media_link: str, kind: str, title: str) -> bool:
        nonlocal convert_budget
        if media_link in feed.seen:
            return False
        feed.seen.add(media_link)
        if kind in ("webm", "webp"):
            proxy = convert.proxy_url(media_link) if converting and is_safe_url(media_link) else None
            if proxy is None or convert_budget <= 0:
                return False
            convert_budget -= 1
            cands.append({
                "id": media_id(media_link), "title": title or "GIF", "media_url": proxy,
                "src_url": media_link, "src_kind": kind, "kind": "mp4", "convert": True,
                "source": st.name, "order": len(cands),
            })
            return True
        cands.append({
            "id": media_id(media_link), "title": title or "GIF", "media_url": media_link,
            "kind": kind, "source": st.name, "order": len(cands),
        })
        return True

    # 1. Need a new listing page? (only when no thumbnail cards are waiting to be opened)
    if not st.pending:
        if paged:
            url = build_url(st.url, query, st.page + 1)
        elif st.page == 0:
            url = build_url(st.url, query, 1)
        else:
            url = st.next_url
        if not url or url in st.visited:
            st.exhausted = True
            return []

        html, status = await fetch_listing(session, url, fails, deadline)
        media = extract_media(html, url, converting) if html else []
        stats.append({"kind": "fetch", "source": st.name, "url": url, "status": status, "links": len(media)})

        if html is None:
            if status in (404, 410):           # past the last page: that is the normal end of the results
                st.exhausted = True
            else:
                st.fail += 1
                if st.fail >= 2:
                    st.exhausted = True
            return []
        st.fail = 0
        st.page += 1
        st.visited.add(url)
        if not paged:
            st.next_url = find_next_link(html, url)

        new_direct = sum(add(m["url"], m["kind"], title_from_url(m["url"], "")) for m in media)
        new_cards = 0
        if len(media) < MIN_DIRECT:            # mostly thumbnails -> open the cards for the real file
            for link in detail_links(html, url):
                if link["url"] not in st.opened and link["url"] not in st.queued:
                    st.queued.add(link["url"])
                    st.pending.append(link)
                    new_cards += 1
        st.stale = 0 if (new_direct or new_cards) else st.stale + 1

    # 2. Open one batch of cards
    if st.pending and deadline - loop.time() > 2.5:
        batch = [st.pending.popleft() for _ in range(min(DETAIL_BATCH, len(st.pending)))]
        pages = await asyncio.gather(*(fetch_listing(session, l["url"], fails, deadline) for l in batch))
        with_media = 0
        for link, (page_html, _status) in zip(batch, pages):
            st.opened.add(link["url"])
            if not page_html:
                continue
            for m in extract_media(page_html, link["url"], converting):
                if m["url"] not in feed.seen:
                    title = page_title(page_html) or link["title"] or title_from_url(m["url"], "")
                    if add(m["url"], m["kind"], title):
                        with_media += 1
                        break
        stats.append({"kind": "detail", "source": st.name, "opened": len(batch), "with_media": with_media})

    verified = await verify_many(session, cands, deadline, len(cands), fails)
    verified.sort(key=lambda v: (v["rank"], v["order"]))
    if converting:
        convert.prefetch(session, [v["src_url"] for v in verified if v.get("convert")][:CONVERT_PREFETCH])

    # 3. More to come? Cards still queued, or another listing page (two stale pages in a row = the end).
    if not st.pending:
        has_next = (paged or bool(st.next_url)) and st.stale < 2 and st.page < MAX_PAGES
        if not has_next:
            st.exhausted = True
    return verified


async def grow(session, query: str, feed: Feed, deadline: float, fails: Counter, stats: list) -> None:
    """One growth step: every source that still has more gives its next batch (in parallel)."""
    live = [st for st in feed.states if not st.exhausted]

    async def run(st: SrcState) -> list[dict]:
        src_fails: Counter = Counter()
        try:
            if st.type == "gifreels":
                items = await grow_gifreels(session, query, st, feed, deadline, src_fails, stats)
            else:
                items = await grow_generic(session, query, st, feed, deadline, src_fails, stats)
        except Exception:
            log.exception("Source %s crashed; skipping it for this search", st.name)
            items, st.exhausted = [], True
        fails.update(src_fails)
        stats.append({"kind": "source", "source": st.name, "usable": len(items),
                      "fails": dict(src_fails), "done": st.exhausted})
        return items

    batches = await asyncio.gather(*(run(st) for st in live))
    feed.items.extend(interleave(list(batches)))
    if all(st.exhausted for st in feed.states) or len(feed.items) >= FEED_ITEMS_MAX:
        feed.exhausted = True


def get_feed(query: str) -> Feed:
    key = query.casefold()
    feed = FEEDS.get(key)
    if feed is None or time.monotonic() - feed.created > FEED_TTL:
        if len(FEEDS) >= FEED_MAX:
            FEEDS.pop(next(iter(FEEDS)))
        feed = FEEDS[key] = Feed(SETTINGS.enabled_sources())
    return feed


async def get_range(session, query: str, start: int, count: int, budget: float, stats=None):
    """Items [start, start+count) of the endless feed -> (chunk, next_start, finished)."""
    loop = asyncio.get_running_loop()
    feed = get_feed(query)
    fails: Counter = Counter()
    if stats is None:
        stats = []

    deadline = loop.time() + budget          # counted from now, so waiting for another request's lock uses it up
    if len(feed.items) < start + count and not feed.exhausted:
        async with feed.lock:
            while len(feed.items) < start + count and not feed.exhausted:
                if deadline - loop.time() < 2.0:
                    break
                await grow(session, query, feed, deadline, fails, stats)

    chunk = feed.items[start:start + count]
    finished = feed.exhausted and start + count >= len(feed.items)
    log.info("feed %r: %d loaded, served %d-%d, exhausted=%s, failures=%s",
             query, len(feed.items), start, start + len(chunk), feed.exhausted, dict(fails))
    stats.append({"kind": "feed", "loaded": len(feed.items), "exhausted": feed.exhausted,
                  "fails": dict(fails)})
    return chunk, start + len(chunk), finished


def schedule_prefetch(query: str, start: int, count: int) -> None:
    """Endless scrolling: load the NEXT batch in the background so it is ready when the user gets there."""
    feed = FEEDS.get(query.casefold())
    if not PREFETCH or feed is None or feed.exhausted or feed.prefetching or len(feed.items) >= start + count:
        return
    feed.prefetching = True

    async def run() -> None:
        try:
            await get_range(NET.session, query, start, count, PREFETCH_BUDGET)
        except Exception:
            log.exception("Prefetch failed for %r", query)
        finally:
            feed.prefetching = False

    task = asyncio.create_task(run())
    BACKGROUND.add(task)
    task.add_done_callback(BACKGROUND.discard)


def reset_feeds() -> None:
    """Sources or DNS changed: forget cached searches so the change takes effect at once."""
    FEEDS.clear()


# --------------------------------------------------------------------------- #
# Telegram handlers: searching
# --------------------------------------------------------------------------- #
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    names = ", ".join(s["name"] for s in SETTINGS.enabled_sources()) or "none enabled"
    await update.effective_message.reply_text(
        "GIF Search Bot (18+ adult content)\n\n"
        "Private search: /search big tits\n"
        "Inline search: type @YourBotUsername latina in any chat, "
        "pick a result and it is sent to that chat.\n\n"
        f"Sources: {names}"
    )


async def myid_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(f"Your Telegram ID: {update.effective_user.id}")


async def search_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = " ".join(context.args).strip()
    if not query:
        await update.effective_message.reply_text("Usage: /search latina")
        return
    if not SETTINGS.enabled_sources():
        await update.effective_message.reply_text("No sources are enabled. The admin can add one with /addsource.")
        return

    status = await update.effective_message.reply_text(
        f"Searching {len(SETTINGS.enabled_sources())} source(s)…"
    )
    context.user_data["results"] = {"query": query}
    await show_page(status, context, 0, first=True)


async def show_page(message, context: ContextTypes.DEFAULT_TYPE, page: int, first: bool = False) -> None:
    state = context.user_data.get("results", {})
    query = state.get("query", "")

    start_at = page * PAGE_SIZE
    chunk, _, finished = await get_range(NET.session, query, start_at, PAGE_SIZE, SEARCH_BUDGET)

    if not chunk:
        text = (
            f"No GIFs found for “{query}”. Try a simpler keyword (e.g. a tag like “latina”).\n"
            f"Admin: /debug {query}"
        ) if page == 0 else "No more results."
        try:
            await message.edit_text(text)
        except TelegramError:
            pass
        return

    keyboard = [
        [InlineKeyboardButton(
            f"{start_at + i + 1}. {(item.get('title') or 'GIF')[:32]} ({item['source']})",
            callback_data=f"send:{start_at + i}",
        )]
        for i, item in enumerate(chunk)
    ]
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("‹ Previous", callback_data=f"page:{page - 1}"))
    if not finished:
        nav.append(InlineKeyboardButton("Next ›", callback_data=f"page:{page + 1}"))
        schedule_prefetch(query, start_at + PAGE_SIZE, PAGE_SIZE)
    if nav:
        keyboard.append(nav)

    try:
        await message.edit_text(
            f"Results for: {query}\n"
            f"Page {page + 1} (results {start_at + 1}–{start_at + len(chunk)}). Tap a result to send it.",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
    except TelegramError as exc:
        log.debug("edit_text skipped: %s", exc)


async def download_media(session: aiohttp.ClientSession, url: str) -> bytes | None:
    try:
        async with session.get(
            url, timeout=aiohttp.ClientTimeout(total=90), max_redirects=3
        ) as resp:
            if resp.status != 200:
                return None
            if resp.content_length and resp.content_length > DOWNLOAD_LIMIT:
                return None
            buf = bytearray()
            async for chunk in resp.content.iter_chunked(256 * 1024):
                buf += chunk
                if len(buf) > DOWNLOAD_LIMIT:
                    return None
        data = bytes(buf)
        return data if (data[4:8] == b"ftyp" or data[:4] == b"GIF8") else None
    except Exception:
        return None


# Uploading up to 50 MB needs far more patience than the library's 5 s default.
UPLOAD_TIMEOUTS = {"read_timeout": 180, "write_timeout": 180, "connect_timeout": 20, "pool_timeout": 20}


async def send_gif(context: ContextTypes.DEFAULT_TYPE, chat_id: int, item: dict) -> bool:
    caption = (item.get("title") or "")[:900] or None

    # webp / webm: convert (or take the cached MP4) and upload it ourselves.
    if item.get("convert"):
        path, reason = await convert.get_converted(NET.session, item["src_url"])
        if path is None:
            log.info("Conversion of %s failed: %s", item["src_url"], reason)
            return False
        try:
            data = await asyncio.to_thread(path.read_bytes)
            await context.bot.send_animation(
                chat_id=chat_id, animation=InputFile(data, filename=f"{item['source']}.mp4"),
                caption=caption, **UPLOAD_TIMEOUTS,
            )
            return True
        except TelegramError:
            log.exception("Uploading the converted file failed")
            return False

    # Telegram can fetch URLs up to 20 MB by itself; bigger (or failed) ones are downloaded and uploaded.
    size = item.get("size")
    if size is None or size <= URL_SEND_LIMIT:
        try:
            await context.bot.send_animation(chat_id=chat_id, animation=item["media_url"], caption=caption)
            return True
        except TelegramError as exc:
            log.info("Telegram could not fetch the URL (%s); uploading the file instead", exc)

    data = await download_media(NET.session, item["media_url"])
    if not data:
        return False
    try:
        await context.bot.send_animation(
            chat_id=chat_id,
            animation=InputFile(data, filename=f"{item['source']}.{'gif' if item['kind'] == 'gif' else 'mp4'}"),
            caption=caption,
            **UPLOAD_TIMEOUTS,
        )
        return True
    except TelegramError:
        log.exception("Uploading the downloaded GIF failed")
        return False


async def result_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    callback = update.callback_query
    kind, _, arg = (callback.data or "").partition(":")
    state = context.user_data.get("results")

    if not state:
        await callback.answer("Results expired. Please search again.", show_alert=True)
        return
    try:
        number = int(arg)
    except ValueError:
        await callback.answer()
        return

    if kind == "page":
        await callback.answer("Loading…")
        await show_page(callback.message, context, max(0, number))
        return

    if kind == "send":
        feed = FEEDS.get(state.get("query", "").casefold())
        if not feed or not 0 <= number < len(feed.items):
            await callback.answer("Result expired. Search again.", show_alert=True)
            return
        await callback.answer("Sending…")
        if not await send_gif(context, update.effective_chat.id, feed.items[number]):
            await context.bot.send_message(
                update.effective_chat.id, "Telegram could not load that GIF. Try another result."
            )


async def inline_search(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    inline_query = update.inline_query
    query = (inline_query.query or "").strip()

    if len(query) < 2:
        await safe_answer(inline_query, [], cache_time=2)
        return

    try:
        start_at = max(0, int(inline_query.offset or 0))
    except ValueError:
        start_at = 0

    items, next_start, finished = await get_range(NET.session, query, start_at, INLINE_CHUNK, INLINE_BUDGET)

    results = []
    for item in items:
        title = (item.get("title") or "GIF")[:60]
        rid = media_id(item["media_url"])
        if item["kind"] == "gif":
            results.append(InlineQueryResultGif(
                id=rid, gif_url=item["media_url"], thumbnail_url=item["media_url"], title=title,
            ))
        else:
            results.append(InlineQueryResultMpeg4Gif(
                id=rid,
                mpeg4_url=item["media_url"],
                # The MP4 doubles as its own animated preview (Telegram accepts video/mp4 thumbnails).
                thumbnail_url=item["media_url"],
                thumbnail_mime_type="video/mp4",
                title=title,
            ))

    # next_offset makes Telegram request the next batch when the user scrolls to the bottom.
    next_offset = "" if (finished or not results) else str(next_start)
    if next_offset:
        schedule_prefetch(query, next_start, INLINE_CHUNK)
    await safe_answer(inline_query, results, cache_time=30 if results else 3, next_offset=next_offset)


async def safe_answer(inline_query, results, cache_time: int, next_offset: str = "") -> None:
    try:
        await inline_query.answer(
            results, cache_time=cache_time, is_personal=False, next_offset=next_offset
        )
    except TelegramError as exc:
        log.info("Could not answer inline query: %s", exc)  # usually "query is too old"


# --------------------------------------------------------------------------- #
# Telegram handlers: admin (sources, DNS, diagnostics)
# --------------------------------------------------------------------------- #
def admin_only(handler):
    @wraps(handler)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user = update.effective_user
        if user is None or user.id not in ADMIN_IDS:
            text = "This command is for the bot admin."
            if not ADMIN_IDS and user is not None:
                text += (
                    f"\nNo admin is set yet. Add your Telegram ID ({user.id}) to the ADMIN_IDS "
                    "environment variable on Render and redeploy."
                )
            await update.effective_message.reply_text(text)
            return
        await handler(update, context)
    return wrapper


SAVE_HINT = (
    "Settings are saved to a file. On Render's free plan that file is lost on redeploy/restart: "
    "run /export and paste the result into the BOT_SETTINGS environment variable to keep them."
)


def render_sources(admin: bool) -> tuple[str, InlineKeyboardMarkup | None]:
    sources = SETTINGS.sources
    lines = [f"Sources ({len(sources)}):"]
    if not sources:
        lines.append("none yet.")
    for s in sources:
        mark = "✅" if s["enabled"] else "⛔"
        line = f"{mark} {s['name']}"
        if admin:
            line += " — " + ("built-in gifreels.com scraper" if s["type"] == "gifreels" else s["url"])
        lines.append(line)
    markup = None
    if admin:
        lines += [
            "",
            "Tap a name to turn it on/off, 🗑 to delete it.",
            "Add one: search a word on the site, copy the link from the address bar and send",
            "/addsource <any name> <link>      e.g.  /addsource mysite https://example.com/?s=anal",
            "(if I can't find the search word, add it at the end: /addsource mysite <link> anal)",
            "",
            SAVE_HINT,
        ]
        rows = [
            [
                InlineKeyboardButton(f"{'✅' if s['enabled'] else '⛔'} {s['name']}", callback_data=f"src:tg:{s['name']}"),
                InlineKeyboardButton("🗑", callback_data=f"src:rm:{s['name']}"),
            ]
            for s in sources
        ]
        markup = InlineKeyboardMarkup(rows) if rows else None
    return "\n".join(lines), markup


async def sources_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    admin = update.effective_user is not None and update.effective_user.id in ADMIN_IDS
    text, markup = render_sources(admin)
    await update.effective_message.reply_text(text, reply_markup=markup, disable_web_page_preview=True)


@admin_only
async def addsource_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if len(context.args) < 2:
        await update.effective_message.reply_text(
            "Add a site in 3 steps:\n"
            "1. Open the site in your browser and search a word, e.g. anal\n"
            "2. Copy the link from the address bar\n"
            "3. Send:  /addsource <any name> <the link>\n\n"
            "Example:\n/addsource mysite https://example.com/?s=anal\n\n"
            "If I can't find the search word in the link, add the word you searched at the end:\n"
            "/addsource mysite https://example.com/gifs/anal anal"
        )
        return
    name, link = context.args[0], context.args[1]
    word = " ".join(context.args[2:]) or None
    template, note = make_template(link, word)
    if template is None:
        await update.effective_message.reply_text(note)
        return
    error = SETTINGS.add_source(name, template)
    if error:
        await update.effective_message.reply_text(error)
        return
    reset_feeds()
    paging = (
        "page numbers (endless scrolling)" if "{page}" in template
        else "the site's own \u201cNext\u201d link (endless scrolling if the site has one)"
    )
    await update.effective_message.reply_text(
        f"Added \u201c{name.lower()}\u201d.\n\n"
        f"I read your link as:\n{template}\n\n"
        f"Search word: {'{slug}' if '{slug}' in template else '{q}'} \u2705\nMore results via: {paging}\n\n"
        "Test it with /debug anal (use a word the site has). If its pages don't load, try /dns.\n\n" + SAVE_HINT
    )


@admin_only
async def delsource_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if len(context.args) != 1:
        await update.effective_message.reply_text("Usage: /delsource <name>   (see /sources)")
        return
    if SETTINGS.remove_source(context.args[0]):
        reset_feeds()
        await update.effective_message.reply_text(f"Deleted “{context.args[0].lower()}”.")
    else:
        await update.effective_message.reply_text("No source with that name. See /sources")


async def source_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    callback = update.callback_query
    if callback.from_user.id not in ADMIN_IDS:
        await callback.answer("Admin only.", show_alert=True)
        return
    _, action, name = (callback.data.split(":", 2) + [""])[:3]

    if action == "tg":
        if SETTINGS.toggle_source(name) is None:
            await callback.answer("That source no longer exists.", show_alert=True)
            return
        reset_feeds()
    elif action == "rm":
        await callback.answer()
        try:
            await callback.message.edit_text(
                f"Delete source “{name}”?",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("Yes, delete", callback_data=f"src:rmy:{name}"),
                    InlineKeyboardButton("Cancel", callback_data="src:back:"),
                ]]),
            )
        except TelegramError:
            pass
        return
    elif action == "rmy":
        if SETTINGS.remove_source(name):
            reset_feeds()

    await callback.answer()
    text, markup = render_sources(True)
    try:
        await callback.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
    except TelegramError as exc:
        log.debug("edit_text skipped: %s", exc)


def render_dns() -> tuple[str, InlineKeyboardMarkup]:
    current = ", ".join(NET.dns) if NET.dns else "system default"
    text = (
        f"DNS servers used to reach the source sites: {current}\n\n"
        "If a source does not load, pick a public DNS below, or send your own:\n"
        "/setdns 1.1.1.1 8.8.8.8   (up to 4 IPs)\n"
        "/cleardns = back to the system default."
    )
    markup = InlineKeyboardMarkup([
        [InlineKeyboardButton("Cloudflare", callback_data="dns:cf"),
         InlineKeyboardButton("Google", callback_data="dns:google")],
        [InlineKeyboardButton("Quad9", callback_data="dns:quad9"),
         InlineKeyboardButton("System default", callback_data="dns:clear")],
    ])
    return text, markup


async def dns_report(dns: list[str], hosts: list[str]) -> str:
    """Resolve each host with the given DNS servers so the admin sees at once if it helps."""
    resolver = None
    try:
        resolver = aiohttp.AsyncResolver(nameservers=dns)

        async def one(host: str) -> str:
            try:
                found = await asyncio.wait_for(resolver.resolve(host, 443), 5)
                return f"✅ {host} → {found[0]['host']}"
            except Exception as exc:
                return f"❌ {host}: {type(exc).__name__}"

        return "\n".join(await asyncio.gather(*(one(h) for h in hosts)))
    finally:
        if resolver is not None:
            await resolver.close()


async def apply_dns(dns: list[str]) -> str:
    try:
        await NET.use_dns(dns)
    except Exception as exc:
        return (
            f"Could not apply DNS ({type(exc).__name__}: {exc}).\n"
            "Custom DNS needs the aiodns package (it is listed in requirements.txt) - redeploy with the "
            "new requirements.txt."
        )
    SETTINGS.set_dns(dns)
    reset_feeds()
    if not dns:
        return "DNS: back to the system default."

    hosts: list[str] = []
    for s in SETTINGS.enabled_sources():
        for host in (["gifreels.com", "p5rn.com"] if s["type"] == "gifreels" else [host_of(s["url"])]):
            if host and host not in hosts:
                hosts.append(host)
    text = f"DNS set to {', '.join(dns)}."
    if hosts:
        text += "\n\nLookup test with these servers:\n" + await dns_report(dns, hosts[:8])
    return text


@admin_only
async def dns_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text, markup = render_dns()
    await update.effective_message.reply_text(text, reply_markup=markup)


@admin_only
async def setdns_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    dns, error = parse_dns(context.args)
    if error or not dns:
        await update.effective_message.reply_text(error or "Usage: /setdns 1.1.1.1 8.8.8.8")
        return
    await update.effective_message.reply_text(await apply_dns(dns))


@admin_only
async def cleardns_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(await apply_dns([]))


async def dns_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    callback = update.callback_query
    if callback.from_user.id not in ADMIN_IDS:
        await callback.answer("Admin only.", show_alert=True)
        return
    choice = callback.data.partition(":")[2]
    await callback.answer("Applying…")
    result = await apply_dns([] if choice == "clear" else DNS_PRESETS.get(choice, []))
    text, markup = render_dns()
    try:
        await callback.message.edit_text(f"{result}\n\n{text}"[:4000], reply_markup=markup)
    except TelegramError as exc:
        log.debug("edit_text skipped: %s", exc)


@admin_only
async def export_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "Paste this as the BOT_SETTINGS environment variable on Render, so your sources and DNS "
        "survive redeploys:\n\n" + SETTINGS.export_json(),
        disable_web_page_preview=True,
    )


def _short(url: str, n: int = 90) -> str:
    return url if len(url) <= n else url[: n - 1] + "…"


@admin_only
async def debug_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = " ".join(context.args).strip()
    if not query:
        await update.effective_message.reply_text("Usage: /debug latina")
        return

    status = await update.effective_message.reply_text("Running diagnostics…")
    FEEDS.pop(query.casefold(), None)  # a cached feed would skip all the fetches we want to see
    stats: list = []
    chunk, _, finished = await get_range(NET.session, query, 0, 40, SEARCH_BUDGET, stats)

    lines = [
        f"Query: {query}",
        f"Sources: {', '.join(s['name'] for s in SETTINGS.enabled_sources()) or 'none enabled'}",
        f"DNS: {', '.join(NET.dns) if NET.dns else 'system default'}",
        f"WebP/WebM converter: {convert.status_text()}",
        f"Max file size: {MAX_BYTES // (1024 * 1024)} MB",
        f"Returned: {len(chunk)} (feed finished: {'yes' if finished else 'no'})",
    ]
    for e in stats[:30]:
        if e["kind"] == "fetch":
            lines.append(f"[{e['source']}] GET {_short(e['url'])} -> {e['status']}, media links {e['links']}")
        elif e["kind"] == "detail":
            lines.append(f"[{e['source']}] opened {e['opened']} detail pages, {e['with_media']} had a GIF")
        elif e["kind"] == "source":
            lines.append(f"[{e['source']}] usable {e['usable']}, failures: {e['fails'] or 'none'}")
        else:
            lines.append(f"Loaded in total: {e['loaded']}, exhausted: {e['exhausted']}")
    by_source = Counter(item["source"] for item in chunk)
    if by_source:
        lines.append("Per source: " + ", ".join(f"{k} {v}" for k, v in by_source.items()))
    if chunk:
        lines.append(f"First: {_short(chunk[0]['media_url'], 120)} ({chunk[0].get('size')} bytes)")
    await status.edit_text("\n".join(lines)[:3900], disable_web_page_preview=True)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("Unhandled error while processing an update", exc_info=context.error)


# --------------------------------------------------------------------------- #
# Web server (Render health check + Telegram webhook)
# --------------------------------------------------------------------------- #
async def health(request: web.Request) -> web.Response:
    return web.json_response({"status": "ok", "bot": "gif-search", "sources": len(SETTINGS.enabled_sources())})


async def process_update_safely(app: Application, update: Update) -> None:
    try:
        await app.process_update(update)
    except Exception:
        log.exception("Could not process Telegram update")


async def converted_file(request: web.Request) -> web.StreamResponse:
    """GET /c/<signature>/<token>.mp4 : the MP4 version of a webp/webm that the bot found (converted on first use)."""
    src = convert.decode_token(request.match_info["sig"], request.match_info["name"])
    if not src or not is_safe_url(src):
        return web.Response(status=404, text="not found")
    path, reason = await convert.get_converted(NET.session, src)
    if path is None:
        return web.Response(status=504 if reason == "timeout" else 502, text=f"conversion failed: {reason}")
    return web.FileResponse(path, headers={"Content-Type": "video/mp4", "Cache-Control": "public, max-age=3600"})


async def telegram_webhook(request: web.Request) -> web.Response:
    app: Application = request.app["telegram_app"]
    try:
        update = Update.de_json(await request.json(), app.bot)
    except Exception:
        return web.Response(status=400, text="bad request")

    # Reply instantly so Telegram never times out or retries while we search.
    task = asyncio.create_task(process_update_safely(app, update))
    BACKGROUND.add(task)
    task.add_done_callback(BACKGROUND.discard)
    return web.Response(text="ok")


async def keep_alive() -> None:
    """Ping our own public URL so Render's free plan doesn't sleep."""
    while True:
        await asyncio.sleep(600)
        try:
            async with NET.session.get(f"{RENDER_URL}/health") as resp:
                await resp.read()
        except Exception as exc:
            log.warning("Keep-alive ping failed: %s", exc)


PUBLIC_COMMANDS = [
    BotCommand("search", "Search GIFs"),
    BotCommand("sources", "Show the source sites"),
    BotCommand("start", "Help"),
]
ADMIN_COMMANDS = PUBLIC_COMMANDS + [
    BotCommand("addsource", "Add a source site"),
    BotCommand("delsource", "Delete a source site"),
    BotCommand("dns", "DNS settings"),
    BotCommand("setdns", "Set DNS servers"),
    BotCommand("cleardns", "Use the system DNS"),
    BotCommand("debug", "Diagnostics for a search"),
    BotCommand("export", "Export settings"),
]


async def main() -> None:
    if not RENDER_URL.startswith("https://"):
        raise RuntimeError(
            "Render did not provide RENDER_EXTERNAL_URL. Deploy this as a Render Web Service."
        )
    if not ADMIN_IDS:
        log.warning("ADMIN_IDS is not set: nobody can manage sources or DNS. Send /myid to the bot.")

    await NET.start(SETTINGS.dns)
    convert.configure(BOT_TOKEN, RENDER_URL, MAX_BYTES)

    telegram_app = Application.builder().token(BOT_TOKEN).build()
    telegram_app.add_handler(CommandHandler("start", start))
    telegram_app.add_handler(CommandHandler("help", start))
    telegram_app.add_handler(CommandHandler("myid", myid_command))
    telegram_app.add_handler(CommandHandler("search", search_command))
    telegram_app.add_handler(CommandHandler("sources", sources_command))
    telegram_app.add_handler(CommandHandler("addsource", addsource_command))
    telegram_app.add_handler(CommandHandler("delsource", delsource_command))
    telegram_app.add_handler(CommandHandler("dns", dns_command))
    telegram_app.add_handler(CommandHandler("setdns", setdns_command))
    telegram_app.add_handler(CommandHandler("cleardns", cleardns_command))
    telegram_app.add_handler(CommandHandler("export", export_command))
    telegram_app.add_handler(CommandHandler("debug", debug_command))
    telegram_app.add_handler(CallbackQueryHandler(result_callback, pattern=r"^(send|page):"))
    telegram_app.add_handler(CallbackQueryHandler(source_callback, pattern=r"^src:"))
    telegram_app.add_handler(CallbackQueryHandler(dns_callback, pattern=r"^dns:"))
    telegram_app.add_handler(InlineQueryHandler(inline_search))
    telegram_app.add_error_handler(on_error)

    secret = hashlib.sha256(BOT_TOKEN.encode()).hexdigest()[:32]
    webhook_path = f"/telegram/{secret}"

    await telegram_app.initialize()
    await telegram_app.start()

    web_app = web.Application()
    web_app["telegram_app"] = telegram_app
    web_app.router.add_get("/", health)
    web_app.router.add_get("/health", health)
    web_app.router.add_post(webhook_path, telegram_webhook)
    web_app.router.add_get("/c/{sig}/{name}", converted_file)

    runner = web.AppRunner(web_app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()

    await telegram_app.bot.set_webhook(
        url=f"{RENDER_URL}{webhook_path}",
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=True,
        max_connections=40,
    )
    try:
        await telegram_app.bot.set_my_commands(PUBLIC_COMMANDS)
        for admin_id in ADMIN_IDS:
            try:
                await telegram_app.bot.set_my_commands(ADMIN_COMMANDS, scope=BotCommandScopeChat(admin_id))
            except TelegramError:
                pass  # the admin has not opened a chat with the bot yet
    except TelegramError as exc:
        log.info("Could not set the command menu: %s", exc)
    log.info("GIF bot started; webhook configured. Sources: %s, DNS: %s",
             [s["name"] for s in SETTINGS.enabled_sources()], NET.dns or "system")

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass

    keep_alive_task = asyncio.create_task(keep_alive()) if KEEP_ALIVE else None
    try:
        await stop.wait()
    finally:
        # Don't delete the webhook: during a Render redeploy the old instance shuts down
        # after the new one registered it, which would break the bot.
        if keep_alive_task:
            keep_alive_task.cancel()
        await runner.cleanup()
        await telegram_app.stop()
        await telegram_app.shutdown()
        await NET.close()


if __name__ == "__main__":
    asyncio.run(main())
