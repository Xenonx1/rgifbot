MULTI-SOURCE GIF TELEGRAM BOT (18+)

One bot, many websites. Results from every enabled source are mixed together.
- Inline mode: @YourBot latina -> animated previews -> tap one -> sent to that chat.
- /search <words> in a private chat: paged list (each button shows its source), tap to send.
- Endless scroll: inline loads 30 more when you reach the bottom; /search "Next" keeps going.
  The next batch is loaded in the background while you look at the current one.
  The next batch is loaded in the background while you look at the current one.

ADMIN SETUP (needed once)
1. Send /myid to your bot -> it replies with your Telegram ID.
2. On Render > Environment add  ADMIN_IDS = <that number>  (several: comma separated). Redeploy.

MANAGING SOURCES (admin only)
/sources                  list; tap a name to turn it on/off, tap the bin to delete (asks to confirm)
/addsource <name> <link>  add a website. Search a word on the site, copy the link from the browser's address
                          bar and paste it:   /addsource mysite https://example.com/?s=anal
                          The bot finds the search word and the page number itself and shows what it made.
                          If it cannot find the word, add it at the end:  /addsource mysite <link> anal
                          Category pages work too:  /addsource x https://site.com/niche/anal/
                          (advanced: you can still write {q} {slug} {page} yourself)
/delsource <name>         delete
/debug <words>            per-source report: which URLs were opened, how many media links were found,
                          how many were usable, and why others were dropped. Use it after /addsource.
The built-in source "gifreels" can be turned off or deleted like any other.

HOW A NEW WEBSITE IS READ
The bot opens the search page and collects every direct .mp4 / .gif / .gifv / .webm / .webp link in it. If
the page has only a few, it opens the thumbnail cards (10 per step, the rest wait in a queue, none is lost)
and takes the main file of each. Every file is checked (really a GIF/MP4/WebM/animated WebP? small enough?)
before it is shown. Still pictures (normal .webp thumbnails) are recognised and skipped.
Works for normal HTML sites. It cannot read sites that build their pages with JavaScript only, sites
behind a login/captcha, or media that is blocked unless the request comes from the site itself.

ENDLESS SCROLL ON A SOURCE
- If the link you copied contains a page number (?page=2 or /page/2/) the bot turns it into {page}.
- No page number in the link (copying page 1 is fine): the bot follows the site's own "Next" link
  (rel=next, "Next", ">>", class "next"...).
It stops when the site answers 404/410 (= past the last page), when two pages in a row bring nothing new
(site ignores the page number), or after MAX_PAGES (default 200) / FEED_ITEMS_MAX (default 2000) results.

FILE SIZE
Default maximum is 50 MB = the most Telegram lets a bot upload. Files up to 20 MB are sent by URL, bigger
ones are downloaded and uploaded by the bot. Inline previews work best below ~1 MB, so small files are
listed first. MAX_GIF_MB can only LOWER the limit (e.g. 10); values above 50 are capped at 50.

WEBP / WEBM CONVERSION
Telegram only plays GIF and silent MP4, so .webm and animated .webp are converted to H.264 MP4 on the fly:
- /search: the bot converts the file and uploads it.
- inline: the result points to https://<your-app>/c/<signature>/<token>.mp4 on the bot's own web server. When
  Telegram opens it, the bot downloads the original, converts it (first time only), caches it and serves it.
  The address is signed, so the endpoint can only fetch links the bot found itself.
Needs ffmpeg: the imageio-ffmpeg package in requirements.txt brings its own (nothing to install on Render).
/debug shows "WebP/WebM converter: on/off". Clips are scaled down to 720 px wide and cut at 60 s.
Optional env: CONVERT_MAX_WIDTH (720), CONVERT_CRF (27, lower = better quality), CONVERT_CONCURRENCY (2),
CONVERT_CACHE_MB (300), CONVERT_SRC_MB (50), CONVERT_DIR, FFMPEG_BIN. On Render's free plan keep
CONVERT_CONCURRENCY at 1 or 2: converting is CPU heavy.

DNS (admin only) - for sites that do not load
/dns                      shows the current DNS; buttons for Cloudflare / Google / Quad9 / system default
/setdns 1.1.1.1 8.8.8.8   your own servers (up to 4 IPs)
/cleardns                 back to the system default
After changing it, the bot looks up every source's domain with the new servers and shows ✅/❌.
This DNS is used for everything the bot fetches itself (search pages + checking files + uploading files).
Telegram's own servers fetch inline previews with THEIR DNS, which you cannot change.

KEEPING SETTINGS
Sources and DNS are saved in bot_settings.json. Render's free plan wipes files on redeploy/restart, so
run /export and paste the text into the BOT_SETTINGS environment variable (Render > Environment).
It is used whenever the file is missing. (Optional: DNS_SERVERS=1.1.1.1,8.8.8.8 sets a first-start DNS.)

RENDER
- Build: pip install -r requirements.txt   Start: python main.py   Health: /health
- Env: BOT_TOKEN (required), ADMIN_IDS, BOT_SETTINGS, DNS_SERVERS, GIFREELS_SEARCH_URL, MAX_GIF_MB
  (default 50 = Telegram's maximum), MAX_PAGES (200), FEED_ITEMS_MAX (2000), PREFETCH=0 (turn off background
  loading), KEEP_ALIVE=0, LOG_LEVEL, SETTINGS_FILE (path, e.g. on a Render disk), plus the CONVERT_* ones above.
- Deploy: replace repo files with ALL files here (main.py, generic.py, convert.py, settings.py, gifreels.py,
  requirements.txt, render.yaml, .python-version), push, then Manual Deploy > Clear build cache & deploy.
  requirements.txt changed (Pillow and imageio-ffmpeg are new) so the build cache must be cleared.
- BotFather: /setinline must be enabled.
