"""F05: routing and discovery, against the real registry.

The three bugs these tests pin down, all confirmed in V8.0.1 source:

1. `route_tools` matched 15 regex groups and took the first 8 names in table
   order. `ui.track_flight` was registered at `tools/__init__.py:~625` and in no
   group, so the model was never told it existed.
2. The routed set was frozen for the turn, so a follow-up sentence ("now zoom
   in") could not reach a tool the first sentence had not selected.
3. There was no discovery at all: a tool that missed the shortlist was
   unreachable rather than one call away.
"""

from __future__ import annotations

import json

import pytest

from jarvis_v6.tools import PROMPT_SCHEMA_CHARS, ToolContext, build_registry, route_tools


@pytest.fixture()
def registry():
    return build_registry()


def names(specs) -> set[str]:
    return {spec.name for spec in specs}


def test_a_registered_tool_with_no_keyword_group_is_still_routable(registry) -> None:
    """`ui.track_flight` was in no route group, so the model never saw it."""
    specs = route_tools("follow that plane over the Hague", registry, {"ui"})
    assert "ui.track_flight" in names(specs)


def test_a_follow_up_reaches_tools_the_first_sentence_did_not_route(registry) -> None:
    # V8.2 offers every tool either way, so the follow-up is proved by order:
    # its map tools come ahead of the ones the weather sentence favoured, and
    # the conversation is what carries "now zoom in" without the word "map".
    first = [spec.name for spec in route_tools("what's the weather", registry, {"ui"}, view="weather")]
    second = [spec.name for spec in route_tools(
        "now zoom in on Delft", registry, {"ui"}, view="map"
    )]
    assert "map.view" in second or "ui.map_navigate" in second
    assert "weather.now" in first
    assert second.index("ui.map_navigate") < second.index("weather.now")
    follow_up = [
        spec.name for spec in route_tools(
            "make it closer", registry, {"ui"}, view="map", conversation=["show me the station"]
        )
    ]
    assert "ui.map_navigate" in follow_up


def test_discovery_is_always_in_the_prompt(registry) -> None:
    """Whatever the sentence says, the way out of a missing tool stays visible."""
    for utterance in ("", "hmm", "play some music", "what's the weather"):
        assert {"tools.search", "tools.describe", "tools.availability"} <= names(
            route_tools(utterance, registry, {"ui", "vision"})
        )


def test_the_prompt_stays_inside_its_schema_budget(registry) -> None:
    generous = route_tools("open the map and show the news and my calendar", registry, {"ui"}, limit=40)
    spent = sum(len(json.dumps(spec.openai_schema())) for spec in generous)
    assert spent <= PROMPT_SCHEMA_CHARS + 2_000  # the always-set is never evicted


def test_routing_is_deterministic(registry) -> None:
    """A prompt that reshuffles between identical turns is unreproducible."""
    one = [spec.name for spec in route_tools("show me the resistor bands", registry, {"ui"})]
    two = [spec.name for spec in route_tools("show me the resistor bands", registry, {"ui"})]
    assert one == two


def test_a_client_tool_needs_its_capability_to_be_routed(registry) -> None:
    assert "ui.track_flight" not in names(route_tools("follow that plane", registry, set()))
    assert "vision.look" not in names(route_tools("look at my desk", registry, set()))


def make_ctx(registry) -> ToolContext:
    from jarvis_v6.config import load_settings
    from jarvis_v6.db import Database
    from jarvis_v6.upstream import Upstream
    import tempfile

    settings = load_settings(
        {
            "data_dir": tempfile.mkdtemp(prefix="routing-"),
            "secrets_file": tempfile.mkdtemp(prefix="routing-s-") + "/openrouter.env",
            "mock_upstream": True,
            "database_path": ":memory:",
        }
    )
    return ToolContext(
        db=Database(":memory:"),
        upstream=Upstream(settings=settings),
        device_id="dev",
        session_id="sess",
        turn_id="turn",
        capabilities={"ui", "vision"},
        registry=registry,
    )


@pytest.mark.asyncio
async def test_search_finds_a_tool_by_what_the_user_wants(registry) -> None:
    ctx = make_ctx(registry)
    result = await registry.call("tools.search", {"query": "follow an aircraft"}, ctx)
    assert result.ok
    found = {tool["name"] for tool in result.data["tools"]}
    assert "ui.track_flight" in found
    assert result.data["revision"].startswith("sha256:")


@pytest.mark.asyncio
async def test_search_says_so_when_nothing_matches(registry) -> None:
    """Nothing in the registry matches: the honest answer is an empty list and a reason."""
    ctx = make_ctx(registry)
    result = await registry.call("tools.search", {"query": "xyzzy plugh"}, ctx)
    assert result.ok and result.data["tools"] == []
    assert "not be configured" in result.data["note"]


@pytest.mark.asyncio
async def test_describe_records_what_the_turn_may_now_call(registry) -> None:
    ctx = make_ctx(registry)
    assert ctx.discovered == []
    result = await registry.call("tools.describe", {"names": ["ui.track_flight"]}, ctx)
    assert result.ok
    assert [tool["name"] for tool in result.data["tools"]] == ["ui.track_flight"]
    assert result.data["tools"][0]["input"]["type"] == "object"
    assert ctx.discovered == ["ui.track_flight"]
    # Describing the same tool twice must not duplicate the schema in the prompt.
    await registry.call("tools.describe", {"names": ["ui.track_flight"]}, ctx)
    assert ctx.discovered == ["ui.track_flight"]


@pytest.mark.asyncio
async def test_describe_accepts_the_wire_name_too(registry) -> None:
    ctx = make_ctx(registry)
    result = await registry.call("tools.describe", {"names": ["ui_track_flight"]}, ctx)
    assert result.ok and result.data["tools"][0]["name"] == "ui.track_flight"


@pytest.mark.asyncio
async def test_availability_explains_an_unconfigured_tool(registry) -> None:
    ctx = make_ctx(registry)
    spec = registry.get("flights.overhead")
    spec.availability, spec.availability_reason = "blocked_by_policy", "the feed licence is unresolved"
    try:
        result = await registry.call("tools.availability", {"names": ["flights.overhead"]}, ctx)
        entry = result.data["tools"][0]
        assert entry["availability"] == "blocked_by_policy"
        assert "licence" in entry["availability_reason"]
        # Visible to the model on purpose: the right answer is a sentence.
        assert "flights.overhead" in names(route_tools("planes overhead", registry, {"ui"}))
    finally:
        spec.availability, spec.availability_reason = "ready", None


@pytest.mark.asyncio
async def test_availability_reports_what_the_device_did_not_offer(registry) -> None:
    ctx = make_ctx(registry)
    ctx.capabilities = set()
    result = await registry.call("tools.availability", {"names": ["ui.track_flight"]}, ctx)
    entry = result.data["tools"][0]
    assert entry["capability"] == "ui" and entry["ready_here"] is False


# ---------------------------------------------------------------- review fixes
@pytest.mark.asyncio
async def test_describe_cannot_open_the_door_a_route_would_keep_shut(registry) -> None:
    """Discovery is a second entrance to the prompt, so the same gate holds.

    A described tool is appended to the next model round. Without this check, a
    client tool whose capability the device never declared would arrive through
    `tools.describe` even though `route_tools` would never offer it.
    """
    ctx = make_ctx(registry)
    ctx.capabilities = set()
    result = await registry.call("tools.describe", {"names": ["ui.track_flight"]}, ctx)
    assert result.ok
    assert result.data["tools"] == [] and result.data["missing"] == ["ui.track_flight"]
    assert ctx.discovered == []


@pytest.mark.asyncio
async def test_describe_refuses_an_unavailable_tool(registry) -> None:
    ctx = make_ctx(registry)
    spec = registry.get("news.headlines")
    spec.availability = "unavailable"
    try:
        result = await registry.call("tools.describe", {"names": ["news.headlines"]}, ctx)
        assert result.data["tools"] == [] and ctx.discovered == []
    finally:
        spec.availability = "ready"


def test_words_from_any_alphabet_and_two_letter_commands(registry) -> None:
    from jarvis_v6.tools.base import tokenize

    assert tokenize("München café") == {"münchen", "café"}
    assert "tv" in tokenize("turn the tv on")
    # An empty or punctuation-only sentence still gets the old floor rather than
    # a prompt made only of discovery tools.
    assert "weather.any" in names(route_tools("", registry, {"ui"}))
    assert "ui.open_view" in names(route_tools("...", registry, {"ui"}))


def test_a_plural_reaches_the_singular_tool(registry) -> None:
    assert "flights.overhead" in names(route_tools("any flights overhead?", registry, {"ui"}))


def test_a_pasted_email_cannot_hide_or_add_a_tool(registry) -> None:
    """With no shortlist to hijack, a paste must not change the offerable set.

    The first 40 words and the five-body-hit cap still bound the scoring, so a
    caller that asks for `limit=10` cannot have every slot filled by a paste.
    """
    paste = " ".join(f"word{i} map news calendar drive spotify flight vision" for i in range(200))
    available = {spec.name for spec in registry.available({"ui", "vision"})}
    offered = names(route_tools(paste, registry, {"ui", "vision"}))
    assert offered <= available
    assert len(offered) <= 16
    assert len(route_tools(paste, registry, {"ui", "vision"}, limit=10)) <= 10
    # The short command still wins on its own sentence.
    assert "ui.track_flight" in names(route_tools("follow that plane", registry, {"ui"}))
