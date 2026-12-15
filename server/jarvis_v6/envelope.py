"""The wire envelope and the per-session sequence counter (Section B §4.1).

Two rules that matter more than they look:

* only state-bearing events get a `seq`; the high-frequency streams
  (`state.setLevel`, `state.appendAssistant`) carry `seq: null` so they never
  enter the replay ring;
* `seq` is assigned at commit under a lock, so a replay can never interleave two
  writers into a client-visible inversion.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

# Events that are state truth and therefore replayable.
SEQUENCED_EVENTS = frozenset(
    {
        "state.setMode",
        "state.setState",
        "state.setStatus",
        "state.setAccent",
        "state.setTheme",
        "state.setPanel",
        "state.showFeed",
        "state.setMediaTab",
        "state.edgeFlash",
        "state.toast",
        "state.showJson",
        "state.addMessage",
        "state.beginAssistant",
        "state.endAssistant",
        "state.clearTranscript",
        "state.setCameraLive",
        "state.enterVision",
        "state.exitVision",
        "state.setBoxes",
        "state.clearBoxes",
        "turn.done",
        "turn.error",
        "asr.final",
        "addressee",
        "tool.call",
        "tool.result",
        "sys.resetRequired",
        "timer.phaseEnded",
    }
)

# Deliberately unsequenced: lossy by design.
STREAM_EVENTS = frozenset(
    {
        "state.setLevel",
        "state.appendAssistant",
        "sys.ping",
        "reply.delta",
        # The metadata for the next audio frame. Replaying it without that frame
        # would describe audio the client no longer has, so it stays out of the
        # ring like the other lossy streams.
        "speech.segment",
    }
)


def uuid7() -> str:
    """A sortable UUIDv7-shaped id. Ordering is the point, not the spec letter."""
    millis = int(time.time() * 1000)
    rand = uuid.uuid4().int & ((1 << 74) - 1)
    value = (millis << 80) | (0x7 << 76) | rand
    return str(uuid.UUID(int=value))


def is_sequenced(event_type: str) -> bool:
    if event_type in STREAM_EVENTS:
        return False
    return event_type in SEQUENCED_EVENTS


@dataclass
class Event:
    type: str
    payload: dict[str, Any]
    seq: Optional[int]
    id: str
    ts: int
    session_id: str
    v: int = 1

    def as_dict(self) -> dict[str, Any]:
        return {
            "v": self.v,
            "seq": self.seq,
            "id": self.id,
            "ts": self.ts,
            "session_id": self.session_id,
            "type": self.type,
            "payload": self.payload,
        }


@dataclass
class SessionRing:
    """Bounded replay ring: N events or T seconds, whichever is smaller."""

    session_id: str
    max_events: int = 2000
    max_seconds: float = 300.0
    _seq: int = 0
    _events: deque = field(default_factory=deque)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def next_seq(self) -> int:
        with self._lock:
            self._seq += 1
            return self._seq

    @property
    def last_seq(self) -> int:
        with self._lock:
            return self._seq

    def append(self, event: Event) -> None:
        if event.seq is None:
            return
        cutoff = time.time() - self.max_seconds
        with self._lock:
            self._events.append(event)
            while self._events and (len(self._events) > self.max_events or self._events[0].ts / 1000 < cutoff):
                self._events.popleft()

    def since(self, last_seq: int) -> Optional[list[Event]]:
        """Events after `last_seq`, or None when the ring cannot cover the gap."""
        with self._lock:
            if not self._events:
                return [] if last_seq >= self._seq else None
            oldest = self._events[0].seq or 0
            if last_seq < oldest - 1:
                return None  # a gap the ring cannot fill: client must resync
            return [e for e in self._events if (e.seq or 0) > last_seq]


class Sequencer:
    """One ring per session, plus the emit callback the socket hub installs."""

    def __init__(self, session_id: str, max_events: int = 2000, max_seconds: float = 300.0) -> None:
        self.session_id = session_id
        self.ring = SessionRing(session_id, max_events, max_seconds)

    def make(self, event_type: str, payload: dict[str, Any]) -> Event:
        seq = self.ring.next_seq() if is_sequenced(event_type) else None
        event = Event(
            type=event_type,
            payload=payload,
            seq=seq,
            id=uuid7(),
            ts=int(time.time() * 1000),
            session_id=self.session_id,
        )
        self.ring.append(event)
        return event


def binary_frame(kind: int, ts: int, payload: bytes) -> bytes:
    """1-byte kind, 4-byte BE length, 8-byte BE ts, then bytes (Section B §4.4)."""
    import struct

    return struct.pack(">BIQ", kind, len(payload), ts) + payload


def parse_binary_frame(raw: bytes) -> tuple[int, int, bytes]:
    import struct

    if len(raw) < 13:
        raise ValueError("binary frame shorter than its header")
    kind, length, ts = struct.unpack(">BIQ", raw[:13])
    body = raw[13:]
    if len(body) != length:
        raise ValueError("binary frame length mismatch")
    return kind, ts, body


def drop_stale(events: Iterable[Event], since_ms: Optional[int]) -> list[Event]:
    if since_ms is None:
        return list(events)
    return [e for e in events if e.ts >= since_ms]
