"""The 23 commands from v5.2.6 `JsApi`, re-expressed as socket commands, plus
v8's `interrupt` (jarvis-v8/incoming/WIDER-CHANGES.md).

16 take no arguments, 7 take arguments, and the split in the plan is the one
recounted from source. A command the platform cannot
honour is answered `rejected` with a reason — v5 swallowed errors inside `api()`
and that is exactly how two P0s hid for a release.
"""

from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable, Optional

from .tools.base import Registry

logger = logging.getLogger("jarvis.commands")

NO_ARG = (
    "ready",
    "talk",
    "look",
    "toggleMute",
    "dashboard",
    "clearMemory",
    "idle",
    "compact",
    "pollActions",
    "toggleTheme",
    "tick",
    "enterVision",
    "exitVision",
    "interrupt",
    "openPanel",
    "closePanel",
    "quit",
)
WITH_ARGS = {
    "typeText": ("text",),
    "media": ("kind",),
    "resistor": ("value",),
    "pinout": ("board",),
    "timer": ("action",),
    "openLink": ("url",),
    "moveBy": ("delta",),
}
DESKTOP_ONLY = {"typeText", "moveBy", "openPanel", "closePanel", "compact", "quit"}

# Arguments a command may take without them being required. `directed` is the client
# saying "this text came from a wake-word capture, not from idle": the addressee gate
# reads it as `addressed` and stops asking "were you talking to me?" about a sentence
# the user just aimed at Jarvis. Optional on purpose - an older client that omits it
# gets exactly the behaviour it had before.
OPTIONAL_ARGS: dict[str, dict[str, type]] = {"typeText": {"directed": bool}}

VALID_TIMER_ACTIONS = {"start", "pause", "reset", "skip", "status"}
MEDIA_KINDS = {
    "news", "map", "camera", "weather", "calendar", "flights", "timer", "tools", "nowplaying",
}


class CommandError(Exception):
    def __init__(self, reason: str, message: str = "") -> None:
        super().__init__(message or reason)
        self.reason = reason
        self.message = message or reason


class CommandRouter:
    """Validates a command and turns it into events. Never touches the socket."""

    def __init__(self, registry: Registry, emit_turn: Callable[..., Awaitable[Any]]) -> None:
        self.registry = registry
        self.emit_turn = emit_turn

    def validate(self, name: str, args: dict[str, Any]) -> None:
        if name in NO_ARG:
            if args:
                raise CommandError("unexpected_arguments", f"{name} takes no arguments")
            return
        if name in WITH_ARGS:
            required = WITH_ARGS[name]
            for field in required:
                if field not in args:
                    raise CommandError("missing_argument", f"{name} needs {field}")
            # Typed, so a client sending `"directed": "false"` (a string, hence truthy)
            # is refused here instead of being read as "yes, he meant this".
            for field, kind in (OPTIONAL_ARGS.get(name) or {}).items():
                if field in args and not isinstance(args[field], kind):
                    raise CommandError("invalid_argument", f"{name}.{field} must be a {kind.__name__}")
            return
        raise CommandError("unknown_command", f"there is no command called {name}")

    async def run(
        self,
        name: str,
        args: dict[str, Any],
        *,
        platform: str,
        emit: Callable[[str, dict[str, Any]], Awaitable[None]],
        run_turn: Callable[..., Awaitable[Any]],
        run_tool: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]],
        store: Any,
        device_id: str = "",
    ) -> dict[str, Any]:
        self.validate(name, args)
        if platform != "desktop" and name in DESKTOP_ONLY:
            raise CommandError("desktop_only", f"{name} is window chrome; it doesn't apply here")

        if name == "typeText":
            text = str(args.get("text") or "").strip()
            if not text:
                raise CommandError("missing_argument", "typeText needs some text")
            # The socket half of the same contract the HTTP path already honours: a
            # question typed after a wake word is addressed to Jarvis, and a turn sent
            # with `directed` absent keeps the old "decide from the words" behaviour.
            wake = {"addressed": args["directed"]} if "directed" in args else None
            await run_turn(text, wake=wake)
            return {"scope": "turn"}

        if name == "talk":
            await emit("state.setMode", {"mode": "wake"})
            await emit("state.setState", {"state": "listening"})
            return {"scope": "state"}

        if name == "look":
            await run_turn("look")
            return {"scope": "turn"}

        if name == "ready":
            await emit("state.setMode", {"mode": "idle"})
            await emit("state.setState", {"state": "idle"})
            return {"scope": "state"}

        if name == "dashboard":
            await emit("state.setMode", {"mode": "dashboard"})
            return {"scope": "state"}

        if name == "idle":
            await emit("state.setMode", {"mode": "idle"})
            await emit("state.setState", {"state": "idle"})
            return {"scope": "state"}

        if name == "interrupt":
            # v8: the human barged in. The half that stops the synthesiser lives in
            # the socket handler (it owns the orchestrator), so this command is
            # only the acknowledgement the client waits for.
            return {"scope": "state", "interrupted": True}

        if name == "compact":
            await emit("state.setMode", {"mode": "compact"})
            return {"scope": "state"}

        if name == "toggleMute":
            return {"scope": "client"}

        if name == "toggleTheme":
            current = store.get_meta("theme", "cyan") or "cyan"
            new = "warm" if current == "cyan" else "cyan"
            store.set_meta("theme", new)
            await emit("state.setTheme", {"theme": new})
            return {"scope": "state", "theme": new}

        if name == "tick":
            return {"scope": "client"}

        if name in {"pollActions", "openPanel", "closePanel", "moveBy"}:
            return {"scope": "client"}

        if name == "quit":
            return {"scope": "close"}

        if name == "clearMemory":
            cleared = store.execute("DELETE FROM turns WHERE session_id=''")
            await emit("state.clearTranscript", {})
            return {"scope": "state", "cleared": int(cleared.rowcount or 0)}

        if name == "enterVision":
            if device_id:
                try:
                    store.set_meta(f"view:{device_id}", "vision")
                except Exception:  # noqa: BLE001
                    pass
            await emit("state.enterVision", {"feed": "/v1/media/vision/latest"})
            await emit("state.setCameraLive", {"live": True})
            return {"scope": "state"}

        if name == "exitVision":
            await emit("state.exitVision", {})
            await emit("state.setCameraLive", {"live": False})
            return {"scope": "state"}

        if name == "media":
            kind = str(args.get("kind") or "")
            if kind not in MEDIA_KINDS:
                raise CommandError("invalid_argument", f"unknown media kind {kind}")
            # V8.2: the tab the client just opened is routing context next turn.
            if device_id:
                try:
                    store.set_meta(f"view:{device_id}", kind)
                except Exception:  # noqa: BLE001
                    pass
            await emit("state.setMediaTab", {"kind": kind})
            return {"scope": "state"}

        if name == "resistor":
            result = await run_tool("resistor.read", {"value": str(args.get("value"))})
            await emit("state.setMediaTab", {"kind": "tools"})
            await emit("state.setPanel", {"slot": "media", "panel": "resistor", "data": result})
            return {"scope": "state"}

        if name == "pinout":
            result = await run_tool("pinout.lookup", {"board": str(args.get("board") or "uno")})
            await emit("state.setMediaTab", {"kind": "tools"})
            await emit("state.setPanel", {"slot": "media", "panel": "pinout", "data": result})
            return {"scope": "state"}

        if name == "timer":
            action = str(args.get("action") or "status")
            if action not in VALID_TIMER_ACTIONS:
                raise CommandError("invalid_argument", f"unknown timer action {action}")
            result = await run_tool(f"timer.{action}", {})
            await emit(
                "state.setPanel",
                {"slot": "media", "panel": "timer", "data": result},
            )
            return {"scope": "state"}

        if name == "openLink":
            url = str(args.get("url") or "")
            if not url.startswith(("http://", "https://")):
                raise CommandError("invalid_argument", "only http(s) links can be opened")
            return {"scope": "client", "url": url}

        raise CommandError("unknown_command", f"there is no command called {name}")
