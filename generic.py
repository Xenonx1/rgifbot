"""Pure helpers for scraping ANY gif site (no network, no third-party imports).

A "generic" source is just a search URL template. The bot opens it, then:
  1. collects direct .mp4 / .gif / .gifv links (and, when the converter is on, .webm / .webp) found in the page, and
  2. if that gives only a few, opens the thumbnail-card links (detail pages) and
     collects the main media file from each of them.
"""
import hashlib
import ipaddress
import re
from html import unescape
from urllib.parse import quote_plus, unquote, unquote_plus, urljoin, urlparse, urlunparse

from gifreels import slugify

# Absolute / protocol-relative links:  "https://cdn.x.com/a.mp4"  or  "//cdn.x.com/a.gif?x=1"
ABS_RE = re.compile(
    r"""["'(=\s,]((?:https?:)?//[^\s"'<>()]+?\.(?:mp4|gifv|gif|webm|webp)(?:\?[^\s"'<>()]*)?)(?=["')\s<>,;#])""",
    re.I,
)
# Relative links, only when quoted:  src="/media/a.mp4"  src="a.gif"
REL_RE = re.compile(
    r"""["'(=]((?:\.{0,2}/)?[\w%+~@.-]+(?:/[\w%+~@.-]+)*\.(?:mp4|gifv|gif|webm|webp)(?:\?[^\s"'<>()]*)?)(?=["')])""",
    re.I,
)
JUNK_PARTS = (
    "sprite", "logo", "icon", "avatar", "favicon", "banner", "/ads/", "adserver", "placeholder",
    "loading", "spinner", "button", "emoji", "flag", "pixel", "spacer", "blank", "track",
    "1x1", "beacon",
)
SKIP_PATHS = (
    "/tag/", "/tags", "/category", "/categories", "/search", "/page/", "/login", "/register",
    "/signup", "/sign-up", "/user/", "/users", "/about", "/contact", "/terms", "/privacy",
    "/dmca", "/2257", "/cdn-cgi/", "/feed", "/rss",
)
STATIC_EXT = (
    ".jpg", ".jpeg", ".png", ".webp", ".svg", ".css", ".js", ".ico", ".mp4", ".gif", ".gifv",
    ".webm", ".pdf", ".zip", ".xml", ".json", ".txt",
)

A_RE = re.compile(r"<a\b([^>]*)>(.*?)</a>", re.S | re.I)
HREF_RE = re.compile(r"""href=["']([^"']+)["']""", re.I)
TITLE_ATTR_RE = re.compile(r"""\btitle=["']([^"']*)["']""", re.I)
ALT_RE = re.compile(r"""\balt=["']([^"']*)["']""", re.I)
MEDIA_TAG_RE = re.compile(r"<(?:img|video|source)\b", re.I)
TAGS_RE = re.compile(r"<[^>]+>")
OG_TITLE_RE = re.compile(
    r"""<meta[^>]+property=["']og:title["'][^>]*content=["']([^"']*)["']"""
    r"""|<meta[^>]+content=["']([^"']*)["'][^>]*property=["']og:title["']""",
    re.I,
)
TITLE_TAG_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.S | re.I)


def build_url(template: str, query: str, page: int = 1) -> str:
    """Fill {q} (url-encoded words), {slug} (words-with-dashes) and {page} into a template."""
    return (
        template.replace("{slug}", slugify(query))
        .replace("{q}", quote_plus(query))
        .replace("{page}", str(page))
    )


def media_id(url: str) -> str:
    """Short stable id for a media URL (used as the inline result id)."""
    return hashlib.sha1(url.encode()).hexdigest()[:24]


def check_template(url: str) -> str | None:
    """Return an error message if the URL is not a usable source template, else None."""
    if len(url) > 300 or any(ch.isspace() for ch in url):
        return "The URL must be under 300 characters and contain no spaces."
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return "The URL must start with http:// or https://"
    if "{q}" not in url and "{slug}" not in url:
        return (
            "The URL must contain {q} (the search words) or {slug} (search-words-with-dashes), "
            "for example https://example.com/search?q={q}"
        )
    host = parsed.hostname.lower()
    if host == "localhost" or host.endswith((".local", ".internal")):
        return "Local addresses are not allowed."
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return None
    if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
        return "Local/private IP addresses are not allowed."
    return None


def host_of(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


def extract_media(html: str, base_url: str, convertible: bool = False) -> list[dict]:
    """Every direct media link in the page, in page order -> [{'url', 'kind'}].

    kind is 'gif' or 'mp4'; with convertible=True also 'webm' / 'webp' (the bot converts those to MP4).
    A .webm/.webp that sits next to an .mp4/.gif of the same name is dropped (it is the same clip).
    """
    text = html.replace("\\/", "/").replace("\\u002F", "/").replace("\\u0026", "&")
    hits: list[tuple[int, str]] = []
    for rx in (ABS_RE, REL_RE):
        hits.extend((m.start(1), m.group(1)) for m in rx.finditer(text))
    hits.sort()

    allowed = ("mp4", "gifv", "gif") + (("webm", "webp") if convertible else ())
    out: list[dict] = []
    seen: set[str] = set()
    for _, raw in hits:
        parsed = urlparse(urljoin(base_url, unescape(raw).strip()))
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            continue
        path = parsed.path
        lower = path.lower()
        ext = lower.rsplit(".", 1)[-1]
        if ext not in allowed or any(j in lower for j in JUNK_PARTS):
            continue
        if ext == "gifv":  # imgur-style: the real file is the .mp4 next to it
            path, ext = path[:-5] + ".mp4", "mp4"
        url = urlunparse((parsed.scheme, parsed.netloc, path, parsed.params, parsed.query, ""))
        if url not in seen:
            seen.add(url)
            out.append({"url": url, "kind": ext if ext in ("webm", "webp") else ("gif" if ext == "gif" else "mp4")})

    if convertible:
        direct = {u["url"].rsplit(".", 1)[0] for u in out if u["kind"] in ("gif", "mp4")}
        out = [u for u in out if u["kind"] in ("gif", "mp4") or u["url"].rsplit(".", 1)[0] not in direct]
    return out


def _clean(text: str) -> str:
    return " ".join(unescape(TAGS_RE.sub(" ", text)).split())[:100]


def detail_links(html: str, base_url: str) -> list[dict]:
    """Thumbnail-card links to pages on the same site -> [{'url', 'title'}] in page order."""
    base_host = host_of(base_url).removeprefix("www.")
    base_clean = base_url.split("#")[0]
    out: list[dict] = []
    seen: set[str] = set()
    for match in A_RE.finditer(html):
        attrs, inner = match.group(1), match.group(2)
        if not MEDIA_TAG_RE.search(inner):
            continue
        href = HREF_RE.search(attrs)
        if not href:
            continue
        parsed = urlparse(urljoin(base_url, unescape(href.group(1)).strip()))
        if parsed.scheme not in ("http", "https"):
            continue
        if (parsed.hostname or "").lower().removeprefix("www.") != base_host:
            continue
        path = parsed.path.lower()
        if path in ("", "/") or path.endswith(STATIC_EXT) or any(s in path for s in SKIP_PATHS):
            continue
        url = urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, parsed.query, ""))
        if url in seen or url == base_clean:
            continue
        seen.add(url)
        title_attr = TITLE_ATTR_RE.search(attrs)
        alt = ALT_RE.search(inner)
        title = (
            (title_attr.group(1) if title_attr and title_attr.group(1).strip() else "")
            or (alt.group(1) if alt and alt.group(1).strip() else "")
            or inner
        )
        out.append({"url": url, "title": _clean(title)})
    return out


def page_title(html: str) -> str:
    """og:title or <title>, with a trailing ' | Site name' removed."""
    og = OG_TITLE_RE.search(html)
    raw = (og.group(1) or og.group(2)) if og else ""
    if not raw:
        tag = TITLE_TAG_RE.search(html)
        raw = tag.group(1) if tag else ""
    text = _clean(raw)
    for sep in (" | ", " - ", " – ", " — ", " :: "):
        head = text.split(sep)[0].strip()
        if len(head) >= 4:
            text = head
    return text


def title_from_url(url: str, fallback: str = "GIF") -> str:
    """'.../hot-latina-dance_01.mp4' -> 'hot latina dance 01'; hash-like names -> fallback."""
    name = unquote(urlparse(url).path.rsplit("/", 1)[-1].rsplit(".", 1)[0])
    name = " ".join(re.sub(r"[-_.+]+", " ", name).split())
    letters = sum(ch.isalpha() for ch in name)
    if letters < 3 or (" " not in name and len(name) > 24):
        return fallback
    return name[:100]


# --------------------------------------------------------------------------- #
# Pagination without a {page} placeholder: follow the site's own "next" link
# --------------------------------------------------------------------------- #
LINK_TAG_RE = re.compile(r"<link\b[^>]*>", re.I)
REL_ATTR_RE = re.compile(r"""\brel=["']([^"']*)["']""", re.I)
CLASS_ATTR_RE = re.compile(r"""\bclass=["']([^"']*)["']""", re.I)
LABEL_ATTR_RE = re.compile(r"""\b(?:aria-label|title)=["']([^"']*)["']""", re.I)
NEXT_CLASS_RE = re.compile(r"(?:^|[\s_-])next(?:$|[\s_-])")
NEXT_WORD_RE = re.compile(r"\bnext\b")
NEXT_TEXTS = {
    "next", "next page", "next »", "next ›", "next >", "next →", "»", "›", ">", ">>", "→", "older",
    "older posts", "load more", "more", "show more", "next ▸", "next ▶",
}


def find_next_link(html: str, base_url: str) -> str | None:
    """URL of the 'next page' of a listing (rel=next, 'Next', '»', class 'next'...), or None."""
    base_host = host_of(base_url).removeprefix("www.")
    base_clean = base_url.split("#")[0]

    def usable(href: str | None) -> str | None:
        if not href or href.startswith(("#", "javascript:", "mailto:")):
            return None
        parsed = urlparse(urljoin(base_url, unescape(href).strip()))
        if parsed.scheme not in ("http", "https") or (parsed.hostname or "").lower().removeprefix("www.") != base_host:
            return None
        url = urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, parsed.query, ""))
        return None if url == base_clean else url

    # 1. <link rel="next" href="..."> in the head
    for tag in LINK_TAG_RE.findall(html):
        rel = REL_ATTR_RE.search(tag)
        if rel and "next" in rel.group(1).lower().split():
            href = HREF_RE.search(tag)
            found = usable(href.group(1) if href else None)
            if found:
                return found
    # 2. <a rel="next"> wins at once; otherwise the first link that is labelled like a "next" button
    fallback: str | None = None
    for match in A_RE.finditer(html):
        attrs, inner = match.group(1), match.group(2)
        href = HREF_RE.search(attrs)
        if not href:
            continue
        rel = REL_ATTR_RE.search(attrs)
        if rel and "next" in rel.group(1).lower().split():
            found = usable(href.group(1))
            if found:
                return found
        if fallback is not None:
            continue
        cls = CLASS_ATTR_RE.search(attrs)
        label = LABEL_ATTR_RE.search(attrs)
        is_next = (
            _clean(inner).lower() in NEXT_TEXTS
            or bool(cls and NEXT_CLASS_RE.search(cls.group(1).lower()))
            or bool(label and NEXT_WORD_RE.search(label.group(1).lower()))
        )
        if is_next:
            fallback = usable(href.group(1))
    return fallback


def is_safe_url(url: str) -> bool:
    """False for localhost / private IPs (the converter downloads URLs it found in web pages)."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or not host:
        return False
    if host == "localhost" or host.endswith((".local", ".internal")):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True
    return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast)


# --------------------------------------------------------------------------- #
# /addsource helper: turn a link copied from the browser into a template
# --------------------------------------------------------------------------- #
SEARCH_PARAMS = {
    "s", "q", "query", "search", "search_query", "search_text", "searchtext", "search_term", "searchterm",
    "keyword", "keywords", "k", "kw", "key", "term", "terms", "text", "find", "tag", "tags",
}
PAGE_PARAMS = {"page", "paged", "pg", "pagenum", "page_num", "pagenumber", "pageno"}
SEARCH_PATH_WORDS = {
    "search", "tag", "tags", "niche", "niches", "category", "categories", "cat", "label", "labels",
    "topic", "topics", "keyword", "keywords", "find", "s", "k",
}
PAGE_PATH_WORDS = {"page", "pages"}


def _norm(text: str) -> str:
    return re.sub(r"[\s_+-]+", " ", unquote_plus(text)).strip().casefold()


def make_template(raw: str, word: str | None = None) -> tuple[str | None, str]:
    """Link copied from the browser -> source template with {q}/{slug} and {page}.

    Returns (template, note). template is None when the search word could not be found; note then says what
    to do. `word` = the word that was searched on the site; it makes the match certain.
    A link that already contains {q} or {slug} is kept as it is.
    """
    url = raw.strip().replace("&amp;", "&").replace("\\&", "&").split("#")[0]
    if "://" not in url:
        url = "https://" + url
    match = re.match(r"(https?://[^/?]+)(/[^?]*)?(?:\?(.*))?$", url, re.I)
    if not match:
        return None, "That does not look like a web address. Copy it from the browser's address bar."
    host, path, query = match.group(1), match.group(2) or "", match.group(3) or ""
    parts = [p for p in query.split("&") if p]
    segs = path.split("/")
    word_norm = _norm(word) if word else None

    found_search = "{q}" in url or "{slug}" in url
    if not found_search:
        # 1. a ?name=value parameter
        for i, part in enumerate(parts):
            key, eq, value = part.partition("=")
            if not eq or not value or "{" in value:
                continue
            if (word_norm and _norm(value) == word_norm) or (not word_norm and key.lower() in SEARCH_PARAMS):
                parts[i] = f"{key}={{q}}"
                found_search = True
                break
    if not found_search:
        # 2. a word inside the path: /niche/anal/
        for i, seg in enumerate(segs):
            if not seg or "{" in seg:
                continue
            if word_norm:
                hit = _norm(seg) == word_norm
            else:
                hit = i > 0 and segs[i - 1].lower() in SEARCH_PATH_WORDS and not seg.isdigit()
            if hit:
                segs[i] = "{slug}"
                found_search = True
                break
    if not found_search:
        if word:
            return None, f"I could not find “{word}” in that link. Search for that word on the site and copy the link again."
        return None, (
            "I could not tell which part of the link is the search word.\n"
            "Add the word you searched at the end, for example:\n"
            "/addsource mysite <link> anal"
        )

    # paging: ?page=2  or  /page/2/
    if "{page}" not in url:
        done = False
        for i, part in enumerate(parts):
            key, eq, value = part.partition("=")
            if eq and key.lower() in PAGE_PARAMS and value.isdigit():
                parts[i] = f"{key}={{page}}"
                done = True
                break
        if not done:
            for i in range(len(segs) - 1):
                if segs[i].lower() in PAGE_PATH_WORDS and segs[i + 1].isdigit():
                    segs[i + 1] = "{page}"
                    break

    new_path = "/".join(segs) or ("/" if parts else "")
    template = host + new_path + ("?" + "&".join(parts) if parts else "")
    return template, "ok"
