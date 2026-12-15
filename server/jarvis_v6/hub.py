"""Socket hub: one connection per client, one sequencer per session, replay, RPC.

Everything realtime is here and everything in here is bounded: the replay ring
is 2,000 events or five minutes, two sockets per device, and a down-channel tool
call has a deadline the client must beat or the answer is `client_unavailable`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Optional, Callable, Optional

from .envelope import Sequencer, Event, binary_frame, drop_stale
from .tools.base import Registry

logger = logging.getLogger("jarvis.hub")

AUDIO_KIND = 0x01
VIDEO_KIND = 0x02


@dataclass
class Connection:
    device_id: str
    platform: str
    client_version: str
    capabilities: set[str]
    session_id: str
    send_json: Callable[[dict[str, Any]], Any]
    send_bytes: Callable[[bytes], Any]
    seq: Sequencer
    connected_at: float = field(default_factory=time.time)
    pending: dict[str, asyncio.Future] = field(default_factory=dict)
    last_pong: float = field(default_factory=time.time)
    closed: bool = False
    # I7: what this client calls the assistant. None means the default ("Jarvis").
    wake_word: Optional[str] = None

    async def emit(self, event_type: str, payload: dict[str, Any]) -> None:
        if self.closed:
            return
        event = self.seq.make(event_type, payload)
        try:
            await self.send_json(event.as_dict())
        except Exception as exc:  # noqa: BLE001 - a dead socket must not break a turn
            logger.debug("emit failed on %s: %s", self.device_id, exc)

    async def emit_raw(self, event: Event) -> None:
        if self.closed:
            return
        try:
            await self.send_json(event.as_dict())
        except Exception as exc:  # noqa: BLE001
            logger.debug("replay send failed: %s", exc)

    async def audio(self, pcm: bytes) -> None:
        if self.closed:
            return
        try:
            await self.send_bytes(binary_frame(AUDIO_KIND, int(time.time() * 1000), pcm))
        except Exception as exc:  # noqa: BLE001
            logger.debug("audio send failed: %s", exc)

    async def video(self, jpeg: bytes) -> None:
        if self.closed:
            return
        try:
            await self.send_bytes(binary_frame(VIDEO_KIND, int(time.time() * 1000), jpeg))
        except Exception as exc:  # noqa: BLE001
            logger.debug("video send failed: %s", exc)


class Hub:
    def __init__(self, registry: Registry, settings: Any) -> None:
        self.registry = registry
        self.settings = settings
        self._by_device: dict[str, list[Connection]] = {}
        self._sequencers: dict[str, Sequencer] = {}
        self._lock = asyncio.Lock()

    # ---------------------------------------------------------------- registry
    def sequencer(self, session_id: str) -> Sequencer:
        if session_id not in self._sequencers:
            self._sequencers[session_id] = Sequencer(
                session_id,
                self.settings.limits.replay_events,
                self.settings.limits.replay_seconds,
            )
        return self._sequencers[session_id]

    async def attach(self, conn: Connection) -> bool:
        async with self._lock:
            existing = self._by_device.setdefault(conn.device_id, [])
            if len(existing) >= self.settings.limits.max_sockets_per_device:
                oldest = existing.pop(0)
                oldest.closed = True
                try:
                    await oldest.send_json(
                        {
                            "v": 1,
                            "seq": None,
                            "id": "evict",
                            "ts": int(time.time() * 1000),
                            "session_id": oldest.session_id,
                            "type": "sys.resetRequired",
                            "payload": {"reason": "too_many_sockets"},
                        }
                    )
                except Exception:  # noqa: BLE001
                    pass
            existing.append(conn)
        return True

    async def detach(self, conn: Connection) -> None:
        async with self._lock:
            conn.closed = True
            sockets = self._by_device.get(conn.device_id) or []
            if conn in sockets:
                sockets.remove(conn)
            if not sockets:
                self._by_device.pop(conn.device_id, None)
            for future in conn.pending.values():
                if not future.done():
                    future.set_result(
                        {"ok": False, "error": {"code": "client_unavailable", "message": "socket closed"}}
                    )
            conn.pending.clear()

    def connections(self, device_id: str) -> list[Connection]:
        return list(self._by_device.get(device_id) or [])

    def all_connections(self) -> list[Connection]:
        return [c for sockets in self._by_device.values() for c in sockets]

    async def broadcast(self, event_type: str, payload: dict[str, Any]) -> None:
        for conn in self.all_connections():
            await conn.emit(event_type, payload)

    async def close_device(self, device_id: str, reason: str = "revoked") -> int:
        sockets = self.connections(device_id)
        for conn in sockets:
            try:
                await conn.send_json(
                    {
                        "v": 1,
                        "seq": None,
                        "id": "revoke",
                        "ts": int(time.time() * 1000),
                        "session_id": conn.session_id,
                        "type": "sys.resetRequired",
                        "payload": {"reason": reason},
                    }
                )
            except Exception:  # noqa: BLE001
                pass
            conn.closed = True
        return len(sockets)

    # ------------------------------------------------------------------- replay
    def resume_plan(
        self, conn: Connection, session_id: Optional[str], last_seq: Optional[int]
    ) -> dict[str, Any]:
        """Decide what to replay *before* announcing it, so the client sees hello first."""
        if session_id and session_id != conn.session_id:
            return {"events": [], "replayed": 0, "reset": True, "reason": "session_changed"}
        if last_seq is None:
            return {"events": [], "replayed": 0, "reset": False}
        events = conn.seq.ring.since(int(last_seq))
        if events is None:
            return {"events": [], "replayed": 0, "reset": True, "reason": "gap"}
        fresh = drop_stale(events, None)
        return {"events": fresh, "replayed": len(fresh), "reset": False}

    @staticmethod
    async def deliver(conn: Connection, events: list[Event]) -> None:
        for event in events:
            await conn.emit_raw(event)

    # ------------------------------------------------------------- client tools
    def client_caller(self, device_id: str) -> Optional[Callable[..., Any]]:
        """A down-channel `tool.call` bound to one device, for the orchestrator."""
        sockets = self.connections(device_id)
        if not sockets:
            return None
        conn = sockets[0]

        async def call(name: str, args: dict[str, Any], deadline_ms: int = 3000) -> dict[str, Any]:
            call_id = f"t_{int(time.time() * 1000)}_{len(conn.pending)}"
            future: asyncio.Future = asyncio.get_running_loop().create_future()
            conn.pending[call_id] = future
            try:
                await conn.send_json(
                    {
                        "v": 1,
                        "seq": None,
                        "id": call_id,
                        "ts": int(time.time() * 1000),
                        "session_id": conn.session_id,
                        "type": "tool.call",
                        "payload": {
                            "id": call_id,
                            "name": name,
                            "args": args,
                            "deadline_ms": deadline_ms,
                        },
                    }
                )
                return await asyncio.wait_for(future, timeout=deadline_ms / 1000.0)
            except asyncio.TimeoutError:
                return {
                    "ok": False,
                    "error": {"code": "client_unavailable", "message": f"{name} didn't answer in time"},
                }
            except Exception as exc:  # noqa: BLE001
                logger.debug("client call failed: %s", exc)
                return {"ok": False, "error": {"code": "client_unavailable", "message": str(exc)[:100]}}
            finally:
                conn.pending.pop(call_id, None)

        return call

    def resolve_tool_result(self, conn: Connection, payload: dict[str, Any]) -> bool:
        call_id = payload.get("id") or payload.get("call_id")
        future = conn.pending.get(str(call_id)) if call_id else None
        if future is None or future.done():
            return False  # a duplicated result is ignored, per the contract
        future.set_result(payload)
        return True

    # ------------------------------------------------------------------ health
    def stats(self) -> dict[str, Any]:
        sessions = {
            session_id: {"last_seq": seq.ring.last_seq, "buffered": len(seq.ring._events)}
            for session_id, seq in self._sequencers.items()
        }
        return {
            "devices": len(self._by_device),
            "sockets": len(self.all_connections()),
            "sessions": sessions,
        }
