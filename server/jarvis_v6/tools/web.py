"""Web search and reading: SearXNG first, Tavily as the paid backup.

Why two engines: SearXNG is local, free and private but depends on upstream
engines that rate-limit a shared IP; Tavily answers when the metasearch layer is
having a bad day. The tool must never leave Jarvis silent because one of them
blinked, and must never spend money quietly — every call is counted in the usage
ledger (`search.searxng` / `search.tavily`, usd 0) so `/v1/usage` shows it, and
Tavily has a hard daily cap.

Rules kept from Section F: a 10-minute cache, a 4-second budget for SearXNG
before falling through, no result returned to the model longer than a snippet,
and a per-turn cap so a confused model cannot loop on a paid engine.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import time
from typing import Any, Optional
from urllib.parse import urljoin, urlparse

import httpx

from ..config import Settings
from ..errors import ToolError
from .base import ToolContext, ToolResult

logger = logging.getLogger("jarvis.tools.web")

SEARCH_TTL_S = 600.0
NEWS_TIME_RANGE = "week"  # SearXNG time_range for news: latest means this week
SEARXNG_TIMEOUT_S = 4.0
TAVILY_TIMEOUT_S = 6.0
READ_TIMEOUT_S = 8.0
READ_MAX_BYTES = 2 * 1024 * 1024
READ_MAX_CHARS = 6000
MAX_REDIRECTS = 3

KINDS = ("web", "news", "images")

_CACHE: dict[tuple[str, str, str], tuple[float, dict[str, Any]]] = {}
_TAVILY_DAY: dict[str, int] = {}
_BLOCKED_HOSTS = {"localhost", "metadata.google.internal", "metadata", "instance-data"}


def reset_cache() -> None:
    _CACHE.clear()
    _TAVILY_DAY.clear()


def _clip(text: Any, limit: int) -> str:
    value = " ".join(str(text or "").split())
    return value if len(value) <= limit else value[: limit - 1].rstrip() + "\u2026"


def _today() -> str:
    return time.strftime("%Y-%m-%d")


def _count(day: str) -> int:
    return _TAVILY_DAY.get(day, 0)


def _record(ctx: ToolContext, kind: str, query: str) -> None:
    """Count the call, never the key. usd stays 0: both engines are free here."""
    try:
        ctx.db.add_usage(ctx.device_id, kind, characters=len(query))
    except Exception:  # noqa: BLE001 - a ledger write must never fail a search
        logger.debug("usage write failed for %s", kind)


def _guard_turn(ctx: ToolContext, limit: int) -> None:
    used = ctx.counters.get("web.search", 0)
    if used >= limit:
        raise ToolError(
            "tool_limit_reached",
            f"I've already searched {used} times this turn. Tell me what to narrow and I'll look once more.",
        )
    ctx.counters["web.search"] = used + 1


# ------------------------------------------------------------------ engines
async def _searxng(settings: Settings, query: str, kind: str, n: int) -> list[dict[str, Any]]:
    params: dict[str, Any] = {"q": query, "format": "json", "safesearch": "0"}
    if kind == "news":
        params["categories"] = "news"
        # The engine's own recency window. Bing-news rows carry no date at all,
        # so "latest news" has to be constrained at the source or it is a guess
        # (BUG-24); a week is the honest meaning of "the latest".
        params["time_range"] = NEWS_TIME_RANGE
    elif kind == "images":
        params["categories"] = "images"
    client = httpx.AsyncClient(timeout=SEARXNG_TIMEOUT_S)
    try:
        response = await client.get(f"{settings.searxng_url.rstrip('/')}/search", params=params)
    finally:
        await client.aclose()
    if response.status_code != 200:
        raise ToolError("upstream_unavailable", f"Local search answered {response.status_code}.")
    try:
        payload = response.json()
    except ValueError as exc:
        raise ToolError("upstream_unavailable", "Local search did not return JSON.") from exc
    results: list[dict[str, Any]] = []
    for item in (payload.get("results") or [])[:n]:
        url = item.get("url") or ""
        if not url:
            continue
        entry = {
            "title": _clip(item.get("title") or url, 140),
            "url": url,
            "snippet": _clip(item.get("content"), 320),
            "source": _clip(item.get("engine") or "searxng", 40),
        }
        # News results carry a date; dropping it is why "latest news" once
        # answered with a 2009 Wikinews story (BUG-24).
        published = (
            item.get("publishedDate")
            or item.get("published_date")
            or item.get("published")
            or item.get("date")
        )
        if published:
            entry["published"] = _clip(published, 40)
        image = item.get("img_src") or item.get("thumbnail_src")
        if kind == "images" and image:
            entry["image"] = image
        results.append(entry)
    return results


async def _tavily(settings: Settings, query: str, kind: str, n: int) -> list[dict[str, Any]]:
    key = settings.tavily_key
    if not key:
        raise ToolError("not_configured", "The backup search isn't set up on the server.")
    day = _today()
    if _count(day) >= settings.tavily_daily_cap:
        raise ToolError(
            "tool_limit_reached",
            "I've used the backup search as much as I'm allowed today.",
            retry_after_s=3600,
        )
    body: dict[str, Any] = {
        "query": query,
        "max_results": max(1, min(n, 10)),
        "search_depth": "basic",
        "include_answer": False,
        "include_images": kind == "images",
    }
    client = httpx.AsyncClient(timeout=TAVILY_TIMEOUT_S)
    try:
        response = await client.post(
            "https://api.tavily.com/search",
            json=body,
            headers={"Authorization": f"Bearer {key}"},
        )
        if response.status_code in (401, 403):
            # Older Tavily endpoints take the key in the body; the header form is
            # current. Try once, and never log either form.
            body["api_key"] = key
            response = await client.post("https://api.tavily.com/search", json=body)
    finally:
        await client.aclose()
    if response.status_code != 200:
        raise ToolError("upstream_unavailable", f"Backup search answered {response.status_code}.")
    _TAVILY_DAY[day] = _count(day) + 1
    try:
        payload = response.json()
    except ValueError as exc:
        raise ToolError("upstream_unavailable", "Backup search did not return JSON.") from exc
    results: list[dict[str, Any]] = []
    for item in (payload.get("results") or [])[:n]:
        url = item.get("url") or ""
        if not url:
            continue
        entry = {
            "title": _clip(item.get("title") or url, 140),
            "url": url,
            "snippet": _clip(item.get("content"), 320),
            "source": "tavily",
        }
        published = item.get("published_date") or item.get("publishedDate")
        if published:
            entry["published"] = _clip(published, 40)
        results.append(entry)
    for image in (payload.get("images") or [])[: max(0, n - len(results))]:
        results.append({"title": "image", "url": image, "snippet": "", "source": "tavily", "image": image})
    return results


async def web_search(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    query = str(args.get("query") or "").strip()
    if not query:
        raise ToolError("invalid_arguments", "I need something to search for.")
    kind = str(args.get("kind") or "web")
    if kind not in KINDS:
        raise ToolError("invalid_arguments", f"Search kind must be one of {', '.join(KINDS)}.")
    n = max(1, min(int(args.get("n") or 6), 10))
    settings = ctx.upstream.settings
    _guard_turn(ctx, settings.search_max_per_turn)

    cache_key = (kind, query.lower(), str(n))
    hit = _CACHE.get(cache_key)
    if hit and time.time() - hit[0] < SEARCH_TTL_S:
        data = dict(hit[1])
        data["cached"] = True
        data["age_s"] = round(time.time() - hit[0], 1)
        return ToolResult(ok=True, data=data)

    engine = "searxng"
    note = ""
    try:
        results = await _searxng(settings, query, kind, n)
    except (ToolError, httpx.HTTPError) as exc:
        results = []
        note = f"local search unavailable ({_clip(exc, 80)})"
    _record(ctx, "search.searxng", query)
    if not results:
        results = await _tavily(settings, query, kind, n)
        _record(ctx, "search.tavily", query)
        engine = "tavily"
        note = note or "local search returned nothing"

    data = {
        "query": query,
        "kind": kind,
        "engine": engine,
        "results": results,
        "count": len(results),
        "cached": False,
    }
    if kind == "news" and engine == "searxng":
        data["time_range"] = NEWS_TIME_RANGE
    if note:
        data["note"] = note
    if not results:
        raise ToolError("upstream_unavailable", "Neither search engine returned anything for that.")
    _CACHE[cache_key] = (time.time(), data)
    return ToolResult(ok=True, data=data)


# ------------------------------------------------------------------- reading
def _is_public_ip(value: str) -> bool:
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global


async def assert_public_url(url: str) -> str:
    """SSRF guard: http(s), a real host, and every resolved address global.

    Resolves rather than pattern-matching, because `127.0.0.1.nip.io` and a
    DNS name pointing at 169.254.169.254 both pass a string check.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ToolError("invalid_arguments", "I can only read http and https pages.")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ToolError("invalid_arguments", "That link has no host.")
    if host in _BLOCKED_HOSTS or host.endswith((".local", ".internal", ".localhost")):
        raise ToolError("permission_denied", "That address is on the local network, so I won't fetch it.")
    try:
        ipaddress.ip_address(host)
        literal = True
    except ValueError:
        literal = False
    if literal:
        if not _is_public_ip(host):
            raise ToolError("permission_denied", "That address is private, so I won't fetch it.")
        return url
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, parsed.port or 443, type=0)
    except OSError as exc:
        raise ToolError("upstream_unavailable", f"I couldn't resolve {host}.") from exc
    for info in infos:
        address = info[4][0]
        if not _is_public_ip(address):
            raise ToolError("permission_denied", "That link points at a private address, so I won't fetch it.")
    return url


class _Extractor:
    """Tiny readability pass: title, paragraphs, headings, list items, links."""

    def __init__(self) -> None:
        self.title = ""
        self.parts: list[str] = []
        self.links: list[tuple[str, str]] = []
        self._skip = 0
        self._in_title = False
        self._href: Optional[str] = None
        self._link_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        if tag in ("script", "style", "noscript", "svg", "template", "nav", "footer"):
            self._skip += 1
        elif tag == "title":
            self._in_title = True
        elif tag == "a":
            href = dict(attrs).get("href")
            self._href = href
            self._link_text = []
        elif tag in ("p", "h1", "h2", "h3", "li", "blockquote", "td", "pre", "br"):
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "noscript", "svg", "template", "nav", "footer"):
            self._skip = max(0, self._skip - 1)
        elif tag == "title":
            self._in_title = False
        elif tag == "a" and self._href:
            label = _clip(" ".join(self._link_text), 60)
            if label and len(self.links) < 12:
                self.links.append((label, self._href))
            self._href = None

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
        if self._skip:
            return
        text = " ".join(data.split())
        if text:
            self.parts.append(text + " ")
            if self._href:
                self._link_text.append(text)


def extract_readable(html: str, base_url: str) -> dict[str, Any]:
    import html as html_module
    from html.parser import HTMLParser

    # _Extractor first in the MRO: HTMLParser defines no-op handlers of the same
    # names, and with the order reversed those no-ops would win and every page
    # would come back empty.
    class _Parser(_Extractor, HTMLParser):
        def __init__(self) -> None:
            HTMLParser.__init__(self, convert_charrefs=True)
            _Extractor.__init__(self)

    parser = _Parser()
    try:
        parser.feed(html)
    except Exception:  # noqa: BLE001 - malformed HTML still yields the text we got
        pass
    text = " ".join("".join(parser.parts).split())
    links = []
    for label, href in parser.links:
        if href.startswith(("http://", "https://")):
            absolute = href
        elif href.startswith("/"):
            absolute = urljoin(base_url, href)
        else:
            continue
        links.append({"text": html_module.unescape(label), "url": absolute})
    return {
        "title": _clip(html_module.unescape(parser.title), 160),
        "text": text[:READ_MAX_CHARS],
        "truncated": len(text) > READ_MAX_CHARS,
        "links": links[:12],
    }


async def web_read(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    url = str(args.get("url") or "").strip()
    if not url:
        raise ToolError("invalid_arguments", "I need a link to read.")
    await assert_public_url(url)
    client = httpx.AsyncClient(timeout=READ_TIMEOUT_S, follow_redirects=False)
    try:
        current = url
        for _ in range(MAX_REDIRECTS + 1):
            response = await client.get(
                current, headers={"User-Agent": "JarvisV7/0.1 (+personal assistant)"}
            )
            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("location")
                if not location:
                    raise ToolError("upstream_unavailable", "That link redirected nowhere.")
                current = urljoin(current, location)
                await assert_public_url(current)
                continue
            break
        if response.status_code >= 400:
            raise ToolError("upstream_unavailable", f"That page answered {response.status_code}.")
        ctype = (response.headers.get("content-type") or "").lower()
        if not any(token in ctype for token in ("text/html", "text/plain", "application/xhtml")):
            raise ToolError("not_supported", "That link isn't a text page I can read.")
        body = response.content[:READ_MAX_BYTES]
    finally:
        await client.aclose()
    encoding = response.encoding or "utf-8"
    html = body.decode(encoding, errors="replace")
    if "text/plain" in ctype:
        text = " ".join(html.split())[:READ_MAX_CHARS]
        return ToolResult(
            ok=True,
            data={
                "url": current,
                "title": "",
                "text": text,
                "truncated": len(html) > READ_MAX_CHARS,
                "links": [],
                "source": "web.read",
            },
        )
    extracted = extract_readable(html, current)
    if not extracted["text"]:
        raise ToolError("not_supported", "That page has no readable text in it.")
    extracted.update({"url": current, "source": "web.read"})
    return ToolResult(ok=True, data=extracted)
