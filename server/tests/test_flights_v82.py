"""W39: the overhead flight feed is real, keyless and honest about empty.

B1-011 was BLOCKED on every board because `flights.overhead` shipped switched
off behind OpenSky's written-agreement licence gate, so the only answer it could
give was "switched off". The tool now reads adsb.lol's open ADS-B API (with
adsb.fi as a second opinion) and these tests pin the honesty rules around it:

* a live payload becomes rows with real units, nulls where the transponder said
  nothing, and no invented callsign;
* an empty sky is `ok: true` with count 0, not an error and not a guess;
* one dead source falls through to the next, and two dead sources never come
  back as `ok: true` with empty data;
* a previous answer survives a failed refresh as `stale: true` with its age;
* the operator's switch is honoured before any HTTP is made.
"""

from __future__ import annotations

import json

import httpx
import pytest

from jarvis_v6.errors import ToolError
from jarvis_v6.tools import ToolContext, feeds
from jarvis_v6.tools import build_registry
from jarvis_v6.upstream import Upstream


def make_ctx(db, upstream) -> ToolContext:
    return ToolContext(
        db=db,
        upstream=upstream,
        device_id="dev_test",
        session_id="sess_test",
        turn_id="turn_test",
    )


def with_settings(settings, **kwargs):
    return settings.__class__(**{**settings.__dict__, **kwargs})


def http_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.fixture(autouse=True)
def clean_cache():
    feeds.reset_cache()
    yield
    feeds.reset_cache()


def adsb_payload(*rows: dict) -> dict:
    return {"ac": list(rows), "now": 1797282879003, "total": len(rows), "msg": "No error"}


KLM = {
    "hex": "484133",
    "flight": "KLM1412 ",
    "lat": 51.975861,
    "lon": 4.173813,
    "alt_baro": 8775,
    "gs": 293.1,
    "track": 22.89,
    "baro_rate": -960,
    "seen_pos": 0.337,
}
NAMELESS = {"hex": "4CA853", "lat": 52.20, "lon": 4.40, "alt_baro": "ground", "gs": 3.0}
FAR = {"hex": "ABC123", "flight": "TRA5151", "lat": 52.0, "lon": 4.9, "alt_baro": 12000, "gs": 400.0}


def url_words(request: httpx.Request) -> str:
    return "adsb.fi" if "adsb.fi" in str(request.url) else "adsb.lol"


# ---------------------------------------------------------------- the wire rows
def test_parse_adsb_converts_units_and_keeps_gaps_null() -> None:
    center = (52.0705, 4.3007)
    rows = feeds.parse_adsb(adsb_payload(KLM, NAMELESS), center, limit=6)
    assert [row["hex"] for row in rows] == ["484133", "4ca853"]
    klm = rows[0]
    assert klm["callsign"] == "KLM1412"
    assert klm["altitude_ft"] == 8775
    assert klm["altitude_m"] == round(8775 * 0.3048)  # 2674 m
    assert klm["speed_ms"] == round(293.1 * 0.514444, 1)
    assert klm["vertical_ms"] == round(-960 * 0.00508, 1)
    assert klm["seen_s"] == 0.3
    assert klm["distance_km"] > 0
    # A ground aircraft reports no altitude at all, and an unheard callsign is
    # the hex: nothing is filled in to make the row look complete.
    ground = rows[1]
    assert ground["on_ground"] is True
    assert ground["altitude_ft"] is None and ground["altitude_m"] is None
    assert ground["callsign"] is None


def test_parse_adsb_orders_by_distance_and_honours_the_limit() -> None:
    rows = feeds.parse_adsb(adsb_payload(FAR, KLM), (52.0705, 4.3007), limit=1)
    assert len(rows) == 1
    assert rows[0]["hex"] == "484133", "the nearest aircraft is the one kept"


def test_parse_adsb_skips_rows_without_a_position() -> None:
    rows = feeds.parse_adsb(adsb_payload({"hex": "1", "flight": "X"}, "junk", {"hex": "2", "lat": None, "lon": 4}), (52.0, 4.3))
    assert rows == []


# ------------------------------------------------------------------ the tool
async def test_overhead_returns_aircraft_from_the_open_feed(settings, db) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=adsb_payload(KLM, FAR))

    upstream = Upstream(settings=with_settings(settings, mock_upstream=False))
    upstream.client = http_client(handler)
    result = await build_registry().call("flights.overhead", {}, make_ctx(db, upstream))
    assert result.ok
    data = result.data
    assert data["count"] == 2
    assert data["source"] == "adsb.lol"
    assert {row["hex"] for row in data["flights"]} == {"484133", "abc123"}
    assert data["radius_km"] == pytest.approx(100.0, abs=0.2)  # 54 nm
    assert data["centre_label"] == "The Hague"


async def test_an_empty_sky_is_an_honest_empty_answer(settings, db) -> None:
    upstream = Upstream(settings=with_settings(settings, mock_upstream=False))
    upstream.client = http_client(lambda request: httpx.Response(200, json=adsb_payload()))
    result = await build_registry().call("flights.overhead", {}, make_ctx(db, upstream))
    assert result.ok
    assert result.data["count"] == 0
    assert result.data["flights"] == []
    assert result.data["source"] == "adsb.lol"


async def test_one_dead_source_falls_through_to_the_next(settings, db) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(url_words(request))
        if "adsb.fi" in str(request.url):
            return httpx.Response(200, json={"aircraft": [KLM], "now": 1797282878})
        return httpx.Response(500)

    upstream = Upstream(settings=with_settings(settings, mock_upstream=False))
    upstream.client = http_client(handler)
    result = await build_registry().call("flights.overhead", {}, make_ctx(db, upstream))
    assert result.ok
    assert result.data["source"] == "adsb.fi"
    assert result.data["count"] == 1
    assert calls == ["adsb.lol", "adsb.fi"]


async def test_two_dead_sources_never_become_a_silent_empty_answer(settings, db) -> None:
    upstream = Upstream(settings=with_settings(settings, mock_upstream=False))
    upstream.client = http_client(lambda request: httpx.Response(503))
    with pytest.raises(ToolError) as caught:
        await feeds.flights_overhead({}, make_ctx(db, upstream))
    assert caught.value.code == "upstream_unavailable"


async def test_a_failed_refresh_serves_the_last_good_set_as_stale(settings, db) -> None:
    upstream = Upstream(settings=with_settings(settings, mock_upstream=False))
    upstream.client = http_client(lambda request: httpx.Response(200, json=adsb_payload(KLM)))
    first = await build_registry().call("flights.overhead", {}, make_ctx(db, upstream))
    assert first.ok and not first.stale

    upstream.client = http_client(lambda request: httpx.Response(503))
    again = await build_registry().call("flights.overhead", {}, make_ctx(db, upstream))
    assert again.ok
    assert again.stale is True
    assert again.age_s is not None and again.age_s >= 0
    assert again.data["count"] == first.data["count"]


async def test_rate_limited_with_no_cache_says_so_and_how_long(settings, db) -> None:
    upstream = Upstream(settings=with_settings(settings, mock_upstream=False))
    upstream.client = http_client(lambda request: httpx.Response(429))
    with pytest.raises(ToolError) as caught:
        await feeds.flights_overhead({}, make_ctx(db, upstream))
    assert caught.value.code == "upstream_rate_limited"
    assert caught.value.retry_after_s == 120


async def test_the_operator_switch_makes_no_http_call_at_all(settings, db) -> None:
    hits: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hits.append(str(request.url))
        return httpx.Response(200, json=adsb_payload(KLM))

    off = with_settings(settings, mock_upstream=False, flights_enabled=False)
    upstream = Upstream(settings=off)
    upstream.client = http_client(handler)
    result = await build_registry().call("flights.overhead", {}, make_ctx(db, upstream))
    assert not result.ok
    assert result.error is not None
    assert result.error.code == "not_configured"
    assert "switched off" in result.error.message
    assert hits == [], "a switched-off feed must not touch the network"


def test_a_retired_licence_flag_cannot_silence_the_feed(monkeypatch) -> None:
    """W39: the live jarvis.env still carries JARVIS_FLIGHTS_ENABLED=false."""
    from jarvis_v6.config import load_settings

    monkeypatch.setenv("JARVIS_FLIGHTS_ENABLED", "false")
    monkeypatch.delenv("JARVIS_FLIGHTS_DISABLED", raising=False)
    assert load_settings({}).flights_enabled is True

    monkeypatch.setenv("JARVIS_FLIGHTS_DISABLED", "true")
    assert load_settings({}).flights_enabled is False


def test_the_map_still_reports_whether_flights_are_on(settings) -> None:
    assert settings.flights_enabled is True, "flights are on by default now"


# ---------------------------------------------- the W39 edge: 429 must not abort
async def test_a_rate_limited_primary_still_asks_the_second_source(settings, db) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(url_words(request))
        if "adsb.fi" in str(request.url):
            return httpx.Response(200, json={"aircraft": [KLM], "now": 1797282878})
        return httpx.Response(429)

    upstream = Upstream(settings=with_settings(settings, mock_upstream=False))
    upstream.client = http_client(handler)
    result = await build_registry().call("flights.overhead", {}, make_ctx(db, upstream))
    assert result.ok, "a 429 on one source is a reason to try the other, not to give up"
    assert result.data["source"] == "adsb.fi"
    assert calls == ["adsb.lol", "adsb.fi"]


async def test_rate_limited_on_every_source_is_still_a_typed_refusal(settings, db) -> None:
    upstream = Upstream(settings=with_settings(settings, mock_upstream=False))
    upstream.client = http_client(lambda request: httpx.Response(429))
    with pytest.raises(ToolError) as caught:
        await feeds.flights_overhead({}, make_ctx(db, upstream))
    assert caught.value.code == "upstream_rate_limited"
    assert caught.value.retry_after_s == 120


# ------------------------------------------------- the optional adsb.lol key (W39)
async def test_the_optional_key_goes_to_adsb_lol_and_nowhere_else(settings, db) -> None:
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append({"host": url_words(request),
                     "key": request.headers.get("x-api-key"),
                     "ua": request.headers.get("user-agent")})
        return httpx.Response(200, json=adsb_payload(KLM))

    keyed = with_settings(settings, mock_upstream=False, secrets={"ADSB_LOL_API_KEY": "k-123"})
    upstream = Upstream(settings=keyed)
    upstream.client = http_client(handler)
    result = await build_registry().call("flights.overhead", {}, make_ctx(db, upstream))
    assert result.ok
    assert seen and seen[0]["host"] == "adsb.lol" and seen[0]["key"] == "k-123"


async def test_keyless_still_works_and_sends_no_key_header(settings, db) -> None:
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append({"key": request.headers.get("x-api-key")})
        return httpx.Response(200, json=adsb_payload(KLM))

    upstream = Upstream(settings=with_settings(settings, mock_upstream=False, secrets={}))
    upstream.client = http_client(handler)
    result = await build_registry().call("flights.overhead", {}, make_ctx(db, upstream))
    assert result.ok
    assert seen[0]["key"] is None


def test_the_licence_attribution_follows_the_answering_source() -> None:
    """W39 audit: an adsb.fi answer must not be labelled as adsb.lol data."""
    assert feeds.FLIGHTS_ATTRIBUTION["adsb.lol"].endswith("ODbL 1.0")
    assert "adsb.fi" in feeds.FLIGHTS_ATTRIBUTION["adsb.fi"]
    assert "licence unconfirmed" in feeds.FLIGHTS_ATTRIBUTION["adsb.fi"]


async def test_an_adsb_fi_answer_carries_the_adsb_fi_attribution(settings, db) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if "adsb.fi" in str(request.url):
            return httpx.Response(200, json={"aircraft": [KLM], "now": 1})
        return httpx.Response(503)

    upstream = Upstream(settings=with_settings(settings, mock_upstream=False))
    upstream.client = http_client(handler)
    result = await build_registry().call("flights.overhead", {}, make_ctx(db, upstream))
    assert result.ok and result.data["source"] == "adsb.fi"
    assert "adsb.fi" in result.data["attribution"]
    assert "ODbL 1.0" not in result.data["attribution"]
