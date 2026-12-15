"""Tool registry gates: schema validity, argument strictness, no-raise, RPC."""

from __future__ import annotations

import asyncio
import json

import pytest

from jarvis_v6.errors import ToolError
from jarvis_v6.tools import ToolContext, ToolSpec, build_registry, route_tools
from jarvis_v6.tools.base import Registry, idempotency_key, validate


def make_ctx(db, upstream, **kwargs) -> ToolContext:
    return ToolContext(
        db=db,
        upstream=upstream,
        device_id="dev_test",
        session_id="sess_test",
        turn_id="turn_test",
        **kwargs,
    )


def test_every_tool_has_a_valid_registry_entry(registry) -> None:
    assert len(registry.names()) >= 18
    for spec in registry.specs():
        entry = spec.registry_entry()
        assert entry["name"] == spec.name
        assert entry["description"], spec.name
        assert entry["input"]["type"] == "object"
        assert entry["input"].get("additionalProperties") is False, spec.name
        assert json.dumps(entry), "registry entry must be serialisable"
        if spec.side_effecting:
            assert spec.idempotent, f"{spec.name} is side-effecting without idempotency"
        if spec.class_ == "client":
            assert spec.capability, f"{spec.name} is client-delegated without a capability"


def test_registry_rejects_a_side_effecting_tool_without_idempotency() -> None:
    registry = Registry()

    async def handler(args, ctx):
        return None  # pragma: no cover

    with pytest.raises(ValueError):
        registry.register(
            ToolSpec(name="bad.write", description="x", handler=handler, side_effecting=True)
        )


@pytest.mark.parametrize(
    "schema,value,expect_ok",
    [
        ({"type": "object", "properties": {"n": {"type": "integer"}}}, {"n": "50"}, False),
        ({"type": "object", "properties": {"n": {"type": "integer"}}}, {"n": 50}, True),
        ({"type": "object", "properties": {"n": {"type": "boolean"}}}, {"n": 1}, False),
        (
            {"type": "object", "properties": {"x": {"type": "string"}}, "additionalProperties": False},
            {"x": "a", "y": "b"},
            False,
        ),
        ({"type": "object", "properties": {"s": {"type": "string"}}}, {"s": "x" * 500}, False),
        ({"type": "object", "properties": {"a": {"type": "array"}}}, {"a": list(range(80))}, False),
        ({"type": "object", "properties": {"e": {"enum": ["a", "b"]}}}, {"e": "c"}, False),
        ({"type": "object", "properties": {"n": {"type": "integer", "minimum": 3}}}, {"n": 2}, False),
    ],
)
def test_validator_never_coerces(schema, value, expect_ok) -> None:
    problems = validate(schema, value)
    assert (not problems) is expect_ok, problems


@pytest.mark.asyncio
async def test_unknown_tool_lists_the_valid_names(registry, db, upstream) -> None:
    result = await registry.call("nope.nothing", {}, make_ctx(db, upstream))
    assert not result.ok
    assert result.error is not None and result.error.code == "not_supported"
    assert "weather.now" in result.error.message


@pytest.mark.asyncio
async def test_a_raising_tool_becomes_an_error_envelope(registry, db, upstream) -> None:
    """The v5.2.6 lesson: no tool may raise into the turn loop."""

    async def explode(args, ctx):
        raise RuntimeError("boom")

    registry.register(
        ToolSpec(name="test.explode", description="raises on purpose", handler=explode, timeout_s=1.0)
    )
    result = await registry.call("test.explode", {}, make_ctx(db, upstream))
    assert not result.ok
    assert result.error is not None
    assert result.error.code == "internal"
    assert "boom" not in result.error.message


@pytest.mark.asyncio
async def test_a_slow_tool_times_out_without_hanging(registry, db, upstream) -> None:
    async def slow(args, ctx):
        await asyncio.sleep(5)
        return None  # pragma: no cover

    registry.register(
        ToolSpec(name="test.slow", description="sleeps", handler=slow, timeout_s=0.2)
    )
    result = await registry.call("test.slow", {}, make_ctx(db, upstream))
    assert not result.ok
    assert result.error is not None and result.error.code == "timeout"


@pytest.mark.asyncio
async def test_every_server_tool_survives_a_broken_upstream(registry, db, upstream) -> None:
    """Fault-inject every tool: each must answer, none may raise."""
    ctx = make_ctx(db, upstream)
    for spec in registry.specs():
        result = await registry.call(spec.name, {}, ctx)
        assert result.error is None or result.error.code in {
            "not_configured",
            "upstream_unavailable",
            "client_unavailable",
            "invalid_arguments",
            "conflict",
            "timeout",
            "not_supported",
            "internal",
        }, spec.name
        assert 0 <= result.ms < 30_000


@pytest.mark.asyncio
async def test_client_tool_without_a_client_is_client_unavailable(registry, db, upstream) -> None:
    result = await registry.call("system.stats", {}, make_ctx(db, upstream, capabilities={"system"}))
    assert not result.ok
    assert result.error is not None and result.error.code == "client_unavailable"


@pytest.mark.asyncio
async def test_client_tool_with_a_client_round_trips(registry, db, upstream) -> None:
    async def client_call(name, args, deadline_ms):
        return {"ok": True, "data": {"cpu": 0.23, "ram": 0.61, "name": name}}

    ctx = make_ctx(db, upstream, capabilities={"system"}, client_call=client_call)
    result = await registry.call("system.stats", {}, ctx)
    assert result.ok and result.data["cpu"] == 0.23


@pytest.mark.asyncio
async def test_client_tool_deadline_is_enforced(registry, db, upstream) -> None:
    async def slow_client(name, args, deadline_ms):
        await asyncio.sleep(0.5)
        return {"ok": True, "data": {}}

    ctx = make_ctx(db, upstream, capabilities={"nowplaying"}, client_call=slow_client)
    registry.get("nowplaying.status").timeout_s = 0.1  # type: ignore[union-attr]
    result = await registry.call("nowplaying.status", {}, ctx)
    assert not result.ok
    assert result.error is not None and result.error.code == "timeout"


def test_undeclared_capability_hides_the_tool(registry) -> None:
    names = {spec.name for spec in registry.available(set())}
    assert "system.stats" not in names
    assert "weather.now" in names
    names_with = {spec.name for spec in registry.available({"system"})}
    assert "system.stats" in names_with


def test_routing_keeps_the_prompt_inside_its_schema_budget(registry) -> None:
    # V8.2 removed the ten-tool choke on purpose: every available tool is
    # offered when the schemas fit, because a sentence must not decide which
    # registered tools exist for the turn. The real bound is characters, and the
    # sentence still has to bring its own tools to the front.
    import json

    from jarvis_v6.tools import PROMPT_SCHEMA_CHARS

    specs = route_tools("what's the weather like and show me the resistor bands", registry, set())
    spent = sum(len(json.dumps(spec.openai_schema())) for spec in specs)
    assert spent <= PROMPT_SCHEMA_CHARS
    assert "weather.now" in {s.name for s in specs}
    assert "resistor.read" in {s.name for s in specs}


def test_idempotency_key_is_canonical() -> None:
    a = idempotency_key("t1", "timer.start", {"minutes": 50, "x": 1})
    b = idempotency_key("t1", "timer.start", {"x": 1, "minutes": 50})
    assert a == b
    assert a != idempotency_key("t2", "timer.start", {"minutes": 50})


@pytest.mark.asyncio
async def test_cache_serves_the_second_call(db, upstream) -> None:
    registry = build_registry()
    calls = {"n": 0}

    async def counted(args, ctx):
        calls["n"] += 1
        from jarvis_v6.tools.base import ToolResult

        return ToolResult(ok=True, data={"n": calls["n"]})

    registry.register(
        ToolSpec(name="test.cached", description="counts", handler=counted, cache_ttl_s=60.0)
    )
    ctx = make_ctx(db, upstream)
    first = await registry.call("test.cached", {}, ctx)
    second = await registry.call("test.cached", {}, ctx)
    assert first.data["n"] == 1
    assert second.data["n"] == 1 and second.cached
    assert calls["n"] == 1


@pytest.mark.asyncio
async def test_resistor_and_pinout_are_pure_and_correct(registry, db, upstream) -> None:
    ctx = make_ctx(db, upstream)
    bands = await registry.call("resistor.read", {"value": "4k7"}, ctx)
    assert bands.ok and bands.data["display"] == "4.7 kΩ"
    back = await registry.call("resistor.read", {"bands": ["yellow", "violet", "red", "gold"]}, ctx)
    assert back.ok and back.data["value"] == 4700
    pin = await registry.call("pinout.lookup", {"board": "esp32", "pin": "GPIO6"}, ctx)
    assert pin.ok and pin.data["rows"][0]["warn"]


@pytest.mark.asyncio
async def test_flights_is_no_longer_gated_behind_a_licence(registry, db, upstream) -> None:
    """W39: the OpenSky licence gate went with OpenSky; the feed is on by default.

    The registry still refuses in words when an operator switches it off, and
    test_flights_v82.py covers that switch, the open feed and its empty answer.
    """
    assert upstream.settings.flights_enabled is True


def test_the_wire_name_resolves_back_to_the_registry_name(registry) -> None:
    """P0 found live: the model is given `resistor_read`, not `resistor.read`.

    OpenAI-style function names cannot contain dots, so openai_schema()
    sanitises them. Without a reverse map, every model-issued tool call came
    back not_supported and the model narrated it as "the tool is down".
    """
    assert registry.get("resistor_read") is None, "the dot name is the registry key"
    spec = registry.resolve("resistor_read")
    assert spec is not None and spec.name == "resistor.read"
    assert registry.resolve("resistor.read").name == "resistor.read"
    assert registry.resolve("nothing_at_all") is None


@pytest.mark.asyncio
async def test_a_tool_called_by_its_wire_name_runs(registry, db, upstream) -> None:
    result = await registry.call("resistor_read", {"value": "4k7"}, make_ctx(db, upstream))
    assert result.ok, result.error
    assert result.data["display"] == "4.7 kΩ"


def test_every_openai_schema_name_maps_back(registry) -> None:
    """No tool may be offered to the model under a name it cannot call back."""
    for spec in registry.specs():
        wire = spec.openai_schema()["function"]["name"]
        assert wire == spec.name.replace(".", "_")
        resolved = registry.resolve(wire)
        assert resolved is not None and resolved.name == spec.name, spec.name
