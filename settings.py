"""Persistent bot settings: the list of source websites and the custom DNS servers.

Stored as JSON in SETTINGS_FILE. On first start (no file) the settings are seeded from the
BOT_SETTINGS environment variable (output of /export), else from built-in defaults.
"""
import ipaddress
import json
import logging
import os
import re
import tempfile
from typing import Iterable

from generic import check_template

log = logging.getLogger("gifreels-bot")

NAME_RE = re.compile(r"^[a-z0-9_-]{1,20}$")
MAX_SOURCES = 30
MAX_DNS = 4
BUILTIN = {"name": "gifreels", "type": "gifreels", "url": "", "enabled": True}
DNS_PRESETS = {
    "cf": ["1.1.1.1", "1.0.0.1"],
    "google": ["8.8.8.8", "8.8.4.4"],
    "quad9": ["9.9.9.9", "149.112.112.112"],
}


def parse_dns(values: Iterable[str]) -> tuple[list[str], str | None]:
    """['1.1.1.1,8.8.8.8', '9.9.9.9'] -> (['1.1.1.1', '8.8.8.8', '9.9.9.9'], None)."""
    out: list[str] = []
    for value in values:
        for token in re.split(r"[,\s]+", str(value).strip()):
            if not token:
                continue
            try:
                ip = ipaddress.ip_address(token)
            except ValueError:
                return [], f"“{token}” is not a valid IP address (example: 1.1.1.1)."
            if ip.is_loopback or ip.is_unspecified or ip.is_multicast:
                return [], f"{token} cannot be used as a DNS server."
            if str(ip) not in out:
                out.append(str(ip))
    if len(out) > MAX_DNS:
        return [], f"Use at most {MAX_DNS} DNS servers."
    return out, None


class Settings:
    def __init__(self, path: str) -> None:
        self.path = path
        self.sources: list[dict] = []
        self.dns: list[str] = []
        self._load()

    # ------------------------------------------------------------------ load/save
    def _load(self) -> None:
        data = None
        if os.path.exists(self.path):
            try:
                with open(self.path, encoding="utf-8") as fh:
                    data = json.load(fh)
            except (OSError, ValueError):
                log.warning("Could not read %s; ignoring it", self.path)
        if not isinstance(data, dict) and os.getenv("BOT_SETTINGS"):
            try:
                data = json.loads(os.environ["BOT_SETTINGS"])
            except ValueError:
                log.warning("BOT_SETTINGS is not valid JSON; ignoring it")
        if not isinstance(data, dict):
            data = {}

        if "sources" in data:
            self.sources = self._clean_sources(data["sources"])
        else:
            self.sources = [dict(BUILTIN)]

        raw_dns = data["dns"] if "dns" in data else os.getenv("DNS_SERVERS", "")
        if isinstance(raw_dns, str):
            raw_dns = [raw_dns]
        dns, err = parse_dns(raw_dns if isinstance(raw_dns, list) else [])
        if err:
            log.warning("Ignoring saved DNS servers: %s", err)
        self.dns = dns

    @staticmethod
    def _clean_sources(raw) -> list[dict]:
        out: list[dict] = []
        names: set[str] = set()
        for item in raw if isinstance(raw, list) else []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name", "")).lower()
            kind = item.get("type", "generic")
            url = str(item.get("url", ""))
            if not NAME_RE.match(name) or name in names or kind not in ("gifreels", "generic"):
                log.warning("Skipping invalid source %r", item)
                continue
            if kind == "generic" and check_template(url):
                log.warning("Skipping source %r: bad url", name)
                continue
            names.add(name)
            out.append({
                "name": name,
                "type": kind,
                "url": url if kind == "generic" else "",
                "enabled": bool(item.get("enabled", True)),
            })
        return out[:MAX_SOURCES]

    def save(self) -> bool:
        try:
            directory = os.path.dirname(self.path) or "."
            fd, tmp = tempfile.mkstemp(dir=directory, prefix=".settings-", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"sources": self.sources, "dns": self.dns}, fh, indent=2)
            os.replace(tmp, self.path)
            return True
        except OSError as exc:
            log.warning("Could not save settings: %s", exc)
            return False

    def export_json(self) -> str:
        return json.dumps({"sources": self.sources, "dns": self.dns}, separators=(",", ":"))

    # ------------------------------------------------------------------ sources
    def get(self, name: str) -> dict | None:
        return next((s for s in self.sources if s["name"] == name.lower()), None)

    def enabled_sources(self) -> list[dict]:
        return [s for s in self.sources if s["enabled"]]

    def add_source(self, name: str, url: str) -> str | None:
        """Returns an error message, or None on success."""
        name = name.lower()
        if not NAME_RE.match(name):
            return "Name: 1-20 characters, only a-z, 0-9, - and _."
        if self.get(name):
            return f"A source called “{name}” already exists. Delete it first with /delsource {name}."
        if len(self.sources) >= MAX_SOURCES:
            return f"At most {MAX_SOURCES} sources."
        err = check_template(url)
        if err:
            return err
        self.sources.append({"name": name, "type": "generic", "url": url, "enabled": True})
        self.save()
        return None

    def remove_source(self, name: str) -> bool:
        src = self.get(name)
        if not src:
            return False
        self.sources.remove(src)
        self.save()
        return True

    def toggle_source(self, name: str) -> bool | None:
        """Flip enabled/disabled. Returns the new state, or None if the source doesn't exist."""
        src = self.get(name)
        if not src:
            return None
        src["enabled"] = not src["enabled"]
        self.save()
        return src["enabled"]

    # ------------------------------------------------------------------ dns
    def set_dns(self, servers: list[str]) -> None:
        self.dns = list(servers)
        self.save()
