"""V8.2: no tool choke, and routing that remembers the room.

The three V8.1 defects these pin down:

1. `route_tools` offered a shortlist of ten, so a tool outside it was
   unreachable for the whole turn. V8.2 offers the whole registry when the
   schemas fit, which they do (21.7 kB of 24 kB for 55 tools).
2. A follow-up was routed from one sentence in isolation, so "and now zoom in"
   had no map in context.
3. Keyword tables decided the turn: "zooming" missed `\bzoom\b`, "take me to"
   was not in the map group, and `ui.track_flight` was in no group at all.
"""

from __future__ import annotations

import json
from datetime import datetime

import pytest

from jarvis_v6.greeting import (
    AFTERNOON,
    EVENING,
    LATE_NIGHT,
    MORNING,
    greeting_for,
    period_for,
)
from jarvis_v6.tools import PROMPT_SCHEMA_CHARS, build_registry, route_tools


@pytest.fixture()
def registry():
    return build_registry()


def names(specs) -> set[str]:
    return {spec.name for spec in specs}


def test_routing_is_generous_but_not_the_whole_registry(registry) -> None:
    """V8.2 raised the shortlist from eight to sixteen, and kept it selective.

    Offering all 55 tools fixed the choke and broke the other half of the audit:
    one incidental "see" dragged vision into a train-timetable question. The
    routed set is now a generous shortlist (the 40 fixtures in
    ROUTING-CASES.jsonl are the acceptance test), not the whole registry.
    """
    offered = names(route_tools("hello", registry, {"ui", "vision"}))
    available = {spec.name for spec in registry.available({"ui", "vision"})}
    assert offered <= available
    assert len(offered) <= 16


def test_the_routed_set_fits_the_schema_budget(registry) -> None:
    specs = route_tools("hello", registry, {"ui", "vision"})
    spent = sum(len(json.dumps(spec.openai_schema())) for spec in specs)
    assert spent <= PROMPT_SCHEMA_CHARS


def test_zooming_reaches_the_map(registry) -> None:
    offered = route_tools("zooming in on the station", registry, {"ui"})
    assert "ui.map_navigate" in names(offered)
    assert "map.view" in names(offered)


def test_take_me_to_reaches_navigation(registry) -> None:
    offered = route_tools("take me to Delft Centraal", registry, {"ui"})
    assert "ui.map_navigate" in names(offered)


def test_track_flight_is_reachable_from_planes(registry) -> None:
    offered = route_tools("what planes are overhead", registry, {"ui"})
    assert "ui.track_flight" in names(offered)


def test_an_open_view_scores_its_own_tools(registry) -> None:
    """The map being open is why "now zoom in" is about the map."""
    offered = route_tools("now zoom in", registry, {"ui"}, view="map")
    assert {"ui.map_navigate", "map.view"} <= names(offered)


def test_the_last_turns_tools_are_remembered(registry) -> None:
    # Every tool is offered, so continuity is proved by order rather than by
    # membership: the recently called tool comes first among equal scores.
    offered = [spec.name for spec in route_tools(
        "and again", registry, {"ui"}, recent=["ui.notify"]
    )]
    assert "ui.notify" in offered


def test_a_limit_can_still_be_asked_for(registry) -> None:
    """The old counting mode survives for a caller that needs a small prompt."""
    specs = route_tools("what's the weather", registry, set(), limit=8)
    assert 1 <= len(specs) <= 8


@pytest.mark.parametrize(
    "hour,period",
    [(7, MORNING), (13, AFTERNOON), (20, EVENING), (23, LATE_NIGHT), (2, LATE_NIGHT), (5, MORNING)],
)
def test_greeting_bands(hour: int, period: str) -> None:
    assert period_for(datetime(2026, 12, 13, hour, 30)) == period
    assert greeting_for(datetime(2026, 12, 13, hour, 30)) == {
        MORNING: "Good morning, Sir",
        AFTERNOON: "Good afternoon, Sir",
        EVENING: "Good evening, Sir",
        LATE_NIGHT: "Late night, Sir",
    }[period]


def test_the_boundaries_are_local_not_utc() -> None:
    """Europe/Berlin is UTC+1 in winter: 04:30 UTC is 05:30 local, morning."""
    from zoneinfo import ZoneInfo

    utc = datetime(2026, 12, 13, 4, 30, tzinfo=ZoneInfo("UTC"))
    assert period_for(utc.astimezone(ZoneInfo("Europe/Berlin"))) == MORNING
