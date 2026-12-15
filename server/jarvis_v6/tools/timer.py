"""The focus timer, server-owned.

v5 depended on the page's 1 Hz timer, so a minimised window froze the clock and
"time is up" never fired. Here the server ticks it and emits `timer.phaseEnded`
to every connected client, which is the v5.2.6 lesson turned into architecture.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Awaitable, Callable, Optional

from ..errors import ToolError
from .base import ToolContext, ToolResult
from .pomodoro_code import Pomodoro

logger = logging.getLogger("jarvis.tools.timer")

EmitFn = Callable[[str, dict[str, Any]], Awaitable[None]]


class TimerService:
    """One timer per session, a 1 s tick, and a persist hook."""

    def __init__(self, emit: Optional[EmitFn] = None) -> None:
        self._timers: dict[str, Pomodoro] = {}
        self._emit = emit
        self._task: Optional[asyncio.Task] = None

    def timer(self, session_id: str) -> Pomodoro:
        if session_id not in self._timers:
            self._timers[session_id] = Pomodoro()
        return self._timers[session_id]

    def set_emitter(self, emit: EmitFn) -> None:
        self._emit = emit

    def restore(self, session_id: str, payload: dict[str, Any]) -> None:
        state = Pomodoro()
        state.phase = payload.get("phase", "work")
        state.remaining_s = float(payload.get("remaining_s") or state.phase_seconds(state.phase))
        state.completed = int(payload.get("completed") or 0)
        state.running = bool(payload.get("running"))
        self._timers[session_id] = state

    # ---------- lifecycle ----------
    async def start_ticking(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop())

    async def stop_ticking(self) -> None:
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    async def _loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(1.0)
                await self.tick_all()
            except asyncio.CancelledError:
                return
            except Exception as exc:  # noqa: BLE001 - one bad tick must not stop the clock
                logger.warning("timer tick failed: %s", exc)

    async def tick_all(self) -> None:
        for session_id, state in list(self._timers.items()):
            if state.tick():
                payload = state.as_payload()
                payload["session_id"] = session_id
                if self._emit is not None:
                    try:
                        await self._emit("timer.phaseEnded", payload)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("timer emit failed: %s", exc)


def _payload(state: Pomodoro, note: str = "") -> dict[str, Any]:
    data = dict(state.as_payload())
    if note:
        data["note"] = note
    return data


async def timer_start(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    service: TimerService = ctx.timers  # type: ignore[attr-defined]
    state = service.timer(ctx.session_id)
    minutes = args.get("minutes")
    if minutes is not None:
        state.work_min = int(minutes)
        state.phase = "work"
        state.remaining_s = state.phase_seconds("work")
    if state.phase == "work":
        state.start()
    else:
        state.start()  # resuming a break is legitimate
    return ToolResult(ok=True, data=_payload(state, "Focus block running."))


async def timer_pause(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    service: TimerService = ctx.timers  # type: ignore[attr-defined]
    state = service.timer(ctx.session_id)
    state.pause()
    return ToolResult(ok=True, data=_payload(state, "Paused."))


async def timer_reset(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    service: TimerService = ctx.timers  # type: ignore[attr-defined]
    state = service.timer(ctx.session_id)
    state.reset()
    return ToolResult(ok=True, data=_payload(state, "Reset to a fresh focus block."))


async def timer_skip(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    service: TimerService = ctx.timers  # type: ignore[attr-defined]
    state = service.timer(ctx.session_id)
    state.skip()
    return ToolResult(ok=True, data=_payload(state, "Skipped; that block doesn't count as completed."))


async def timer_status(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    service: TimerService = ctx.timers  # type: ignore[attr-defined]
    state = service.timer(ctx.session_id)
    state.tick()
    return ToolResult(ok=True, data=_payload(state))


def dump_states(service: TimerService) -> dict[str, dict[str, Any]]:
    return {
        session_id: {
            "phase": state.phase,
            "remaining_s": state.remaining_s,
            "completed": state.completed,
            "running": state.running,
        }
        for session_id, state in service._timers.items()
    }


def load_states(service: TimerService, raw: Optional[str]) -> None:
    if not raw:
        return
    try:
        blob = json.loads(raw)
    except json.JSONDecodeError:
        return
    for session_id, payload in (blob or {}).items():
        try:
            service.restore(session_id, payload)
        except (TypeError, ValueError):
            continue


__all__ = [
    "TimerService",
    "timer_start",
    "timer_pause",
    "timer_reset",
    "timer_skip",
    "timer_status",
    "dump_states",
    "load_states",
    "ToolError",
]
