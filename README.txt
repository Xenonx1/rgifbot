MULTI-SOURCE GIF TELEGRAM BOT (18+)

One bot, many websites. Results from every enabled source are mixed together.
- Inline mode: @YourBot latina -> animated previews -> tap one -> sent to that chat.
- /search <words> in a private chat: paged list (each button shows its source), tap to send.
- Endless scroll: inline loads 30 more when you reach the bottom; /search "Next" keeps going.

ADMIN SETUP (needed once)
1. Send /myid to your bot -> it replies with your Telegram ID.
2. On Render > Environment add  ADMIN_IDS = <that number>  (several: comma separated). Redeploy.

MANAGING SOURCES (admin only)
/sources                  list; tap a name to turn it on/off, tap the bin to delete (asks to confirm)
/addsource <name> <url>   add a website. <url> = that site's search page with {q} where the words go:
                          /addsource mysite https://example.com/search?q={q}
                          Other placeholders:  {slug} = words-with-dashes   {page} = page number
                          (use {page} if the site has ?page=2 style paging -> endless scroll on that site)
/delsource <name>         delete
/debug <words>            per-source report: which URLs were opened, how many media links were found,
                          how many were usable, and why others were dropped. Use it after /addsource.
The built-in source "gifreels" can be turned off or deleted like any other.

HOW A NEW WEBSITE IS READ
The bot opens the search page and collects every direct .mp4 / .gif / .gifv link in it. If the page has
only a few, it opens the thumbnail cards (up to 10 per step) and takes the main video of each.
Every file is checked (really an MP4/GIF? small enough for Telegram?) before it is shown.
Works for normal HTML sites. It cannot read sites that build their pages with JavaScript only, sites
behind a login/captcha, or media that is blocked unless the request comes from the site itself.
Telegram only plays MP4 (H.264) and GIF; .webm is ignored.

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
  (default 5, use 1 for strict), KEEP_ALIVE=0, LOG_LEVEL, SETTINGS_FILE (path, e.g. on a Render disk).
- Deploy: replace repo files with ALL files here (main.py, generic.py, settings.py, gifreels.py,
  requirements.txt, render.yaml, .python-version), push, then Manual Deploy > Clear build cache & deploy.
  requirements.txt changed (aiodns is new) so the build cache must be cleared.
- BotFather: /setinline must be enabled.
