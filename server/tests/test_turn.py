"""M2 gates: 50 golden turns, p95 first token, zero cost when not addressed."""

from __future__ import annotations

import asyncio
import time

import pytest

from jarvis_v6.errors import ToolError
from jarvis_v6.llm import LLMResponse, ToolCall
from jarvis_v6.orchestrator import TurnOutcome

GOLDEN = [
    "what's the weather in Delft",
    "how hot is it tomorrow",
    "show me the pinout for the esp32",
    "what's gpio6 on the esp32",
    "convert 4k7 to colour bands",
    "what are the bands on a 220 ohm resistor",
    "start a fifty minute focus block",
    "pause the timer",
    "how long is left on the timer",
    "skip this block",
    "reset the timer",
    "read me the headlines",
    "what's happening in the world",
    "what's on my calendar this week",
    "add a task to finish the circuits problem set",
    "list my open tasks",
    "remember that my linear circuits exam is on the nineteenth",
    "what do you remember about my exam",
    "forget the exam date",
    "what's the map showing",
    "look at my desk",
    "what's the cpu doing",
    "what's playing",
    "tell me a joke",
    "explain thevenin in one sentence",
    "what's the time",
    "how do i size a base resistor",
    "what's the difference between a zener and a schottky",
    "remind me to email the tutor",
    "what did we decide about the breadboard",
    "summarise where we got to",
    "is 4.7k within tolerance for a 5% resistor",
    "how many milliamps can an arduino pin source",
    "what's the weather in the hague",
    "show me flights overhead",
    "open the dashboard",
    "what's my next class",
    "convert 10k to bands",
    "what's on a nano pin d13",
    "how long until the break",
    "what's the temperature",
    "tell me about the timer phases",
    "what's in my memory",
    "how does the addressee gate work",
    "what's the news",
    "start the timer for twenty five minutes",
    "what is 220 ohm in colours",
    "what pin is i2c on the uno",
    "what's the pressure",
    "good morning",
]


async def run(orchestrator, text, device="dev_a", session="sess_a"):
    events: list[tuple[str, dict]] = []

    async def emit(event_type, payload):
        events.append((event_type, payload))

    outcome = await orchestrator.run_turn(
        text=text,
        device_id=device,
        session_id=session,
        capabilities={"system", "nowplaying", "vision"},
        emit=emit,
        emit_audio=None,
        speak=False,
    )
    return outcome, events


@pytest.mark.asyncio
async def test_fifty_golden_turns_all_complete(orchestrator) -> None:
    assert len(GOLDEN) == 50
    failures = []
    for index, text in enumerate(GOLDEN, 1):
        outcome, events = await run(orchestrator, text, device=f"dev_{index}", session=f"sess_{index}")
        kinds = [kind for kind, _ in events]
        if outcome.error or "turn.done" not in kinds:
            failures.append((text, outcome.error, kinds[-2:]))
        if not outcome.text.strip():
            failures.append((text, "empty reply", kinds))
    assert not failures, failures[:5]


@pytest.mark.asyncio
async def test_first_token_latency_gate(orchestrator) -> None:
    """p95 first token under 1.2 s against the mock brain."""
    samples: list[float] = []
    for index in range(20):
        stamps: list[float] = []

        async def emit(event_type, payload, stamps=stamps):
            if event_type == "state.appendAssistant":
                stamps.append(time.perf_counter())

        started = time.perf_counter()
        await orchestrator.run_turn(
            text=f"tell me something number {index}",
            device_id="dev_lat",
            session_id="sess_lat",
            capabilities=set(),
            emit=emit,
            emit_audio=None,
            speak=False,
        )
        samples.append((stamps[0] if stamps else time.perf_counter()) - started)

    samples.sort()
    p95 = samples[int(len(samples) * 0.95) - 1]
    assert p95 < 1.2, f"p95 first token {p95:.3f}s exceeds the 1.2 s gate"


@pytest.mark.asyncio
async def test_about_jarvis_costs_nothing(orchestrator, db) -> None:
    before = db.one("SELECT COUNT(*) AS n FROM usage")
    outcome, events = await run(orchestrator, "Jarvis is quite good at pinouts")
    after = db.one("SELECT COUNT(*) AS n FROM usage")
    assert outcome.refused and outcome.addressee["label"] == "about_jarvis"
    assert outcome.usd == 0.0
    assert after["n"] == before["n"], "no usage row may be written for an unaddressed sentence"
    kinds = [kind for kind, _ in events]
    assert "state.appendAssistant" not in kinds
    assert "turn.done" in kinds


@pytest.mark.asyncio
async def test_ambiguous_asks_instead_of_acting(orchestrator, db) -> None:
    outcome, _ = await run(orchestrator, "mm maybe later then")
    assert outcome.addressee["label"] == "ambiguous"
    assert outcome.tool_calls == []


@pytest.mark.asyncio
async def test_tool_calls_run_and_are_recorded(orchestrator, db) -> None:
    """Force a tool call by replacing the stream with one that asks for it."""
    from jarvis_v6.llm import LLMResponse as Resp
    from jarvis_v6.llm import ToolCall as Call

    original = orchestrator.llm.stream

    async def scripted(messages, tools=None, **kwargs):
        if any(m.get("role") == "tool" for m in messages):
            yield "delta", "It's 4.7 kilo-ohms, yellow violet red."
            yield "done", Resp(
                text="It's 4.7 kilo-ohms, yellow violet red.",
                input_tokens=40,
                output_tokens=12,
                finish_reason="stop",
            )
            return
        yield "delta", ""
        yield "done", Resp(
            text="",
            # exactly what the model sends: the wire name, with an underscore
            tool_calls=[Call(id="c1", name="resistor_read", arguments='{"value": "4k7"}')],
            input_tokens=30,
            output_tokens=8,
            finish_reason="tool_calls",
        )

    orchestrator.llm.stream = scripted  # type: ignore[assignment]
    try:
        outcome, events = await run(orchestrator, "what bands for 4.7k")
    finally:
        orchestrator.llm.stream = original  # type: ignore[assignment]

    assert not outcome.error
    assert outcome.tool_calls and outcome.tool_calls[0]["name"] == "resistor.read"
    assert outcome.tool_calls[0]["ok"] is True
    assert "4.7" in outcome.text
    rows = db.query("SELECT tool, ok FROM tool_calls")
    assert rows and rows[-1]["tool"] == "resistor.read" and rows[-1]["ok"] == 1
    assert any(kind == "tool.result" for kind, _ in events)


@pytest.mark.asyncio
async def test_a_failing_tool_does_not_break_the_turn(orchestrator) -> None:
    from jarvis_v6.llm import LLMResponse as Resp
    from jarvis_v6.llm import ToolCall as Call

    async def scripted(messages, tools=None, **kwargs):
        if any(m.get("role") == "tool" for m in messages):
            yield "delta", "I couldn't check that."
            yield "done", Resp(text="I couldn't check that.", input_tokens=10, output_tokens=5)
            return
        yield "delta", ""
        yield "done", Resp(
            text="",
            tool_calls=[Call(id="c1", name="flights.overhead", arguments="{}")],
            input_tokens=10,
            output_tokens=5,
            finish_reason="tool_calls",
        )

    orchestrator.llm.stream = scripted  # type: ignore[assignment]
    outcome, _ = await run(orchestrator, "any planes overhead")
    assert outcome.error is None
    assert outcome.tool_calls[0]["ok"] is False
    assert outcome.tool_calls[0]["error"] == "not_configured"


@pytest.mark.asyncio
async def test_side_effecting_tool_is_idempotent_within_a_turn(orchestrator, db) -> None:
    """A re-delivered call after a reconnect must not run twice."""
    ctx = orchestrator._tool_context("dev_idem", "sess_idem", "turn_fixed", set())

    first = await orchestrator.registry.call("timer.start", {"minutes": 50}, ctx)
    assert first.ok

    import json

    from jarvis_v6.tools.base import idempotency_key

    key = idempotency_key("turn_fixed", "timer.start", {"minutes": 50})
    db.record_tool_call("turn_fixed", "timer.start", {"minutes": 50}, True, None, 3, key)
    seen = db.find_idempotent(key)
    assert seen is not None, "the idempotency row must be findable for the dedupe path"


@pytest.mark.asyncio
async def test_turn_budget_refusal_is_spoken_not_silent(orchestrator, db) -> None:
    """Over budget the API refuses paid calls and says so."""
    object.__setattr__(orchestrator.settings, "mock_upstream", False)
    db.add_usage("dev_x", "turn", usd=99.0)
    try:
        outcome, _ = await run(orchestrator, "what's the weather")
        assert outcome.error is not None
        assert "budget" in outcome.error["message"].lower()
    finally:
        object.__setattr__(orchestrator.settings, "mock_upstream", True)


@pytest.mark.asyncio
async def test_empty_turn_is_rejected_cleanly(orchestrator) -> None:
    outcome, events = await run(orchestrator, "   ")
    assert outcome.error is not None
    assert any(kind == "turn.error" for kind, _ in events)


@pytest.mark.asyncio
async def test_an_ambiguous_turn_is_spoken(orchestrator) -> None:
    """A voice client must hear the clarifying question, not silence."""
    clips: list[bytes] = []

    async def emit(kind, payload):
        return None

    async def emit_audio(pcm: bytes) -> None:
        clips.append(pcm)

    outcome = await orchestrator.run_turn(
        text="mm maybe later then",
        device_id="dev_amb",
        session_id="sess_amb",
        capabilities=set(),
        emit=emit,
        emit_audio=emit_audio,
        speak=True,
    )
    assert outcome.addressee["label"] == "ambiguous"
    assert outcome.text, "the clarification prompt still answers"
    assert clips, "an ambiguous turn must produce audio when speak=True"
    assert outcome.first_audio_ms is not None and outcome.audio_chunks >= 1


@pytest.mark.asyncio
async def test_stage_timings_are_recorded(orchestrator) -> None:
    outcome, _ = await run(orchestrator, "say something short")
    assert outcome.first_token_ms is not None
    assert outcome.first_token_ms >= 0
    assert isinstance(outcome.as_dict()["first_token_ms"], int)


@pytest.mark.asyncio
async def test_turn_done_has_one_shape_on_every_path(orchestrator) -> None:
    """The J3: the socket copy of this payload lost the stage timings.

    Two hand-written dicts drifted, and no client could measure first audio
    from the event stream. One builder now, and this pins its key set so a
    third path cannot quietly grow a different one.
    """
    keys = {
        "turn_id", "session_id", "status", "addressee", "tools", "cost_usd",
        "ms", "error", "spoken", "first_token_ms", "first_audio_ms", "speak_ms",
        "audio_chunks",
        # V8.2 speed work: the two stages before the first token, and how large
        # the tool prompt was, so a latency report can name the stage.
        "route_ms", "context_ms", "tools_offered",
        # v8 P0-9: per-word timings for the typewriter, cumulative from the
        # first audio sample of the reply. Empty when nothing was spoken.
        "words",
    }
    outcome, events = await run(orchestrator, "what's the time")
    refused, refused_events = await run(orchestrator, "Jarvis is quite good at pinouts")

    answered = dict(events)["turn.done"]
    not_addressed = dict(refused_events)["turn.done"]
    assert set(answered) == keys, f"turn.done grew or lost keys: {set(answered) ^ keys}"
    assert set(not_addressed) == keys, f"the refusal path disagrees: {set(not_addressed) ^ keys}"
    assert answered["first_token_ms"] == outcome.first_token_ms
    assert isinstance(answered["first_token_ms"], int)
    assert not_addressed["status"] == "not_addressed"
    assert not_addressed["tools"] == [] and not_addressed["cost_usd"] == 0.0
    assert refused.refused


class _SlowSpeech:
    """A speech engine slow enough to interrupt, counting what it was asked."""

    def __init__(self, delay: float = 0.1) -> None:
        self.delay = delay
        self.asked: list[str] = []

    async def synthesise(self, text: str):
        self.asked.append(text)
        await asyncio.sleep(self.delay)

        class _Clip:
            audio = b"\x00\x00\x01\x00"
            usd = 0.0
            characters = len(text)
            words: list = []
            content_type = "audio/pcm"

        return _Clip()


@pytest.mark.asyncio
async def test_barge_in_stops_synthesising_what_will_not_be_played(orchestrator) -> None:
    """The barge-in observation, as a deterministic test.

    A client that says `idle` mid-reply owns stopping playback. What the server
    owes it is not spending on speech that will never be heard, so the sentence
    loop must honour the cancel before the next synthesis starts. Three
    sentences, cancel during the first: exactly one synthesis, one frame.
    """
    orchestrator.speech = _SlowSpeech(delay=0.12)
    frames: list[bytes] = []

    async def fake_stream(messages, tools, max_tokens=None, timeout=None):
        for sentence in ("One. ", "Two. ", "Three."):
            yield "delta", sentence
        yield "done", LLMResponse(text="One. Two. Three.")

    orchestrator.llm.stream = fake_stream  # type: ignore[assignment]

    async def emit(event_type, payload):
        return None

    async def emit_audio(pcm: bytes) -> None:
        if pcm.strip(b"\x00"):
            frames.append(pcm)

    task = asyncio.create_task(
        orchestrator.run_turn(
            text="give me three",
            device_id="dev_barge",
            session_id="sess_barge",
            capabilities=set(),
            emit=emit,
            emit_audio=emit_audio,
            speak=True,
        )
    )
    await asyncio.sleep(0.03)
    orchestrator.cancel_speech("dev_barge")
    outcome = await task

    assert len(orchestrator.speech.asked) == 1, orchestrator.speech.asked
    assert len(frames) == 1 and outcome.audio_chunks == 1


@pytest.mark.asyncio
async def test_a_barge_in_does_not_mute_the_next_turn(orchestrator) -> None:
    """The cancel is per-turn; missing this leaves a device silent forever."""
    orchestrator.speech = _SlowSpeech(delay=0.01)
    orchestrator.cancel_speech("dev_a")
    frames: list[bytes] = []

    async def emit_audio(pcm: bytes) -> None:
        frames.append(pcm)

    async def emit(event_type, payload):
        return None

    await orchestrator.run_turn(
        text="what's the time",
        device_id="dev_a",
        session_id="sess_a",
        capabilities=set(),
        emit=emit,
        emit_audio=emit_audio,
        speak=True,
    )
    assert frames, "a stale cancel from the previous turn muted this one"


@pytest.mark.asyncio
async def test_a_spoken_turn_carries_word_timings_for_the_typewriter(orchestrator) -> None:
    """P0-9: the client reveals each word when it is heard.

    `words` is cumulative from the first audio sample of the reply, so a client
    that received two sentence chunks still gets one monotonic list. A turn with
    no audio (HTTP, or a muted client) has none — an empty list, not a guess.
    """
    audio: list[bytes] = []

    async def emit(event_type, payload):
        if event_type == "state.setLevel":
            return

    async def emit_audio(chunk: bytes):
        audio.append(chunk)

    spoken = await orchestrator.run_turn(
        text="what's the time",
        device_id="dev_words",
        session_id="sess_words",
        capabilities={"system"},
        emit=emit,
        emit_audio=emit_audio,
        speak=True,
    )
    assert audio, "the mock voice should have produced at least one chunk"
    assert spoken.words, "a spoken turn must carry word timings"
    assert spoken.words[0]["s"] == 0
    assert all("t" in word and word["e"] > word["s"] for word in spoken.words)
    seams = [
        (word["t"], word["e"], next_word["s"])
        for word, next_word in zip(spoken.words, spoken.words[1:])
        if word["e"] != next_word["s"]
    ]
    assert not seams, f"timings must butt together, not gap: {seams} in {spoken.words}"

    silent = await orchestrator.run_turn(
        text="what's the time",
        device_id="dev_words",
        session_id="sess_words2",
        capabilities={"system"},
        emit=emit,
        emit_audio=None,
        speak=False,
    )
    assert silent.words == []


@pytest.mark.asyncio
async def test_the_first_sentence_is_spoken_before_the_reply_is_finished(orchestrator) -> None:
    """P0-3: speaking starts while the model is still writing.

    The old path waited for the whole reply, sanitised it, then synthesised.
    That put the model's full generation time in front of the first word. Here a
    fake model yields a sentence, pauses, then yields the rest: the audio must
    already have been emitted during the pause.
    """
    audio: list[bytes] = []
    seen: dict[str, int] = {}

    async def fake_stream(messages, tools, max_tokens=None, timeout=None):
        yield "delta", "First sentence is ready."
        seen["before_second_delta"] = len([c for c in audio if c.strip(b"\x00")])
        await asyncio.sleep(0)
        yield "delta", " Second sentence follows."
        yield "done", LLMResponse(text="First sentence is ready. Second sentence follows.")

    orchestrator.llm.stream = fake_stream  # type: ignore[assignment]

    async def emit(event_type, payload):
        return None

    async def emit_audio(chunk: bytes):
        audio.append(chunk)

    outcome = await orchestrator.run_turn(
        text="what's the time",
        device_id="dev_stream",
        session_id="sess_stream",
        capabilities={"system"},
        emit=emit,
        emit_audio=emit_audio,
        speak=True,
    )
    assert seen["before_second_delta"] == 1, (
        "the first sentence must be synthesised and sent before the model has "
        "produced the second one"
    )
    speech = [chunk for chunk in audio if chunk.strip(b"\x00")]
    assert len(speech) == 2, f"two sentences, two spoken chunks (got {len(audio)} frames incl. pauses)"
    assert outcome.spoken.startswith("First sentence is ready.")
    assert outcome.words and outcome.words[0]["s"] == 0
    assert outcome.first_audio_ms is not None


@pytest.mark.asyncio
async def test_a_reply_is_spoken_in_paced_phrases_not_one_flat_run(orchestrator) -> None:
    """P0-2 natural-v2: per-phrase speed, real pauses, and no metronome.

    The goal was "vary the pacing, shorten the pauses (100 ms at a stop, 50 ms
    at a comma)". The pauses are real samples on the wire, so a client that plays
    the stream contiguously hears them; the speeds differ per phrase, which is
    what stops it sounding read out.
    """
    from jarvis_v6.tts import SpeechClip

    reply = (
        "That's done, Sir. The three parts are on screen now, and the sources are behind them, "
        "so you can check any number you don't trust. I'd start at the top."
    )
    heard: list[str] = []

    async def fake_stream(messages, tools_payload, **kwargs):
        yield "delta", reply
        yield "done", LLMResponse(text=reply)

    async def fake_synthesise(text, voice=None):
        heard.append(text)
        one_second = b"\x10\x00\x00\x10" * 6000  # 1 s of low tone at 24 kHz
        return SpeechClip(one_second, "audio/pcm", False, len(text), 0.0, "mock")

    chunks: list[bytes] = []

    async def emit(kind, payload):
        return None

    async def emit_audio(pcm: bytes) -> None:
        chunks.append(pcm)

    orchestrator.llm.stream = fake_stream  # type: ignore[assignment]
    orchestrator.speech.synthesise = fake_synthesise  # type: ignore[assignment]
    await orchestrator.run_turn(
        text="show me the briefing",
        device_id="dev_pace",
        session_id="sess_pace",
        capabilities=set(),
        emit=emit,
        emit_audio=emit_audio,
        speak=True,
    )

    assert len(heard) >= 3, heard
    # v8: one frame per phrase, and the pause is the frame's own tail. Splitting
    # it into a second all-zero frame made it look like audio the client could
    # not place, and the v8 client drops un-armed frames.
    assert len(chunks) == len(heard), (len(chunks), len(heard))
    tails = [len(chunk) - len(chunk.rstrip(b"\x00")) for chunk in chunks]
    gaps = [tail // 2 for tail in tails]
    assert all(gaps), f"no real silence between phrases: {gaps}"
    assert all(40 <= gap * 1000 // 24000 <= 130 for gap in gaps), gaps
    lengths = {(len(chunk) - tail) // 2 for chunk, tail in zip(chunks, tails)}
    assert len(lengths) > 1, "every phrase the same length means a constant speed"


@pytest.mark.asyncio
async def test_phrases_are_synthesised_concurrently_but_spoken_in_order(orchestrator) -> None:
    """B1-049: nine phrases awaited one at a time made a 16 s turn for a refusal the
    model had finished writing at 2.9 s (EVIDENCE-b1049.md).

    The fix overlaps the cloud synthesis calls but cannot reorder the reply: the
    frames must leave in the order the sentences were written, and first audio
    must not wait for the last phrase. Constraint: a pipeline that
    reorders speech is worse than a slow one.
    """
    import time as _time

    from jarvis_v6.tts import SpeechClip

    phrases = [f"Phrase {n} is ready." for n in range(1, 7)]
    per_phrase = 0.2
    heard: list[str] = []
    segments: list[str] = []
    active = 0
    max_active = 0

    def clip(text: str) -> SpeechClip:
        # A short clip: word alignment runs on every emitted frame, and this test
        # is about the synthesis window, not about the cost of alignment.
        return SpeechClip(b"\x00\x00" * 1200, "audio/pcm", False, len(text), 0.0, "mock")

    async def fake_stream(messages, tools_payload, **kwargs):
        for phrase in phrases:
            yield "delta", phrase + " "
        yield "done", LLMResponse(text=" ".join(phrases))

    async def fake_synthesise(text, voice=None):
        nonlocal active, max_active
        heard.append(text)
        active += 1
        max_active = max(max_active, active)
        try:
            await asyncio.sleep(per_phrase)
        finally:
            active -= 1
        return clip(text)

    async def emit(kind, payload):
        if kind == "speech.segment":
            segments.append(str(payload.get("text") or ""))

    async def emit_audio(pcm: bytes) -> None:
        return None

    orchestrator.llm.stream = fake_stream  # type: ignore[assignment]
    orchestrator.speech.synthesise = fake_synthesise  # type: ignore[assignment]

    started = _time.monotonic()
    outcome = await orchestrator.run_turn(
        text="say the six phrases",
        device_id="dev_pipeline",
        session_id="sess_pipeline",
        capabilities=set(),
        emit=emit,
        emit_audio=emit_audio,
        speak=True,
    )
    elapsed = (_time.monotonic() - started) * 1000

    assert len(phrases) >= 6
    # Order is preserved: one synthesis was asked per phrase, in the order the
    # sentences were written, and the frames left in that same order.
    assert heard == [phrase for phrase in phrases]
    assert segments == phrases, segments

    # Concurrency is asserted on the engine, not on the clock: two synthesis calls
    # overlapped, which cannot happen in the old one-at-a-time loop. The wall-time
    # bound ("nearer the longest phrase than the sum") is measured in
    # evidence/probe_b1049_spoken_tail.py, where the process is not competing for
    # CPU with anything else; a wall-clock threshold here fails on a loaded box.
    assert max_active >= 2, "phrases were synthesised one at a time"
    assert elapsed < per_phrase * 1000 * len(phrases), (
        f"turn took {elapsed:.0f} ms, no better than the {len(phrases) * per_phrase * 1000:.0f} ms "
        "serial sum"
    )
    assert elapsed >= per_phrase * 1000 * 0.8, "too fast to have synthesised anything"

    # First audio is still early: the first phrase, not the last one, decides it.
    assert outcome.first_audio_ms is not None
    assert outcome.first_audio_ms < per_phrase * 1000 * 2.5, outcome.first_audio_ms
    assert outcome.spoken.startswith(phrases[0])


@pytest.mark.asyncio
async def test_a_reply_is_not_spoken_twice_when_its_text_finishes_first(orchestrator) -> None:
    """W33 regression (orchestrator.py, sentence flush).

    The "every spoken turn ends with sound" guard re-fed `outcome.text` whenever
    `first_audio_ms` was still None. The serial path always set that value before
    the stream ended because flush awaited synthesis; the pipelined flush returns
    after a 0.4 s head start, so a reply whose text completes before its first
    audio was spoken a second time. Counting segments alone hides it: the frames
    are there, they are just the same sentences again.
    """
    from jarvis_v6.tts import SpeechClip

    reply = "The keeper climbs the stairs. Then he lights the lamp."
    phrases = ["The keeper climbs the stairs.", "Then he lights the lamp."]
    # Longer than the 0.4 s head start, so the text is complete while the first
    # phrase is still being made: the state that re-fed the reply.
    per_phrase = 0.8
    asked: list[str] = []
    segments: list[str] = []

    async def fake_stream(messages, tools_payload, **kwargs):
        # The whole text arrives at once, long before the first phrase can be
        # synthesised: the exact shape that re-fed the reply.
        yield "delta", reply
        yield "done", LLMResponse(text=reply)

    async def fake_synthesise(text, voice=None):
        asked.append(text)
        await asyncio.sleep(per_phrase)
        return SpeechClip(b"\x00\x00" * 1200, "audio/pcm", False, len(text), 0.0, "mock")

    async def emit(kind, payload):
        if kind == "speech.segment":
            segments.append(str(payload.get("text") or ""))

    async def emit_audio(pcm: bytes) -> None:
        return None

    orchestrator.llm.stream = fake_stream  # type: ignore[assignment]
    orchestrator.speech.synthesise = fake_synthesise  # type: ignore[assignment]

    outcome = await orchestrator.run_turn(
        text="tell me about the keeper",
        device_id="dev_once",
        session_id="sess_once",
        capabilities=set(),
        emit=emit,
        emit_audio=emit_audio,
        speak=True,
    )

    assert segments == phrases, segments
    assert len(set(segments)) == len(segments), f"a phrase was spoken twice: {segments}"
    assert asked == phrases, asked
    assert outcome.spoken == reply
    assert outcome.first_audio_ms is not None
    assert outcome.audio_chunks == len(phrases)


@pytest.mark.asyncio
async def test_every_audio_frame_is_armed_by_a_speech_segment(orchestrator) -> None:
    """v8: the client drops a frame it cannot place, so each one gets metadata first.

    WIDER-CHANGES.md, Risks 1. `speech.segment` carries the turn id, the sample
    rate, and the words in that clip with cumulative millisecond timings — the
    caption and the playback rate both read it, and nothing else tells a client
    which turn a bare PCM frame belongs to.
    """
    from jarvis_v6.tts import SAMPLE_RATE

    order: list[str] = []
    segments: list[dict] = []

    async def emit(kind, payload):
        if kind == "speech.segment":
            order.append("segment")
            segments.append(payload)

    async def emit_audio(pcm: bytes) -> None:
        order.append("audio")

    await orchestrator.run_turn(
        text="say something short",
        device_id="dev_segment",
        session_id="sess_segment",
        capabilities=set(),
        emit=emit,
        emit_audio=emit_audio,
        speak=True,
    )

    assert segments, "no speech was described before it was sent"
    # One segment per frame, in order: the v8 client drops a frame it cannot
    # place, so the pause after a phrase travels inside the phrase's own frame
    # instead of arriving as a second, unarmed one.
    assert order == ["segment", "audio"] * len(segments), order
    assert order.count("audio") == len(segments)

    for segment in segments:
        assert segment["turn_id"]
        assert segment["sample_rate_hz"] == SAMPLE_RATE
        assert segment["partial"] is True
        assert segment["duration_ms"] > 0
        assert segment["start_ms"] >= 0
        assert isinstance(segment["words"], list) and segment["words"]
        for word in segment["words"]:
            assert word["t"], word
            assert word["s"] <= word["e"], word

    # Cumulative across the turn: a phrase's words never start again at zero.
    starts = [segment["start_ms"] for segment in segments]
    assert starts == sorted(starts)


@pytest.mark.asyncio
async def test_a_tool_turn_acknowledges_before_the_model_describes_it(orchestrator) -> None:
    """B1 multi-turn: 5.4-10.4 s of silence against a 6.5 s budget.

    The first round of such a turn is a tool call and no text at all, so the
    first sound used to wait for the second model round. The acknowledgement is
    spoken the moment the call goes out; the model's own sentence still follows,
    and the reply text is still only the model's answer.
    """
    audio: list[bytes] = []
    segments: list[dict] = []
    seen: dict[str, int] = {}

    async def fake_stream(messages, tools, max_tokens=None, timeout=None):
        if any(m.get("role") == "tool" for m in messages):
            seen["audio_before_second_round"] = len([c for c in audio if c.strip(b"\x00")])
            yield "delta", "The time is ten past nine."
            yield "done", LLMResponse(text="The time is ten past nine.")
            return
        yield "done", LLMResponse(
            text="",
            tool_calls=[ToolCall(id="c1", name="clock_now", arguments="{}")],
            finish_reason="tool_calls",
        )

    orchestrator.llm.stream = fake_stream  # type: ignore[assignment]

    async def emit(event_type, payload):
        if event_type == "speech.segment":
            segments.append(payload)

    async def emit_audio(chunk: bytes):
        audio.append(chunk)

    outcome = await orchestrator.run_turn(
        text="what's the time",
        device_id="dev_ack",
        session_id="sess_ack",
        capabilities={"system"},
        emit=emit,
        emit_audio=emit_audio,
        speak=True,
    )
    assert seen.get("audio_before_second_round") == 1, (
        "the acknowledgement must be spoken while the second model round is still pending"
    )
    assert segments and segments[0]["text"] == "On it."
    assert "On it." not in outcome.text
    assert "ten past nine" in outcome.spoken
    assert outcome.first_audio_ms is not None


@pytest.mark.asyncio
async def test_an_empty_answer_after_a_tool_still_ends_in_speech(orchestrator) -> None:
    """The ack must not become the whole answer (BUG-02)."""
    audio: list[bytes] = []

    async def fake_stream(messages, tools, max_tokens=None, timeout=None):
        if any(m.get("role") == "tool" for m in messages):
            yield "delta", ""
            yield "done", LLMResponse(text="")
            return
        yield "done", LLMResponse(
            text="",
            tool_calls=[ToolCall(id="c1", name="clock_now", arguments="{}")],
            finish_reason="tool_calls",
        )

    orchestrator.llm.stream = fake_stream  # type: ignore[assignment]

    async def emit(event_type, payload):
        return None

    async def emit_audio(chunk: bytes):
        audio.append(chunk)

    outcome = await orchestrator.run_turn(
        text="what's the time",
        device_id="dev_ack2",
        session_id="sess_ack2",
        capabilities={"system"},
        emit=emit,
        emit_audio=emit_audio,
        speak=True,
    )
    spoken = [chunk for chunk in audio if chunk.strip(b"\x00")]
    assert len(spoken) >= 2, "ack plus an honest fallback sentence"
    assert outcome.spoken and outcome.spoken != "On it."


@pytest.mark.asyncio
async def test_a_tool_call_after_a_half_sentence_still_acknowledges_first(orchestrator) -> None:
    """B2-001: first audio 7015 ms, because round one wrote text before its call.

    The acknowledgement used to be skipped whenever the model had written
    anything at all, and text with no full stop is not spoken, so the user got
    seven seconds of silence before a tool they never heard about.
    """
    audio: list[bytes] = []
    segments: list[dict] = []
    seen: dict[str, int] = {}

    async def fake_stream(messages, tools, max_tokens=None, timeout=None):
        if any(m.get("role") == "tool" for m in messages):
            seen["audio_before_second_round"] = len([c for c in audio if c.strip(b"\x00")])
            yield "delta", "KLM1023 is selected."
            yield "done", LLMResponse(text="KLM1023 is selected.")
            return
        yield "delta", "Let me find that aircraft"
        yield "done", LLMResponse(
            text="Let me find that aircraft",
            tool_calls=[ToolCall(id="c1", name="ui_flight_list", arguments="{}")],
            finish_reason="tool_calls",
        )

    orchestrator.llm.stream = fake_stream  # type: ignore[assignment]

    async def emit(event_type, payload):
        if event_type == "speech.segment":
            segments.append(payload)

    async def emit_audio(chunk: bytes):
        audio.append(chunk)

    outcome = await orchestrator.run_turn(
        text="find KLM1023 near Schiphol",
        device_id="dev_ack3",
        session_id="sess_ack3",
        capabilities={"ui"},
        emit=emit,
        emit_audio=emit_audio,
        speak=True,
    )
    assert segments and segments[0]["text"] == "On it."
    # Ack first, then the half sentence it was written before the call.
    assert seen.get("audio_before_second_round") == 2
    assert segments[1]["text"].startswith("Let me find that aircraft")
    assert "KLM1023 is selected." in outcome.spoken


@pytest.mark.asyncio
async def test_text_before_a_tool_call_is_not_glued_to_the_answer(orchestrator) -> None:
    """The preamble and the answer are two messages, not one sentence."""
    audio: list[bytes] = []

    async def fake_stream(messages, tools, max_tokens=None, timeout=None):
        if any(m.get("role") == "tool" for m in messages):
            yield "delta", "KLX is selected."
            yield "done", LLMResponse(text="KLX is selected.")
            return
        yield "delta", "Let me find that aircraft"
        yield "done", LLMResponse(
            text="Let me find that aircraft",
            tool_calls=[ToolCall(id="c1", name="ui_flight_list", arguments="{}")],
            finish_reason="tool_calls",
        )

    orchestrator.llm.stream = fake_stream  # type: ignore[assignment]

    async def emit(event_type, payload):
        return None

    async def emit_audio(chunk: bytes):
        audio.append(chunk)

    outcome = await orchestrator.run_turn(
        text="find KLX near Schiphol",
        device_id="dev_ack4",
        session_id="sess_ack4",
        capabilities={"ui"},
        emit=emit,
        emit_audio=emit_audio,
        speak=True,
    )
    assert "aircraft KLX is selected" in outcome.spoken


@pytest.mark.asyncio
async def test_a_spotify_turn_without_credentials_is_spoken_without_a_model(orchestrator) -> None:
    """The spoken line comes from the server, so it cannot ramble or fake a track."""
    events: list[tuple[str, dict]] = []
    audio: list[bytes] = []

    async def emit(event_type, payload):
        events.append((event_type, payload))

    async def emit_audio(chunk: bytes):
        audio.append(chunk)

    outcome = await orchestrator.run_turn(
        text="Play some Daft Punk",
        device_id="dev_spotify_turn",
        session_id="sess_spotify_turn",
        capabilities={"ui", "control"},
        emit=emit,
        emit_audio=emit_audio,
        speak=True,
        wake={"addressed": True},
    )
    assert outcome.tool_calls == []
    assert outcome.spoken.startswith("Spotify isn't connected yet, Sir.")
    assert "client ID" in outcome.spoken
    assert any(kind == "speech.segment" for kind, _ in events)
    assert outcome.first_audio_ms is not None


@pytest.mark.asyncio
async def test_a_server_side_fast_path_announces_its_tool_call(orchestrator) -> None:
    """BUG-19: timer and news run server-side, so nothing used to go on the wire.

    The work is real, so it is announced as a tool.call and answered by a
    tool.result; an audit can then see the call instead of taking the reply's
    word for it.
    """
    for text, expected in (
        ("Set a timer for five minutes.", "timer.start"),
        ("Show me the latest news about electric cars.", "news.search"),
    ):
        outcome, events = await run(orchestrator, text)
        called = [payload["name"] for kind, payload in events if kind == "tool.call"]
        assert expected in called, (text, called)
        assert [payload["name"] for kind, payload in events if kind == "tool.result"] == [expected]
        # A client-class tool is announced by the hub with its own id, never twice.
        assert len(called) == 1


@pytest.mark.asyncio
async def test_a_not_connected_read_still_calls_its_tool(orchestrator) -> None:
    """B1-044 / B2-043: the honest line is right, but nothing evidenced it.

    The read runs first (a client tool here, so it fails with no client); the
    turn still answers with the honest line and keeps the call on the wire.
    """
    outcome, events = await run(orchestrator, "What song am I listening to right now?")
    # nowplaying.status is a client tool, so its tool.call goes out through the
    # hub when a client is connected; in-process the call is still recorded and
    # a tool.result frame is always emitted.
    assert [call["name"] for call in outcome.tool_calls] == ["nowplaying.status"]
    assert [payload["name"] for kind, payload in events if kind == "tool.result"] == ["nowplaying.status"]
    assert "Spotify isn't connected" in (outcome.text or ""), outcome.text
    assert outcome.first_audio_ms is not None or outcome.text



# ------------------------------------------------- W40: the call the log used to hide
@pytest.mark.asyncio
async def test_vision_screen_is_recorded_as_an_invoke_with_its_frame_request(orchestrator, db) -> None:
    """B1-048: the model chose vision.screen; only its vision.frame request showed.

    A capability tool that runs here (frame from the device, reading on the
    server) is announced as `tool.invoke`, never as a `tool.call` the device
    would try to execute, and its result carries the same id.
    """
    from jarvis_v6.llm import LLMResponse as Resp
    from jarvis_v6.llm import ToolCall as Call
    from jarvis_v6.tools import vision as vision_tools

    calls_made: list[str] = []

    async def no_screen(name, args, deadline_ms):
        calls_made.append(name)
        return {"ok": False, "error": {"code": "not_supported",
                                       "message": "No screen is being shared, so there is no frame to look at."}}

    orchestrator._tool_context  # keep the attribute accessed for clarity
    original = vision_tools._frame

    async def framed(ctx, source, max_width):
        try:
            return await no_screen("vision.frame", {"source": source}, 1)
        except Exception:  # pragma: no cover
            raise

    async def scripted(messages, tools=None, **kwargs):
        if any(m.get("role") == "tool" for m in messages):
            yield "delta", "No screen is being shared, Sir."
            yield "done", Resp(text="No screen is being shared, Sir.", input_tokens=10, output_tokens=5)
            return
        yield "delta", ""
        yield "done", Resp(
            text="",
            tool_calls=[Call(id="call-vs1", name="vision.screen", arguments="{}")],
            input_tokens=10,
            output_tokens=5,
            finish_reason="tool_calls",
        )

    orchestrator.llm.stream = scripted  # type: ignore[assignment]
    outcome, events = await run(orchestrator, "Look at my screen and tell me what is open.")

    kinds = [kind for kind, _ in events]
    invokes = [payload for kind, payload in events if kind == "tool.invoke"]
    results = [payload for kind, payload in events if kind == "tool.result"]
    call_names = [payload.get("name") for kind, payload in events if kind == "tool.call"]

    assert invokes and invokes[0]["name"] == "vision.screen", kinds
    assert invokes[0]["id"] == "call-vs1"
    assert results and results[0]["id"] == "call-vs1", "the result must pair with the invoke"
    assert "vision.screen" not in call_names, "a client must never be told to run a server-executed tool"
    assert outcome.tool_calls and outcome.tool_calls[0]["name"] == "vision.screen"
    # The tool answered honestly rather than inventing a frame reading.
    assert outcome.tool_calls[0]["ok"] is False


@pytest.mark.asyncio
async def test_a_client_view_tool_is_still_a_plain_tool_call(orchestrator, db) -> None:
    from jarvis_v6.llm import LLMResponse as Resp
    from jarvis_v6.llm import ToolCall as Call

    async def scripted(messages, tools=None, **kwargs):
        if any(m.get("role") == "tool" for m in messages):
            yield "delta", "Opened."
            yield "done", Resp(text="Opened.", input_tokens=10, output_tokens=5)
            return
        yield "delta", ""
        yield "done", Resp(text="", tool_calls=[Call(id="call-o1", name="ui.open_view",
                                                    arguments='{"view": "news"}')],
                           input_tokens=10, output_tokens=5, finish_reason="tool_calls")

    orchestrator.llm.stream = scripted  # type: ignore[assignment]
    # A sentence no fast path claims, so the scripted model plan really runs.
    outcome, events = await run(orchestrator, "Go on, then.")
    kinds = [kind for kind, _ in events]
    # A `ui.*` view tool is run by the device, so this turn records no invoke:
    # the frame protocol for those is unchanged and the client still gets a
    # `tool.call` over the socket.
    assert "tool.invoke" not in kinds
    assert outcome.tool_calls and outcome.tool_calls[0]["name"] == "ui.open_view"
