"""Source sites, their on/off selection, DNS-over-HTTPS, and a generic MP4 extractor."""
import ipaddress
import json
import logging
import os
import re
import socket
import time
from html import unescape
from urllib.parse import urljoin, urlsplit

import aiohttp
from aiohttp.abc import AbstractResolver
from aiohttp.resolver import ThreadedResolver

log = logging.getLogger("sources")

BUILTIN = "gifreels"
CONFIG_FILE = "config.json"
DNS_PRESETS = {
    "system": "",
    "cloudflare": "https://cloudflare-dns.com/dns-query",
    "google": "https://dns.google/resolve",
    "adguard": "https://dns.adguard-dns.com/resolve",
}


def load_config() -> dict:
    """config.json first, then the SITES_CONFIG env var (survives Render redeploys)."""
    cfg = {"sites": {}, "enabled": [BUILTIN], "dns": "system"}
    try:
        if os.path.exists(CONFIG_FILE):
            with open(CONFIG_FILE) as fh:
                cfg.update(json.load(fh))
        elif os.getenv("SITES_CONFIG"):
            cfg.update(json.loads(os.environ["SITES_CONFIG"]))
    except (OSError, ValueError):
        log.exception("Bad config; using defaults")
    return cfg


CONFIG = load_config()


def save_config() -> None:
    try:
        with open(CONFIG_FILE, "w") as fh:
            json.dump(CONFIG, fh)
    except OSError:
        log.exception("Could not save config")


def all_sites() -> list[str]:
    return [BUILTIN, *CONFIG["sites"]]


def enabled_sites() -> list[str]:
    return [s for s in all_sites() if s in CONFIG["enabled"]] or [BUILTIN]


def valid_template(url: str) -> bool:
    parts = urlsplit(url)
    host = parts.hostname or ""
    if parts.scheme != "https" or "." not in host or not ("{q}" in url or "{slug}" in url):
        return False
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        return True


class DohResolver(AbstractResolver):
    """Resolves names through the DNS-over-HTTPS server chosen with /dns."""

    def __init__(self) -> None:
        self.system = ThreadedResolver()
        self.session: aiohttp.ClientSession | None = None
        self.cache: dict = {}

    async def resolve(self, host, port=0, family=socket.AF_INET):
        server = DNS_PRESETS.get(CONFIG["dns"], CONFIG["dns"])
        if not server or host == urlsplit(server).hostname:
            return await self.system.resolve(host, port, family)

        key = (server, host)
        expires, ips = self.cache.get(key, (0, []))
        if time.monotonic() > expires:
            if self.session is None:
                self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=4))
            try:
                async with self.session.get(
                    server, params={"name": host, "type": "A"},
                    headers={"Accept": "application/dns-json"},
                ) as resp:
                    data = await resp.json(content_type=None)
                ips = [
                    a["data"] for a in data.get("Answer", [])
                    if a.get("type") == 1 and ipaddress.ip_address(a["data"]).is_global
                ]
            except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
                raise OSError(f"DNS lookup failed for {host}: {exc}") from exc
            if not ips:
                raise OSError(f"DNS returned no address for {host}")
            self.cache[key] = (time.monotonic() + 300, ips)

        return [
            {"hostname": host, "host": ip, "port": port, "family": socket.AF_INET,
             "proto": 0, "flags": socket.AI_NUMERICHOST}
            for ip in ips
        ]

    async def close(self) -> None:
        if self.session:
            await self.session.close()


MP4_ATTR_RE = re.compile(r'(?:src|data-src|data-mp4|href|content)=["\']([^"\']+?\.mp4(?:\?[^"\']*)?)["\']', re.I)
MP4_URL_RE = re.compile(r'https://[^\s"\'<>\\]+?\.mp4(?:\?[^\s"\'<>\\]*)?', re.I)
THUMB_LINK_RE = re.compile(r'<a\b[^>]*?href=["\']([^"\'#]+)["\'][^>]*>(?:(?!</a>).)*?<img\b', re.S | re.I)


def find_mp4s(html: str, base: str) -> list[str]:
    """Every distinct https MP4 URL mentioned in a page, in page order."""
    html = unescape(html.replace("\\/", "/"))
    urls = [urljoin(base, u) for u in MP4_ATTR_RE.findall(html)] + MP4_URL_RE.findall(html)
    return list(dict.fromkeys(u for u in urls if u.startswith("https://")))


def find_detail_links(html: str, base: str, limit: int = 12) -> list[str]:
    """Same-site thumbnail links, for sites whose listing has no MP4 URLs."""
    host = urlsplit(base).hostname
    links = (urljoin(base, unescape(u)) for u in THUMB_LINK_RE.findall(html))
    return list(dict.fromkeys(u for u in links if urlsplit(u).hostname == host))[:limit]
