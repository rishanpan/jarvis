"""A model's tool-call envelope is protocol, not speech (B2-020, ship blocker).

Live 08:17 board, B2-020 turns 1 and 2, verbatim `spoken`:

    On it. <｜DSML｜ calls> <｜DSML｜ invoke name="tools_availability"> ...
    On it. <｜DSML｜ invoke name="ui_arrange"> <parameter name="layout" ...

The tags arrive with three fullwidth vertical bars (U+FF5C), which is why a
plain `<|` matcher missed them. These tests build the markup from character
codes on purpose: the point is the shape, not a pasted literal.
"""

from __future__ import annotations

import json

import httpx
import pytest

from jarvis_v6.llm import LLMResponse, LLMClient, ToolCall
from jarvis_v6.orchestrator import Orchestrator  # noqa: F401  (fixture type)
from jarvis_v6.persona import sanitise_for_speech, split_protocol_stream, strip_protocol_markup
from jarvis_v6.upstream import Upstream

BARS = chr(0xFF5C) * 3


def tag(name: str, inner: str = "", attrs: str = "") -> str:
    return f"<{BARS} {name}{attrs}>{inner}</{BARS} {name}>"


def envelope(*calls: tuple[str, str]) -> str:
    """One calls block the way the model actually wrote it."""
    body = " ".join(
        tag("invoke", " ".join(tag("parameter", value, f' name="{key}"') for key, value in params.items()), f' name="{name}"')
        for name, params in calls
    )
    return tag("calls", " " + body)


LEAK_LINE = "On it. " + envelope(("tools_availability", {}))
TWO_TOOL_LINE = "On it. " + envelope(
    ("ui_arrange", {"layout": "grid"}),
    ("ui_open_view", {"view": "news"}),
)
FORBIDDEN = ("DSML", "<|", chr(0xFF5C), "invoke name=", "parameter name=")


def assert_no_markup(text: str) -> None:
    for marker in FORBIDDEN:
        assert marker not in text, f"{marker!r} leaked into {text!r}"


def test_the_live_b2_020_lines_are_scrubbed() -> None:
    for line in (LEAK_LINE, TWO_TOOL_LINE):
        assert strip_protocol_markup(line).strip() == "On it."
        assert sanitise_for_speech(line) == "On it."
        assert_no_markup(strip_protocol_markup(line))


def test_a_streamed_envelope_split_across_chunks_never_escapes() -> None:
    line = TWO_TOOL_LINE
    held = ""
    emitted = ""
    for index in range(0, len(line), 5):
        safe, held = split_protocol_stream(held + line[index:index + 5])
        emitted += safe
    tail, _ = split_protocol_stream(held, final=True)
    emitted += tail
    assert emitted.strip() == "On it."
    assert_no_markup(emitted)


def test_prose_containing_an_angle_bracket_is_not_swallowed() -> None:
    assert sanitise_for_speech("Set the pin to <5> volts.") == "Set the pin to <5> volts."
    safe, held = split_protocol_stream("Set the pin to 5 <")
    assert safe == "Set the pin to 5 " and held == "<"
    # A real tag name that is not protocol markup survives.
    assert sanitise_for_speech("Open <settings> now.") == "Open <settings> now."


def sse_body(pieces: list[str], tool_calls: list[dict] | None = None) -> bytes:
    chunks: list[dict] = [{"content": piece} for piece in pieces]
    if tool_calls:
        chunks.append({"tool_calls": tool_calls})
    lines = [
        "data: " + json.dumps({"choices": [{"delta": chunk, "finish_reason": None}]})
        for chunk in chunks
    ]
    lines.append("data: " + json.dumps({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}))
    lines.append("data: [DONE]")
    return ("\n\n".join(lines) + "\n\n").encode()


@pytest.mark.asyncio
async def test_the_llm_stream_never_yields_the_envelope(settings) -> None:
    import dataclasses

    settings.secrets["OPENROUTER_API_KEY"] = "sk-or-test"
    settings = dataclasses.replace(settings, mock_upstream=False)

    body = sse_body(
        ["On it. ", tag("calls"), " " + tag("invoke", tag("parameter", "grid", ' name="layout"'), ' name="ui_arrange"')],
        tool_calls=[{"index": 0, "id": "c1", "function": {"name": "ui_arrange", "arguments": '{"layout": "grid"}'}}],
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

    upstream = Upstream(settings=settings)
    upstream.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = LLMClient(upstream)
    deltas: list[str] = []
    final: LLMResponse | None = None
    try:
        async for kind, value in client.stream([{"role": "user", "content": "put them in a grid"}]):
            if kind == "delta":
                deltas.append(str(value))
            elif kind == "done":
                final = value
    finally:
        await upstream.client.aclose()

    spoken = "".join(deltas)
    assert spoken.strip() == "On it.", spoken
    assert_no_markup(spoken)
    assert final is not None and final.text.strip() == "On it."
    assert [call.name for call in (final.tool_calls if final else [])] == ["ui_arrange"]


@pytest.mark.asyncio
async def test_a_two_tool_turn_speaks_and_captions_no_markup(orchestrator) -> None:
    """End to end: the reply carries the envelope, two tools run, speech is clean."""
    original = orchestrator.llm.stream

    async def scripted(messages, tools=None, **kwargs):
        if any(message.get("role") == "tool" for message in messages):
            yield "delta", "Both views are open, Sir."
            yield "done", LLMResponse(text="Both views are open, Sir.", input_tokens=10, output_tokens=6)
            return
        yield "delta", "On it. "
        yield "delta", envelope(("ui_open_view", {"view": "news"}), ("ui_open_view", {"view": "research"}))
        yield "done", LLMResponse(
            text="On it. ",
            tool_calls=[
                ToolCall(id="c1", name="ui_open_view", arguments='{"view": "news"}'),
                ToolCall(id="c2", name="ui_open_view", arguments='{"view": "research"}'),
            ],
            input_tokens=30,
            output_tokens=12,
            finish_reason="tool_calls",
        )

    orchestrator.llm.stream = scripted  # type: ignore[assignment]
    segments: list[str] = []
    captions: list[str] = []

    async def emit(event_type, payload):
        if event_type == "speech.segment":
            segments.append(str(payload.get("text") or ""))
        if event_type == "state.appendAssistant":
            captions.append(str(payload.get("delta") or ""))

    async def emit_audio(chunk: bytes) -> None:
        return None

    try:
        outcome = await orchestrator.run_turn(
            text="Arrange the news and research panes the way you think looks best, and tell me why.",
            device_id="dev_leak",
            session_id="sess_leak",
            capabilities={"ui", "vision", "system"},
            emit=emit,
            emit_audio=emit_audio,
            speak=True,
        )
    finally:
        orchestrator.llm.stream = original  # type: ignore[assignment]

    assert [call["name"] for call in outcome.tool_calls] == ["ui.open_view", "ui.open_view"]
    assert segments, "a spoken turn must emit at least one segment"
    for segment in segments:
        assert_no_markup(segment)
    assert_no_markup(outcome.spoken)
    assert_no_markup(" ".join(captions))
    assert "On it." in " ".join(segments)
    assert "Both views are open" in " ".join(segments)


def test_bare_calls_tag_is_markup_too() -> None:
    """B2-036's carried record spoke the opening tag literally.

    The envelope's opening tag is `<` + fullwidth bar + `DSML` + fullwidth bar +
    ` calls>`; the argument tags were stripped but that one was not a name the
    matcher knew, so its literal text survived into the caption.
    """
    from jarvis_v6.persona import split_protocol_stream, strip_protocol_markup

    bar = chr(0xFF5C)
    openings = (f"<{bar}DSML{bar} calls>", f"<{bar}DSML{bar} parallel calls>",
                "<calls>", "<tool_calls>", "<function_calls>")
    for opening in openings:
        raw = (
            "On it. " + opening + ' <invoke name="ui_open_view">'
            ' <parameter name="view">pc</parameter> </invoke> '
            + f"</{bar}DSML{bar} function_calls>"
        )
        assert strip_protocol_markup(raw) == "On it. ", opening
        # And in pieces: nothing inside the envelope is ever emitted early.
        emitted, held = split_protocol_stream("On it. " + opening + ' <invoke name="x"> ')
        assert emitted == "On it. " and held, opening
        emitted, held = split_protocol_stream(
            held + ' <parameter name="view">pc</parameter> </invoke> '
            + f"</{bar}DSML{bar} function_calls>", final=True,
        )
        assert "pc" not in emitted and "<" not in emitted, opening

    # Prose that merely mentions the word is untouched.
    assert strip_protocol_markup("It calls twice a day.") == "It calls twice a day."
    assert strip_protocol_markup("Under <5 volts") == "Under <5 volts"


@pytest.mark.asyncio
async def test_a_server_tool_call_is_on_the_wire_before_its_result(orchestrator) -> None:
    """B1-046: a `tool.result` for `memory.search` arrived with no `tool.call`.

    A server-class tool never asks the client anything, so the hub announces only
    client calls. The fast path announced server calls (BUG-19); a model-chosen
    one did not, so the log hid the call and the judge could not see what ran.
    """
    original = orchestrator.llm.stream

    async def scripted(messages, tools=None, **kwargs):
        if any(message.get("role") == "tool" for message in messages):
            yield "delta", "102."
            yield "done", LLMResponse(text="102.", input_tokens=10, output_tokens=2)
            return
        yield "done", LLMResponse(
            text="",
            tool_calls=[ToolCall(id="s1", name="tools.search", arguments='{"query": "arithmetic"}')],
            input_tokens=20,
            output_tokens=4,
            finish_reason="tool_calls",
        )

    orchestrator.llm.stream = scripted  # type: ignore[assignment]
    events: list[tuple[str, dict]] = []

    async def emit(event_type, payload):
        events.append((event_type, payload))

    try:
        outcome = await orchestrator.run_turn(
            text="tell me what tool I could use",
            device_id="dev_wire",
            session_id="sess_wire",
            capabilities={"ui"},
            emit=emit,
            emit_audio=None,
            speak=False,
        )
    finally:
        orchestrator.llm.stream = original  # type: ignore[assignment]

    kinds = [kind for kind, _ in events]
    assert "tool.call" in kinds and "tool.result" in kinds
    assert kinds.index("tool.call") < kinds.index("tool.result")
    call = events[kinds.index("tool.call")][1]
    result = events[kinds.index("tool.result")][1]
    assert call["name"] == "tools.search" and call["origin"] == "server"
    assert call["id"] == result.get("id", call["id"])
    assert call["args"] == {"query": "arithmetic"}
    assert result["name"] == "tools.search"
    assert [row["name"] for row in outcome.tool_calls] == ["tools.search"]
