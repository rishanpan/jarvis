"""V8.2 server behaviour: context carry, the raised router cap, clause-first audio."""

from __future__ import annotations

import asyncio

import pytest

from jarvis_v6.context import build_context
from jarvis_v6.greeting import clock_line
from jarvis_v6.llm import LLMResponse
from jarvis_v6.tools import build_registry, route_tools


def names(specs) -> list[str]:
    return [spec.name for spec in specs]


def test_the_old_eight_tool_cap_is_gone(registry) -> None:
    specs = route_tools(
        "show the map with planes, the news, my calendar and the weather, then screenshot it",
        registry,
        {"ui", "vision", "system"},
    )
    assert len(specs) > 8
    assert len(specs) <= 16


def test_context_carry_view_scores_map_tools(registry) -> None:
    specs = names(route_tools("now zoom in closer", registry, {"ui"}, view="map"))
    assert "ui.map_navigate" in specs


def test_context_carry_recent_tool_survives_the_cap(registry) -> None:
    specs = names(route_tools("do that again", registry, {"ui"}, recent=["ui.flight.select"]))
    assert "ui.flight.select" in specs


def test_the_orchestrator_routes_with_the_view_and_the_last_tools(orchestrator) -> None:
    orchestrator.db.set_meta("view:dev_ctx", "map")
    orchestrator.db.set_meta("tools:dev_ctx", '["ui.flight.select"]')
    specs = orchestrator._tool_plan("dev_ctx", "sess_ctx", "and now closer", {"ui"})
    chosen = names(specs)
    assert "ui.map_navigate" in chosen
    assert "ui.flight.select" in chosen


def test_the_prompt_carries_the_right_greeting(orchestrator, db) -> None:
    bundle = build_context(
        db, orchestrator.settings.budgets, "sess_greet", "hello", [], extra_system=clock_line()
    )
    assert "Europe/Berlin" in bundle.messages[0]["content"]
    assert "Good " in bundle.messages[0]["content"] or "Late night" in bundle.messages[0]["content"]


class _CountingSpeech:
    def __init__(self) -> None:
        self.asked: list[str] = []

    async def synthesise(self, text: str):
        self.asked.append(text)

        class _Clip:
            audio = b"\x00\x00\x01\x00"
            usd = 0.0
            characters = len(text)
            words: list = []
            content_type = "audio/pcm"

        return _Clip()


@pytest.mark.asyncio
async def test_first_audio_starts_on_a_clause_then_speaks_sentences(orchestrator) -> None:
    """First-audio lever: a finished clause is enough to start speaking.

    The rest of the reply must still arrive, in order, exactly once: this is the
    check that says the speed change did not drop or duplicate text.
    """
    orchestrator.speech = _CountingSpeech()
    reply = (
        "The map is already open in the corner of your screen, so every plane over Delft is in view. "
        "I left the camera where you had it."
    )

    async def fake_stream(messages, tools, max_tokens=None, timeout=None):
        # Two deltas, because the clause branch only exists while the first
        # sentence is still arriving: one delta with the full stop would take
        # the sentence path and prove nothing about starting early.
        yield "delta", "The map is already open in the corner of your screen, "
        await asyncio.sleep(0.02)
        yield "delta", "so every plane over Delft is in view. I left the camera where you had it."
        yield "done", LLMResponse(text=reply)

    orchestrator.llm.stream = fake_stream  # type: ignore[assignment]

    async def emit(event_type, payload):
        return None

    async def emit_audio(pcm: bytes) -> None:
        return None

    outcome = await orchestrator.run_turn(
        text="Jarvis, where are the planes",
        device_id="dev_clause",
        session_id="sess_clause",
        capabilities=set(),
        emit=emit,
        emit_audio=emit_audio,
        speak=True,
    )
    asked = orchestrator.speech.asked
    assert asked, "nothing was spoken"
    assert asked[0].endswith(","), asked[0]
    spoken = " ".join(unit.strip() for unit in asked)
    for fragment in ("The map is already open", "so every plane over Delft is in view.", "I left the camera"):
        assert fragment in spoken
    assert spoken.count("every plane over Delft") == 1


@pytest.mark.asyncio
async def test_the_new_v82_view_ids_are_accepted(registry, db, upstream) -> None:
    """CONTRACTS-v82 adds `pc`; an enum the server rejects is a tool that fails."""
    from jarvis_v6.tools import ToolContext

    async def client_call(name, args, deadline_ms=3000):
        return {"ok": True, "data": {"view": args.get("view"), "opened": True}}

    ctx = ToolContext(
        db=db,
        upstream=upstream,
        device_id="dev_views",
        session_id="sess_views",
        turn_id="turn_views",
        capabilities={"ui"},
        client_call=client_call,
        registry=registry,
    )
    for view in ("pc", "chat", "cloud_desktop", "map3d"):
        result = await registry.call("ui.open_view", {"view": view}, ctx)
        assert result.ok, (view, result.error)
    assert db.get_meta("view:dev_views") == "map3d"


def test_the_greeting_endpoint_is_open_and_local(client) -> None:
    response = client.get("/v1/greeting")
    assert response.status_code == 200
    body = response.json()
    assert body["timezone"] == "Europe/Berlin"
    assert body["period"] in {"morning", "afternoon", "evening", "late_night"}
    assert body["text"].endswith("Sir")


def test_the_flight_tools_match_atlas_contract(registry) -> None:
    """CONTRACTS-v82 §1.2: these four names and no others; extras are rejected."""
    expected = {
        "ui.flight.list": {"limit", "filter"},
        "ui.flight.select": {"callsign", "icao24", "follow"},
        "ui.flight.camera": {"callsign", "icao24", "view", "zoom", "range_nm"},
        "ui.flight.filter": {"callsign", "type", "min_altitude", "max_altitude", "clear"},
    }
    for name, props in expected.items():
        spec = registry.get(name)
        assert set(spec.input_schema["properties"]) == props, name
        assert spec.input_schema["additionalProperties"] is False


def test_the_open_view_tool_speaks_the_camera_contract(registry) -> None:
    spec = registry.get("ui.open_view")
    props = spec.input_schema["properties"]
    for name in ("lat", "lon", "zoom", "pitch", "bearing", "mode"):
        assert name in props, name
    assert props["mode"]["enum"] == ["2d", "3d"]


def test_the_detection_adapter_takes_no_arguments(registry) -> None:
    """The client entry reads the frame; argument names it ignores would lie."""
    spec = registry.get("vision.objects.detect")
    assert spec.input_schema["properties"] == {}
    assert spec.capability == "vision"


@pytest.mark.asyncio
async def test_the_detection_adapter_passes_the_client_answer_through(registry, db, upstream) -> None:
    from jarvis_v6.tools import ToolContext

    answer = {
        "source": "desk", "live": True, "count": 1,
        "objects": [{"label": "laptop", "score": 0.81, "box": [0.1, 0.2, 0.5, 0.6]}],
    }

    async def client_call(name, args, deadline_ms=3000):
        assert name == "vision.objects.detect"
        return {"ok": True, "data": answer}

    ctx = ToolContext(
        db=db,
        upstream=upstream,
        device_id="dev_detect",
        session_id="sess_detect",
        turn_id="turn_detect",
        capabilities={"vision"},
        client_call=client_call,
        registry=registry,
    )
    result = await registry.call("vision.objects.detect", {}, ctx)
    assert result.ok, result.error
    assert result.data["count"] == 1 and result.data["objects"][0]["label"] == "laptop"


def test_the_prompt_says_which_view_is_open(orchestrator, db) -> None:
    db.set_meta("view:dev_ctx", "map")
    line = orchestrator._view_line("dev_ctx")
    assert line == "The desktop app's active view is map."
    assert orchestrator._view_line("dev_none") == ""


@pytest.mark.asyncio
async def test_an_explicit_command_skips_the_model(orchestrator) -> None:
    """The speed lever: tool runs, one canned line, no model call in between."""
    order: list[str] = []

    async def fake_client(name, args, deadline_ms=3000):
        order.append(name)
        return {"ok": True, "data": {"view": args.get("view"), "opened": True}}

    orchestrator.client_call_factory = lambda device_id: fake_client
    outcome = await orchestrator.run_turn(
        text="Could you open the news for me?",
        device_id="dev_fast",
        session_id="sess_fast",
        capabilities={"ui"},
        emit=lambda *_args, **_kwargs: _done(),
        emit_audio=lambda _pcm: _done(),
        speak=True,
    )
    assert order == ["ui.open_view"]
    assert [call["name"] for call in outcome.tool_calls] == ["ui.open_view"]
    assert outcome.spoken == "News is open."
    assert outcome.usd == 0.0
    assert outcome.first_audio_ms is not None


async def _done():
    return None


@pytest.mark.asyncio
async def test_a_refused_fast_tool_falls_back_to_the_model(orchestrator) -> None:
    async def refused(name, args, deadline_ms=3000):
        return {"ok": False, "error": {"code": "not_supported", "message": "old client"}}

    orchestrator.client_call_factory = lambda device_id: refused

    async def fake_stream(messages, tools, max_tokens=None, timeout=None):
        yield "delta", "This build can't open that window."
        yield "done", LLMResponse(text="This build can't open that window.")

    orchestrator.llm.stream = fake_stream  # type: ignore[assignment]

    outcome = await orchestrator.run_turn(
        text="Could you open the news for me?",
        device_id="dev_slow",
        session_id="sess_slow",
        capabilities={"ui"},
        emit=lambda *_args, **_kwargs: _done(),
        emit_audio=lambda _pcm: _done(),
        speak=False,
    )
    assert outcome.spoken == ""
    assert outcome.text.startswith("This build can't")
    assert outcome.tool_calls[0]["name"] == "ui.open_view"
    assert outcome.tool_calls[0]["ok"] is False


@pytest.mark.asyncio
async def test_a_silent_model_still_produces_sound(orchestrator) -> None:
    """Every spoken turn must emit a segment, even if the model says nothing."""

    async def empty_stream(messages, tools, max_tokens=None, timeout=None):
        yield "done", LLMResponse(text="")

    orchestrator.llm.stream = empty_stream  # type: ignore[assignment]
    orchestrator.speech = _CountingSpeech()
    outcome = await orchestrator.run_turn(
        text="How is the weather in Delft?",
        device_id="dev_silent",
        session_id="sess_silent",
        capabilities=set(),
        emit=lambda *_args, **_kwargs: _done(),
        emit_audio=lambda _pcm: _done(),
        speak=True,
    )
    assert outcome.spoken.startswith("I couldn't turn that")
    assert outcome.first_audio_ms is not None
    assert outcome.text.strip()


@pytest.mark.asyncio
async def test_a_tool_heavy_turn_ends_with_a_reply(orchestrator) -> None:
    """Three tool rounds then a forced no-tools answer; a silent fourth is caught."""
    from jarvis_v6.llm import ToolCall

    calls = {"n": 0}

    async def tool_stream(messages, tools, max_tokens=None, timeout=None):
        calls["n"] += 1
        if tools:
            call = ToolCall(id=f"c{calls['n']}", name="memory.search", arguments='{"query": "x"}')
            yield "done", LLMResponse(text="", tool_calls=[call])
        else:
            yield "delta", "I looked, and there is nothing useful."
            yield "done", LLMResponse(text="I looked, and there is nothing useful.")

    orchestrator.llm.stream = tool_stream  # type: ignore[assignment]
    orchestrator.speech = _CountingSpeech()
    outcome = await orchestrator.run_turn(
        text="Search your memory for my old project then tell me what you found.",
        device_id="dev_tools",
        session_id="sess_tools",
        capabilities=set(),
        emit=lambda *_args, **_kwargs: _done(),
        emit_audio=lambda _pcm: _done(),
        speak=True,
    )
    assert outcome.first_audio_ms is not None
    assert "nothing useful" in outcome.spoken
    assert calls["n"] == 4, "three tool rounds plus the forced answer"


@pytest.mark.asyncio
async def test_a_model_error_is_spoken_not_silent(orchestrator) -> None:
    from jarvis_v6.errors import ToolError

    async def failing_stream(messages, tools, max_tokens=None, timeout=None):
        yield "error", ToolError("upstream_unavailable", "My brain is having a moment.")
        yield "done", LLMResponse(text="", finish_reason="error")

    orchestrator.llm.stream = failing_stream  # type: ignore[assignment]
    orchestrator.speech = _CountingSpeech()
    outcome = await orchestrator.run_turn(
        text="How is the weather in Delft?",
        device_id="dev_err",
        session_id="sess_err",
        capabilities=set(),
        emit=lambda *_args, **_kwargs: _done(),
        emit_audio=lambda _pcm: _done(),
        speak=True,
    )
    assert outcome.error is not None
    assert "brain is having a moment" in outcome.spoken
    assert outcome.first_audio_ms is not None


@pytest.mark.asyncio
async def test_a_flight_tool_hands_the_client_a_real_deadline() -> None:
    """BUG-21: `4.0` was passed as milliseconds, so 4 ms instead of 4 s."""
    from jarvis_v6.tools import ui_tools
    from jarvis_v6.tools import _ui_flight

    seen: list[float] = []

    async def fake_call(name, args, ctx, deadline_ms=3500):
        seen.append(deadline_ms)
        from jarvis_v6.tools.base import ToolResult

        return ToolResult(ok=True, data={})

    original = ui_tools._call
    ui_tools._call = fake_call
    try:
        handler = _ui_flight("ui.flight.list")
        await handler({}, None)
    finally:
        ui_tools._call = original
    assert seen == [4000]
