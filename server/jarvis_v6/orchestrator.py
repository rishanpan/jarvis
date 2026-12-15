"""The turn loop: addressee -> context -> brain -> tools -> reply -> speech.

The one rule this file exists to enforce is the v5.2.6 lesson: **nothing raises
into the turn loop**. A dead feed, a bad tool argument, a dropped socket and an
unconfigured key all become a typed sentence the model can read, and the turn
always ends with `turn.done` or `turn.error`.

Ordering inside one turn:

1. addressee gate — `about_jarvis` costs nothing and calls no tool;
2. context assembly under the 6k budget;
3. DeepSeek streamed, up to `tool_calls_per_turn` calls, each validated;
4. reply deltas emitted as they arrive, sentences spoken as they complete;
5. turns, tool calls and usage recorded; `turn.done` last.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from .addressee import ABOUT_JARVIS, AMBIGUOUS, TO_JARVIS, AddresseeGate, Verdict
from .config import Settings
from .context import build_context
from .db import Database
from .envelope import uuid7
from .errors import ToolError
from .greeting import clock_line
from .intents import plan as fast_plan
from .llm import LLMClient, LLMResponse, ToolCall
from .persona import AMBIGUOUS_PROMPT, cap_spoken, sanitise_for_speech, strip_protocol_markup
from .tools import PROMPT_SCHEMA_CHARS, Registry, ToolContext, ToolResult, route_tools
from .tools.base import idempotency_key
from .tts import SAMPLE_RATE, SpeechEngine
from .audio_time import stretch_pcm16
from .natural_speech import PACE_VARIATION
from .natural_speech import pace as speech_pace
from .word_timing import align as align_words

logger = logging.getLogger("jarvis.turn")

EmitText = Callable[[str, dict[str, Any]], Awaitable[None]]
EmitAudio = Callable[[bytes], Awaitable[None]]

_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
# A sentence is ready to speak as soon as its terminator arrives, plus the
# whitespace after it. Used to start the first sentence while the model is still
# writing, instead of waiting for the whole reply.
_SENTENCE_READY = re.compile(r"(.+?[.!?])(\s+|$)", re.S)
# V8.2 speed: the first sound used to wait for a whole sentence. A clause
# boundary 50+ characters in is enough to start speaking it, and the sentence
# is still read as clauses (speech_pace splits it that way anyway), so this
# moves the first audio byte earlier without changing how a sentence sounds.
_CLAUSE_READY = re.compile(r"(.{50,}?[;:,])\s+", re.S)
# One short line when a turn has to call a tool before it can answer (see
# Settings.ack_tool_calls). Deliberately flat and unclaiming: it is a reply to
# "I heard you", not a statement about the thing that has not happened yet.
_ACK_LINE = "On it."

# B1-049: how many phrases may be synthesised at once. One phrase per turn is
# what made a nine-phrase refusal a 16 s turn; the window overlaps the cloud
# calls without changing the order anything is spoken in. The frames still
# leave one at a time, in order, so a client never sees a reordered reply.
SPEECH_LOOKAHEAD = 4

# How long the model stream waits for the first phrase to be spoken before it is
# read on. The first phrase has its own task from the moment it is fed, so reading
# the rest of the reply early cannot delay first audio; waiting for the whole
# first synthesis only stops the later phrases being fed, which is what left the
# pipeline with one phrase in hand (B1-049). A head start, not a lock.
SPEECH_FIRST_HEAD_START_S = 0.4
# What a completed tool call can honestly be said to have done, when the model
# leaves the turn without prose. Names, not results: the acks said these
# happened, and nothing here claims more than that (B1-036, B2-049).
_TOOL_NOUNS = {
    "ui.open_view": "the views",
    "ui.close_view": "the views",
    "ui.arrange": "the layout",
    "ui.map_navigate": "the map",
    "ui.map_layer": "the map layers",
    "ui.set_theme": "the theme",
    "vision.objects.detect": "the camera",
    "vision.desk": "the desk",
    "news.search": "the news search",
    "tools.search": "the search",
    "calendar.events": "the calendar",
    "task.add": "the task",
    "task.list": "the task list",
}


def _join_words(items: list[str]) -> str:
    if not items:
        return ""
    if len(items) == 1:
        return items[0]
    return ", ".join(items[:-1]) + " and " + items[-1]


@dataclass
class TurnOutcome:
    turn_id: str
    session_id: str
    device_id: str
    text: str = ""
    spoken: str = ""
    addressee: Optional[dict[str, Any]] = None
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    usd: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    error: Optional[dict[str, Any]] = None
    refused: bool = False
    started_at: float = field(default_factory=time.time)
    ms: int = 0
    # Stage timings: a p95 first-audio number with nothing behind it cannot be
    # debugged, and "which stage was slow" is the only useful question.
    first_token_ms: Optional[int] = None
    first_audio_ms: Optional[int] = None
    speak_ms: Optional[int] = None
    # V8.2 speed work: the two stages before the first token, measured rather
    # than assumed. Routing and context assembly are ours; the model is not.
    route_ms: Optional[int] = None
    context_ms: Optional[int] = None
    tools_offered: int = 0
    audio_chunks: int = 0
    # v8 P0-9: one timing per spoken word, cumulative from the first audio
    # sample of the reply, so the typewriter can follow the voice.
    words: list[dict[str, Any]] = field(default_factory=list)

    def done_payload(self, status: str) -> dict[str, Any]:
        """The `turn.done` body, for both transports.

        One builder on purpose. These keys were written out by hand in two
        places, the copy that goes down the socket lost the stage timings, and
        so no client could measure first audio from the event stream even
        though the HTTP body carried it. A second copy of this
        dict is a bug waiting to be re-discovered by the next client author.
        """
        return {
            "turn_id": self.turn_id,
            "session_id": self.session_id,
            "status": status,
            "addressee": self.addressee,
            "tools": [call["name"] for call in self.tool_calls],
            "cost_usd": round(self.usd, 6),
            "ms": self.ms,
            "error": self.error,
            # What was actually said, which is not always the reply text: the
            # clarification prompt and the cap both change it, and a client
            # that records memory needs the version that came out of the
            # speaker.
            "spoken": self.spoken,
            "first_token_ms": self.first_token_ms,
            "first_audio_ms": self.first_audio_ms,
            "speak_ms": self.speak_ms,
            "route_ms": self.route_ms,
            "context_ms": self.context_ms,
            "tools_offered": self.tools_offered,
            "audio_chunks": self.audio_chunks,
            "words": self.words,
        }

    def as_dict(self) -> dict[str, Any]:
        return {
            "turn_id": self.turn_id,
            "session_id": self.session_id,
            "device_id": self.device_id,
            "text": self.text,
            "spoken": self.spoken,
            "addressee": self.addressee,
            "tool_calls": self.tool_calls,
            "usd": round(self.usd, 6),
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "error": self.error,
            "refused": self.refused,
            "ms": self.ms,
            "first_token_ms": self.first_token_ms,
            "first_audio_ms": self.first_audio_ms,
            "speak_ms": self.speak_ms,
            "route_ms": self.route_ms,
            "context_ms": self.context_ms,
            "tools_offered": self.tools_offered,
            "audio_chunks": self.audio_chunks,
            "words": self.words,
        }


class Orchestrator:
    def __init__(
        self,
        db: Database,
        settings: Settings,
        registry: Registry,
        llm: LLMClient,
        speech: SpeechEngine,
        gate: Optional[AddresseeGate] = None,
        timers: Any = None,
        client_call_factory: Optional[Callable[[str], Optional[Callable[..., Awaitable[dict]]]]] = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.registry = registry
        self.llm = llm
        self.speech = speech
        self.gate = gate or AddresseeGate(llm=llm)
        self.timers = timers
        self.client_call_factory = client_call_factory
        self._cancelled: set[str] = set()

    # ------------------------------------------------------------------ helpers
    def _conversation(self, session_id: str, utterance: str) -> list[str]:
        """The last few things said, minus the sentence being routed now."""
        rows = self.db.recent_turns(session_id, limit=6)
        lines = [str(row["text"]) for row in rows if row["text"]]
        if lines and lines[-1] == utterance:
            lines = lines[:-1]
        return lines[-4:]

    def _tool_plan(self, device_id: str, session_id: str, text: str, capabilities: set[str]):
        """Route with the conversation, the open window and the last turn's tools.

        V8.2: these three are why a follow-up works. `route_tools` used to see
        one sentence in isolation, so "and now zoom in" had no idea a map was
        open, and every turn started from the alphabet.
        """
        view = self.db.get_meta(f"view:{device_id}") or None
        raw_recent = self.db.get_meta(f"tools:{device_id}", "[]") or "[]"
        try:
            recent = json.loads(raw_recent)
        except (TypeError, ValueError):
            recent = []
        specs = route_tools(
            text,
            self.registry,
            capabilities,
            recent=recent if isinstance(recent, list) else [],
            view=view,
            conversation=self._conversation(session_id, text),
        )
        return specs

    def _view_line(self, device_id: str) -> str:
        """Tell the model what is already on screen.

        Routing sees the view, and the prompt has to see it too: "and now zoom
        in" only makes sense with "the map is open" in front of the model.
        """
        view = (self.db.get_meta(f"view:{device_id}") or "").strip()
        return f"The desktop app's active view is {view}." if view else ""

    def _recent_tools(self, device_id: str) -> set[str]:
        try:
            names = json.loads(self.db.get_meta(f"tools:{device_id}") or "[]")
        except Exception:  # noqa: BLE001 - absent context is not an error
            return set()
        return {str(name) for name in names if isinstance(name, str)}

    def _remember_tools(self, device_id: str, outcome: TurnOutcome) -> None:
        names = [call["name"] for call in outcome.tool_calls if call.get("name")]
        if not names:
            return
        try:
            self.db.set_meta(f"tools:{device_id}", json.dumps(names[-24:]))
        except Exception:  # noqa: BLE001 - bookkeeping must not fail a turn
            logger.debug("could not record tools for %s", device_id)

    def _follow_state(self, device_id: str) -> dict[str, Any]:
        """What the last turns actually did, for a follow-up to attach to.

        The client's own acknowledgements are the source: a view is open because
        `ui.open_view` returned ok, the map is on Schiphol because
        `ui.map_navigate` returned ok. Nothing here is inferred from what was
        asked, so a follow-up can never act on a window that never opened
        (B1-018's "close it again" closed nothing, and said so).
        """
        state: dict[str, Any] = {}
        try:
            raw = self.db.get_meta(f"state:{device_id}") or "{}"
            loaded = json.loads(raw)
            if isinstance(loaded, dict):
                state.update(loaded)
        except Exception:  # noqa: BLE001 - absent state is not an error
            pass
        try:
            views = json.loads(self.db.get_meta(f"views:{device_id}") or "[]")
            state["views"] = [str(view) for view in views] if isinstance(views, list) else []
        except Exception:  # noqa: BLE001
            state["views"] = []
        state["view"] = (self.db.get_meta(f"view:{device_id}") or "").strip() or None
        try:
            places = json.loads(self.db.get_meta(f"weather_places:{device_id}") or "[]")
            state["weather_places"] = [str(place) for place in places] if isinstance(places, list) else []
        except Exception:  # noqa: BLE001
            state["weather_places"] = []
        fact_key = (self.db.get_meta(f"fact_key:{device_id}") or "").strip()
        if fact_key:
            state["fact_key"] = fact_key
        try:
            from .spotify_oauth import missing as spotify_missing

            gaps = spotify_missing(self.settings)
            state["spotify_ready"] = not gaps
            state["spotify_missing"] = gaps
        except Exception:  # noqa: BLE001 - a provider check must not fail a turn
            pass
        try:
            names = json.loads(self.db.get_meta(f"tools:{device_id}") or "[]")
        except Exception:  # noqa: BLE001
            names = []
        if isinstance(names, list) and names:
            state["tool"] = str(names[-1])
        return state

    def _tool_context(self, device_id: str, session_id: str, turn_id: str, capabilities: set[str]) -> ToolContext:
        client_call = None
        if self.client_call_factory is not None:
            client_call = self.client_call_factory(device_id)
        return ToolContext(
            db=self.db,
            upstream=self.llm.upstream,
            device_id=device_id,
            session_id=session_id,
            turn_id=turn_id,
            capabilities=capabilities,
            client_call=client_call,
            timers=self.timers,
            # F05: `tools.search`/`tools.describe` read the registry, and what
            # they describe is added to this turn's tool set by _brain_loop.
            registry=self.registry,
        )

    async def _fast_turn(
        self,
        command: Any,
        *,
        started: float,
        turn_id: str,
        session_id: str,
        device_id: str,
        capabilities: set[str],
        emit: EmitText,
        emit_audio: Optional[EmitAudio],
        speak: bool,
        outcome: TurnOutcome,
    ) -> bool:
        """Run a planned command and say one line, without a model call.

        Returns False if the client refused a tool, so the slow path can take
        over. Every call is recorded through `_run_tool`, so the work is as
        visible as a model-chosen call and nothing here fakes a postcondition.
        """
        await emit("state.beginAssistant", {"turn_id": turn_id, "addressee": TO_JARVIS})
        ctx = self._tool_context(device_id, session_id, turn_id, capabilities)
        last_data: Any = None
        datas: list[Any] = []
        queue = list(enumerate(command.tools))
        decided_reply = ""
        while queue:
            index, (name, args) = queue.pop(0)
            call = ToolCall(id=f"fast_{index}", name=name, arguments=json.dumps(args))
            result, _payload = await self._run_tool(call, ctx, turn_id, outcome, emit)
            if not result.ok and not getattr(command, "tolerate_failure", False):
                return False
            last_data = result.data if result.ok else {
                "ok": False,
                "error": result.error.as_payload() if result.error else {},
            }
            datas.append(last_data)
            # A conditional plan decides its next calls from what came back; the
            # extra calls are numbered from the end of the original plan.
            decide = getattr(command, "decide", None)
            if decide is not None:
                extra, reply_line = decide(name, last_data)
                if reply_line:
                    decided_reply = reply_line
                for extra_name, extra_args in extra:
                    queue.append((len(queue) + len(datas), (extra_name, extra_args)))

        if command.formatter_all is not None:
            reply = command.formatter_all(datas)
        elif command.formatter is not None:
            reply = command.formatter(last_data)
        else:
            reply = decided_reply or command.reply
        if not reply:
            return False
        outcome.text = reply
        outcome.route_ms = 0
        outcome.context_ms = 0
        outcome.tools_offered = 0
        await emit("state.appendAssistant", {"delta": reply, "turn_id": turn_id})

        if speak and emit_audio is not None:
            try:
                clip = await self.speech.synthesise(reply)
            except Exception as exc:  # noqa: BLE001 - text still reaches the chat
                logger.info("fast path speech skipped: %s", exc)
                clip = None
            if clip is not None:
                outcome.spoken = reply
                outcome.first_audio_ms = int((time.monotonic() - started) * 1000)
                outcome.audio_chunks = 1
                outcome.usd += clip.usd
                if clip.characters:
                    self.db.add_usage(device_id, "tts", characters=clip.characters, usd=clip.usd)
                duration_ms = int(len(clip.audio) / 2 / SAMPLE_RATE * 1000)
                await emit(
                    "speech.segment",
                    {
                        "turn_id": turn_id,
                        "sample_rate_hz": SAMPLE_RATE,
                        "text": reply,
                        "start_ms": 0,
                        "duration_ms": duration_ms,
                        "pause_ms": 0,
                        "words": [],
                        "partial": False,
                    },
                )
                await emit_audio(clip.audio)
        return True

    def _budget_exhausted(self) -> bool:
        if self.settings.mock_upstream:
            return False
        return self.db.usage_month() >= self.settings.monthly_budget_usd

    # ------------------------------------------------------------------ the turn
    async def run_turn(
        self,
        *,
        text: str,
        device_id: str,
        session_id: str,
        capabilities: set[str],
        emit: EmitText,
        emit_audio: Optional[EmitAudio] = None,
        wake: Optional[dict[str, Any]] = None,
        speak: bool = True,
        turn_id: Optional[str] = None,
    ) -> TurnOutcome:
        started = time.monotonic()
        self._cancelled.discard(device_id)
        turn_id = turn_id or uuid7()
        outcome = TurnOutcome(turn_id=turn_id, session_id=session_id, device_id=device_id)
        text = (text or "").strip()
        if not text:
            outcome.error = ToolError("invalid_arguments", "There was nothing to answer.").as_payload()
            await emit("turn.error", {"turn_id": turn_id, **outcome.error})
            return outcome

        self.db.add_turn(session_id, device_id, "user", text, turn_id=turn_id)

        # 1. addressee ------------------------------------------------------
        verdict = await self.gate.decide(text, wake)
        outcome.addressee = verdict.as_payload()
        await emit("addressee", {"turn_id": turn_id, **verdict.as_payload()})

        if verdict.label == ABOUT_JARVIS:
            self.db.add_turn(session_id, device_id, "assistant", "", turn_id=turn_id)
            outcome.refused = True
            outcome.ms = int((time.monotonic() - started) * 1000)
            await emit("turn.done", outcome.done_payload("not_addressed"))
            return outcome

        if self._budget_exhausted():
            message = "I've hit the monthly budget you set, so I'm not calling the paid model until you raise it."
            outcome.error = ToolError("not_configured", message).as_payload()
            if emit_audio is not None:
                await self._speak_fallback(
                    message, outcome=outcome, started=started, turn_id=turn_id,
                    emit=emit, emit_audio=emit_audio,
                )
            await emit("turn.error", {"turn_id": turn_id, **outcome.error})
            return outcome

        # V8.2 speed: an explicit command ("open the news", "grid layout",
        # "Amsterdam on the map") does not need a model call to decide what to
        # do. The tool still runs through the registry and its ack decides
        # whether this path is allowed; a failure falls back to the model.
        if verdict.label == TO_JARVIS:
            command = await fast_plan(
                text, capabilities, self._recent_tools(device_id), self._follow_state(device_id)
            )
            if command is not None:
                finished = await self._fast_turn(
                    command,
                    started=started,
                    turn_id=turn_id,
                    session_id=session_id,
                    device_id=device_id,
                    capabilities=capabilities,
                    emit=emit,
                    emit_audio=emit_audio,
                    speak=speak,
                    outcome=outcome,
                )
                if finished:
                    outcome.ms = int((time.monotonic() - started) * 1000)
                    logger.info(
                        "turn %s in %d ms: fast path %s, tools %s",
                        turn_id, outcome.ms, command.kind,
                        [call["name"] for call in outcome.tool_calls],
                    )
                    self.db.add_turn(
                        session_id, device_id, "assistant", outcome.spoken or outcome.text,
                        turn_id=turn_id,
                    )
                    self._remember_tools(device_id, outcome)
                    if outcome.usd:
                        self.db.add_usage(device_id, "tts", usd=outcome.usd)
                    await emit("state.endAssistant", {"turn_id": turn_id})
                    await emit("turn.done", outcome.done_payload("ok"))
                    return outcome

        # 2. context --------------------------------------------------------
        if verdict.label == AMBIGUOUS:
            bundle_messages = [
                {"role": "system", "content": AMBIGUOUS_PROMPT},
                {"role": "user", "content": text},
            ]
            tool_specs = []
        else:
            routed_at = time.monotonic()
            tool_specs = self._tool_plan(device_id, session_id, text, capabilities)
            outcome.route_ms = int((time.monotonic() - routed_at) * 1000)
            outcome.tools_offered = len(tool_specs)
            context_at = time.monotonic()
            bundle = build_context(
                self.db,
                self.settings.budgets,
                session_id,
                text,
                tool_specs,
                extra_system="\n".join(
                    line
                    for line in (
                        clock_line(),
                        self._view_line(device_id),
                        "The tools listed are the tools for this turn. Call the one you "
                        "need directly; use tools.search only when none of them fits.",
                        # B2-021 turn 2: the model searched, described ui.arrange,
                        # then narrated it ("say the word and I'll put the map in
                        # the left split") and the turn ended with nothing moved.
                        # Describing a tool is reading, not asking permission.
                        "When tools.describe has told you what a tool takes and it "
                        "does what I asked, call that tool in this same turn with the "
                        "arguments you just read. Never end by offering to do it, "
                        "asking me to say the word, or saying you haven't run it yet.",
                    )
                    if line
                ),
            )
            outcome.context_ms = int((time.monotonic() - context_at) * 1000)
            bundle_messages = bundle.messages

        tools_payload = [spec.openai_schema() for spec in tool_specs] or None

        await emit(
            "state.beginAssistant",
            {"turn_id": turn_id, "addressee": verdict.label},
        )

        # 3-4. brain, tools, reply -----------------------------------------
        # The speech pipeline runs beside the turn; a timeout cancels the brain
        # loop, so the box is how the last phrases stop rather than outliving it.
        speech_tasks: list[asyncio.Task] = []
        try:
            await asyncio.wait_for(
                self._brain_loop(
                    started=started,
                    turn_id=turn_id,
                    session_id=session_id,
                    device_id=device_id,
                    capabilities=capabilities,
                    messages=bundle_messages,
                    tools_payload=tools_payload,
                    outcome=outcome,
                    emit=emit,
                    emit_audio=emit_audio,
                    # The ambiguous branch asks a question, so a voice-only
                    # client must hear it. Only about_jarvis stays silent.
                    speak=speak and verdict.label in (TO_JARVIS, AMBIGUOUS),
                    speech_box=speech_tasks,
                ),
                timeout=self.settings.limits.turn_deadline_s,
            )
        except asyncio.TimeoutError:
            outcome.error = ToolError(
                "timeout", "That turn ran past its deadline, so I stopped it."
            ).as_payload()
        except Exception as exc:  # noqa: BLE001 - the whole point of this file
            logger.exception("turn failed: %s", exc)
            outcome.error = ToolError("internal", "Something went wrong mid-turn.").as_payload()
        finally:
            for task in speech_tasks:
                if not task.done():
                    task.cancel()
            for task in speech_tasks:
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception:  # noqa: BLE001 - the worker reports its own failures
                    logger.exception("speech pipeline ended badly")

        # A timeout or an exception can return before the loop's own fallback.
        # Silence is the one outcome the user cannot interpret, so the last
        # guard in the turn speaks the error text or one honest sentence.
        if speak and emit_audio is not None and outcome.first_audio_ms is None:
            line = str((outcome.error or {}).get("message") or "").strip()
            line = line or "Something went wrong before I could answer; try me again."
            await self._speak_fallback(
                line, outcome=outcome, started=started, turn_id=turn_id,
                emit=emit, emit_audio=emit_audio,
            )

        outcome.ms = int((time.monotonic() - started) * 1000)
        # One line per turn, in the journal, with the stages that can be slow.
        # A failing acceptance test can tell you the client waited 95 s and show
        # you a screenshot of nothing; it cannot tell you whether the server was
        # part of that. This line can, and it costs one write per turn.
        logger.info(
            "turn %s in %d ms: route %s, context %s, %d tools, text %d chars, token %s, audio %s, tools %s%s",
            turn_id,
            outcome.ms,
            outcome.route_ms,
            outcome.context_ms,
            outcome.tools_offered,
            len(outcome.text or ""),
            outcome.first_token_ms,
            outcome.first_audio_ms,
            [f"{call['name']}:{call.get('ms', 0)}" for call in outcome.tool_calls] or "none",
            f", error {outcome.error['code']}" if outcome.error else "",
        )
        self.db.add_turn(
            session_id, device_id, "assistant", outcome.spoken or outcome.text, turn_id=turn_id
        )
        self._remember_tools(device_id, outcome)
        if outcome.usd:
            self.db.add_usage(
                device_id,
                "turn",
                input_tokens=outcome.input_tokens,
                output_tokens=outcome.output_tokens,
                usd=outcome.usd,
            )
        await emit("state.endAssistant", {"turn_id": turn_id})
        await emit("turn.done", outcome.done_payload("error" if outcome.error else "ok"))
        return outcome

    async def _brain_loop(
        self,
        *,
        started: float,
        turn_id: str,
        session_id: str,
        device_id: str,
        capabilities: set[str],
        messages: list[dict[str, Any]],
        tools_payload: Optional[list[dict[str, Any]]],
        outcome: TurnOutcome,
        emit: EmitText,
        emit_audio: Optional[EmitAudio],
        speak: bool,
        speech_box: Optional[list[asyncio.Task]] = None,
    ) -> None:
        ctx = self._tool_context(device_id, session_id, turn_id, capabilities)
        reply_parts: list[str] = []
        spoken_parts: list[str] = []
        spoken_chars = 0

        # v8 P0-3: speak sentence by sentence while the model is still writing.
        # `pending` is the text that has arrived but has no complete sentence
        # yet; `spoken_sentences` is what actually came out of the speaker.
        speak_now = bool(speak and emit_audio is not None)
        speak_started_for_audio = time.monotonic()
        pending = ""
        spoken_sentences: list[str] = []
        audio_offset_ms = 0
        speech_queue: asyncio.Queue = asyncio.Queue()
        speech_first = asyncio.Event()
        # The queue is empty and nothing is in flight: what `drain_speech` waits
        # for at every turn boundary, so a tool round can speak again afterwards.
        speech_idle = asyncio.Event()
        speech_idle.set()
        head_start_done = False
        # Whether any phrase has been handed to the voice this turn. The safety
        # net below must not re-feed the reply when it has: with a pipelined
        # flush, text can complete while its first audio is still being made,
        # and re-feeding the text spoke the reply twice.
        speech_fed = False

        async def synth_clip(text: str):
            """One synthesis call. A phrase that cannot be spoken is skipped, not an error."""
            try:
                return await self.speech.synthesise(text)
            except ToolError as error:
                logger.info("speech skipped: %s", error.code)
                return None
            except Exception as exc:  # noqa: BLE001
                logger.warning("speech failed: %s", exc)
                return None

        async def prepare_unit(text: str, speed: float | None):
            """Synthesise, pace and align one phrase, off the emission path.

            The speed change and the word alignment used to happen between two
            frames, so alignment's CPU time was added to the gap the listener
            hears. Both run here instead, in the same task as the cloud call, so
            they overlap the other phrases. The returned offsets are relative;
            `emit_unit` adds the reply's running offset, which is what keeps the
            timings cumulative and monotonic.
            """
            clip = await synth_clip(text)
            if clip is None:
                return None
            if speed is None:
                speed = float(getattr(self.settings, "tts_speed", 1.0) or 1.0)
            # P0-2 FINAL: the faster, more human delivery. Kokoro cannot take a
            # `speed` parameter through OpenRouter, so the change is applied to
            # the audio we already have, pitch preserved, rather than resampled.
            # The speed is per phrase when the caller paced it, so the delivery
            # breathes instead of marching.
            audio = clip.audio
            if abs(speed - 1.0) > 1e-3:
                audio = stretch_pcm16(audio, SAMPLE_RATE, speed)
            provider_words = list(getattr(clip, "words", []) or [])
            if speed != 1.0 and provider_words:
                # Provider timings are for the un-stretched audio.
                provider_words = [
                    {"t": word["t"], "s": int(round(int(word.get("s") or 0) / speed)),
                     "e": int(round(int(word.get("e") or 0) / speed))}
                    for word in provider_words
                ]
            if provider_words:
                words = [
                    {"t": word["t"], "s": int(word.get("s") or 0), "e": int(word.get("e") or 0)}
                    for word in provider_words
                ]
            else:
                # Align against the audio that will be played, not the source
                # clip: a slowdown moves every boundary after it.
                words = [
                    word.as_dict() for word in align_words(text, audio, SAMPLE_RATE, 0)
                ]
            return clip, audio, words

        async def emit_unit(text: str, prepared: Any, pause_ms: int) -> bool:
            """Emit one prepared phrase: its frame, its audio, then its pause."""
            nonlocal audio_offset_ms
            clip, audio, words = prepared
            if outcome.first_audio_ms is None:
                outcome.first_audio_ms = int((time.monotonic() - started) * 1000)
            outcome.audio_chunks += 1
            outcome.usd += clip.usd
            if clip.characters:
                self.db.add_usage(device_id, "tts", characters=clip.characters, usd=clip.usd)

            segment_start = len(outcome.words)
            segment_start_ms = audio_offset_ms
            for word in words:
                outcome.words.append(
                    {
                        "t": word["t"],
                        "s": audio_offset_ms + int(word["s"]),
                        "e": audio_offset_ms + int(word["e"]),
                    }
                )
            if outcome.words:
                audio_offset_ms = outcome.words[-1]["e"]
            else:
                audio_offset_ms += int(len(audio) / 2 / SAMPLE_RATE * 1000)

            # v8 (jarvis-v8/incoming/WIDER-CHANGES.md, Risks 1): the new UI arms
            # each audio frame with the metadata that belongs to it — which turn
            # it is, the rate to play it at, and the words inside it — and drops
            # the frame when the turn or the rate says it is not wanted. Emitted
            # immediately before the frame and unsequenced, so a replay can never
            # resurrect a segment whose audio is gone.
            #
            # The pause after the phrase travels inside the same frame. It used to
            # be a second frame of silence, which looked identical to audio the
            # client could not place — so a client that drops un-armed frames (the
            # v8 one does) would have swallowed the only silence in a reply and
            # played the sentences hard against each other.
            if pause_ms:
                audio = audio + b"\x00\x00" * int(SAMPLE_RATE * pause_ms / 1000)
            await emit(
                "speech.segment",
                {
                    "turn_id": turn_id,
                    "sample_rate_hz": SAMPLE_RATE,
                    "text": text,
                    "start_ms": segment_start_ms,
                    "duration_ms": int(len(audio) / 2 / SAMPLE_RATE * 1000),
                    "pause_ms": int(pause_ms or 0),
                    "words": outcome.words[segment_start:],
                    "partial": True,
                },
            )
            await emit_audio(audio)
            speech_first.set()
            if pause_ms:
                # A real silence, not a hope that the voice pauses: the gap is
                # what stops a reply sounding like a list being read out.
                audio_offset_ms += pause_ms
            return True

        async def speak_unit(text: str, pause_ms: int, speed: float | None = None) -> bool:
            """Synthesise one phrase then emit it. False stops the turn's speech."""
            if device_id in self._cancelled:
                return False
            prepared = await prepare_unit(text, speed)
            if prepared is None:
                return False
            return await emit_unit(text, prepared, pause_ms)

        async def speech_worker() -> None:
            """Synthesise a window of phrases at once, emit them strictly in order.

            B1-049: a 65-word refusal is nine speech units, each 1.0-2.7 s of cloud
            synthesis, awaited one after another made a 16 s turn while the model
            had finished at 2.9 s. Up to SPEECH_LOOKAHEAD phrases are synthesised
            concurrently, but the frames still leave in the order they were fed,
            with the same sentences, pacing and pauses, so the speaker hears the
            same reply sooner and never hears phrase n+1 before phrase n.

            The worker outlives one sentence or one tool round: a turn can speak,
            call a tool, then speak again, and each `drain_speech` waits for the
            frames it fed before the turn moves on.
            """
            in_flight: list[tuple[str, int, float | None, asyncio.Task]] = []
            muted = False
            try:
                while True:
                    if device_id in self._cancelled and not in_flight:
                        # Barge-in with nothing prepared: start nothing new and
                        # drop whatever was queued. A phrase already synthesised
                        # is paid for, so it still leaves (below), which is what
                        # keeps "One." audible in the barge-in test.
                        while not speech_queue.empty():
                            speech_queue.get_nowait()
                    while (
                        not muted
                        and len(in_flight) < SPEECH_LOOKAHEAD
                        and not speech_queue.empty()
                        and device_id not in self._cancelled
                    ):
                        item = speech_queue.get_nowait()
                        text, pause_ms, speed = item
                        in_flight.append(
                            (text, pause_ms, speed, asyncio.create_task(prepare_unit(text, speed)))
                        )
                    if not in_flight:
                        if device_id in self._cancelled:
                            while not speech_queue.empty():
                                speech_queue.get_nowait()
                        speech_idle.set()
                        item = await speech_queue.get()
                        speech_idle.clear()
                        if muted or device_id in self._cancelled:
                            speech_idle.set()
                            continue
                        text, pause_ms, speed = item
                        in_flight.append(
                            (text, pause_ms, speed, asyncio.create_task(prepare_unit(text, speed)))
                        )
                        continue
                    text, pause_ms, _speed, task = in_flight.pop(0)
                    prepared = await task
                    if prepared is None:
                        # A voice that refused one phrase is not asked again this
                        # turn, and nothing half-spoken is claimed.
                        muted = True
                        while not speech_queue.empty():
                            speech_queue.get_nowait()
                        continue
                    if not await emit_unit(text, prepared, pause_ms):
                        muted = True
                        continue
            finally:
                for _, _, _, task in in_flight:
                    task.cancel()
                for _, _, _, task in in_flight:
                    try:
                        await task
                    except BaseException:  # noqa: BLE001 - a cancelled prefetch
                        pass
                speech_first.set()
                speech_idle.set()

        def feed_speech(units: list[tuple[str, int, float | None]]) -> None:
            nonlocal speech_fed
            if not speak_now:
                return
            if units:
                speech_fed = True
                speech_idle.clear()
            for unit in units:
                speech_queue.put_nowait(unit)

        async def drain_speech() -> None:
            """Wait for every fed phrase to be spoken, in order, before the turn ends."""
            if not speak_now:
                return
            await speech_idle.wait()

        async def flush_sentences(final: bool = False) -> None:
            nonlocal pending, head_start_done
            if not speak_now:
                return
            units: list[tuple[str, int, float | None]] = []
            while True:
                match = _SENTENCE_READY.match(pending)
                if match:
                    sentence = match.group(1).strip()
                    pending = pending[match.end():]
                elif outcome.first_audio_ms is None and not final:
                    # The first sound of the reply: a finished clause is soon
                    # enough, and waiting for the full stop was a second of
                    # silence on a long opening sentence.
                    clause = _CLAUSE_READY.match(pending)
                    if not clause:
                        break
                    sentence = clause.group(1).strip()
                    pending = pending[clause.end():]
                    if not sentence:
                        continue
                elif final and pending.strip():
                    sentence, pending = pending.strip(), ""
                else:
                    break
                if not sentence:
                    continue
                # Defense in depth for B2-020: a protocol envelope that reached
                # the reply text (an unfiltered stream, a provider that puts the
                # call in `content`) must never be spoken or captioned.
                sentence = sanitise_for_speech(sentence)
                if not sentence:
                    continue
                if device_id in self._cancelled:
                    pending = ""
                    break
                budget = self.settings.budgets.spoken_reply_chars
                already = len(" ".join(spoken_sentences))
                if already + len(sentence) > budget:
                    # Stop rather than cut a sentence in half mid-word.
                    pending = ""
                    break
                spoken_sentences.append(sentence)
                outcome.spoken = " ".join(spoken_sentences)
                # Speech-sized phrases, with the pause after each: clauses in a
                # long sentence, whole sentences when they are short. `pace`
                # adds the small unevenness in speed and gaps that a person has
                # and a narrator does not.
                paced = speech_pace(
                    sentence,
                    float(getattr(self.settings, "tts_speed", 1.05) or 1.05),
                    float(getattr(self.settings, "tts_pace_variation", PACE_VARIATION)),
                )
                units.extend((unit, pause, unit_speed) for unit, pause, unit_speed in paced)

            if units:
                feed_speech(units)
            if final:
                # A boundary (end of turn, a tool call, an error line): the text so
                # far has to have been spoken before the turn moves on.
                await drain_speech()
            elif units and outcome.first_audio_ms is None and not head_start_done:
                # First sound first: give the first phrase a short head start so it
                # is spoken before the model gets far ahead, then read on. Waiting
                # for the whole synthesis here would leave the pipeline with one
                # phrase in hand until first audio, which is the serialisation this
                # change removes. With no complete phrase yet there is nothing to
                # wait for, and waiting would stop the stream that completes it.
                head_start_done = True
                try:
                    await asyncio.wait_for(speech_first.wait(), timeout=SPEECH_FIRST_HEAD_START_S)
                except asyncio.TimeoutError:
                    pass

        speech_task: Optional[asyncio.Task] = None
        if speak_now:
            speech_task = asyncio.create_task(speech_worker())
            if speech_box is not None:
                speech_box.append(speech_task)

        # V8.2 speed: three rounds is a tool, its result, and one correction.
        # The old ceiling let a flailing model search for five rounds, which
        # cost four seconds and still answered nothing.
        max_rounds = max(1, min(3, self.settings.limits.tool_calls_per_turn // 2 + 1))
        # One extra round with no tools: the model must say something after the
        # last tool result. Without it a tool-heavy prompt ended in silence with
        # no speech.segment at all.
        prose_since_tools: list[str] = []
        for _round in range(max_rounds + 1):
            final_round = _round == max_rounds and bool(outcome.tool_calls)
            response: Optional[LLMResponse] = None
            error: Optional[ToolError] = None
            async for kind, value in self.llm.stream(
                messages,
                None if final_round else tools_payload,
                max_tokens=self.settings.budgets.max_output_tokens,
                timeout=self.settings.limits.brain_timeout_s,
            ):
                if kind == "delta":
                    if outcome.first_token_ms is None:
                        outcome.first_token_ms = int((time.monotonic() - started) * 1000)
                    # B2-020: a tool envelope in the reply text is protocol. The
                    # model stream already holds it back; this is the second
                    # guard for any other stream, so it never reaches the
                    # caption, the transcript or the voice.
                    delta_text = strip_protocol_markup(str(value))
                    if delta_text:
                        reply_parts.append(delta_text)
                        prose_since_tools.append(delta_text)
                        outcome.text = "".join(reply_parts)
                        await emit("state.appendAssistant", {"delta": delta_text, "turn_id": turn_id})
                    if speak_now:
                        pending += delta_text
                        # Speak only what is grammatically finished: a sentence
                        # that has its full stop can be synthesised now.
                        await flush_sentences()
                    _ = spoken_parts  # kept for the non-streaming path below
                elif kind == "error":
                    error = value
                elif kind == "done":
                    response = value

            if response is not None:
                outcome.input_tokens += response.input_tokens
                outcome.output_tokens += response.output_tokens
                outcome.usd += response.usd
            if error is not None:
                outcome.error = error.as_payload()
                if speak_now:
                    line = str(getattr(error, "message", "") or "").strip()
                    line = line or "I couldn't reach the model just now; try me again."
                    outcome.text = line
                    await emit("state.appendAssistant", {"delta": line, "turn_id": turn_id})
                    pending = line
                    await flush_sentences(final=True)
                return
            if response is None:
                outcome.error = ToolError("upstream_unavailable", "The model didn't answer.").as_payload()
                if speak_now:
                    line = "The model didn't answer; try me again in a moment."
                    outcome.text = line
                    await emit("state.appendAssistant", {"delta": line, "turn_id": turn_id})
                    pending = line
                    await flush_sentences(final=True)
                return

            if not response.tool_calls or final_round:
                break

            # First sound inside a second: the tool call is the decision, and the
            # sentence describing it is a whole model round away. The ack is an
            # acknowledgement, not an answer, so it cannot be wrong, and it is
            # kept out of the reply text: what the model says is still the answer.
            if (
                speak_now
                and outcome.first_audio_ms is None
                and getattr(self.settings, "ack_tool_calls", True)
            ):
                ack = _ACK_LINE
                spoken_sentences.append(ack)
                outcome.spoken = " ".join(spoken_sentences)
                await speak_unit(ack, 0)

            # Text written before a tool call ends at the call: carrying the
            # fragment into the next round would glue two different messages
            # together ("Let me find that aircraftKLM1023 is selected").
            if speak_now and pending.strip():
                await flush_sentences(final=True)

            messages.append(
                {
                    "role": "assistant",
                    "content": response.text or "",
                    "tool_calls": [
                        {
                            "id": call.id or f"call_{index}",
                            "type": "function",
                            "function": {"name": call.name, "arguments": call.arguments or "{}"},
                        }
                        for index, call in enumerate(response.tool_calls)
                    ],
                }
            )

            prose_since_tools.clear()  # prose before a tool call is not the answer
            for call in response.tool_calls:
                result, payload = await self._run_tool(call, ctx, turn_id, outcome, emit)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.id or "call_0",
                        "name": call.name,
                        "content": json.dumps(payload, ensure_ascii=False),
                    }
                )

        # A tool-heavy turn can end with no prose at all: the model answers its
        # own last result with nothing, or with another tool envelope that the
        # protocol filter then correctly removes. Nine rows on the 08:40 board
        # spoke the generic fallback after four or five tools had succeeded
        # (B1-036, B2-049, B2-020), so the missing prose is not an unavailable
        # brain. One plain retry with the results restated, then a line that
        # says what actually happened.
        if not "".join(prose_since_tools).strip() and outcome.tool_calls:
            restated = []
            for message in messages:
                if message.get("role") != "tool":
                    continue
                name = str(message.get("name") or "").replace(".", " ")
                body = str(message.get("content") or "").strip()
                restated.append(f"- {name}: {body[:200]}")
            retry_messages = messages + [
                {
                    "role": "user",
                    "content": (
                        "Answer my previous request in one or two plain sentences, using only "
                        "the tool results above. The tools already ran successfully:\n"
                        + ("\n".join(restated[-6:]) or "no tool output")
                        + "\nDo not call a tool and do not write tool-call markup. "
                        "If the results do not support an answer, say what you did and what is missing."
                    ),
                }
            ]
            retry_error = None
            async for kind, value in self.llm.stream(
                retry_messages, None, max_tokens=self.settings.budgets.max_output_tokens,
                timeout=self.settings.limits.brain_timeout_s,
            ):
                if kind == "delta":
                    delta_text = strip_protocol_markup(str(value))
                    if not delta_text:
                        continue
                    if outcome.first_token_ms is None:
                        outcome.first_token_ms = int((time.monotonic() - started) * 1000)
                    reply_parts.append(delta_text)
                    prose_since_tools.append(delta_text)
                    outcome.text = "".join(reply_parts)
                    await emit("state.appendAssistant", {"delta": delta_text, "turn_id": turn_id})
                    if speak_now:
                        pending += delta_text
                        await flush_sentences()
                elif kind == "error":
                    retry_error = value
                elif kind == "done":
                    outcome.input_tokens += value.input_tokens
                    outcome.output_tokens += value.output_tokens
                    outcome.usd += value.usd
            logger.info(
                "turn %s: no prose after %d tool calls; one plain retry %s",
                turn_id,
                len(outcome.tool_calls),
                "failed" if retry_error else "ran",
            )
            if not "".join(prose_since_tools).strip():
                nouns: list[str] = []
                for call in outcome.tool_calls:
                    if not call.get("ok"):
                        continue
                    noun = _TOOL_NOUNS.get(str(call.get("name")), str(call.get("name") or "").replace(".", " "))
                    if noun and noun not in nouns:
                        nouns.append(noun)
                # Only claim an action when an ack said it happened. With
                # nothing successful, the generic handling below owns the turn.
                if nouns:
                    line = (
                        f"I did {_join_words(nouns)}, but I couldn't put the answer into words."
                        " Ask me again and I'll try a plainer summary."
                    )
                    outcome.text = line
                    await emit("state.appendAssistant", {"delta": line, "turn_id": turn_id})
                    if speak_now:
                        pending = line

        # Every spoken turn ends with sound. An empty model response, a depleted
        # token budget or a silent failure used to leave the client with no audio
        # and no measurable first-audio. The guard is "nothing
        # was fed", not "no audio yet": a pipelined flush returns after the head
        # start, so first audio may still be in flight while the text is complete,
        # and re-feeding that text spoke the whole reply a second time.
        if speak_now and (not speech_fed or not outcome.text.strip()):
            if not outcome.text.strip():
                if outcome.error:
                    fallback = str(outcome.error.get("message") or "").strip()
                else:
                    fallback = "I couldn't turn that into an answer. Could you say it a different way?"
                if not fallback:
                    fallback = "Something went wrong before I could answer; try me again."
                outcome.text = fallback
                await emit("state.appendAssistant", {"delta": fallback, "turn_id": turn_id})
                pending = fallback
            else:
                pending = outcome.text
            await flush_sentences(final=True)
            # F05: discovery expands the tool set for the rest of this turn.
            # V8.0.1 kept the routed set frozen, so a described tool was a
            # schema the model could read and not call.
            if ctx.discovered:
                existing = {item["function"]["name"] for item in (tools_payload or [])}
                # Same gate and same budget as routing: discovery is a second
                # door into the prompt, not a way around what the device offered.
                offerable = {spec.name for spec in self.registry.available(capabilities)}
                spent = sum(
                    len(json.dumps(item)) for item in (tools_payload or [])
                )
                for name in ctx.discovered:
                    spec = self.registry.resolve(name)
                    if spec is None or spec.name not in offerable:
                        continue
                    wire = spec.name.replace(".", "_")
                    if wire in existing:
                        continue
                    schema = spec.openai_schema()
                    cost = len(json.dumps(schema))
                    if spent + cost > PROMPT_SCHEMA_CHARS and tools_payload:
                        continue
                    tools_payload = (tools_payload or []) + [schema]
                    existing.add(wire)
                    spent += cost

        outcome.text = "".join(reply_parts) if reply_parts else outcome.text
        if speak_now:
            # Whatever is left after the last full stop, plus the closing
            # sentence, goes out now. `sanitise_for_speech` still has the final
            # word on the whole text; streaming cannot rewrite what it already
            # said, so a phrase that must not be spoken is scrubbed per
            # sentence inside the flush above.
            remaining = sanitise_for_speech(pending)
            pending = remaining
            await flush_sentences(final=True)
            outcome.speak_ms = int((time.monotonic() - speak_started_for_audio) * 1000)
        else:
            spoken = sanitise_for_speech(outcome.text)
            if speak and spoken:
                spoken = cap_spoken(spoken, self.settings.budgets.spoken_reply_chars)
                outcome.spoken = spoken

    async def _run_tool(
        self,
        call: Any,
        ctx: ToolContext,
        turn_id: str,
        outcome: TurnOutcome,
        emit: EmitText,
    ) -> tuple[ToolResult, dict[str, Any]]:
        # BUG-19: a server-side tool (timer, news, calendar, memory, tools.search)
        # never asks the client anything, so nothing went on the wire for it and an
        # audit could not see the call at all. The work is real, so the call is
        # announced here, for the fast path and a model-chosen call alike: a
        # `tool.result` with no `tool.call` is what hid B1-046's memory lookup.
        # A client-class tool is announced by the hub itself with its own id and
        # is not doubled here.
        try:
            args = json.loads(call.arguments or "{}")
        except json.JSONDecodeError:
            error = ToolError("invalid_arguments", f"The arguments for {call.name} weren't valid JSON.")
            record = {"name": call.name, "ok": False, "error": error.code}
            outcome.tool_calls.append(record)
            spec = self.registry.resolve(call.name)
            if spec is None or spec.class_ != "client":
                await emit("tool.call", {
                    "turn_id": turn_id, "id": call.id or "call_0",
                    "name": spec.name if spec is not None else call.name,
                    "args": call.arguments or {}, "deadline_ms": 0, "origin": "server",
                })
                await emit("tool.result", {
                    "id": call.id or "call_0",
                    "turn_id": turn_id, "name": call.name, "ok": False, "ms": 0,
                    "error": error.as_payload(),
                })
            return ToolResult.fail(error), error.as_payload()

        spec = self.registry.resolve(call.name)
        if spec is None or spec.class_ != "client":
            await emit(
                "tool.call",
                {
                    "turn_id": turn_id,
                    "id": call.id or "call_0",
                    "name": spec.name if spec is not None else call.name,
                    "args": args,
                    "deadline_ms": 0,
                    "origin": "server",
                },
            )
        elif spec.runs_on_server:
            # W40: the model chose a capability tool that this server executes
            # (vision.screen asks the device for one frame, then reads it here).
            # It used to be silent, so a turn log showed only the `vision.frame`
            # request and a row expecting `vision.screen` saw the wrong tool.
            # `tool.invoke` is a record, not a request: a client must not run it,
            # so it is a distinct type rather than a `tool.call` it would try to
            # answer (which is how `server.services` once drew a phantom
            # "not a UI tool" reply).
            await emit(
                "tool.invoke",
                {
                    "turn_id": turn_id,
                    "id": call.id or "call_0",
                    "name": spec.name,
                    "args": args,
                    "deadline_ms": 0,
                    "origin": "server",
                },
            )
        # Record under the registry name so tool_calls reads the same as /v1/tools.
        canonical = spec.name if spec is not None else call.name
        key = idempotency_key(turn_id, canonical, args) if isinstance(args, dict) else None

        # Reconnect can re-deliver a side-effecting call: return the first result.
        if spec is not None and spec.side_effecting and key:
            seen = self.db.find_idempotent(key)
            if seen is not None:
                payload = {
                    "ok": bool(seen["ok"]),
                    "note": "already done in this turn; returning the stored result",
                }
                record = {"name": call.name, "ok": bool(seen["ok"]), "deduped": True}
                outcome.tool_calls.append(record)
                await emit("tool.result", {
                    "id": call.id or "call_0",
                    "turn_id": turn_id, "name": canonical, "ok": bool(seen["ok"]),
                    "ms": 0, "error": None,
                })
                return ToolResult(ok=bool(seen["ok"]), data=payload, cached=True), payload

        started = time.monotonic()
        result = await self.registry.call(call.name, args if isinstance(args, dict) else {}, ctx)
        elapsed_ms = int((time.monotonic() - started) * 1000)

        self.db.record_tool_call(
            turn_id,
            canonical,
            args if isinstance(args, dict) else {},
            result.ok,
            result.error.code if result.error else None,
            elapsed_ms,
            key if (spec is not None and spec.side_effecting) else None,
        )
        record = {
            "name": canonical,
            "ok": result.ok,
            "ms": elapsed_ms,
            "error": result.error.code if result.error else None,
        }
        outcome.tool_calls.append(record)
        await emit(
            "tool.result",
            {
                # The id pairs this result with the call announced above, so a
                # log cannot show a result whose call it never saw.
                "id": call.id or "call_0",
                "turn_id": turn_id,
                "name": canonical,
                "ok": result.ok,
                "ms": elapsed_ms,
                "error": result.error.as_payload() if result.error else None,
            },
        )
        return result, result.for_model()

    def cancel_speech(self, device_id: str) -> None:
        """Stop synthesising the rest of this device's reply (client barge-in)."""
        self._cancelled.add(device_id)

    async def _speak_fallback(
        self,
        text: str,
        *,
        outcome: TurnOutcome,
        started: float,
        turn_id: str,
        emit: EmitText,
        emit_audio: EmitAudio,
    ) -> None:
        """One last segment for paths that returned before the loop's fallback."""
        try:
            clip = await self.speech.synthesise(text)
        except Exception as exc:  # noqa: BLE001 - text already went to the chat
            logger.info("fallback speech skipped: %s", exc)
            return
        outcome.text = outcome.text or text
        outcome.spoken = outcome.spoken or text
        outcome.first_audio_ms = int((time.monotonic() - started) * 1000)
        outcome.audio_chunks += 1
        outcome.usd += clip.usd
        if clip.characters:
            self.db.add_usage(outcome.device_id, "tts", characters=clip.characters, usd=clip.usd)
        duration_ms = int(len(clip.audio) / 2 / SAMPLE_RATE * 1000)
        await emit(
            "speech.segment",
            {
                "turn_id": turn_id,
                "sample_rate_hz": SAMPLE_RATE,
                "text": text,
                "start_ms": 0,
                "duration_ms": duration_ms,
                "pause_ms": 0,
                "words": [],
                "partial": False,
            },
        )
        await emit_audio(clip.audio)

    async def _speak(self, text: str, emit_audio: Optional[EmitAudio]) -> None:
        if emit_audio is None:
            return
        try:
            clip = await self.speech.synthesise(text)
            await emit_audio(clip.audio)
        except Exception:  # noqa: BLE001 - a failed apology must not fail the turn
            return
