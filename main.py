import asyncio
import hashlib
import json
import logging
import os
import re
import signal
import time
from collections import Counter, deque
from itertools import zip_longest
from urllib.parse import quote

import aiohttp
from aiohttp import web
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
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

import sources
from gifreels import SITE, media_url, parse_listing, slugify
from sources import BUILTIN, CONFIG, DNS_PRESETS

# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
BOT_TOKEN = os.environ["BOT_TOKEN"]
PORT = int(os.getenv("PORT", "10000"))
RENDER_URL = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
OWNER_ID = int(os.getenv("OWNER_ID") or 0)   # only this user can change sites / DNS

# Where to look for results. {slug} = "big-tits", {q} = url-encoded query.
# If you find the site's real search URL (browser dev tools > Network), set it
# in Render as GIFREELS_SEARCH_URL, e.g.  https://gifreels.com/search?q={q}
SEARCH_TEMPLATES = [
    t for t in (
        os.getenv("GIFREELS_SEARCH_URL"),
        f"{SITE}/tag/{{slug}}",
        f"{SITE}/search?q={{q}}",
    ) if t
]
EXPAND_BATCH = 6                # GIF pages opened per growth step ("Related" lists)
INLINE_CHUNK = 30               # results per inline batch (Telegram max 50)
FEED_TTL = 1800
FEED_MAX = 100

SMALL_BYTES = 1024 * 1024        # Telegram's documented inline limit (1 MB)
MAX_BYTES = int(float(os.getenv("MAX_GIF_MB", "5")) * 1024 * 1024)
DOWNLOAD_LIMIT = 20 * 1024 * 1024

VERIFY_CONCURRENCY = 20
VERIFY_TIMEOUT = 4
PAGE_TIMEOUT = 8
INLINE_BUDGET = 8.0
SEARCH_BUDGET = 15.0
PAGE_SIZE = 10
CACHE_TTL = 600
CACHE_MAX = 200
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

SITE_SEM = asyncio.Semaphore(4)
FEEDS: dict[str, "Feed"] = {}
BACKGROUND: set[asyncio.Task] = set()


# --------------------------------------------------------------------------- #
# gifreels.com scraping
# --------------------------------------------------------------------------- #
async def fetch_listing(session: aiohttp.ClientSession, url: str, fails: Counter):
    """Returns (html or None, status or error text)."""
    try:
        async with SITE_SEM:
            async with session.get(
                url,
                headers=BROWSER_HEADERS,
                timeout=aiohttp.ClientTimeout(total=PAGE_TIMEOUT),
            ) as resp:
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


async def first_page(session, query: str, fails: Counter, stats: list | None) -> list[dict]:
    """The site's own listing for the query (tag page / search page)."""
    slug = slugify(query)
    for template in SEARCH_TEMPLATES:
        url = template.replace("{slug}", slug).replace("{q}", quote(query))
        html, status = await fetch_listing(session, url, fails)
        items = parse_listing(html) if html else []
        if stats is not None:
            stats.append({"url": url, "status": status, "ids": len(items)})
        if items:
            return items
    return []


async def related_of(session, gif_id: str, fails: Counter, stats: list | None) -> list[dict]:
    """The 'Related' GIFs listed on a gif's own page (this is how we keep loading more)."""
    url = f"{SITE}/gif/{gif_id}"
    html, status = await fetch_listing(session, url, fails)
    items = parse_listing(html) if html else []
    if stats is not None:
        stats.append({"url": url, "status": status, "ids": len(items)})
    return items


# --------------------------------------------------------------------------- #
# Check that each MP4 really exists and is small enough for Telegram
# --------------------------------------------------------------------------- #
async def verify_media(session, sem, cand: dict, fails: Counter) -> dict | None:
    try:
        async with sem:
            async with session.get(
                cand["media_url"],
                headers={"User-Agent": TELEGRAM_UA, "Range": "bytes=0-1023", "Accept": "*/*"},
                max_redirects=3,
            ) as resp:
                if resp.status not in (200, 206):
                    fails[f"media_http_{resp.status}"] += 1
                    return None
                try:
                    head = await resp.content.readexactly(12)
                except asyncio.IncompleteReadError:
                    fails["media_empty"] += 1
                    return None
                if head[4:8] != b"ftyp":
                    fails["media_not_mp4"] += 1
                    return None

                size = None
                if resp.status == 206:
                    match = re.search(r"/(\d+)\s*$", resp.headers.get("Content-Range", ""))
                    if match:
                        size = int(match.group(1))
                elif resp.content_length is not None:
                    size = resp.content_length

                if size is not None and size > MAX_BYTES:
                    fails["media_too_big"] += 1
                    return None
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


class Feed:
    """Everything found so far for one search word. Grows on demand = endless scrolling."""

    def __init__(self) -> None:
        self.items: list[dict] = []     # verified GIFs in display order
        self.seen: set[str] = set()     # every media URL discovered
        self.queue: deque[str] = deque()  # gifreels pages we can still open for 'Related'
        self.sites = sources.enabled_sites()
        self.pages = {name: 0 for name in self.sites}
        self.done: set[str] = set()
        self.exhausted = False
        self.lock = asyncio.Lock()
        self.created = time.monotonic()


async def gifreels_step(session, query: str, feed: Feed, fails: Counter, stats) -> list[dict]:
    """First the site listing, afterwards 'Related' lists of known GIFs."""
    if not feed.pages[BUILTIN]:
        found = await first_page(session, query, fails, stats)
    else:
        batch = [feed.queue.popleft() for _ in range(min(EXPAND_BATCH, len(feed.queue)))]
        lists = await asyncio.gather(*(related_of(session, g, fails, stats) for g in batch))
        found = [item for related in lists for item in related]
    feed.pages[BUILTIN] += 1

    out = []
    for item in found:
        url = media_url(item["id"])
        if url not in feed.seen:
            feed.seen.add(url)
            feed.queue.append(item["id"])
            out.append({"title": item["title"], "media_url": url})
    if not feed.queue:
        feed.done.add(BUILTIN)
    return out


async def custom_step(session, name: str, query: str, feed: Feed, fails: Counter, stats) -> list[dict]:
    """One results page of a user-added site."""
    template = CONFIG["sites"].get(name, "")
    feed.pages[name] += 1
    url = (template.replace("{slug}", slugify(query)).replace("{q}", quote(query))
           .replace("{page}", str(feed.pages[name])))
    html, status = await fetch_listing(session, url, fails)
    urls = sources.find_mp4s(html, url) if html else []
    if html and not urls:
        links = sources.find_detail_links(html, url)
        pages = await asyncio.gather(*(fetch_listing(session, u, fails) for u in links))
        for link, (page, _) in zip(links, pages):
            urls += sources.find_mp4s(page, link)[:1] if page else []
    new = [u for u in dict.fromkeys(urls) if u not in feed.seen]
    feed.seen.update(new)
    if stats is not None:
        stats.append({"url": url, "status": status, "ids": len(new)})
    if not new or "{page}" not in template:
        feed.done.add(name)
    return [{"title": f"{name}: {query}", "media_url": u} for u in new]


async def grow(session, query: str, feed: Feed, deadline: float, fails: Counter, stats) -> None:
    """One growth step across all selected sites, mixing their results."""
    steps = [
        gifreels_step(session, query, feed, fails, stats) if name == BUILTIN
        else custom_step(session, name, query, feed, fails, stats)
        for name in feed.sites if name not in feed.done
    ]
    lists = await asyncio.gather(*steps)
    found = [item for row in zip_longest(*lists) for item in row if item]

    cands = [
        {**item, "id": hashlib.md5(item["media_url"].encode()).hexdigest(), "order": n}
        for n, item in enumerate(found)
    ]
    verified = await verify_many(session, cands, deadline, len(cands), fails)
    verified.sort(key=lambda v: (v["rank"], v["order"]))
    feed.items.extend(verified)
    feed.exhausted = len(feed.done) == len(feed.sites)


def get_feed(query: str) -> Feed:
    key = query.casefold()
    feed = FEEDS.get(key)
    if feed is None or time.monotonic() - feed.created > FEED_TTL:
        if len(FEEDS) >= FEED_MAX:
            FEEDS.pop(next(iter(FEEDS)))
        feed = FEEDS[key] = Feed()
    return feed


async def get_range(session, query: str, start: int, count: int, budget: float, stats=None):
    """Items [start, start+count) of the endless feed -> (chunk, next_start, finished)."""
    loop = asyncio.get_running_loop()
    feed = get_feed(query)
    fails: Counter = Counter()

    async with feed.lock:
        deadline = loop.time() + budget
        while len(feed.items) < start + count and not feed.exhausted:
            if deadline - loop.time() < 2.0:
                break
            await grow(session, query, feed, deadline, fails, stats)

    chunk = feed.items[start:start + count]
    finished = feed.exhausted and start + count >= len(feed.items)
    log.info("feed %r: %d loaded, served %d-%d, exhausted=%s, failures=%s",
             query, len(feed.items), start, start + len(chunk), feed.exhausted, dict(fails))
    if stats is not None:
        stats.append({"loaded": len(feed.items), "exhausted": feed.exhausted, "fails": dict(fails)})
    return chunk, start + len(chunk), finished


# --------------------------------------------------------------------------- #
# Telegram handlers
# --------------------------------------------------------------------------- #
def is_owner(update: Update) -> bool:
    return bool(OWNER_ID) and update.effective_user.id == OWNER_ID


def apply_changes() -> None:
    sources.save_config()
    FEEDS.clear()  # old results came from the old selection / DNS


def sites_keyboard() -> InlineKeyboardMarkup:
    on = sources.enabled_sites()
    rows = [
        [InlineKeyboardButton(f"{'✅' if name in on else '⬜'} {name}", callback_data=f"site:{name}")]
        for name in sources.all_sites()
    ]
    rows.append([InlineKeyboardButton("Select all", callback_data="site:*")])
    return InlineKeyboardMarkup(rows)


async def settings_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/myid /sites /addsite /delsite /dns /export"""
    reply = update.effective_message.reply_text
    cmd = update.effective_message.text.split()[0][1:].split("@")[0].lower()
    args = context.args

    if cmd == "myid":
        await reply(f"Your ID: {update.effective_user.id}")
    elif not is_owner(update):
        await reply("Owner only. Set OWNER_ID in Render (get yours with /myid).")
    elif cmd == "sites":
        await reply("Tap to turn sources on or off:", reply_markup=sites_keyboard())
    elif cmd == "addsite":
        name = args[0].lower() if args else ""
        if len(args) != 2 or not re.fullmatch(r"[a-z0-9_-]{1,20}", name) or name == BUILTIN \
                or not sources.valid_template(args[1]):
            await reply("Usage: /addsite name https://example.com/search?q={q}&page={page}\n"
                        "Use {q} or {slug} for the search word; {page} is optional.")
            return
        CONFIG["sites"][name] = args[1]
        if name not in CONFIG["enabled"]:
            CONFIG["enabled"].append(name)
        apply_changes()
        await reply(f"Added and enabled {name}.")
    elif cmd == "delsite":
        if not args or CONFIG["sites"].pop(args[0].lower(), None) is None:
            await reply("Usage: /delsite name (see /sites)")
            return
        CONFIG["enabled"] = [s for s in CONFIG["enabled"] if s != args[0].lower()]
        apply_changes()
        await reply("Removed.")
    elif cmd == "dns":
        choice = args[0] if args else ""
        if choice not in DNS_PRESETS and not choice.startswith("https://"):
            await reply(f"Current: {CONFIG['dns']}\nUsage: /dns {' | '.join(DNS_PRESETS)} | https://<DoH JSON URL>")
            return
        CONFIG["dns"] = choice
        apply_changes()
        await reply(f"DNS set to {choice}.")
    elif cmd == "export":
        await reply("Save this as SITES_CONFIG in Render:")
        await reply(json.dumps(CONFIG, separators=(",", ":")), disable_web_page_preview=True)


async def site_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    callback = update.callback_query
    if not is_owner(update):
        await callback.answer("Owner only.", show_alert=True)
        return
    name = callback.data.partition(":")[2]
    on = sources.enabled_sites()
    if name == "*":
        on = sources.all_sites()
    elif name in on:
        on.remove(name)
    elif name in sources.all_sites():
        on.append(name)
    if not on:
        await callback.answer("Keep at least one site on.", show_alert=True)
        return
    CONFIG["enabled"] = on
    apply_changes()
    await callback.answer("Saved")
    try:
        await callback.message.edit_reply_markup(sites_keyboard())
    except TelegramError:
        pass


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "GifReels Search Bot (18+ adult content)\n\n"
        "Private search: /search big tits\n"
        "Inline search: type @YourBotUsername latina in any chat, "
        "pick a result and it is sent to that chat.\n\n"
        "Owner: /sites /addsite /delsite /dns /export"
    )


async def search_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = " ".join(context.args).strip()
    if not query:
        await update.effective_message.reply_text("Usage: /search latina")
        return

    status = await update.effective_message.reply_text("Searching…")
    context.user_data["results"] = {"query": query}
    await show_page(status, context, 0, first=True)


async def debug_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = " ".join(context.args).strip()
    if not query:
        await update.effective_message.reply_text("Usage: /debug latina")
        return

    status = await update.effective_message.reply_text("Running diagnostics…")
    session = context.application.bot_data["http"]
    stats: list = []
    chunk, _, finished = await get_range(session, query, 0, 40, SEARCH_BUDGET, stats)

    lines = [f"Query: {query}", f"Returned: {len(chunk)} (feed finished: {'yes' if finished else 'no'})"]
    for entry in stats[:14]:
        if "fails" in entry:
            lines.append(
                f"Loaded in total: {entry['loaded']}, exhausted: {entry['exhausted']}, "
                f"failures: {entry['fails'] or 'none'}"
            )
        else:
            lines.append(f"GET {entry['url']} -> {entry['status']}, gif links {entry['ids']}")
    if chunk:
        lines.append(f"First: {chunk[0]['media_url']} ({chunk[0].get('size')} bytes)")
    await status.edit_text("\n".join(lines)[:3900], disable_web_page_preview=True)


async def show_page(message, context: ContextTypes.DEFAULT_TYPE, page: int, first: bool = False) -> None:
    state = context.user_data.get("results", {})
    query = state.get("query", "")
    session = context.application.bot_data["http"]

    start = page * PAGE_SIZE
    chunk, _, finished = await get_range(session, query, start, PAGE_SIZE, SEARCH_BUDGET)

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
            f"{start + i + 1}. {(item.get('title') or 'GIF')[:40]}",
            callback_data=f"send:{start + i}",
        )]
        for i, item in enumerate(chunk)
    ]
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("‹ Previous", callback_data=f"page:{page - 1}"))
    if not finished:
        nav.append(InlineKeyboardButton("Next ›", callback_data=f"page:{page + 1}"))
    if nav:
        keyboard.append(nav)

    try:
        await message.edit_text(
            f"Results for: {query}\n"
            f"Page {page + 1} (results {start + 1}–{start + len(chunk)}). Tap a result to send it.",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
    except TelegramError as exc:
        log.debug("edit_text skipped: %s", exc)


async def download_media(session: aiohttp.ClientSession, url: str) -> bytes | None:
    try:
        async with session.get(
            url, timeout=aiohttp.ClientTimeout(total=30), max_redirects=3
        ) as resp:
            if resp.status != 200:
                return None
            if resp.content_length and resp.content_length > DOWNLOAD_LIMIT:
                return None
            buf = bytearray()
            async for chunk in resp.content.iter_chunked(65536):
                buf += chunk
                if len(buf) > DOWNLOAD_LIMIT:
                    return None
        data = bytes(buf)
        return data if data[4:8] == b"ftyp" else None
    except Exception:
        return None


async def send_gif(context: ContextTypes.DEFAULT_TYPE, chat_id: int, item: dict) -> bool:
    caption = (item.get("title") or "")[:900] or None
    try:
        await context.bot.send_animation(chat_id=chat_id, animation=item["media_url"], caption=caption)
        return True
    except TelegramError as exc:
        log.info("Telegram could not fetch the URL (%s); uploading the file instead", exc)

    data = await download_media(context.application.bot_data["http"], item["media_url"])
    if not data:
        return False
    try:
        await context.bot.send_animation(
            chat_id=chat_id,
            animation=InputFile(data, filename="gif.mp4"),
            caption=caption,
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
        start = max(0, int(inline_query.offset or 0))
    except ValueError:
        start = 0

    session = context.application.bot_data["http"]
    items, next_start, finished = await get_range(session, query, start, INLINE_CHUNK, INLINE_BUDGET)

    results = [
        InlineQueryResultMpeg4Gif(
            id=item["id"][:64],
            mpeg4_url=item["media_url"],
            # The MP4 doubles as its own animated preview (Telegram accepts video/mp4 thumbnails).
            thumbnail_url=item["media_url"],
            thumbnail_mime_type="video/mp4",
            title=(item.get("title") or "GIF")[:60],
        )
        for item in items
    ]

    # next_offset makes Telegram request the next batch when the user scrolls to the bottom.
    next_offset = "" if (finished or not results) else str(next_start)
    await safe_answer(inline_query, results, cache_time=5 if results else 3, next_offset=next_offset)


async def safe_answer(inline_query, results, cache_time: int, next_offset: str = "") -> None:
    try:
        await inline_query.answer(
            results, cache_time=cache_time, is_personal=False, next_offset=next_offset
        )
    except TelegramError as exc:
        log.info("Could not answer inline query: %s", exc)  # usually "query is too old"


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("Unhandled error while processing an update", exc_info=context.error)


# --------------------------------------------------------------------------- #
# Web server (Render health check + Telegram webhook)
# --------------------------------------------------------------------------- #
async def health(request: web.Request) -> web.Response:
    return web.json_response({"status": "ok", "bot": "gifreels-search"})


async def process_update_safely(app: Application, update: Update) -> None:
    try:
        await app.process_update(update)
    except Exception:
        log.exception("Could not process Telegram update")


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


async def keep_alive(session: aiohttp.ClientSession) -> None:
    """Ping our own public URL so Render's free plan doesn't sleep."""
    while True:
        await asyncio.sleep(600)
        try:
            async with session.get(f"{RENDER_URL}/health") as resp:
                await resp.read()
        except Exception as exc:
            log.warning("Keep-alive ping failed: %s", exc)


async def main() -> None:
    if not RENDER_URL.startswith("https://"):
        raise RuntimeError(
            "Render did not provide RENDER_EXTERNAL_URL. Deploy this as a Render Web Service."
        )

    resolver = sources.DohResolver()
    session = aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=VERIFY_TIMEOUT),
        connector=aiohttp.TCPConnector(limit=60, resolver=resolver, use_dns_cache=False),
        headers={"User-Agent": TELEGRAM_UA},
    )

    telegram_app = Application.builder().token(BOT_TOKEN).build()
    telegram_app.bot_data["http"] = session
    telegram_app.add_handler(CommandHandler("start", start))
    telegram_app.add_handler(CommandHandler("help", start))
    telegram_app.add_handler(CommandHandler("search", search_command))
    telegram_app.add_handler(CommandHandler("debug", debug_command))
    telegram_app.add_handler(CommandHandler(
        ["myid", "sites", "addsite", "delsite", "dns", "export"], settings_command))
    telegram_app.add_handler(CallbackQueryHandler(site_toggle, pattern=r"^site:"))
    telegram_app.add_handler(CallbackQueryHandler(result_callback, pattern=r"^(send|page):"))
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

    runner = web.AppRunner(web_app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()

    await telegram_app.bot.set_webhook(
        url=f"{RENDER_URL}{webhook_path}",
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=True,
        max_connections=40,
    )
    log.info("GifReels bot started; webhook configured.")

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass

    keep_alive_task = asyncio.create_task(keep_alive(session)) if KEEP_ALIVE else None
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
        await session.close()
        await resolver.close()


if __name__ == "__main__":
    asyncio.run(main())
