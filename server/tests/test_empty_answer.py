"""A tool-heavy turn must not end in the generic empty-answer line.

08:40 board, nine FAILs and eight were this shape: four or five tools succeed,
then the model returns no prose and the turn speaks "I couldn't turn that into
an answer" (B1-036, B2-049, B2-020, B2-021, B2-033, B2-034, B2-040, B2-050).

The cause is an empty follow-up, not an unavailable brain. The rule under test:
one plain retry with the tool results restated, then a line that says what the
tools actually did. The generic line is for a turn with nothing to report.
"""

from __future__ import annotations

import pytest

from jarvis_v6.llm import LLMResponse, ToolCall

BARS = chr(0xFF5C) * 3
GENERIC = "couldn't turn that into an answer"


def tag(name: str, inner: str = "", attrs: str = "") -> str:
    return f"<{BARS} {name}{attrs}>{inner}</{BARS} {name}>"


def envelope(name: str, params: dict[str, str]) -> str:
    body = " ".join(tag("parameter", value, f' name="{key}"') for key, value in params.items())
    return tag("calls", " " + tag("invoke", body, f' name="{name}"'))


def open_news_call() -> ToolCall:
    return ToolCall(id="c1", name="ui_open_view", arguments='{"view": "news"}')


async def turn_with(orchestrator, text: str, speak: bool = False) -> tuple[object, list, list]:
    segments: list[str] = []
    captions: list[str] = []
    calls: list[str] = []

    async def emit(event_type, payload):
        if event_type == "speech.segment":
            segments.append(str(payload.get("text") or ""))
        if event_type == "state.appendAssistant":
            captions.append(str(payload.get("delta") or ""))

    async def emit_audio(chunk: bytes):
        return None

    outcome = await orchestrator.run_turn(
        text=text,
        device_id="dev_empty",
        session_id="sess_empty",
        capabilities={"ui", "vision", "system"},
        emit=emit,
        emit_audio=emit_audio if speak else None,
        speak=speak,
    )
    del calls
    return outcome, segments, captions


@pytest.mark.asyncio
async def test_an_empty_follow_up_is_retried_plainly_and_answered(orchestrator) -> None:
    original = orchestrator.llm.stream
    rounds: list[dict] = []

    async def scripted(messages, tools=None, **kwargs):
        rounds.append({"tools": tools, "last_role": messages[-1].get("role"),
                       "last": str(messages[-1].get("content") or "")[:40]})
        if rounds[-1]["last_role"] == "tool":
            yield "done", LLMResponse(text="", input_tokens=10, output_tokens=0)
            return
        if "Answer my previous request" in rounds[-1]["last"]:
            yield "delta", "News is open, Sir."
            yield "done", LLMResponse(text="News is open, Sir.", input_tokens=10, output_tokens=4)
            return
        yield "done", LLMResponse(
            text="", tool_calls=[open_news_call()],
            input_tokens=20, output_tokens=6, finish_reason="tool_calls",
        )

    orchestrator.llm.stream = scripted  # type: ignore[assignment]
    try:
        outcome, segments, captions = await turn_with(orchestrator, "Open the news view for me, will you.", speak=True)
    finally:
        orchestrator.llm.stream = original  # type: ignore[assignment]

    assert outcome.text == "News is open, Sir.", outcome.text
    assert len(rounds) == 3, rounds
    assert rounds[2]["last_role"] == "user" and "Answer my previous request" in rounds[2]["last"]
    assert rounds[2]["tools"] is None, "the retry must not offer tools"
    spoken = " ".join(segments or [str(outcome.spoken)])
    assert "News is open" in spoken
    assert GENERIC not in spoken.lower()
    assert GENERIC not in " ".join(captions).lower()


@pytest.mark.asyncio
async def test_a_retry_that_is_also_empty_says_what_the_tools_did(orchestrator) -> None:
    original = orchestrator.llm.stream
    rounds: list[int] = []

    async def scripted(messages, tools=None, **kwargs):
        rounds.append(1)
        if rounds[-1] == 1 and messages[-1].get("role") != "tool":
            yield "done", LLMResponse(
                text="", tool_calls=[open_news_call()],
                input_tokens=20, output_tokens=6, finish_reason="tool_calls",
            )
            return
        yield "done", LLMResponse(text="", input_tokens=10, output_tokens=0)

    from jarvis_v6.tools import ToolResult

    async def ack_ok(name, args, ctx):
        return ToolResult(ok=True, data={"view": args.get("view"), "ready": True})

    original_call = orchestrator.registry.call
    orchestrator.llm.stream = scripted  # type: ignore[assignment]
    orchestrator.registry.call = ack_ok  # type: ignore[assignment]
    try:
        outcome, segments, _ = await turn_with(orchestrator, "Open the news view for me, will you.", speak=True)
    finally:
        orchestrator.llm.stream = original  # type: ignore[assignment]
        orchestrator.registry.call = original_call  # type: ignore[assignment]

    assert len(rounds) == 3, "exactly one plain retry, no loop"
    assert "couldn't put the answer into words" in outcome.text.lower(), outcome.text
    assert "the views" in outcome.text.lower()
    assert GENERIC not in " ".join(segments).lower()
    assert "couldn't put the answer into words" in " ".join(segments).lower()
    # A caption is the same line the voice reads, not a different one.
    assert outcome.text in " ".join(segments)


@pytest.mark.asyncio
async def test_an_envelope_only_follow_up_counts_as_empty(orchestrator) -> None:
    """The markup filter removes the envelope; that must not become silence."""
    original = orchestrator.llm.stream
    rounds: list[str] = []

    async def scripted(messages, tools=None, **kwargs):
        rounds.append(str(messages[-1].get("role")))
        if rounds[-1] == "tool":
            yield "delta", envelope("ui_open_view", {"view": "news"})
            yield "delta", " "
            yield "done", LLMResponse(text=envelope("ui_open_view", {"view": "news"}),
                                      input_tokens=10, output_tokens=8)
            return
        if "Answer my previous request" in str(messages[-1].get("content") or ""):
            yield "delta", "News is open, Sir, and that is all I did."
            yield "done", LLMResponse(text="News is open, Sir, and that is all I did.",
                                      input_tokens=10, output_tokens=8)
            return
        yield "done", LLMResponse(
            text="", tool_calls=[open_news_call()],
            input_tokens=20, output_tokens=6, finish_reason="tool_calls",
        )

    orchestrator.llm.stream = scripted  # type: ignore[assignment]
    try:
        outcome, segments, captions = await turn_with(orchestrator, "Open the news view for me, will you.", speak=True)
    finally:
        orchestrator.llm.stream = original  # type: ignore[assignment]

    assert len(rounds) == 3, rounds
    assert "News is open" in outcome.text
    joined = " ".join([*segments, *captions, str(outcome.spoken)])
    for marker in ("DSML", "<|", BARS, "invoke name=", "parameter name="):
        assert marker not in joined
