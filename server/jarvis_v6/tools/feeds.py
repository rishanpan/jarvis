"""Feed tools: weather, news, flights, map, calendar.

Rules these all obey, from Section F §3 and §4:

* lazy only, no background poller except the timer;
* last good data is served with `stale: true` and an age, never blanked;
* a missing measurement is `null`, never `0`;
* every upstream has a TTL that keeps it inside a free tier.
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
import xml.etree.ElementTree as ET
from typing import Any, Optional

from ..errors import ToolError
from .base import ToolContext, ToolResult
from .resistor_code import format_ohms  # noqa: F401  (re-exported for scripts)

logger = logging.getLogger("jarvis.tools.feeds")

OPEN_METEO = "https://api.open-meteo.com/v1/forecast"

PLACES = {
    "the_hague": {"label": "The Hague", "lat": 52.0705, "lon": 4.3007},
    "delft": {"label": "Delft", "lat": 52.0116, "lon": 4.3571},
}
DEFAULT_PLACE = "the_hague"

# Last good reading per (tool, place), so a failed refresh still paints.
_LAST_GOOD: dict[str, tuple[dict[str, Any], float]] = {}

NEWS_FEEDS = (
    ("NOS", "https://feeds.nos.nl/nosnieuwsalgemeen"),
    ("BBC", "https://feeds.bbci.co.uk/news/world/rss.xml"),
    ("Guardian", "https://www.theguardian.com/world/rss"),
    ("Hacker News", "https://hnrss.org/frontpage"),
)

WMO = {
    0: "Clear", 1: "Mostly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Freezing fog", 51: "Light drizzle", 53: "Drizzle",
    55: "Heavy drizzle", 61: "Light rain", 63: "Rain", 65: "Heavy rain",
    71: "Light snow", 73: "Snow", 75: "Heavy snow", 80: "Showers",
    81: "Showers", 82: "Heavy showers", 95: "Thunderstorm",
    96: "Storm with hail", 99: "Storm with hail",
}


def describe(code: Any) -> str:
    try:
        return WMO.get(int(code), "Unknown")
    except (TypeError, ValueError):
        return "Unknown"


def _remember(key: str, data: dict[str, Any]) -> None:
    _LAST_GOOD[key] = (data, time.time())


def _stale(key: str, reason: str) -> Optional[ToolResult]:
    entry = _LAST_GOOD.get(key)
    if not entry:
        return None
    data, fetched = entry
    return ToolResult(ok=True, data=dict(data), stale=True, age_s=round(time.time() - fetched, 1))


def reset_cache() -> None:
    _LAST_GOOD.clear()


# --------------------------------------------------------------------------- weather
async def weather_now(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    place_key = str(args.get("place") or DEFAULT_PLACE)
    place = PLACES.get(place_key) or PLACES[DEFAULT_PLACE]
    if ctx.upstream.settings.mock_upstream:
        stale = _stale(f"weather:{place_key}", "offline")
        if stale:
            return stale
        raise ToolError("not_configured", "The weather service isn't reachable from this offline run.")

    params = {
        "latitude": place["lat"],
        "longitude": place["lon"],
        "current": "temperature_2m,apparent_temperature,relative_humidity_2m,wind_speed_10m,weather_code",
        "hourly": "temperature_2m,precipitation_probability",
        "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max",
        "timezone": "Europe/Amsterdam",
        "forecast_days": 3,
    }
    from urllib.parse import urlencode

    try:
        response = await ctx.upstream.request(
            "GET", f"{OPEN_METEO}?{urlencode(params)}", name="open-meteo", timeout=6.0
        )
    except ToolError:
        stale = _stale(f"weather:{place_key}", "upstream")
        if stale:
            return stale
        raise
    if response.status_code >= 400:
        stale = _stale(f"weather:{place_key}", "upstream")
        if stale:
            return stale
        raise ToolError("upstream_unavailable", "The weather service refused that request.", safe_to_retry=True)

    payload = response.json()
    current = payload.get("current") or {}
    daily = payload.get("daily") or {}
    hourly = payload.get("hourly") or {}

    temps = daily.get("temperature_2m_max") or []
    lows = daily.get("temperature_2m_min") or []
    rain = daily.get("precipitation_probability_max") or []
    days = []
    for index, day in enumerate((daily.get("time") or [])[:3]):
        days.append(
            {
                "date": day,
                "high_c": temps[index] if index < len(temps) else None,
                "low_c": lows[index] if index < len(lows) else None,
                "rain_chance": rain[index] if index < len(rain) else None,
            }
        )

    next_hours = []
    stamps = hourly.get("time") or []
    for index, stamp in enumerate(stamps):
        if len(next_hours) >= 6:
            break
        if stamp <= (current.get("time") or ""):
            continue
        next_hours.append(
            {
                "time": stamp,
                "temp_c": (hourly.get("temperature_2m") or [None] * (index + 1))[index],
                "rain_chance": (hourly.get("precipitation_probability") or [None] * (index + 1))[index],
            }
        )

    data = {
        "place": place["label"],
        "condition": describe(current.get("weather_code")),
        "temperature_c": current.get("temperature_2m"),
        "feels_like_c": current.get("apparent_temperature"),
        "humidity": current.get("relative_humidity_2m"),
        "wind_kmh": current.get("wind_speed_10m"),
        "days": days,
        "hours": next_hours,
        "observed_at": current.get("time"),
    }
    _remember(f"weather:{place_key}", data)
    return ToolResult(ok=True, data=data)


# --------------------------------------------------------------------------- news
def _parse_rss(raw: bytes, limit: int = 6) -> list[dict[str, Any]]:
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return []
    items = root.findall(".//item")
    if not items:
        items = root.findall(".//{http://www.w3.org/2005/Atom}entry")
    out = []
    for item in items[:limit]:
        title = (item.findtext("title") or item.findtext("{http://www.w3.org/2005/Atom}title") or "").strip()
        link = (item.findtext("link") or "").strip()
        if not link:
            link_el = item.find("{http://www.w3.org/2005/Atom}link")
            link = (link_el.get("href") if link_el is not None else "") or ""
        published = (
            item.findtext("pubDate")
            or item.findtext("{http://www.w3.org/2005/Atom}updated")
            or ""
        ).strip()
        if title:
            out.append({"title": title[:200], "link": link, "published": published})
    return out


async def news_headlines(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    limit = int(args.get("limit") or 6)
    if ctx.upstream.settings.mock_upstream:
        stale = _stale("news", "offline")
        if stale:
            return stale
        raise ToolError("not_configured", "The news feeds aren't reachable from this offline run.")

    last_error = ""
    for source, url in NEWS_FEEDS:
        try:
            response = await ctx.upstream.request("GET", url, name="rss", timeout=6.0, retry=False)
        except ToolError as exc:
            last_error = exc.message
            continue
        if response.status_code >= 400:
            last_error = f"HTTP {response.status_code}"
            continue
        items = _parse_rss(response.content, limit)
        if items:
            data = {"source": source, "headlines": items}
            _remember("news", data)
            return ToolResult(ok=True, data=data)
        last_error = "empty feed"
    stale = _stale("news", last_error)
    if stale:
        return stale
    raise ToolError("upstream_unavailable", "None of the news feeds answered just now.", safe_to_retry=True)


# -------------------------------------------------------------- news briefing
# A briefing is several feeds merged, not the first one that answers, so the
# same story from NOS and the BBC has to collapse and every item keeps the
# source it actually came from. Nothing here is ever generated: an item is in
# the list because a feed carried it.
BRIEFING_FRESHNESS_S = 6 * 3600
TITLE_STOPWORDS = frozenset(
    "the a an and or of to in on for at by with from as is are was were be been it its this that "
    "after before over under new says say said".split()
)


def configured_feeds(settings: Any) -> tuple[tuple[str, str], ...]:
    """`JARVIS_NEWS_FEEDS="NOS=https://...,BBC=https://..."`, else the defaults."""
    raw = (getattr(settings, "news_feeds", "") or "").strip()
    if not raw:
        return NEWS_FEEDS
    feeds: list[tuple[str, str]] = []
    for part in raw.split(","):
        name, _, url = part.partition("=")
        name, url = name.strip(), url.strip()
        if name and url.startswith(("http://", "https://")):
            feeds.append((name, url))
    return tuple(feeds) or NEWS_FEEDS


def parse_published(text: str) -> Optional[float]:
    """RFC822 (RSS) or ISO 8601 (Atom) to an epoch, or None if it won't parse.

    Unknown is `None`, never `time.time()`: an undated item must not be able to
    look fresh, because that would be the one fabrication this tool can make.
    """
    raw = str(text or "").strip()
    if not raw:
        return None
    from datetime import datetime, timezone
    from email.utils import parsedate_to_datetime

    try:
        moment = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        moment = None
    if moment is not None:
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.timestamp()
    candidate = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        moment = datetime.fromisoformat(candidate)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def _title_tokens(title: str) -> set[str]:
    words = {word for word in str(title or "").lower().replace("—", " ").split() if word}
    cleaned = {word.strip(".,:;!?\"'()[]") for word in words}
    return {word for word in cleaned if word and word not in TITLE_STOPWORDS and len(word) > 1}


def titles_match(left: str, right: str, threshold: float = 0.6) -> bool:
    """Same story, different headline: enough shared content words.

    The ratio is over the smaller title, so "Storm hits Delft" and "Storm hits
    Delft: schools shut" match while "Delft" alone does not swallow the feed.
    """
    a, b = _title_tokens(left), _title_tokens(right)
    if not a or not b:
        return False
    shared = len(a & b)
    return shared / min(len(a), len(b)) >= threshold


def _dated_item(title: str, link: str, published: str, source: str, now: float,
                 window_s: float) -> dict[str, Any]:
    from datetime import datetime, timezone

    stamp = parse_published(published)
    age = round(now - stamp, 1) if stamp is not None else None
    return {
        "title": title,
        "link": link,
        "source": source,
        "published": published,
        "published_at": (
            datetime.fromtimestamp(stamp, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
            if stamp is not None else None
        ),
        "age_s": age,
        "fresh": bool(age is not None and age <= window_s),
    }


def _relabel_ages(data: dict[str, Any], window_s: float, now: float) -> dict[str, Any]:
    """Re-age every item, so a cached briefing is honest about being old."""
    from datetime import datetime, timezone

    refreshed = dict(data)
    items = []
    for item in data.get("items") or []:
        copy = dict(item)
        stamp = parse_published(copy.get("published") or "")
        age = round(now - stamp, 1) if stamp is not None else None
        copy["age_s"] = age
        copy["fresh"] = bool(age is not None and age <= window_s)
        copy["published_at"] = (
            datetime.fromtimestamp(stamp, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
            if stamp is not None else None
        )
        items.append(copy)
    refreshed["items"] = items
    refreshed["count"] = len(items)
    refreshed["freshness_window_s"] = window_s
    return refreshed


async def news_briefing(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """A19: one briefing from every configured feed, deduped, dated, honest."""
    limit = max(1, min(int(args.get("limit") or 8), 20))
    hours = max(1, min(int(args.get("freshness_hours") or 6), 48))
    window_s = hours * 3600
    if ctx.upstream.settings.mock_upstream:
        stale = _stale("news.briefing", "offline")
        if stale:
            stale.data = _relabel_ages(stale.data, window_s, time.time())
            return stale
        raise ToolError("not_configured", "The news feeds aren't reachable from this offline run.")

    feeds = configured_feeds(ctx.upstream.settings)
    now = time.time()
    items: list[dict[str, Any]] = []
    answered: list[str] = []
    errors: list[str] = []
    for source, url in feeds:
        try:
            response = await ctx.upstream.request("GET", url, name="rss", timeout=6.0, retry=False)
        except ToolError as exc:
            errors.append(f"{source}: {exc.message}")
            continue
        if response.status_code >= 400:
            errors.append(f"{source}: HTTP {response.status_code}")
            continue
        parsed = _parse_rss(response.content, limit * 2)
        if not parsed:
            errors.append(f"{source}: empty feed")
            continue
        answered.append(source)
        for entry in parsed:
            item = _dated_item(entry["title"], entry["link"], entry["published"], source, now, window_s)
            duplicate = next(
                (kept for kept in items if titles_match(kept["title"], item["title"])), None
            )
            if duplicate is not None:
                if duplicate["source"] != source:
                    duplicate.setdefault("also_in", []).append(source)
                continue
            items.append(item)

    if not items:
        stale = _stale("news.briefing", "; ".join(errors) or "no feed answered")
        if stale:
            stale.data = _relabel_ages(stale.data, window_s, time.time())
            return stale
        raise ToolError(
            "upstream_unavailable", "None of the news feeds answered just now.", safe_to_retry=True
        )

    # Dated stories first, newest first; an undated story sorts last and is
    # labelled not-fresh rather than being given a made-up timestamp.
    items.sort(key=lambda item: (item["age_s"] is None, item["age_s"] or 0.0))
    items = items[:limit]
    data = {
        "items": items,
        "count": len(items),
        "sources": answered,
        "source_errors": errors,
        "freshness_window_s": window_s,
        "observed_at": int(now),
    }
    _remember("news.briefing", data)
    return ToolResult(ok=True, data=data)


# --------------------------------------------------------------------------- flights
# Source: adsb.lol's open ADS-B API, with adsb.fi as the second opinion. Both are
# free, keyless and community-run, and both speak the ADS-B Exchange field names,
# so one parser reads either. OpenSky is deliberately *not* used: its terms want a
# prior written agreement for a live product, which is why this tool shipped
# switched off and why B1-011 could only ever be BLOCKED. The licence question
# went with the source, so the tool is on unless an operator turns it off.
ADSB_POINT = "https://api.adsb.lol/v2/point/{lat:.4f}/{lon:.4f}/{radius_nm:d}"
ADSB_FI_POINT = "https://opendata.adsb.fi/api/v2/lat/{lat:.4f}/lon/{lon:.4f}/dist/{radius_nm:d}"
FLIGHTS_SOURCES = (("adsb.lol", ADSB_POINT), ("adsb.fi", ADSB_FI_POINT))
# Two sources, each bounded, and the total stays inside the registry's 6 s guard
# and the row's 8.5 s first-audio budget: a live answer takes ~0.3 s, and a dead
# source costs 2.5 s, not the whole turn.
FLIGHTS_SOURCE_TIMEOUT_S = 2.5
# adsb.lol's terms (API openapi.json, read 23:40 W39): keyless traffic is metered
# at 500 requests/day per IP and the operators ask automated clients to use the
# optional key; a free key raises it to 1000/day. Attribution is ODbL 1.0.
# Attribution follows the source that answered: adsb.lol publishes under ODbL 1.0
# (its own openapi.json says so), adsb.fi's terms could not be read from this box,
# so naming it plainly is the honest string until that changes. A row never sees
# the difference; a reader does.
FLIGHTS_ATTRIBUTION = {
    "adsb.lol": "Aircraft data © adsb.lol contributors, ODbL 1.0",
    "adsb.fi": "Aircraft data © adsb.fi contributors (licence unconfirmed)",
}
FLIGHTS_KEY_HEADER = "x-api-key"
FLIGHTS_MIN_RADIUS_NM = 5
FLIGHTS_MAX_RADIUS_NM = 250

FT_TO_M = 0.3048
KT_TO_MS = 0.514444
FPM_TO_MS = 0.00508


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    import math

    radius = 6371.0
    d_lat = math.radians(lat2 - lat1)
    d_lon = math.radians(lon2 - lon1)
    a = (
        math.sin(d_lat / 2) ** 2
        + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(d_lon / 2) ** 2
    )
    return 2 * radius * math.asin(math.sqrt(a))


def _number(value: Any) -> Optional[float]:
    """A real number or None. `"ground"` is not zero, and `True` is not a speed."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def parse_adsb(payload: dict, center: tuple[float, float], limit: int = 6) -> list[dict[str, Any]]:
    """ADS-B Exchange-shaped rows -> this tool's row.

    Missing measurements stay null: an altitude the transponder did not report is
    not zero metres, and an aircraft whose callsign was not heard is named by its
    hex, never by an invented flight number.
    """
    rows = (payload or {}).get("ac") or (payload or {}).get("aircraft") or []
    flights: list[dict[str, Any]] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        lat, lon = _number(row.get("lat")), _number(row.get("lon"))
        if lat is None or lon is None:
            continue
        hex_id = str(row.get("hex") or "").strip().lower()
        callsign = str(row.get("flight") or "").strip()
        if not callsign and not hex_id:
            continue
        alt_raw = row.get("alt_baro")
        if alt_raw is None:
            alt_raw = row.get("alt_geom")
        on_ground = str(alt_raw or "").strip().lower() in ("ground", "grnd")
        altitude_ft = None if on_ground else _number(alt_raw)
        speed_kt = _number(row.get("gs"))
        heading = _number(row.get("track"))
        vertical_fpm = _number(row.get("baro_rate"))
        if vertical_fpm is None:
            vertical_fpm = _number(row.get("geom_rate"))
        seen = _number(row.get("seen_pos"))
        if seen is None:
            seen = _number(row.get("seen"))
        flights.append(
            {
                "callsign": callsign or None,
                "hex": hex_id or None,
                "country": None,
                "lat": round(lat, 5),
                "lon": round(lon, 5),
                "distance_km": round(haversine_km(center[0], center[1], lat, lon), 1),
                "altitude_ft": int(altitude_ft) if altitude_ft is not None else None,
                "altitude_m": int(round(altitude_ft * FT_TO_M)) if altitude_ft is not None else None,
                "speed_kt": round(speed_kt, 1) if speed_kt is not None else None,
                "speed_ms": round(speed_kt * KT_TO_MS, 1) if speed_kt is not None else None,
                "heading": round(heading, 0) if heading is not None else None,
                "vertical_ms": round(vertical_fpm * FPM_TO_MS, 1) if vertical_fpm is not None else None,
                "on_ground": on_ground,
                "seen_s": round(seen, 1) if seen is not None else None,
            }
        )
    flights.sort(key=lambda item: item["distance_km"])
    return flights[:limit]


def _adsb_headers(ctx: ToolContext, name: str) -> dict[str, str]:
    """The optional key goes to adsb.lol only, never to a third party."""
    headers = {"Accept": "application/json"}
    key = getattr(ctx.upstream.settings, "adsb_key", None)
    if name == "adsb.lol" and key:
        headers[FLIGHTS_KEY_HEADER] = key
    return headers


async def _adsb_request(ctx: ToolContext, name: str, url: str) -> dict[str, Any]:
    """One aircraft source, bounded, with every refusal typed."""
    response = await ctx.upstream.request(
        "GET",
        url,
        name=name,
        timeout=FLIGHTS_SOURCE_TIMEOUT_S,
        retry=False,
        headers=_adsb_headers(ctx, name),
    )
    if response.status_code == 429:
        raise ToolError(
            "upstream_rate_limited",
            "Flight data is rate limited right now.",
            retry_after_s=120,
            safe_to_retry=True,
        )
    if response.status_code >= 400:
        raise ToolError(
            "upstream_unavailable", f"{name} answered {response.status_code}.", safe_to_retry=True
        )
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        raise ToolError(
            "upstream_unavailable", f"{name} did not answer with aircraft data.", safe_to_retry=True
        )
    return payload


async def flights_overhead(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """Aircraft near The Hague, from a keyless open feed, honestly empty when empty."""
    if not ctx.upstream.settings.flights_enabled:
        raise ToolError(
            "not_configured", "Flight tracking is switched off on this server."
        )
    place = PLACES[DEFAULT_PLACE]
    center = (place["lat"], place["lon"])
    span = float(args.get("span_deg") or 0.9)
    limit = int(args.get("limit") or 6)
    radius_nm = int(round(span * 60))
    radius_nm = max(FLIGHTS_MIN_RADIUS_NM, min(FLIGHTS_MAX_RADIUS_NM, radius_nm))
    key = f"flights:{center[0]:.2f}:{center[1]:.2f}:{radius_nm}"
    if ctx.upstream.settings.mock_upstream:
        # Same rule as weather and news: an offline run says so instead of
        # reaching for a feed, and the test suite stays off the network.
        stale = _stale(key, "offline")
        if stale:
            return stale
        raise ToolError("not_configured", "The aircraft feed isn't reachable from this offline run.")
    failures: list[str] = []
    rate_limited: Optional[ToolError] = None
    for name, template in FLIGHTS_SOURCES:
        url = template.format(lat=center[0], lon=center[1], radius_nm=radius_nm)
        try:
            payload = await _adsb_request(ctx, name, url)
        except ToolError as error:
            # One source refusing is a reason to try the other, not to end the
            # turn: a 429 on adsb.lol used to abort before adsb.fi was asked
            # and cost the row an answer that was one call away.
            failures.append(f"{name}: {error.code}")
            if error.code == "upstream_rate_limited":
                rate_limited = error
            continue
        flights = parse_adsb(payload, center, limit)
        data = {
            "flights": flights,
            "count": len(flights),
            "center": [center[0], center[1]],
            "centre_label": place["label"],
            "radius_km": round(radius_nm * 1.852, 1),
            "source": name,
            "attribution": FLIGHTS_ATTRIBUTION.get(name, FLIGHTS_ATTRIBUTION["adsb.fi"]),
            "observed_at": int(time.time()),
        }
        _remember(key, data)
        return ToolResult(ok=True, data=data)
    stale = _stale(key, "rate limited" if rate_limited else "upstream")
    if stale:
        return stale
    if rate_limited is not None:
        raise rate_limited
    raise ToolError(
        "upstream_unavailable",
        "No aircraft feed answered just now" + (f" ({'; '.join(failures)})" if failures else "") + ".",
        safe_to_retry=True,
    )


# --------------------------------------------------------------------------- map
MAP_ATTRIBUTION = "Tiles © Esri — Esri, DeLorme, NAVTEQ"


async def map_view(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """Tiles are a template the client resolves; the server holds the attribution.

    No provider key and no per-tile server cost: the client caches tiles and the
    terms live in one string that both SDKs read.
    """
    lat = float(args.get("lat") or PLACES[DEFAULT_PLACE]["lat"])
    lon = float(args.get("lon") or PLACES[DEFAULT_PLACE]["lon"])
    zoom = int(args.get("zoom") or 9)
    data = {
        "center": {"lat": lat, "lon": lon},
        "zoom": zoom,
        "tiles": "/v1/media/tiles/{z}/{x}/{y}.png",
        "attribution": MAP_ATTRIBUTION,
        "style": "dark",
        "flights_enabled": ctx.upstream.settings.flights_enabled,
    }
    return ToolResult(ok=True, data=data)


# --------------------------------------------------------------------------- calendar
async def calendar_events(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """Local calendar file: no third-party account, no OAuth, no silent writes."""
    days = int(args.get("days") or 7)
    path = ctx.upstream.settings.data_dir / "calendar.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return ToolResult(
            ok=True,
            data={"events": [], "note": "No calendar file yet, so there's nothing scheduled in it.", "source": "local"},
        )
    except (OSError, json.JSONDecodeError) as exc:
        raise ToolError("upstream_unavailable", f"The calendar file couldn't be read ({type(exc).__name__}).") from exc
    horizon = time.time() + days * 86400
    events = []
    for item in raw.get("events") or []:
        when = item.get("start") or ""
        try:
            epoch = float(item["epoch"])
        except (KeyError, TypeError, ValueError):
            epoch = None
        if epoch is not None and epoch > horizon:
            continue
        events.append({"title": str(item.get("title") or "")[:200], "start": when, "location": item.get("location")})
    events.sort(key=lambda e: e.get("start") or "")
    return ToolResult(ok=True, data={"events": events[:20], "source": "local"})


# ----------------------------------------------------------------- weather.any
GEOCODE = "https://geocoding-api.open-meteo.com/v1/search"


async def weather_any(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """Any place on earth: geocode the name, then the same forecast as home.

    The Hague and Delft stay the default when no place is given, because that is
    what he asks about nine times out of ten and it saves a geocoding hop.
    """
    from urllib.parse import urlencode

    raw = str(args.get("place") or "").strip()
    if not raw:
        return await weather_now({"place": DEFAULT_PLACE}, ctx)
    result = await _weather_any(raw, ctx)
    if result.ok:
        _remember_weather_place(ctx, raw)
    return result


def _remember_weather_place(ctx: ToolContext, place: str) -> None:
    """The last two places asked about, for "compare the two" (B2-022 turn 3)."""
    import json as _json

    try:
        loaded = _json.loads(ctx.db.get_meta(f"weather_places:{ctx.device_id}", "[]") or "[]")
    except (TypeError, ValueError):
        loaded = []
    places = [str(item) for item in loaded if isinstance(item, str)] if isinstance(loaded, list) else []
    places = ([place] + [item for item in places if item.strip().lower() != place.strip().lower()])[-2:]
    try:
        ctx.db.set_meta(f"weather_places:{ctx.device_id}", _json.dumps(places))
    except Exception:  # noqa: BLE001 - context is best effort
        pass


async def _weather_any(raw: str, ctx: ToolContext) -> ToolResult:
    from urllib.parse import urlencode


    key = raw.lower().replace(" ", "_")
    if key in PLACES:
        return await weather_now({"place": key}, ctx)
    if ctx.upstream.settings.mock_upstream:
        stale = _stale(f"weather:{key}", "offline")
        if stale:
            return stale
        raise ToolError("not_configured", "The weather service isn't reachable from this offline run.")

    geo_params = {"name": raw, "count": 1, "language": "en", "format": "json"}
    try:
        geo = await ctx.upstream.request(
            "GET", f"{GEOCODE}?{urlencode(geo_params)}", name="open-meteo-geocode", timeout=6.0
        )
    except ToolError:
        stale = _stale(f"weather:{key}", "geocode")
        if stale:
            return stale
        raise
    if geo.status_code >= 400:
        raise ToolError("upstream_unavailable", "The place lookup refused that request.", safe_to_retry=True)
    matches = (geo.json() or {}).get("results") or []
    if not matches:
        raise ToolError("invalid_arguments", f"I couldn't find a place called {raw}.")
    match = matches[0]
    label = ", ".join(
        part for part in (match.get("name"), match.get("admin1"), match.get("country")) if part
    )

    params = {
        "latitude": match.get("latitude"),
        "longitude": match.get("longitude"),
        "current": "temperature_2m,apparent_temperature,relative_humidity_2m,wind_speed_10m,weather_code",
        "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max",
        "timezone": match.get("timezone") or "auto",
        "forecast_days": 3,
    }
    try:
        response = await ctx.upstream.request(
            "GET", f"{OPEN_METEO}?{urlencode(params)}", name="open-meteo", timeout=6.0
        )
    except ToolError:
        stale = _stale(f"weather:{key}", "upstream")
        if stale:
            return stale
        raise
    if response.status_code >= 400:
        raise ToolError("upstream_unavailable", "The weather service refused that request.", safe_to_retry=True)

    payload = response.json()
    current = payload.get("current") or {}
    daily = payload.get("daily") or {}
    temps = daily.get("temperature_2m_max") or []
    lows = daily.get("temperature_2m_min") or []
    rain = daily.get("precipitation_probability_max") or []
    days = []
    for index, day in enumerate((daily.get("time") or [])[:3]):
        days.append(
            {
                "date": day,
                "high_c": temps[index] if index < len(temps) else None,
                "low_c": lows[index] if index < len(lows) else None,
                "rain_chance": rain[index] if index < len(rain) else None,
            }
        )
    data = {
        "place": label or raw,
        "country": match.get("country"),
        "latitude": match.get("latitude"),
        "longitude": match.get("longitude"),
        "condition": describe(current.get("weather_code")),
        "temperature_c": current.get("temperature_2m"),
        "feels_like_c": current.get("apparent_temperature"),
        "humidity": current.get("relative_humidity_2m"),
        "wind_kmh": current.get("wind_speed_10m"),
        "days": days,
        "observed_at": current.get("time"),
    }
    _remember(f"weather:{key}", data)
    return ToolResult(ok=True, data=data)


# ---------------------------------------------------------------- news.search
# How old a story may be and still answer "the latest news". Forty-five days
# covers a monthly briefing without quoting last year's article as today's.
NEWS_MAX_AGE_DAYS = 45
def _topic_words(topic: str) -> list[str]:
    return [word for word in re.findall(r"[^\W_]+", topic.lower(), re.UNICODE) if len(word) >= 4]


def _published_epoch(item: dict[str, Any]) -> Optional[float]:
    """A result's date as epoch seconds, from ISO 8601 or an RSS date string."""
    raw = str(item.get("published") or "").strip()
    if not raw:
        return None
    text = re.sub(r"\b(?:GMT|UTC)\b", "+0000", raw.replace("Z", "+00:00"))
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        pass
    for pattern in ("%a, %d %b %Y %H:%M:%S %z", "%a, %d %b %Y %H:%M:%S", "%d %b %Y", "%Y-%m-%d"):
        try:
            parsed = datetime.strptime(text, pattern)
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    return None


def _mentions_topic(item: dict[str, Any], words: list[str]) -> bool:
    haystack = " ".join(
        str(item.get(key) or "") for key in ("title", "snippet", "description")
    ).lower()
    return any(word in haystack for word in words)


async def news_search(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """Topic news from SearXNG's news category, falling back to the RSS feeds.

    A news-category search returns whatever sits in that feed: for "solar power"
    it came back with a Wikinews interview and a squid film, and the fast path
    read the first one out as if it answered the question (B1-020). Results that
    do not mention the topic are dropped here, before any reply can quote them;
    if nothing relevant survives, the backup search gets one try, and an empty
    answer with a note is honest where a squid story is not.
    """
    from .web import web_search

    topic = str(args.get("topic") or "").strip()
    limit = max(1, min(int(args.get("limit") or 6), 10))
    if not topic:
        return await news_headlines({"limit": limit}, ctx)
    words = _topic_words(topic)
    try:
        result = await web_search({"query": topic, "kind": "news", "n": limit}, ctx)
    except ToolError:
        return await news_headlines({"limit": limit}, ctx)
    data = dict(result.data)
    results = [item for item in (data.get("results") or []) if isinstance(item, dict)]
    if words:
        relevant = [item for item in results if _mentions_topic(item, words)]
        if not relevant:
            try:
                backup = await web_search({"query": f"{topic} news", "kind": "news", "n": limit}, ctx)
                backup_data = dict(backup.data)
                backup_results = [
                    item for item in (backup_data.get("results") or [])
                    if isinstance(item, dict) and _mentions_topic(item, words)
                ]
                if backup_results:
                    data = backup_data
                    results = backup_results
                else:
                    results = []
            except ToolError:
                results = []
        else:
            results = relevant
    # Recency (BUG-24): a "latest news" answer once quoted a 2009 Wikinews story,
    # because the date was dropped on the way in and nothing was sorted or aged
    # out. Newest first, and anything older than the cap is not this answer.
    cutoff = time.time() - NEWS_MAX_AGE_DAYS * 86400
    dated: list[tuple[float, dict[str, Any]]] = []
    undated: list[dict[str, Any]] = []
    for item in results:
        epoch = _published_epoch(item)
        if epoch is None:
            undated.append(item)
        elif epoch >= cutoff:
            dated.append((epoch, item))
    dated.sort(key=lambda pair: pair[0], reverse=True)
    # A topic search is a request for what is current, and an undated result
    # cannot be that: an undated Wikinews archival story is what BUG-24 caught.
    # Dated rows win outright. Undated ones are used only when nothing is dated,
    # and each is tagged so the spoken line says "date unknown" rather than
    # passing it off as today's news.
    ordered = [item for _, item in dated]
    if not ordered and undated:
        # Every undated row is tagged, even inside a time_range request. The
        # window is a request to the engine, not evidence: SearXNG's bing-news
        # rows carry `publishedDate: null`, so nothing in the payload proves a
        # row is inside the last week, and an unproven row must not be spoken as
        # today's news. A dated row still wins outright.
        for item in undated:
            item["undated"] = True
        ordered = undated
    data["results"] = ordered[:limit]
    data["count"] = len(data["results"])
    data["topic"] = topic
    if not data["results"]:
        data["note"] = f"no {topic} stories came back that mention {topic} in the last {NEWS_MAX_AGE_DAYS} days"
    elif data.get("time_range") and any(item.get("undated") for item in data["results"]):
        data["note"] = (
            f"asked for the last {data['time_range']}, but these results carried no "
            "publication date, so recency is unverified"
        )
    elif data.get("time_range"):
        data["note"] = f"results limited to the last {data['time_range']}"
    elif any(item.get("undated") for item in data["results"]):
        data["note"] = "these results carried no publication date"
    return ToolResult(ok=True, data=data)
