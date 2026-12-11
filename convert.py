"""Turn animated WebP / WebM into small silent H.264 MP4s, which Telegram plays like GIFs.

Telegram only understands GIF and MP4, so sites that serve .webm or animated .webp are made usable by
converting them on demand:

  * inline mode: the result points at  https://<bot>/c/<signature>/<token>.mp4 . When Telegram (or the user's
    app) opens that URL, the bot downloads the original, converts it, caches the MP4 and serves it.
  * /search:     the bot converts the file itself and uploads it.

The URL is signed (HMAC), so the endpoint can only ever fetch addresses the bot itself discovered; it is not
an open proxy.

Needs ffmpeg (the `imageio-ffmpeg` package ships its own binary; or set FFMPEG_BIN) and Pillow for WebP.
No third-party imports at module level except what is imported lazily inside functions.
"""
import asyncio
import base64
import hashlib
import hmac
import logging
import math
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import urlparse

log = logging.getLogger("gifreels-bot")

MB = 1024 * 1024
CACHE_DIR = Path(os.getenv("CONVERT_DIR") or os.path.join(tempfile.gettempdir(), "gifbot-convert"))
CACHE_MAX_BYTES = int(float(os.getenv("CONVERT_CACHE_MB", "300")) * MB)
MAX_SRC_BYTES = int(float(os.getenv("CONVERT_SRC_MB", "50")) * MB)   # biggest original we will download
MAX_WIDTH = int(os.getenv("CONVERT_MAX_WIDTH", "720"))                # wider videos are scaled down
CRF = os.getenv("CONVERT_CRF", "27")                                  # H.264 quality (lower = better/bigger)
MAX_SECONDS = 60                                                      # longer clips are cut here
CONCURRENCY = max(1, int(os.getenv("CONVERT_CONCURRENCY", "2")))      # conversions at the same time
DOWNLOAD_TIMEOUT = 45
FFMPEG_TIMEOUT = 120
WAIT_SECONDS = 100                                                    # how long a request waits for a conversion
FAIL_TTL = 600                                                        # don't retry a failed file for 10 min
WEBP_MAX_FPS = 50                                                     # fastest frame rate used for animated WebP

# Set by configure()
PUBLIC_URL = ""
MAX_OUT_BYTES = 50 * MB
_SECRET = b""

_inflight: dict[str, asyncio.Task] = {}
_failed: dict[str, float] = {}
_background: set[asyncio.Task] = set()
_sem: asyncio.Semaphore | None = None


# --------------------------------------------------------------------------- #
# Setup
# --------------------------------------------------------------------------- #
def _find_ffmpeg() -> str | None:
    wanted = os.getenv("FFMPEG_BIN")
    if wanted and shutil.which(wanted):
        return shutil.which(wanted)
    system = shutil.which("ffmpeg")
    if system:
        return system
    try:
        import imageio_ffmpeg  # bundles a static ffmpeg binary

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


FFMPEG = _find_ffmpeg()


def configure(secret: str, public_url: str, max_out_bytes: int) -> None:
    global PUBLIC_URL, MAX_OUT_BYTES, _SECRET
    _SECRET = hashlib.sha256(b"convert:" + secret.encode()).digest()
    PUBLIC_URL = public_url.rstrip("/")
    MAX_OUT_BYTES = max_out_bytes
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        for leftover in CACHE_DIR.glob("*.part*"):   # half-finished files from a previous run
            leftover.unlink(missing_ok=True)
        for leftover in CACHE_DIR.glob("*.src"):
            leftover.unlink(missing_ok=True)
    except OSError as exc:
        log.warning("Convert cache dir %s is not usable: %s", CACHE_DIR, exc)
    log.info("WebP/WebM converter: ffmpeg=%s, public url=%s", FFMPEG or "NOT FOUND", PUBLIC_URL or "none")


def ready() -> bool:
    return bool(FFMPEG and PUBLIC_URL and _SECRET)


def status_text() -> str:
    if not FFMPEG:
        return "off (ffmpeg not found: add imageio-ffmpeg to requirements.txt)"
    if not PUBLIC_URL:
        return "off (no public URL)"
    return f"on (ffmpeg: {os.path.basename(FFMPEG)}, max width {MAX_WIDTH}px, cache {CACHE_MAX_BYTES // MB} MB)"


# --------------------------------------------------------------------------- #
# Signed proxy URLs
# --------------------------------------------------------------------------- #
def _sign(src_url: str) -> str:
    return hmac.new(_SECRET, src_url.encode(), hashlib.sha256).hexdigest()[:24]


def proxy_url(src_url: str) -> str | None:
    """The public URL Telegram can open to get the converted MP4 of src_url."""
    if not ready() or len(src_url) > 700:
        return None
    token = base64.urlsafe_b64encode(src_url.encode()).decode().rstrip("=")
    return f"{PUBLIC_URL}/c/{_sign(src_url)}/{token}.mp4"


def decode_token(sig: str, name: str) -> str | None:
    """Reverse of proxy_url(); None if the signature does not match."""
    if not _SECRET:
        return None
    token = name[:-4] if name.endswith(".mp4") else name
    try:
        src = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode()
    except Exception:
        return None
    if not hmac.compare_digest(_sign(src), sig):
        return None
    return src


# --------------------------------------------------------------------------- #
# File type detection
# --------------------------------------------------------------------------- #
def sniff(head: bytes) -> str | None:
    """'gif' | 'mp4' | 'webm' | 'webp' from the first bytes of a file."""
    if head[:4] == b"GIF8":
        return "gif"
    if head[4:8] == b"ftyp":
        return "mp4"
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return "webm"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    return None


def webp_is_animated(head: bytes) -> bool:
    """Animated WebP always uses the extended 'VP8X' header whose flag byte has the animation bit (0x02)."""
    return len(head) > 20 and head[12:16] == b"VP8X" and bool(head[20] & 0x02)


# --------------------------------------------------------------------------- #
# Conversion (blocking code, always run in a thread)
# --------------------------------------------------------------------------- #
def _video_filter() -> str:
    # even width/height are required by yuv420p H.264; the comma inside min() must be escaped for ffmpeg
    return f"scale=trunc(min({MAX_WIDTH}\\,iw)/2)*2:-2:flags=bicubic,format=yuv420p"


def _encode_args() -> list[str]:
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", CRF, "-pix_fmt", "yuv420p",
            "-movflags", "+faststart", "-an", "-f", "mp4"]


def _read_err(path: str) -> str:
    try:
        with open(path, "rb") as fh:
            return fh.read(600).decode("utf-8", "ignore").strip().replace("\n", " | ")
    except OSError:
        return ""


def _run_ffmpeg(cmd: list[str], timeout: float) -> str | None:
    with tempfile.NamedTemporaryFile(prefix="ffmpeg-err-", delete=False) as errf:
        err_path = errf.name
    try:
        with open(err_path, "wb") as errf:
            try:
                proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                      stderr=errf, timeout=timeout)
            except subprocess.TimeoutExpired:
                return "ffmpeg_timeout"
        if proc.returncode != 0:
            log.info("ffmpeg failed (%s): %s", proc.returncode, _read_err(err_path))
            return "ffmpeg_failed"
        return None
    finally:
        try:
            os.unlink(err_path)
        except OSError:
            pass


def _video_to_mp4(src: Path, out: Path) -> str | None:
    cmd = [FFMPEG, "-nostdin", "-v", "error", "-y", "-i", str(src), "-map", "0:v:0", "-t", str(MAX_SECONDS),
           "-vf", _video_filter(), *_encode_args(), str(out)]
    return _run_ffmpeg(cmd, FFMPEG_TIMEOUT)


def _webp_to_mp4(src: Path, out: Path) -> str | None:
    """ffmpeg cannot reliably read animated WebP, so Pillow decodes the frames and pipes them to ffmpeg."""
    from PIL import Image

    try:
        im = Image.open(src)
        frames = getattr(im, "n_frames", 1)
        width, height = im.size
    except Exception:
        return "webp_unreadable"
    if frames < 2:
        return "webp_static"

    # Frame durations vary, MP4 wants a constant rate: use the greatest common divisor of all durations as the
    # tick (80 ms frames -> 12.5 fps) and repeat each frame as often as its duration needs.
    try:
        durations = []
        for index in range(frames):
            im.seek(index)
            durations.append(max(10, int(im.info.get("duration") or 100)))
    except Exception:
        return "webp_unreadable"
    tick_ms = math.gcd(*durations)
    min_tick = 1000 / WEBP_MAX_FPS
    if tick_ms < min_tick:
        tick_ms = int(min_tick)
    fps = 1000 / tick_ms
    max_frames = int(MAX_SECONDS * fps)

    scale = min(1.0, MAX_WIDTH / width)
    w, h = max(2, int(width * scale) // 2 * 2), max(2, int(height * scale) // 2 * 2)
    cmd = [FFMPEG, "-nostdin", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24",
           "-s", f"{w}x{h}", "-framerate", f"{fps:.4f}", "-i", "-",
           "-vf", "format=yuv420p", *_encode_args(), str(out)]

    with tempfile.NamedTemporaryFile(prefix="ffmpeg-err-", delete=False) as errf:
        err_path = errf.name
    deadline = time.monotonic() + FFMPEG_TIMEOUT
    result: str | None = None
    try:
        with open(err_path, "wb") as errf:
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=errf)
            try:
                written = 0
                for index in range(frames):
                    if time.monotonic() > deadline:
                        proc.kill()
                        result = "ffmpeg_timeout"
                        break
                    im.seek(index)
                    repeats = max(1, min(60, round(durations[index] / tick_ms)))
                    frame = im.convert("RGBA")
                    canvas = Image.new("RGBA", frame.size, (0, 0, 0, 255))
                    canvas.alpha_composite(frame)
                    rgb = canvas.convert("RGB")
                    if rgb.size != (w, h):
                        rgb = rgb.resize((w, h), Image.Resampling.BILINEAR)
                    raw = rgb.tobytes()
                    for _ in range(repeats):
                        proc.stdin.write(raw)
                        written += 1
                    if written >= max_frames:
                        break
                proc.stdin.close()
            except (BrokenPipeError, OSError):
                result = result or "ffmpeg_failed"
            except Exception:
                log.exception("WebP decoding failed")
                proc.kill()
                result = result or "webp_unreadable"
            try:
                code = proc.wait(timeout=max(5, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                code, result = -1, result or "ffmpeg_timeout"
        if result is None and code != 0:
            log.info("ffmpeg (webp) failed (%s): %s", code, _read_err(err_path))
            result = "ffmpeg_failed"
        return result
    finally:
        try:
            os.unlink(err_path)
        except OSError:
            pass


def convert_file(src: Path, out: Path, kind: str) -> str | None:
    """Convert src (kind = 'webm' | 'webp' | 'gif') to an MP4 at out. Returns None on success, else a reason."""
    if not FFMPEG:
        return "no_ffmpeg"
    if kind == "webp":
        return _webp_to_mp4(src, out)
    return _video_to_mp4(src, out)


# --------------------------------------------------------------------------- #
# Download + convert + cache
# --------------------------------------------------------------------------- #
def cache_path(src_url: str) -> Path:
    return CACHE_DIR / (hashlib.sha1(src_url.encode()).hexdigest() + ".mp4")


def _evict() -> None:
    """Delete the least recently used MP4s until the cache fits its size limit."""
    try:
        files = [(p, p.stat()) for p in CACHE_DIR.glob("*.mp4")]
    except OSError:
        return
    total = sum(st.st_size for _, st in files)
    for path, st in sorted(files, key=lambda item: item[1].st_mtime):
        if total <= CACHE_MAX_BYTES:
            break
        try:
            path.unlink()
            total -= st.st_size
        except OSError:
            pass


async def _download(session, src_url: str, dest: Path) -> tuple[str | None, str | None]:
    """Stream the original to disk. Returns (reason or None, detected kind)."""
    import aiohttp

    parsed = urlparse(src_url)
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
        "Referer": f"{parsed.scheme}://{parsed.netloc}/",
        "Accept": "*/*",
    }
    try:
        async with session.get(src_url, headers=headers, max_redirects=3,
                               timeout=aiohttp.ClientTimeout(total=DOWNLOAD_TIMEOUT)) as resp:
            if resp.status != 200:
                return f"http_{resp.status}", None
            if resp.content_length and resp.content_length > MAX_SRC_BYTES:
                return "source_too_big", None
            size = 0
            head = b""
            with open(dest, "wb") as fh:
                async for chunk in resp.content.iter_chunked(256 * 1024):
                    if not head:
                        head = chunk[:32]
                    size += len(chunk)
                    if size > MAX_SRC_BYTES:
                        return "source_too_big", None
                    fh.write(chunk)
    except asyncio.TimeoutError:
        return "download_timeout", None
    except Exception as exc:
        return f"download_{type(exc).__name__}", None
    kind = sniff(head)
    if kind is None:
        return "unknown_format", None
    return None, kind


async def _build(session, src_url: str, out: Path) -> tuple[Path | None, str]:
    global _sem
    if _sem is None:
        _sem = asyncio.Semaphore(CONCURRENCY)
    key = hashlib.sha1(src_url.encode()).hexdigest()
    src_tmp = CACHE_DIR / f"{key}.src"
    out_tmp = CACHE_DIR / f"{key}.part.mp4"
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        reason, kind = await _download(session, src_url, src_tmp)
        if reason:
            return None, reason
        if kind == "mp4":                    # already an MP4: just keep it
            os.replace(src_tmp, out)
            return out, "ok"
        async with _sem:
            reason = await asyncio.to_thread(convert_file, src_tmp, out_tmp, kind)
        if reason:
            return None, reason
        if not out_tmp.exists() or out_tmp.stat().st_size < 1024:
            return None, "empty_output"
        if out_tmp.stat().st_size > MAX_OUT_BYTES:
            return None, "output_too_big"
        os.replace(out_tmp, out)
        await asyncio.to_thread(_evict)
        return out, "ok"
    except Exception:
        log.exception("Conversion of %s crashed", src_url)
        return None, "error"
    finally:
        for leftover in (src_tmp, out_tmp):
            try:
                leftover.unlink(missing_ok=True)
            except OSError:
                pass


async def get_converted(session, src_url: str, wait: float = WAIT_SECONDS) -> tuple[Path | None, str]:
    """MP4 for src_url -> (path, 'ok') or (None, reason). Converts at most once; concurrent callers share the work."""
    out = cache_path(src_url)
    if out.exists():
        try:
            os.utime(out)                    # mark as recently used
        except OSError:
            pass
        return out, "ok"
    if _failed.get(src_url, 0) > time.monotonic():
        return None, "failed_recently"

    task = _inflight.get(src_url)
    if task is None:
        task = asyncio.create_task(_build(session, src_url, out))
        _inflight[src_url] = task

        def _done(t: asyncio.Task, url: str = src_url) -> None:
            _inflight.pop(url, None)
            if t.cancelled():
                return
            result = t.result() if not t.exception() else (None, "error")
            if result[0] is None:
                _failed[url] = time.monotonic() + FAIL_TTL
                if len(_failed) > 2000:
                    _failed.clear()

        task.add_done_callback(_done)
    try:
        return await asyncio.wait_for(asyncio.shield(task), wait)
    except asyncio.TimeoutError:
        return None, "timeout"               # the conversion keeps running; the next request finds it ready


def prefetch(session, src_urls: list[str]) -> None:
    """Start converting in the background so results are ready by the time somebody opens them."""
    for url in src_urls:
        if cache_path(url).exists() or url in _inflight:
            continue
        task = asyncio.create_task(get_converted(session, url, wait=WAIT_SECONDS * 2))
        _background.add(task)
        task.add_done_callback(_background.discard)
