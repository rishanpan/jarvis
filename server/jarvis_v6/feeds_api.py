"""Backend feed proxies for the map and the news window (B-10).

The desktop app talks to its local bridge first. That bridge is the only thing
that needs `START JARVIS.cmd`, and on a locked-down network adsb.lol, CelesTrak
or the RSS hosts can be blocked from his machine while they are perfectly
reachable from this server. So the same four feeds are served here, behind the
device token, with a short cache — and the app can fall back to them without
the bridge running at all.

Every upstream is bounded: a 3–8 s timeout, a retry through the shared client,
and a cache TTL chosen per feed (10 s for aircraft, 5 min for news and METAR,
6 h for orbital elements, which is what the source itself refreshes at).
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Callable, Optional
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query

from .upstream import RateLimiter

ADSB_POINT = "https://api.adsb.lol/v2/point/{lat}/{lon}/{radius}"
# Second source for the same rows: one ADS-B feed having a bad hour must not blank
# the aircraft layer, and the desktop's fallback path reads this route.
ADSB_FI_POINT = "https://opendata.adsb.fi/api/v2/lat/{lat}/lon/{lon}/dist/{radius}"
CELESTRAK = "https://celestrak.org/NORAD/elements/gp.php"
METAR = "https://aviationweather.gov/api/data/metar"
AIRPORT = "https://aviationweather.gov/api/data/airport"

NEWS_TTL = 300.0
# W39 licence note: adsb.lol meters /v2/ at 500 requests/day per IP keyless and
# 1000/day with a free key; over quota it answers 429 with Retry-After. The map
# polls while it is open, and a day is 86,400 s: a 10 s TTL is 8,640 requests a
# day (an hour of map use is 360 of them), 120 s is 720 and 180 s is 480. 180 s
# is the number that fits the keyless day as well, and it still moves aircraft at
# map zoom; a keyed install can shorten it deliberately.
FLIGHTS_TTL = 180.0
FLIGHTS_ATTRIBUTION = {
    "adsb.lol": "Aircraft data © adsb.lol contributors, ODbL 1.0",
    "adsb.fi": "Aircraft data © adsb.fi contributors (licence unconfirmed)",
}
TLE_TTL = 21600.0
AIRPORT_TTL = 300.0

TLE_GROUPS = {"stations", "visual", "active", "weather"}


class _Cache:
    """One tiny TTL cache. Keys are route + args; values are plain dicts."""

    def __init__(self) -> None:
        self._data: dict[str, tuple[float, dict[str, Any]]] = {}
        # The last good answer per key, kept past its TTL. A six-hour orbital
        # element set is still true when CelesTrak is briefly unreachable, and a
        # blank satellite layer is a worse lie than a marked-stale one.
        self._last: dict[str, tuple[float, dict[str, Any]]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def get(self, key: str, ttl: float) -> Optional[tuple[dict[str, Any], float]]:
        entry = self._data.get(key)
        if entry is None:
            return None
        stamped, value = entry
        age = time.time() - stamped
        if age > ttl:
            return None
        return value, age

    def put(self, key: str, value: dict[str, Any]) -> None:
        self._data[key] = (time.time(), value)
        if not value.get("stale"):
            self._last[key] = (time.time(), value)
        if len(self._data) > 256:  # a long-lived map with panning cannot grow forever
            oldest = sorted(self._data.items(), key=lambda item: item[1][0])[:64]
            for stale_key, _ in oldest:
                self._data.pop(stale_key, None)

    def previous(self, key: str) -> Optional[tuple[dict[str, Any], float]]:
        """The last good answer, however old it is, with its age in seconds."""
        entry = self._last.get(key)
        if entry is None:
            return None
        stamped, value = entry
        return value, time.time() - stamped

    def lock(self, key: str) -> asyncio.Lock:
        return self._locks.setdefault(key, asyncio.Lock())


async def _get_json(url: str, timeout: float = 8.0,
                     headers: Optional[dict[str, str]] = None) -> tuple[int, Any]:
    async with httpx.AsyncClient(timeout=timeout,
                                 headers={"User-Agent": "JarvisV7/7.2 (+feeds)", **(headers or {})}) as client:
        response = await client.get(url)
    try:
        return response.status_code, response.json()
    except ValueError:
        return response.status_code, None


def _tle_rows(text: str) -> list[dict[str, str]]:
    """Three-line element sets -> [{name, line1, line2}].

    CelesTrak is checked with the same shape the client gets, so "the fetch worked
    but every line was a notice" cannot become a successful empty answer.
    """
    lines = [line.rstrip() for line in (text or "").splitlines() if line.strip()]
    satellites: list[dict[str, str]] = []
    for index in range(0, len(lines) - 2, 3):
        name, line1, line2 = lines[index].strip(), lines[index + 1], lines[index + 2]
        if not line1.startswith("1 ") or not line2.startswith("2 "):
            continue
        satellites.append({"name": name, "line1": line1, "line2": line2})
    return satellites


async def _get_text(url: str, timeout: float = 8.0) -> tuple[int, str]:
    async with httpx.AsyncClient(timeout=timeout, headers={"User-Agent": "JarvisV7/7.2 (+feeds)"}) as client:
        response = await client.get(url)
    return response.status_code, response.text


def _aircraft(payload: Any) -> list[dict[str, Any]]:
    rows = (payload or {}).get("ac") or (payload or {}).get("aircraft") or []
    out: list[dict[str, Any]] = []
    for row in rows[:400]:
        lat, lon = row.get("lat"), row.get("lon")
        if lat is None or lon is None:
            continue
        out.append(
            {
                "icao24": str(row.get("hex") or "").strip().lower(),
                "callsign": str(row.get("flight") or "").strip(),
                "lat": float(lat),
                "lon": float(lon),
                "alt_ft": row.get("alt_baro") if isinstance(row.get("alt_baro"), (int, float)) else None,
                "ground_speed_kt": row.get("gs"),
                "track_deg": row.get("track"),
                "vertical_rate_fpm": row.get("baro_rate"),
                "squawk": row.get("squawk"),
                "category": row.get("category"),
                "seen_s": row.get("seen"),
            }
        )
    return out


def build_feeds_router(state: Any, require: Callable[..., Any]) -> APIRouter:
    settings = state.settings
    router = APIRouter(prefix="/v1/feeds", tags=["feeds"])
    cache = _Cache()
    limit = RateLimiter(rate=120 / 60.0, burst=120)

    def guard(device_id: str) -> None:
        if not limit.allow(device_id):
            raise HTTPException(status_code=429, detail="slow down")

    async def cached(key: str, ttl: float, load: Callable[[], Any]) -> dict[str, Any]:
        hit = cache.get(key, ttl)
        if hit is not None:
            value, age = hit
            return {**value, "cached": True, "age_s": round(age, 1)}
        async with cache.lock(key):
            hit = cache.get(key, ttl)
            if hit is not None:
                value, age = hit
                return {**value, "cached": True, "age_s": round(age, 1)}
            value = await load()
            if value.get("stale"):
                # Never re-stamp a stale answer as fresh: the next TTL window
                # would then serve old orbits believing they were new.
                return value
            cache.put(key, value)
            return {**value, "cached": False, "age_s": 0.0}

    # ------------------------------------------------------------------- news
    @router.get("/news")
    async def news(principal: Any = Depends(require("read")), limit_: int = Query(default=12, alias="limit", ge=1, le=30)) -> dict[str, Any]:
        guard(principal.device_id)

        async def load() -> dict[str, Any]:
            from .tools import feeds as feeds_tools

            items: list[dict[str, Any]] = []
            seen: set[str] = set()
            for name, url in feeds_tools.NEWS_FEEDS:
                try:
                    code, raw = await _get_text(url, timeout=6.0)
                except httpx.HTTPError:
                    continue
                if code != 200:
                    continue
                for item in feeds_tools._parse_rss(raw.encode("utf-8"), limit=8):
                    link = item.get("link") or ""
                    if not link or link in seen:
                        continue
                    seen.add(link)
                    items.append(
                        {
                            "title": item["title"],
                            "link": link,
                            "published": item.get("published") or "",
                            "source": name,
                        }
                    )
                if len(items) >= limit_:
                    break
            if not items:
                # Same fallback as news.search: the local metasearch, which is
                # already running for the rest of the assistant. It needs a real
                # context (the ledger write), so build a minimal one.
                try:
                    from .tools.base import ToolContext

                    ctx = ToolContext(
                        db=state.db,
                        upstream=state.upstream,
                        device_id=principal.device_id,
                        session_id="feeds",
                        turn_id="feeds",
                    )
                    result = await feeds_tools.news_search({"topic": "world", "limit": limit_}, ctx)
                    items = [
                        {
                            "title": row.get("title") or "",
                            "link": row.get("url") or "",
                            "published": "",
                            "source": row.get("source") or "searxng",
                        }
                        for row in (result.data.get("results") or [])
                    ]
                except Exception:  # noqa: BLE001 - a dead fallback is still no news
                    items = []
            return {"items": items[:limit_], "count": len(items[:limit_])}

        return await cached(f"news:{limit_}", NEWS_TTL, load)

    # ---------------------------------------------------------------- flights
    @router.get("/flights")
    async def flights(
        principal: Any = Depends(require("read")),
        bbox: str = Query(default="", max_length=80),
        lat: Optional[float] = Query(default=None, ge=-90, le=90),
        lon: Optional[float] = Query(default=None, ge=-180, le=180),
        radius_nm: float = Query(default=40.0, ge=5, le=250),
    ) -> dict[str, Any]:
        guard(principal.device_id)
        centre_lat, centre_lon = lat, lon
        if bbox:
            try:
                min_lat, min_lon, max_lat, max_lon = (float(part) for part in bbox.split(","))
            except ValueError:
                raise HTTPException(
                    status_code=400,
                    detail={"code": "invalid_arguments", "message": "bbox must be minLat,minLon,maxLat,maxLon"},
                ) from None
            centre_lat = (min_lat + max_lat) / 2
            centre_lon = (min_lon + max_lon) / 2
            span = max(max_lat - min_lat, max_lon - min_lon)
            radius_nm = max(5.0, min(250.0, span * 60))  # a degree of latitude is 60 nm
        if centre_lat is None or centre_lon is None:
            centre_lat, centre_lon = 52.0705, 4.3007  # The Hague, the map's home
        key = f"flights:{centre_lat:.2f}:{centre_lon:.2f}:{radius_nm:.0f}"

        async def load() -> dict[str, Any]:
            failures: list[str] = []
            # adsb.lol asks automated clients to use their optional key; a keyless
            # install still works, inside the 500/day meter.
            adsb_key = (getattr(settings, "adsb_key", None) or "").strip()
            key_header = {"x-api-key": adsb_key} if adsb_key else None
            for source, template in (("adsb.lol", ADSB_POINT), ("adsb.fi", ADSB_FI_POINT)):
                url = template.format(lat=f"{centre_lat:.4f}", lon=f"{centre_lon:.4f}",
                                      radius=int(radius_nm))
                try:
                    code, payload = await _get_json(url, timeout=8.0,
                                                    headers=key_header if source == "adsb.lol" else None)
                except httpx.HTTPError as exc:
                    failures.append(f"{source} unreachable ({type(exc).__name__})")
                    continue
                if code != 200 or not isinstance(payload, dict):
                    failures.append(f"{source} answered {code}")
                    continue
                aircraft = _aircraft(payload)
                return {
                    "aircraft": aircraft,
                    "count": len(aircraft),
                    "centre": {"lat": centre_lat, "lon": centre_lon},
                    "radius_nm": radius_nm,
                    "source": source,
                    "attribution": FLIGHTS_ATTRIBUTION.get(source, FLIGHTS_ATTRIBUTION["adsb.fi"]),
                }
            raise HTTPException(
                status_code=503,
                detail={"code": "upstream_unavailable",
                        "message": f"the aircraft feed is unreachable ({'; '.join(failures)})"},
            )

        return await cached(key, FLIGHTS_TTL, load)

    # -------------------------------------------------------------------- tle
    @router.get("/tle")
    async def tle(
        principal: Any = Depends(require("read")),
        group: str = Query(default="stations"),
    ) -> dict[str, Any]:
        guard(principal.device_id)
        if group not in TLE_GROUPS:
            raise HTTPException(
                status_code=400, detail={"code": "invalid_arguments", "message": f"group must be one of {sorted(TLE_GROUPS)}"}
            )

        async def load() -> dict[str, Any]:
            url = f"{CELESTRAK}?{urlencode({'GROUP': group, 'FORMAT': 'tle'})}"
            reason = "unknown"
            # One retry, short: CelesTrak answers a burst with 403 and one quiet
            # request a moment later with the data. The second attempt is what
            # turns a one-second blip into nothing at all.
            for attempt in range(2):
                try:
                    code, text = await _get_text(url, timeout=10.0)
                except httpx.HTTPError as exc:
                    reason = f"unreachable ({type(exc).__name__})"
                else:
                    if code != 200:
                        reason = f"answered {code}"
                    else:
                        satellites = _tle_rows(text)
                        if satellites:
                            return {
                                "group": group,
                                "satellites": satellites,
                                "count": len(satellites),
                                "source": "celestrak",
                                "stale": False,
                            }
                        # A 200 with no TLE rows is CelesTrak's maintenance page or
                        # a rate-limit notice, not data. Treating it as success is
                        # how the map goes quiet with a 200.
                        reason = "answered 200 without a single TLE row"
                if attempt == 0:
                    await asyncio.sleep(0.25)

            # No fresh orbits: keep the ones we had rather than blank the sky.
            previous = cache.previous(f"tle:{group}")
            if previous is not None and previous[0].get("satellites"):
                value, age = previous
                return {
                    **value,
                    "source": "celestrak-cache",
                    "stale": True,
                    "stale_age_s": int(age),
                    "reason": reason,
                }
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "upstream_unavailable",
                    "message": f"CelesTrak {reason} and nothing is cached for {group}",
                },
            )

        key = f"tle:{group}"
        hit = cache.get(key, TLE_TTL)
        if hit is not None:
            value, age = hit
            return {**value, "cached": True, "age_s": round(age, 1)}
        async with cache.lock(key):
            hit = cache.get(key, TLE_TTL)
            if hit is not None:
                value, age = hit
                return {**value, "cached": True, "age_s": round(age, 1)}
            value = await load()
            if value.get("stale"):
                return value  # never re-stamp old orbits as fresh
            cache.put(key, value)
            return {**value, "cached": False, "age_s": 0.0}

    # ---------------------------------------------------------------- airport
    @router.get("/airport/{icao}")
    async def airport(icao: str, principal: Any = Depends(require("read"))) -> dict[str, Any]:
        guard(principal.device_id)
        code_icao = icao.strip().upper()
        if not (3 <= len(code_icao) <= 4 and code_icao.isalnum()):
            raise HTTPException(status_code=400, detail={"code": "invalid_arguments", "message": "icao must be 3-4 letters or digits"})

        async def load() -> dict[str, Any]:
            metar_url = f"{METAR}?{urlencode({'ids': code_icao, 'format': 'json', 'taf': 'false'})}"
            info_url = f"{AIRPORT}?{urlencode({'ids': code_icao, 'format': 'json'})}"
            metar_rows: Any = []
            airport_rows: Any = []
            try:
                code, metar_rows = await _get_json(metar_url, timeout=6.0)
                if code != 200:
                    metar_rows = []
            except httpx.HTTPError:
                metar_rows = []
            try:
                code, airport_rows = await _get_json(info_url, timeout=6.0)
                if code != 200:
                    airport_rows = []
            except httpx.HTTPError:
                airport_rows = []
            metar = (metar_rows or [{}])[0] if isinstance(metar_rows, list) and metar_rows else {}
            info = (airport_rows or [{}])[0] if isinstance(airport_rows, list) and airport_rows else {}
            if not metar and not info:
                raise HTTPException(
                    status_code=404,
                    detail={"code": "not_supported", "message": f"no weather for {code_icao}"},
                )
            return {
                "icao": code_icao,
                "name": info.get("name"),
                "lat": info.get("lat") or metar.get("lat"),
                "lon": info.get("lon") or metar.get("lon"),
                "elevation_m": info.get("elev"),
                "metar": metar.get("rawOb") or metar.get("raw_text"),
                "observed": metar.get("obsTime") or metar.get("reportTime"),
                "temp_c": metar.get("temp"),
                "wind_kt": metar.get("wspd"),
                "source": "aviationweather.gov",
            }

        return await cached(f"airport:{code_icao}", AIRPORT_TTL, load)

    return router
