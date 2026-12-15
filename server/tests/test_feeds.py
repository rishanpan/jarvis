"""B-10: the backend feed proxies, so the map and news survive a blocked network.

Every upstream is patched: these tests are about the shape, the cache and the
auth, not about adsb.lol being up at 3 a.m.
"""

from __future__ import annotations

import json

import pytest

from jarvis_v6 import feeds_api


@pytest.fixture()
def read_headers(client):
    from jarvis_v6.auth import AuthService

    state = client.app.state.jarvis
    code, _ = AuthService(state.db, state.settings).start_pairing()
    paired = client.post("/v1/pair", json={"code": code, "device_name": "map test", "platform": "desktop"})
    token = client.post("/v1/auth/token", json={"device_token": paired.json()["device_token"]}).json()
    return client, {"Authorization": f"Bearer {token['access_token']}"}


RSS = b"""<?xml version="1.0"?><rss version="2.0"><channel>
<item><title>First headline</title><link>https://news.example/1</link><pubDate>Mon, 07 Dec 2026 10:00:00 GMT</pubDate></item>
<item><title>Second headline</title><link>https://news.example/2</link><pubDate>Mon, 07 Dec 2026 09:00:00 GMT</pubDate></item>
</channel></rss>"""


def test_feeds_require_a_token(client) -> None:
    assert client.get("/v1/feeds/news").status_code == 401
    assert client.get("/v1/feeds/tle").status_code == 401


def test_news_is_served_and_cached(read_headers, monkeypatch) -> None:
    client, headers = read_headers
    calls = []

    async def fake_text(url, timeout=8.0):
        calls.append(url)
        return 200, RSS.decode()

    monkeypatch.setattr(feeds_api, "_get_text", fake_text)
    first = client.get("/v1/feeds/news?limit=5", headers=headers).json()
    assert first["cached"] is False
    assert [item["title"] for item in first["items"]][:2] == ["First headline", "Second headline"]
    assert first["items"][0]["source"]
    after_first = len(calls)
    second = client.get("/v1/feeds/news?limit=5", headers=headers).json()
    assert second["cached"] is True
    assert len(calls) == after_first  # the second request never left the process


def test_flights_are_normalised_and_bbox_is_a_centre(read_headers, monkeypatch) -> None:
    client, headers = read_headers
    seen = {}

    async def fake_json(url, timeout=8.0, headers=None):
        seen["url"] = url
        return 200, {
            "ac": [
                {"hex": "484506", "flight": "KL1234 ", "lat": 52.1, "lon": 4.2, "alt_baro": 32000,
                 "gs": 420, "track": 180, "baro_rate": -640, "squawk": "1000"},
                {"hex": "abc123", "flight": "", "lat": None, "lon": 4.0},  # dropped: no position
            ]
        }

    monkeypatch.setattr(feeds_api, "_get_json", fake_json)
    body = client.get("/v1/feeds/flights?bbox=51.9,4.0,52.3,4.5", headers=headers).json()
    assert body["count"] == 1
    plane = body["aircraft"][0]
    assert plane["icao24"] == "484506" and plane["callsign"] == "KL1234"
    assert plane["alt_ft"] == 32000
    assert "52.10" in seen["url"] and "4.25" in seen["url"]  # centre of the box


def test_flights_default_to_the_hague(read_headers, monkeypatch) -> None:
    client, headers = read_headers
    seen = {}

    async def fake_json(url, timeout=8.0, headers=None):
        seen["url"] = url
        return 200, {"ac": []}

    monkeypatch.setattr(feeds_api, "_get_json", fake_json)
    body = client.get("/v1/feeds/flights", headers=headers).json()
    assert body["count"] == 0
    assert "52.0705" in seen["url"]


def test_flights_route_falls_back_to_the_second_source(read_headers, monkeypatch) -> None:
    """W39: the client mirror is not single-source; one dead feed must not blank the layer."""
    client, headers = read_headers
    seen = []

    async def fake_json(url, timeout=8.0, headers=None):
        seen.append(url)
        if "adsb.fi" in url:
            return 200, {"aircraft": [{"hex": "abc123", "flight": "EZY1 ", "lat": 52.0, "lon": 4.3,
                                       "alt_baro": 30000, "gs": 400, "track": 90}]}
        return 503, None

    monkeypatch.setattr(feeds_api, "_get_json", fake_json)
    body = client.get("/v1/feeds/flights", headers=headers).json()
    assert body["source"] == "adsb.fi" and body["count"] == 1
    assert len(seen) == 2
    assert "adsb.fi" in body["attribution"] and "ODbL 1.0" not in body["attribution"]


def test_tle_parses_three_line_blocks(read_headers, monkeypatch) -> None:
    client, headers = read_headers
    text = (
        "ISS (ZARYA)\n1 25544U 98067A   26341.5 .00016717  00000-0  30250-3 0  9993\n"
        "2 25544  51.6416 247.4627 0006703 130.5360 325.0288 15.50000000  1234\n"
    )

    async def fake_text(url, timeout=8.0):
        return 200, text

    monkeypatch.setattr(feeds_api, "_get_text", fake_text)
    body = client.get("/v1/feeds/tle", headers=headers).json()
    assert body["count"] == 1
    assert body["satellites"][0]["name"] == "ISS (ZARYA)"
    assert body["satellites"][0]["line1"].startswith("1 25544")


def test_tle_rejects_an_unknown_group(read_headers) -> None:
    client, headers = read_headers
    assert client.get("/v1/feeds/tle?group=everything", headers=headers).status_code == 400


def test_airport_merges_metar_and_info(read_headers, monkeypatch) -> None:
    client, headers = read_headers

    async def fake_json(url, timeout=8.0):
        if "metar" in url:
            return 200, [{"icaoId": "EHAM", "rawOb": "EHAM 071025Z 20012KT 9999 FEW020 09/06 Q1013",
                          "obsTime": "2026-12-07T10:25:00Z", "temp": 9, "wspd": 12}]
        return 200, [{"icaoId": "EHAM", "name": "Amsterdam Schiphol", "lat": 52.3, "lon": 4.76, "elev": -3}]

    monkeypatch.setattr(feeds_api, "_get_json", fake_json)
    body = client.get("/v1/feeds/airport/eham", headers=headers).json()
    assert body["icao"] == "EHAM"
    assert body["name"] == "Amsterdam Schiphol"
    assert body["metar"].startswith("EHAM 071025Z")
    assert body["lat"] == 52.3


def test_airport_unknown_is_a_clean_404(read_headers, monkeypatch) -> None:
    client, headers = read_headers

    async def fake_json(url, timeout=8.0):
        return 200, []

    monkeypatch.setattr(feeds_api, "_get_json", fake_json)
    response = client.get("/v1/feeds/airport/ZZZZ", headers=headers)
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "not_supported"


def test_upstream_failure_is_a_typed_503_not_a_crash(read_headers, monkeypatch) -> None:
    client, headers = read_headers
    import httpx

    async def broken(url, timeout=8.0, headers=None):
        raise httpx.ConnectError("no route")

    monkeypatch.setattr(feeds_api, "_get_json", broken)
    response = client.get("/v1/feeds/flights", headers=headers)
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "upstream_unavailable"


def test_feeds_never_return_a_key(read_headers, monkeypatch) -> None:
    client, headers = read_headers

    async def fake_text(url, timeout=8.0):
        return 200, RSS.decode()

    monkeypatch.setattr(feeds_api, "_get_text", fake_text)
    body = client.get("/v1/feeds/news", headers=headers).text
    for forbidden in ("sk-or-", "tvly-", "Bearer "):
        assert forbidden not in body


# --------------------------------------------------- TLE resilience (B-10 AT)
TLE_TEXT = (
    "ISS (ZARYA)\n1 25544U 98067A   26341.5 .00016717  00000-0  30250-3 0  9993\n"
    "2 25544  51.6416 247.4627 0006703 130.5360 325.0288 15.50000000  1234\n"
)


def test_tle_survives_an_upstream_blip_with_the_last_orbits(read_headers, monkeypatch) -> None:
    """B-10 on the MSI: feeds [200, 200, 503] — the TLE one blipped.

    A six-hour element set is still true when CelesTrak is briefly angry, so the
    map keeps its satellites and the payload says they are old. A 503 there turns
    one bad second at a volunteer service into a failed acceptance run.
    """
    client, headers = read_headers
    state = {"broken": False}

    async def flaky(url, timeout=8.0):
        if state["broken"]:
            import httpx

            raise httpx.ConnectTimeout("celestrak took too long")
        return 200, TLE_TEXT

    monkeypatch.setattr(feeds_api, "_get_text", flaky)
    monkeypatch.setattr(feeds_api, "TLE_TTL", 0.0)  # every call is a cache miss

    first = client.get("/v1/feeds/tle", headers=headers)
    assert first.status_code == 200 and first.json()["count"] == 1
    assert first.json()["stale"] is False

    state["broken"] = True
    second = client.get("/v1/feeds/tle", headers=headers)
    assert second.status_code == 200, second.text
    body = second.json()
    assert body["stale"] is True
    assert body["source"] == "celestrak-cache"
    assert body["count"] == 1 and body["satellites"][0]["name"] == "ISS (ZARYA)"
    assert body["stale_age_s"] >= 0
    assert "ConnectTimeout" in body["reason"]


def test_tle_is_503_only_when_it_has_never_succeeded(read_headers, monkeypatch) -> None:
    client, headers = read_headers
    import httpx

    async def broken(url, timeout=8.0, headers=None):
        raise httpx.ConnectError("no route")

    monkeypatch.setattr(feeds_api, "_get_text", broken)
    monkeypatch.setattr(feeds_api, "TLE_TTL", 0.0)
    response = client.get("/v1/feeds/tle", headers=headers)
    assert response.status_code == 503
    assert "unreachable" in response.json()["detail"]["message"]
    assert "nothing is cached" in response.json()["detail"]["message"]


def test_a_two_hundred_with_no_orbits_is_not_success(read_headers, monkeypatch) -> None:
    """CelesTrak's maintenance and rate-limit pages come back as 200 text."""
    client, headers = read_headers
    notice = "<html><body>GP data has not been updated since 2026010.</body></html>"

    async def notice_page(url, timeout=8.0):
        return 200, notice

    monkeypatch.setattr(feeds_api, "_get_text", notice_page)
    monkeypatch.setattr(feeds_api, "TLE_TTL", 0.0)
    response = client.get("/v1/feeds/tle", headers=headers)
    assert response.status_code == 503
    assert "without a single TLE row" in response.json()["detail"]["message"]
    assert feeds_api._tle_rows(notice) == []


def test_tle_asks_twice_before_giving_up(read_headers, monkeypatch) -> None:
    """One quiet retry is what turns a burst limit into nothing at all."""
    client, headers = read_headers
    import httpx

    calls = []

    async def rate_limited(url, timeout=8.0):
        calls.append(url)
        raise httpx.HTTPStatusError("403", request=None, response=None)

    monkeypatch.setattr(feeds_api, "_get_text", rate_limited)
    monkeypatch.setattr(feeds_api, "TLE_TTL", 0.0)
    assert client.get("/v1/feeds/tle", headers=headers).status_code == 503
    assert len(calls) == 2, calls


def test_news_search_drops_results_that_do_not_mention_the_topic(monkeypatch) -> None:
    """B1-020: a "solar power" search quoted a Wikinews squid story."""
    import asyncio

    from jarvis_v6.tools import feeds
    from jarvis_v6.tools.base import ToolResult

    calls: list[str] = []

    async def fake_search(args, ctx):
        calls.append(args["query"])
        if args["query"] == "solar power":
            return ToolResult(ok=True, data={"results": [
                {"title": "Wikinews interviews Australian Fusion Party President", "source": "wikinews"},
                {"title": "Researchers film colossal squid", "source": "wikinews"},
            ]})
        return ToolResult(ok=True, data={"results": [
            {"title": "Idaho turns to solar + storage to ease a power shortfall", "source": "electrek"},
        ]})

    monkeypatch.setattr("jarvis_v6.tools.web.web_search", fake_search)
    result = asyncio.run(feeds.news_search({"topic": "solar power", "limit": 3}, None))
    assert result.ok
    titles = [item["title"] for item in result.data["results"]]
    assert titles == ["Idaho turns to solar + storage to ease a power shortfall"]
    assert calls == ["solar power", "solar power news"]


def test_news_search_prefers_fresh_and_drops_old_stories(monkeypatch) -> None:
    """BUG-24: "latest news" quoted a 2009 Wikinews story."""
    import asyncio

    from jarvis_v6.tools import feeds
    from jarvis_v6.tools.base import ToolResult

    async def fake_search(args, ctx):
        return ToolResult(ok=True, data={"results": [
            {"title": "Dutch railways plan for solar", "source": "wikinews", "published": "2009-03-01"},
            {"title": "Old Dutch railways story", "source": "wikinews", "published": "2024-01-01"},
            {"title": "Dutch railways add night trains with solar power", "source": "nu.nl", "published": "2026-12-11T08:00:00Z"},
            {"title": "Dutch railways strike called off", "source": "nos", "published": "2026-12-10T18:00:00Z"},
        ]})

    monkeypatch.setattr("jarvis_v6.tools.web.web_search", fake_search)
    result = asyncio.run(feeds.news_search({"topic": "Dutch railways", "limit": 4}, None))
    titles = [item["title"] for item in result.data["results"]]
    assert titles[0] == "Dutch railways add night trains with solar power"
    assert "Old Dutch railways story" not in titles
    assert all("2009" not in item.get("published", "") for item in result.data["results"])

    # An undated result cannot be "the latest": it is used only when nothing is
    # dated, and it is tagged so the spoken line says "date unknown".
    async def undated_only(args, ctx):
        return ToolResult(ok=True, data={"results": [
            {"title": "Dutch railways freight archive", "source": "wikinews"},
        ]})

    monkeypatch.setattr("jarvis_v6.tools.web.web_search", undated_only)
    only = asyncio.run(feeds.news_search({"topic": "Dutch railways", "limit": 4}, None))
    assert [item["title"] for item in only.data["results"]] == ["Dutch railways freight archive"]
    assert only.data["results"][0]["undated"] is True
    assert "no publication date" in only.data["note"]

def test_a_time_range_does_not_make_an_undated_row_provable(monkeypatch) -> None:
    """01:38 item 2: the engine's window is a request, not evidence.

    SearXNG's bing-news rows carry `publishedDate: null`, so a row returned
    inside time_range=week cannot prove it is inside the week. Every undated row
    is tagged, and the note says recency is unverified.
    """
    import asyncio

    from jarvis_v6.tools import feeds
    from jarvis_v6.tools.base import ToolResult

    async def fake_search(args, ctx):
        return ToolResult(ok=True, data={
            "time_range": "week",
            "results": [{"title": "Dutch railways freight archive", "source": "bing news"}],
        })

    monkeypatch.setattr("jarvis_v6.tools.web.web_search", fake_search)
    result = asyncio.run(feeds.news_search({"topic": "Dutch railways", "limit": 3}, None))
    assert result.ok
    assert result.data["results"][0]["undated"] is True
    assert "recency is unverified" in result.data["note"]
