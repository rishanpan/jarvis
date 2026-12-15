"""FastAPI surface: `/v1` REST, `/v1/ws`, and the lifespan that owns everything.

Client-agnostic by construction: nothing here knows what a window is. Tauri,
Android and a Python script all see the same routes and the same events.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager, suppress
from typing import Any, Optional
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response

from .auth import AuthService, Principal
from .commands import CommandError, CommandRouter, DESKTOP_ONLY, NO_ARG, WITH_ARGS
from .config import BUILD_VERSION, SCHEMA_VERSION, Settings, load_settings
from .db import Database, budget_window_start, local_midnight
from .envelope import SEQUENCED_EVENTS
from .errors import ToolError
from .hub import Connection, Hub
from .greeting import greeting_payload
from .llm import LLMClient
from .orchestrator import Orchestrator
from .persona import build_system_prompt
from .addressee import classify as classify_addressee, detect_wake, normalise_wake
from .local_stt import EngineMissing, LocalWhisper
from .stt import TranscriptionEngine
from .tools import Registry, ToolContext, build_registry, idempotency_key
from .tools.timer import TimerService, dump_states, load_states
from .tts import SAMPLE_RATE, SpeechCache, SpeechEngine
from .upstream import RateLimiter, Upstream

logger = logging.getLogger("jarvis.api")

STARTED_AT = time.time()

# Events the SDK codegen and the contract test read.
EVENT_CATALOGUE: dict[str, str] = {
    "state.setMode": "idle | wake | dashboard | compact",
    "state.setState": "idle | listening | thinking | speaking",
    "state.setLevel": "0..1, coalesced at 25 Hz",
    "state.setStatus": "open dict of status fields",
    "state.setAccent": "#RRGGBB",
    "state.setTheme": "cyan | warm",
    "state.setPanel": "slot media|chart|feed",
    "state.showFeed": "rows of the transcript",
    "state.setMediaTab": "which media tab is showing",
    "state.edgeFlash": "one-shot edge flash",
    "state.toast": "one-shot toast",
    "state.showJson": "raw payload for the debug view",
    "state.addMessage": "a finished transcript row",
    "state.beginAssistant": "start of a streaming reply",
    "state.appendAssistant": "one delta, unsequenced",
    "speech.segment": "metadata for the next audio frame: turn, rate, words",
    "state.endAssistant": "end of a streaming reply",
    "state.clearTranscript": "clear the transcript",
    "state.setCameraLive": "vision on or off",
    "state.enterVision": "vision feed URL",
    "state.exitVision": "leave vision",
    "state.setBoxes": "normalised 0..1 detection boxes",
    "state.clearBoxes": "clear boxes",
    "addressee": "to_jarvis | about_jarvis | ambiguous, with score",
    "tool.call": "server asks the client for hardware data",
    "tool.result": "client answers a tool.call",
    "turn.done": "one turn finished, with cost",
    "turn.error": "one turn failed, with a readable code",
    "asr.final": "final transcript when the server did the STT",
    "timer.phaseEnded": "the focus timer changed phase",
    "sys.cmdAck": "command accepted or rejected",
    "sys.ping": "20 s heartbeat",
    "sys.resetRequired": "client must take /v1/state",
}


class AppState:
    """Everything the routes need, built once in the lifespan."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.db = Database(settings.db_path)
        self.auth = AuthService(self.db, settings)
        self.registry: Registry = build_registry()
        self.upstream = Upstream(settings=settings)
        self.llm = LLMClient(self.upstream)
        self.speech = SpeechEngine(self.upstream, SpeechCache(settings.tts_cache_dir))
        self.stt = TranscriptionEngine(
            self.upstream,
            LocalWhisper(
                model_dir=settings.whisper_dir,
                model_name=settings.whisper_model,
                threads=settings.whisper_threads,
            ),
        )
        self.timers = TimerService()
        self.hub = Hub(self.registry, settings)
        self.orchestrator = Orchestrator(
            db=self.db,
            settings=settings,
            registry=self.registry,
            llm=self.llm,
            speech=self.speech,
            timers=self.timers,
            client_call_factory=self.hub.client_caller,
        )
        self.commands = CommandRouter(self.registry, emit_turn=self._noop)
        self.command_limiter = RateLimiter(settings.limits.commands_per_second, settings.limits.command_burst)
        self.utterance_limiter = RateLimiter(
            settings.limits.utterance_per_minute / 60.0, settings.limits.utterance_per_minute
        )
        self.turns_in_flight: set[str] = set()
        # V8.2: one turn at a time per device, in arrival order. Rejecting the
        # second used to drop it silently; a typed
        # command is a user instruction, so it waits rather than disappears.
        self.turn_locks: dict[str, asyncio.Lock] = {}
        self._tasks: list[asyncio.Task] = []
        load_states(self.timers, self.db.get_meta("timer_state"))

    @staticmethod
    async def _noop(*args: Any, **kwargs: Any) -> None:
        return None

    async def start(self) -> None:
        self.settings.data_dir.mkdir(parents=True, exist_ok=True)
        self.settings.media_dir.mkdir(parents=True, exist_ok=True)
        await self.upstream.start()
        self.timers.set_emitter(self._emit_timer)
        await self.timers.start_ticking()
        # I-03: who the primary user is, in the persona and in pinned memories.
        # Idempotent, and it never overwrites a fact the owner has edited.
        from .persona import seed_primary_user

        seeded = seed_primary_user(self.db)
        if seeded:
            logger.info("seeded %d primary-user memories", seeded)

    async def _emit_timer(self, event_type: str, payload: dict[str, Any]) -> None:
        session_id = payload.get("session_id")
        for conn in self.hub.all_connections():
            if session_id and conn.session_id != session_id:
                continue
            await conn.emit(event_type, payload)
        self.db.set_meta("timer_state", json.dumps(dump_states(self.timers)))

    async def stop(self) -> None:
        await self.timers.stop_ticking()
        for task in self._tasks:
            task.cancel()
        await self.upstream.close()
        self.db.set_meta("timer_state", json.dumps(dump_states(self.timers)))
        self.db.close()


def _spotify_page(title: str, message: str) -> str:
    """The page the user's browser lands on after consenting. No scripts, no fonts."""
    return (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<title>{title} \u00b7 Jarvis</title><style>"
        "body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0b0e13;"
        "color:#e8eef7;font:16px/1.6 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}"
        "main{max-width:34rem;padding:2rem;border:1px solid #1e2733;border-radius:14px;"
        "background:linear-gradient(160deg,#111823,#0d121a)}"
        "h1{font-size:1.25rem;margin:0 0 .6rem}p{margin:0;color:#9fb0c5}</style></head>"
        f"<body><main><h1>{title}</h1><p>{message}</p></main></body></html>"
    )


def create_app(settings: Optional[Settings] = None) -> FastAPI:
    settings = settings or load_settings()
    state = AppState(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await state.start()
        logger.info("jarvis v6 %s listening on %s:%s", BUILD_VERSION, settings.host, settings.port)
        try:
            yield
        finally:
            await state.stop()

    app = FastAPI(title="Jarvis v6", version=BUILD_VERSION, lifespan=lifespan)
    app.state.jarvis = state

    # Desktop webview origins (Tauri on macOS/Linux, WebView2 on Windows). Bearer
    # tokens, not cookies: no allow_credentials.
    from fastapi.middleware.cors import CORSMiddleware
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["tauri://localhost", "http://tauri.localhost", "https://tauri.localhost"],
        allow_methods=["GET", "POST", "DELETE", "PATCH"],
        allow_headers=["authorization", "content-type", "idempotency-key"],
    )

    # ------------------------------------------------------------------ auth
    def principal_from_header(authorization: Optional[str]) -> Principal:
        if not authorization or not authorization.lower().startswith("bearer "):
            raise HTTPException(status_code=401, detail="missing bearer token")
        principal = state.auth.check_access(authorization.split(" ", 1)[1].strip())
        if principal is None:
            raise HTTPException(status_code=401, detail="invalid or expired token")
        return principal

    def require(scope: str = "read"):
        def dependency(authorization: Optional[str] = Header(default=None)) -> Principal:
            principal = principal_from_header(authorization)
            if not principal.has(scope):
                raise HTTPException(status_code=403, detail=f"token lacks the {scope} scope")
            return principal

        return dependency

    def device_session(device_id: str) -> str:
        """The one session this device owns, creating and claiming it if needed."""
        session_id = state.db.get_meta(f"session:{device_id}")
        if not session_id:
            session_id = f"sess_{device_id[-8:]}"
            state.db.set_meta(f"session:{device_id}", session_id)
        state.db.set_meta(f"session_owner:{session_id}", device_id)
        return session_id

    # ------------------------------------------------------- v7.2: admin, feeds
    from .admin import build_admin_router
    from .feeds_api import build_feeds_router

    app.include_router(build_admin_router(state, require, device_session))
    app.include_router(build_feeds_router(state, require))


    # ---------------------------------------------------------------- health
    @app.get("/v1/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "build": BUILD_VERSION,
            "schema_v": SCHEMA_VERSION,
            "started_at": int(STARTED_AT),
            "uptime_s": int(time.time() - STARTED_AT),
            "model": settings.model,
            "tts_backend": settings.tts_backend,
            "stt_backend": state.stt.backend,
            "stt_local": state.stt.local_ready()[0],
            "key_present": settings.has_key,
            "mock_upstream": settings.mock_upstream,
        }

    @app.get("/v1/greeting")
    async def greeting() -> dict[str, Any]:
        """The time-of-day greeting, server-side, so client and prompt agree.

        Europe/Berlin, four bands. The client can ask at wake and show the
        right one; the prompt gets the same answer through `clock_line()`.
        """
        return greeting_payload()

    # ------------------------------------------------------------- spotify oauth
    # The one-time connect (owner priority 21:20). The desktop app's Settings
    # opens this URL; Spotify redirects back to the callback, which is the only
    # unauthenticated route in the app and authorises itself with the CSRF state.
    @app.get("/v1/spotify/connect")
    async def spotify_connect(_: Principal = Depends(require("read"))) -> dict[str, Any]:
        from . import spotify_oauth

        return spotify_oauth.begin(settings, state.db, "active")

    @app.get("/v1/spotify/callback")
    async def spotify_callback(request: Request) -> Response:
        from fastapi.responses import HTMLResponse

        from . import spotify_oauth

        params = request.query_params
        code = str(params.get("code") or "")
        incoming_state = str(params.get("state") or "")
        refused = str(params.get("error") or "")
        if refused:
            body = (
                "Spotify refused the connection: "
                + refused
                + ". Nothing changed; press Connect in Jarvis and try again."
            )
            return HTMLResponse(_spotify_page("Not connected", body), status_code=400)
        if not code:
            return HTMLResponse(
                _spotify_page("Not connected", "Spotify sent no authorization code."), status_code=400
            )
        try:
            done = await spotify_oauth.complete(settings, state.db, "active", code, incoming_state)
        except ToolError as error:
            return HTMLResponse(
                _spotify_page("Not connected", str(error.message)), status_code=400
            )
        except Exception as exc:  # noqa: BLE001 - a callback must not 500 at the user
            logger.warning("spotify callback failed: %s", exc)
            return HTMLResponse(
                _spotify_page("Not connected", "That sign-in didn't finish; press Connect again."),
                status_code=400,
            )
        logger.info("spotify connected, scopes %s", done.get("scopes") or "default")
        return HTMLResponse(
            _spotify_page(
                "Spotify connected",
                "Jarvis can play, queue and skip music now. You can close this tab.",
            )
        )

    @app.get("/v1/schema")
    async def schema() -> dict[str, Any]:
        return {
            "schema_v": SCHEMA_VERSION,
            "envelope_v": 1,
            "events": EVENT_CATALOGUE,
            "sequenced": sorted(SEQUENCED_EVENTS),
            "commands": {"no_arg": list(NO_ARG), "with_args": {k: list(v) for k, v in WITH_ARGS.items()}},
            "desktop_only": sorted(DESKTOP_ONLY),
            "deprecated": [],
        }

    @app.get("/v1/capabilities")
    async def capabilities(_: Principal = Depends(require("read"))) -> dict[str, Any]:
        """capability.v1: what this server and each device can do, and why not.

        `providers` is the same `provider_states` the integrations tool reads,
        so a missing credential is visible to the client and speakable by the
        model from one source.
        """
        from .tools.providers import provider_states

        connected = {
            conn.device_id: conn for conn in state.hub.all_connections()
        }
        devices: list[dict[str, Any]] = []
        for row in state.db.list_devices():
            if row["revoked"]:
                continue
            conn = connected.get(row["id"])
            devices.append(
                {
                    "device_id": row["id"],
                    "name": row["name"],
                    "platform": row["platform"],
                    "client_version": conn.client_version if conn else None,
                    "caps": sorted(conn.capabilities) if conn else [],
                    "online": bool(conn),
                    "last_seen": row["last_seen"],
                }
            )
        revision = int(state.registry.revision().split(":", 1)[1], 16)
        providers = provider_states(settings)
        return {
            "revision": revision,
            "server": {
                "model": settings.model,
                "providers": [item["id"] for item in providers if item["status"] == "ready"],
                "budget": {
                    "monthly_usd": settings.monthly_budget_usd,
                    "spent_usd": round(state.db.usage_month(), 4),
                },
            },
            "devices": devices,
            "providers": providers,
            "missing_credentials": [
                {"id": item["id"], "reason": item.get("reason")}
                for item in providers
                if item["status"] in {"unconfigured", "degraded", "unavailable", "blocked_by_policy"}
            ],
        }

    @app.get("/v1/tools")
    async def tools(_: Principal = Depends(require("read"))) -> dict[str, Any]:
        # Manifest v2: the entries are additive, and `revision` lets a client see
        # a registry change (MCP connect, availability flip) without diffing.
        return {
            "tools": state.registry.entries(),
            "manifest_version": state.registry.manifest_version,
            "revision": state.registry.revision(),
        }

    @app.post("/v1/tools/{name}")
    async def call_tool(
        name: str,
        body: dict[str, Any],
        request: Request,
        principal: Principal = Depends(require("read")),
    ) -> dict[str, Any]:
        """Invoke one tool directly, without a model turn.

        In the contract from the start and missing from this implementation
        until the end-to-end pass found it. It matters for three reasons:
        a script or a test can exercise a tool without spending money, memory
        can be written and read without going through the brain, and the
        offline path keeps working when the model is down.

        Side-effecting tools need the `control` scope; a read tool needs only
        `read`. The idempotency key follows the same rule as a turn, so a
        retried POST cannot restart the timer twice.
        """
        # F03: the desktop client calls `drive_list`, the registry calls it
        # `drive.list`. `Registry.call` already accepted either form, so this
        # route was the one place a wire name failed, and the client narrated it
        # as "no tool drive_list". Resolve here too; one rule at every door.
        spec = state.registry.resolve(name)
        if spec is None:
            valid = ", ".join(state.registry.names())
            raise HTTPException(status_code=404, detail={"code": "not_supported",
                                                         "message": f"no tool {name}; valid: {valid}"})
        name = spec.name
        if spec.side_effecting and not principal.has("control"):
            raise HTTPException(status_code=403, detail={"code": "permission_denied",
                                                         "message": f"{name} needs the control scope"})

        args = body.get("args") if isinstance(body.get("args"), dict) else {}
        session_id = device_session(principal.device_id)
        turn_id = f"api:{principal.device_id}"
        key = idempotency_key(turn_id, name, args) if spec.side_effecting else None

        if key:
            header_key = request.headers.get("idempotency-key")
            if header_key:
                key = f"{turn_id}:{name}:{header_key}"
            seen = state.db.find_idempotent(key)
            if seen is not None:
                return {"ok": bool(seen["ok"]), "cached": True,
                        "note": "this exact call already ran; returning the stored result"}

        ctx = ToolContext(
            db=state.db,
            upstream=state.upstream,
            device_id=principal.device_id,
            session_id=session_id,
            turn_id=turn_id,
            capabilities={c for conn in state.hub.connections(principal.device_id)
                          for c in conn.capabilities},
            client_call=state.hub.client_caller(principal.device_id),
            timers=state.timers,
        )
        started = time.monotonic()
        result = await state.registry.call(name, args, ctx)
        elapsed = int((time.monotonic() - started) * 1000)
        if spec.side_effecting:
            state.db.record_tool_call(turn_id, name, args, result.ok,
                                      result.error.code if result.error else None, elapsed, key)
        payload = result.as_payload()
        payload["ms"] = elapsed
        return payload

    # ------------------------------------------------------------------ auth
    @app.post("/v1/pair")
    async def pair(body: dict[str, Any]) -> dict[str, Any]:
        code = str(body.get("code") or "").strip()
        name = str(body.get("device_name") or body.get("label") or "unnamed device")[:80]
        platform = str(body.get("platform") or "unknown")[:20]
        result = state.auth.complete_pairing(code, name, platform)
        if result is None:
            raise HTTPException(status_code=401, detail="that pairing code is wrong, used, or expired")
        return result

    @app.post("/v1/auth/token")
    async def auth_token(body: dict[str, Any]) -> dict[str, Any]:
        token = str(body.get("device_token") or "")
        result = state.auth.issue_access(token)
        if result is None:
            raise HTTPException(status_code=401, detail="device token is invalid, revoked, or expired")
        return result

    @app.post("/v1/auth/refresh")
    async def auth_refresh(body: dict[str, Any]) -> dict[str, Any]:
        result = state.auth.refresh(str(body.get("refresh_token") or ""))
        if result is None:
            raise HTTPException(status_code=401, detail="refresh token rejected; re-pair this device")
        return result

    @app.post("/v1/auth/ws-ticket")
    async def ws_ticket(principal: Principal = Depends(require("read"))) -> dict[str, Any]:
        ticket = state.auth.issue_ws_ticket(principal.device_id)
        return {"ticket": ticket, "expires_in": settings.ws_ticket_ttl_s, "ws_url": "/v1/ws"}

    @app.get("/v1/devices")
    async def devices(principal: Principal = Depends(require("read"))) -> dict[str, Any]:
        rows = state.db.list_devices()
        return {
            "devices": [
                {
                    "id": row["id"],
                    "name": row["name"],
                    "platform": row["platform"],
                    "created": int(row["created"]),
                    "last_seen": int(row["last_seen"] or row["created"]),
                    "revoked": bool(row["revoked"]),
                    "current": row["id"] == principal.device_id,
                }
                for row in rows
            ]
        }

    @app.delete("/v1/devices/{device_id}")
    async def revoke(device_id: str, principal: Principal = Depends(require("control"))) -> dict[str, Any]:
        if state.db.get_device(device_id) is None:
            raise HTTPException(status_code=404, detail="no such device")
        state.db.revoke_device(device_id)
        closed = await state.hub.close_device(device_id, "revoked")
        return {"revoked": device_id, "sockets_closed": closed}

    # ------------------------------------------------------------------ usage
    @app.get("/v1/usage")
    async def usage(_: Principal = Depends(require("read"))) -> dict[str, Any]:
        """Spend, tokens and the remaining budget, read from the usage ledger.

        Every paid call has been written to `usage` since the first build, but
        only the operator CLI could read it back. With a hard cap in force the
        number that matters is how close the window is to refusing the next
        turn, so `month` is computed with the same helper as the gate that
        refuses it: a client must never see headroom the server will not spend.
        """
        now = time.time()
        window = budget_window_start(now)
        day = local_midnight(now)
        budget = float(settings.monthly_budget_usd)

        def totals(since: float) -> dict[str, Any]:
            row = state.db.usage_since(since)
            return {
                "since": int(since),
                "usd": round(float(row["usd"]), 6),
                "calls": int(row["calls"]),
                "input_tokens": int(row["input_tokens"]),
                "output_tokens": int(row["output_tokens"]),
                "characters": int(row["characters"]),
                "last_call": int(row["last_call"]) if row["last_call"] else None,
            }

        def grouped(column: str) -> list[dict[str, Any]]:
            return [
                {
                    column: row["name"],
                    "usd": round(float(row["usd"]), 6),
                    "calls": int(row["calls"]),
                    "input_tokens": int(row["input_tokens"]),
                    "output_tokens": int(row["output_tokens"]),
                    "characters": int(row["characters"]),
                }
                for row in state.db.usage_by(window, column)
            ]

        month = totals(window)
        by_device = grouped("device_id")
        names = {row["id"]: row["name"] for row in state.db.list_devices()}
        for entry in by_device:
            entry["name"] = names.get(entry["device_id"], "unknown")
        return {
            "now": int(now),
            "budget_usd": budget,
            "remaining_usd": max(0.0, round(budget - month["usd"], 6)),
            "budget_exhausted": month["usd"] >= budget,
            "window_days": 30,
            "month": month,
            "today": totals(day),
            "all_time": totals(0.0),
            "by_kind": grouped("kind"),
            "by_device": by_device,
        }

    # ------------------------------------------------------------------ state
    @app.get("/v1/state")
    async def get_state(principal: Principal = Depends(require("read"))) -> dict[str, Any]:
        session_id = device_session(principal.device_id)
        sequencer = state.hub.sequencer(session_id)
        history = state.db.recent_turns(session_id, limit=40)
        return {
            "mode": state.db.get_meta("mode", "idle"),
            "state": state.db.get_meta("ui_state", "idle"),
            "theme": state.db.get_meta("theme", "cyan"),
            "accent": state.db.get_meta("accent", "#22d3ee"),
            "level": 0.0,
            "panels": {},
            "transcript": [
                {"role": row["role"], "text": row["text"], "time": int(row["ts"] * 1000)}
                for row in history
                if row["text"]
            ],
            "vision": {"live": False, "feed": None, "boxes": []},
            "seq": sequencer.ring.last_seq,
            "session_id": session_id,
        }

    # --------------------------------------------------------------- commands
    @app.post("/v1/commands")
    async def post_command(
        body: dict[str, Any],
        request: Request,
        principal: Principal = Depends(require("control")),
    ) -> dict[str, Any]:
        cmd_id = body.get("id") or request.headers.get("idempotency-key") or f"http_{int(time.time()*1000)}"
        cached = state.db.seen_command(str(cmd_id))
        if cached is not None:
            return cached
        if not state.command_limiter.allow(principal.device_id):
            raise HTTPException(status_code=429, detail="too many commands")
        name = str(body.get("name") or "")
        args = body.get("args") or {}
        try:
            await state.commands.run(
                name,
                args,
                platform="desktop",
                emit=state._noop,
                run_turn=lambda text: _run_turn_http(principal.device_id, text),
                run_tool=lambda tool, tool_args: _run_tool_http(principal.device_id, tool, tool_args),
                store=state.db,
                device_id=principal.device_id,
            )
        except CommandError as error:
            response = {"cmd_id": cmd_id, "status": "rejected", "reason": error.reason, "detail": error.message}
            state.db.remember_command(str(cmd_id), response)
            return response
        response = {"cmd_id": cmd_id, "status": "ok"}
        state.db.remember_command(str(cmd_id), response)
        return response

    async def _run_tool_http(device_id: str, tool: str, tool_args: dict[str, Any]) -> dict[str, Any]:
        ctx = ToolContext(
            db=state.db,
            upstream=state.upstream,
            device_id=device_id,
            session_id=device_session(device_id),
            turn_id=f"cmd_{int(time.time()*1000)}",
            capabilities=set(),
            client_call=state.hub.client_caller(device_id),
            timers=state.timers,
            registry=state.registry,
            settings=state.settings,
        )
        result = await state.registry.call(tool, tool_args, ctx)
        return result.as_payload()

    async def _run_turn_http(device_id: str, text: str) -> dict[str, Any]:
        session_id = device_session(device_id)
        outcome = await _execute_turn(device_id, session_id, text, capabilities=set())
        return outcome.as_dict()

    async def _execute_turn(
        device_id: str,
        session_id: str,
        text: str,
        capabilities: set[str],
        conn: Optional[Connection] = None,
        speak: bool = False,
        wake: Optional[dict[str, Any]] = None,
    ):
        lock = state.turn_locks.setdefault(device_id, asyncio.Lock())
        if lock.locked():
            logger.info("turn for %s queued behind the one in flight", device_id)
        async with lock:
            state.turns_in_flight.add(device_id)
            try:
                if conn is None:
                    async def emit(event_type: str, payload: dict[str, Any]) -> None:
                        return None

                    async def emit_audio(pcm: bytes) -> None:
                        return None
                else:
                    emit = conn.emit
                    emit_audio = conn.audio
                return await state.orchestrator.run_turn(
                    text=text,
                    device_id=device_id,
                    session_id=session_id,
                    capabilities=capabilities,
                    emit=emit,
                    emit_audio=emit_audio if speak else None,
                    speak=speak,
                    wake=wake if wake is not None else ({"word": conn.wake_word} if conn and conn.wake_word else None),
                )
            finally:
                state.turns_in_flight.discard(device_id)

    @app.post("/v1/turns")
    async def post_turn(
        body: dict[str, Any], principal: Principal = Depends(require("voice"))
    ) -> dict[str, Any]:
        text = str(body.get("text") or "")
        if not text and body.get("input", {}).get("kind") == "text":
            text = str(body["input"].get("text") or "")
        if not text.strip():
            raise HTTPException(status_code=422, detail="a turn needs text")
        # I7: the client may send the wake word it was configured with, either as
        # {"wake": {"word": "computer"}} or as a flat "wake_word".
        wake = body.get("wake") if isinstance(body.get("wake"), dict) else {}
        if body.get("wake_word"):
            wake = {**wake, "word": str(body["wake_word"])}
        session_id = device_session(principal.device_id)
        try:
            outcome = await _execute_turn(
                principal.device_id, session_id, text, capabilities=set(), wake=wake or None
            )
        except HTTPException:
            raise
        return outcome.as_dict()

    @app.post("/v1/utterance")
    async def post_utterance(
        request: Request, principal: Principal = Depends(require("voice"))
    ) -> dict[str, Any]:
        if not state.utterance_limiter.allow(principal.device_id):
            raise HTTPException(status_code=429, detail="too many utterances; wait a minute")
        audio = await request.body()
        if not audio:
            raise HTTPException(status_code=422, detail="empty audio body")
        if len(audio) > settings.limits.utterance_max_bytes:
            raise HTTPException(status_code=413, detail="utterance too large (2 MiB max)")
        try:
            transcript = await state.stt.transcribe(audio)
        except ToolError as error:
            raise HTTPException(status_code=503, detail=error.as_payload()) from error
        if not transcript.text:
            raise HTTPException(status_code=422, detail="nothing was recognised in that clip")
        # v8 (jarvis-v8/incoming/WIDER-CHANGES.md, Risks 1): the new UI uploads a
        # clip only to know what was said — the turn itself already goes over the
        # socket, so a turn here would answer the same words twice and bill twice.
        if _is_true(request.query_params.get("transcribe_only")):
            return {"transcript": transcript.text, "transcribe_only": True}
        session_id = device_session(principal.device_id)
        wake_word = (request.query_params.get("wake_word") or request.headers.get("x-wake-word") or "").strip()
        outcome = await _execute_turn(
            principal.device_id,
            session_id,
            transcript.text,
            capabilities=set(),
            wake={"word": wake_word} if wake_word else None,
        )
        return {"transcript": transcript.text, "turn": outcome.as_dict()}

    # ------------------------------------------------------------------ media
    @app.get("/v1/media/{asset_id:path}")
    async def media(asset_id: str, principal: Principal = Depends(require("read"))) -> Response:
        if asset_id.startswith("tiles/"):
            return await _tile(asset_id)
        path = (settings.media_dir / asset_id).resolve()
        if not str(path).startswith(str(settings.media_dir.resolve())) or not path.is_file():
            raise HTTPException(status_code=404, detail="no such asset")
        return Response(path.read_bytes(), media_type=_guess_type(path.suffix))

    async def _tile(asset_id: str) -> Response:
        parts = asset_id.split("/")
        if len(parts) != 4:
            raise HTTPException(status_code=404, detail="tile path must be tiles/{z}/{x}/{y}.png")
        _, z, x, y = parts
        if not all(p.isdigit() for p in (z, x, y[:-4] or "0")):
            raise HTTPException(status_code=404, detail="bad tile coordinate")
        cache_path = settings.media_dir / "tiles" / z / x / f"{y}"
        if cache_path.is_file() and time.time() - cache_path.stat().st_mtime < 86400:
            return Response(cache_path.read_bytes(), media_type="image/png")
        url = f"https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{z}/{y[:-4]}/{x}"
        try:
            response = await state.upstream.request("GET", url, name="tiles", timeout=8.0, retry=False)
        except ToolError as error:
            raise HTTPException(status_code=502, detail=error.as_payload()) from error
        if response.status_code >= 400 or not response.content:
            raise HTTPException(status_code=502, detail="tile provider did not answer")
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_bytes(response.content)
        return Response(response.content, media_type="image/png", headers={"Cache-Control": "max-age=86400"})

    # -------------------------------------------------------------------- tts
    @app.post("/v1/audio/speech")
    async def speech_endpoint(
        body: dict[str, Any], principal: Principal = Depends(require("voice"))
    ) -> Response:
        text = str(body.get("text") or "").strip()
        if not text:
            raise HTTPException(status_code=422, detail="no text to speak")
        try:
            clip = await state.speech.synthesise(text, body.get("voice"))
        except ToolError as error:
            raise HTTPException(status_code=503, detail=error.as_payload()) from error
        return Response(
            clip.audio,
            media_type="audio/pcm",
            headers={
                "X-Cache": "hit" if clip.cached else "miss",
                "X-Characters": str(clip.characters),
                # v8 P0-2: say the format out loud. The client used to assume
                # 24 kHz; a client that assumed 48 kHz played Kotoro at double
                # speed and called the voice bad, and nothing on the wire could
                # tell it otherwise.
                "X-Audio-Rate": str(SAMPLE_RATE),
                "X-Audio-Format": "pcm_s16le",
                "X-Backend": clip.backend,
            },
        )

    # ------------------------------------------------------------------ voice
    @app.get("/v1/audio/engines")
    async def audio_engines(principal: Principal = Depends(require("read"))) -> dict[str, Any]:
        """What can hear and speak right now. One call, honest answers.

        The Settings/diagnostics surface and the P0 evidence scripts read this
        instead of guessing from config: a backend named in a unit file is not
        the same as one that loaded its model.
        """
        whisper_ok, whisper_reason = state.stt.local_ready()
        speech_ok, speech_reason = state.speech.local_ready()
        return {
            "stt": {
                "preferred": state.stt.backend,
                "local": {**state.stt.local.health(), "reason": whisper_reason},
                "cloud": {"model": settings.stt_model, "key_present": settings.has_key},
            },
            "tts": {
                "preferred": settings.tts_backend,
                "local": {"url": settings.local_tts_url, "ready": speech_ok, "reason": speech_reason},
                "cloud": {"model": settings.tts_model, "voice": settings.tts_voice, "key_present": settings.has_key},
            },
            "wake": {"word": normalise_wake(None)["word"], "custom": True},
        }

    @app.post("/v1/audio/wake")
    async def wake_check(
        request: Request, principal: Principal = Depends(require("voice"))
    ) -> dict[str, Any]:
        """A short clip in, one question out: was that my name?

        Only for a client with no local detector. It exists because the honest
        fallback has to be *something*: 7.2.0 sent nothing and the UI said
        "speech recognition unavailable". This path is local Whisper plus the
        same addressee rules a full turn uses, so the wake decision cannot
        drift from the addressing decision. It never calls a paid provider: a
        wake word that costs credits would be a battery and a bill.
        """
        if not state.utterance_limiter.allow(principal.device_id):
            raise HTTPException(status_code=429, detail="too many utterances; wait a minute")
        audio = await request.body()
        if not audio:
            raise HTTPException(status_code=422, detail="empty audio body")
        if len(audio) > settings.limits.utterance_max_bytes:
            raise HTTPException(status_code=413, detail="utterance too large (2 MiB max)")
        ready, reason = state.stt.local_ready()
        if not ready:
            raise HTTPException(
                status_code=503,
                detail={"code": "not_configured", "message": f"local transcription unavailable ({reason})"},
            )
        try:
            transcript = await state.stt.transcribe(audio)
        except ToolError as error:
            raise HTTPException(status_code=503, detail=error.as_payload()) from error
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        word = (request.query_params.get("wake_word") or request.headers.get("x-wake-word") or "").strip()
        wake = {"word": word} if word else None
        hit, found = detect_wake(transcript.text, wake)
        verdict = classify_addressee(transcript.text, wake)
        return {
            "addressed": verdict.label == "to_jarvis",
            "wake": hit,
            "wake_word": normalise_wake(wake)["word"],
            "transcript": transcript.text,
            "features": sorted(name for name, value in found.items() if value),
            "verdict": verdict.as_payload(),
            "backend": transcript.backend,
        }

    # -------------------------------------------------------------- websocket
    @app.websocket("/v1/ws")
    async def websocket(ws: WebSocket, ticket: Optional[str] = Query(default=None)) -> None:
        await ws.accept()
        principal = None
        header = ws.headers.get("authorization")
        if header and header.lower().startswith("bearer "):
            principal = state.auth.check_access(header.split(" ", 1)[1].strip())
        elif ticket:
            principal = state.auth.redeem_ws_ticket(ticket)
        if principal is None:
            await ws.send_json(
                {
                    "v": 1,
                    "seq": None,
                    "id": "auth",
                    "ts": int(time.time() * 1000),
                    "session_id": "",
                    "type": "turn.error",
                    "payload": {"code": "permission_denied", "message": "bad or missing token"},
                }
            )
            await ws.close(code=4401)
            return

        async def send_json(payload: dict[str, Any]) -> None:
            await ws.send_json(payload)

        async def send_bytes(payload: bytes) -> None:
            await ws.send_bytes(payload)

        # The first frame is the client's hello; without it the socket is a zombie.
        try:
            hello_raw = await asyncio.wait_for(ws.receive_text(), timeout=10.0)
            hello = json.loads(hello_raw)
        except (asyncio.TimeoutError, json.JSONDecodeError, WebSocketDisconnect):
            await ws.close(code=4400)
            return

        platform = str(hello.get("client_type") or hello.get("platform") or "unknown")[:20]
        capabilities = set(hello.get("capabilities") or [])

        # A session belongs to one device. Without this check a client could
        # name somebody else's session_id, join that sequencer and receive
        # their replay ring — every state event, including transcript text.
        requested_session = str(hello.get("session_id") or "").strip()
        stored_session = state.db.get_meta(f"session:{principal.device_id}")
        owner = state.db.get_meta(f"session_owner:{requested_session}") if requested_session else None
        foreign = bool(requested_session) and (
            (owner is not None and owner != principal.device_id)
            or (stored_session is not None and requested_session != stored_session)
        )
        if foreign:
            await ws.send_json(
                {
                    "v": 1,
                    "seq": None,
                    "id": "ownership",
                    "ts": int(time.time() * 1000),
                    "session_id": requested_session,
                    "type": "turn.error",
                    "payload": {
                        "code": "permission_denied",
                        "message": "that session belongs to another device; take /v1/state",
                    },
                }
            )
            await ws.close(code=4403)
            return
        session_id = stored_session or requested_session or f"sess_{uuid4().hex[:8]}"
        state.db.set_meta(f"session:{principal.device_id}", session_id)
        state.db.set_meta(f"session_owner:{session_id}", principal.device_id)
        conn = Connection(
            device_id=principal.device_id,
            platform=platform,
            client_version=str(hello.get("client_version") or "")[:20],
            capabilities=capabilities,
            session_id=session_id,
            send_json=send_json,
            send_bytes=send_bytes,
            seq=state.hub.sequencer(session_id),
            wake_word=str(hello.get("wake_word") or hello.get("wakeWord") or "").strip()[:24] or None,
        )
        await state.hub.attach(conn)
        state.db.touch_device(principal.device_id)

        plan = state.hub.resume_plan(conn, hello.get("session_id"), hello.get("last_seq"))
        await conn.emit(
            "sys.hello",
            {
                "device_id": principal.device_id,
                "session_id": session_id,
                "resumed": {"replayed": plan["replayed"], "reset": plan["reset"]},
                "capabilities": sorted(capabilities),
                # v8 (WIDER-CHANGES.md, Risks 1): what this server can do, so the
                # client can pick its route instead of guessing. `transcribe_only`
                # means /v1/utterance?transcribe_only=1 will not run a second turn;
                # `interrupt` means a cmd called `interrupt` stops the speech.
                "features": {"transcribe_only": True, "interrupt": True},
                "schema_v": SCHEMA_VERSION,
                "build": BUILD_VERSION,
            },
        )
        if plan["events"]:
            await state.hub.deliver(conn, plan["events"])
            await conn.emit("sys.replayEnd", {"replayed": plan["replayed"]})
        if plan.get("reset"):
            await conn.emit("sys.resetRequired", {"reason": plan.get("reason", "gap")})

        ping_task = asyncio.create_task(_pinger(conn))
        turn_tasks: set[asyncio.Task] = set()
        try:
            while True:
                raw = await ws.receive_text()
                try:
                    message = json.loads(raw)
                except json.JSONDecodeError:
                    await conn.emit("turn.error", {"code": "invalid_arguments", "message": "frame was not JSON"})
                    continue
                await _handle_frame(message, conn, turn_tasks)
        except WebSocketDisconnect:
            pass
        except Exception as exc:  # noqa: BLE001
            logger.debug("socket loop ended: %s", exc)
        finally:
            ping_task.cancel()
            for task in turn_tasks:
                task.cancel()
            await state.hub.detach(conn)
            with suppress(Exception):
                await ws.close()

    async def _pinger(conn: Connection) -> None:
        while not conn.closed:
            await asyncio.sleep(20.0)
            if conn.closed:
                return
            await conn.emit("sys.ping", {"ts": int(time.time() * 1000)})

    async def _handle_frame(message: dict[str, Any], conn: Connection, turn_tasks: set[asyncio.Task]) -> None:
        frame_type = message.get("type")

        if frame_type == "sys.pong":
            conn.last_pong = time.time()
            return

        if frame_type == "sys.resume":
            plan = state.hub.resume_plan(conn, message.get("session_id"), message.get("last_seq"))
            if plan["events"]:
                await state.hub.deliver(conn, plan["events"])
            if plan.get("reset"):
                await conn.emit("sys.resetRequired", {"reason": plan.get("reason", "gap")})
            else:
                await conn.emit("sys.replayEnd", {"replayed": plan["replayed"]})
            return

        if frame_type == "tool.result":
            state.hub.resolve_tool_result(conn, message.get("payload") or {})
            return

        if frame_type != "cmd":
            await conn.emit("turn.error", {"code": "not_supported", "message": f"unknown frame type {frame_type}"})
            return

        cmd_id = str(message.get("id") or "")
        if cmd_id:
            cached = state.db.seen_command(cmd_id)
            if cached is not None:
                await conn.send_json(
                    {
                        "v": 1,
                        "seq": None,
                        "id": cmd_id,
                        "ts": int(time.time() * 1000),
                        "session_id": conn.session_id,
                        "type": "sys.cmdAck",
                        "payload": cached,
                    }
                )
                return

        name = str(message.get("name") or "")
        args = message.get("args") or {}
        if not state.command_limiter.allow(conn.device_id):
            ack = {"id": cmd_id, "status": "rejected", "reason": "rate_limited"}
            state.db.remember_command(cmd_id, ack)
            await conn.emit("sys.cmdAck", ack)
            return

        async def run_turn_local(text: str, *, wake: Optional[dict[str, Any]] = None) -> Any:
            task = asyncio.create_task(
                _execute_turn(
                    conn.device_id, conn.session_id, text, conn.capabilities, conn=conn, speak=True,
                    wake=wake,
                )
            )
            turn_tasks.add(task)
            task.add_done_callback(turn_tasks.discard)
            return task

        async def run_tool_local(tool: str, tool_args: dict[str, Any]) -> dict[str, Any]:
            ctx = ToolContext(
                db=state.db,
                upstream=state.upstream,
                device_id=conn.device_id,
                session_id=conn.session_id,
                turn_id=f"cmd_{int(time.time()*1000)}",
                capabilities=conn.capabilities,
                client_call=state.hub.client_caller(conn.device_id),
                timers=state.timers,
                registry=state.registry,
                settings=state.settings,
            )
            result = await state.registry.call(tool, tool_args, ctx)
            return result.as_payload()

        # "idle", "toggleMute" and "exitVision" while a reply is speaking mean
        # the human interrupted, and v8's client says so outright with "interrupt"
        # (it is gated on sys.hello features.interrupt). Stop synthesising.
        if name in {"idle", "toggleMute", "exitVision", "interrupt"}:
            state.orchestrator.cancel_speech(conn.device_id)

        try:
            info = await state.commands.run(
                name,
                args,
                platform=conn.platform,
                emit=conn.emit,
                run_turn=run_turn_local,
                run_tool=run_tool_local,
                store=state.db,
                device_id=conn.device_id,
            )
        except CommandError as error:
            ack = {"id": cmd_id, "status": "rejected", "reason": error.reason, "detail": error.message}
            if cmd_id:
                state.db.remember_command(cmd_id, ack)
            await conn.emit("sys.cmdAck", ack)
            return

        ack = {"id": cmd_id, "status": "ok", **info}
        if cmd_id:
            state.db.remember_command(cmd_id, ack)
        await conn.emit("sys.cmdAck", ack)
        if info.get("scope") == "close":
            conn.closed = True
            with suppress(Exception):
                await ws_close(conn)

    async def ws_close(conn: Connection) -> None:  # pragma: no cover - exercised via quit
        await conn.send_json(
            {
                "v": 1,
                "seq": None,
                "id": "quit",
                "ts": int(time.time() * 1000),
                "session_id": conn.session_id,
                "type": "sys.close",
                "payload": {},
            }
        )

    # ------------------------------------------------------------------- misc
    @app.get("/")
    async def root() -> dict[str, str]:
        return {"service": "jarvis-v6", "build": BUILD_VERSION, "docs": "/docs", "health": "/v1/health"}

    @app.exception_handler(ToolError)
    async def tool_error_handler(_: Request, exc: ToolError) -> JSONResponse:
        return JSONResponse(status_code=400, content={"ok": False, "error": exc.as_payload()})

    return app


def _is_true(value: Optional[str]) -> bool:
    """A query flag that means yes: 1, true, yes, on, case and spaces ignored.

    Written out rather than `bool(value)`: `?transcribe_only=0` would then be
    true, which is the sort of thing a client author finds the hard way.
    """
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _guess_type(suffix: str) -> str:
    return {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".json": "application/json",
        ".pcm": "audio/pcm",
        ".mp3": "audio/mpeg",
    }.get(suffix.lower(), "application/octet-stream")


def system_prompt_for_client(capabilities: set[str]) -> str:
    extra = "" if capabilities else "\nNo client capabilities were declared this session.\n"
    return build_system_prompt() + extra
