"""M5: backup, restore drill, replay ring bounds, breaker and rate limiter."""

from __future__ import annotations

import sqlite3
import time

import pytest

from jarvis_v6.db import Database
from jarvis_v6.envelope import Sequencer, binary_frame, is_sequenced, parse_binary_frame
from jarvis_v6.upstream import Breaker, RateLimiter


def test_backup_and_restore_matches_rows(tmp_path) -> None:
    source = Database(tmp_path / "live.sqlite3")
    for index in range(25):
        source.add_turn("sess_backup", "dev", "user", f"turn {index}")
    source.upsert_fact("exam.date", "2026-12-19", "turn", 0.9)
    source.add_usage("dev", "turn", input_tokens=100, output_tokens=20, usd=0.01)

    backup = source.backup_to(tmp_path / "backup.sqlite3")
    source.close()

    restored = Database(backup)
    assert restored.one("SELECT COUNT(*) AS n FROM turns")["n"] == 25
    assert restored.get_fact("exam.date")["value"] == "2026-12-19"
    assert restored.one("SELECT COUNT(*) AS n FROM usage")["n"] == 1
    assert restored.one("PRAGMA integrity_check")[0] == "ok"
    restored.close()


def test_backup_survives_a_write_mid_flight(tmp_path) -> None:
    source = Database(tmp_path / "busy.sqlite3")
    for index in range(10):
        source.add_turn("s", "d", "user", f"before {index}")
    source.backup_to(tmp_path / "snapshot.sqlite3")
    for index in range(10):
        source.add_turn("s", "d", "user", f"after {index}")
    restored = Database(tmp_path / "snapshot.sqlite3")
    assert restored.one("SELECT COUNT(*) AS n FROM turns")["n"] == 10
    source.close()
    restored.close()


def test_restore_into_a_fresh_volume_then_replay_memory(tmp_path) -> None:
    """The M5 drill, without systemd: destroy, restore, replay 20 turns, compare."""
    original = Database(tmp_path / "drill.sqlite3")
    for index in range(20):
        original.add_turn("sess_drill", "dev", "user", f"memory row {index}")
    original.upsert_fact("course", "Linear Circuits B", "turn", 0.9)
    snapshot = original.backup_to(tmp_path / "drill-backup.sqlite3")
    before = original.one("SELECT COUNT(*) AS n FROM turns")["n"]
    original.close()

    # "destroy the volume": the live file is gone
    (tmp_path / "drill.sqlite3").unlink()
    restored = Database(tmp_path / "drill.sqlite3")
    with sqlite3.connect(snapshot) as src, sqlite3.connect(tmp_path / "drill.sqlite3") as dst:
        src.backup(dst)
    restored.close()

    recovered = Database(tmp_path / "drill.sqlite3")
    assert recovered.one("SELECT COUNT(*) AS n FROM turns")["n"] == before
    assert recovered.get_fact("course")["value"] == "Linear Circuits B"
    recovered.close()


def test_replay_ring_is_bounded_by_count() -> None:
    seq = Sequencer("sess_ring", max_events=50, max_seconds=300)
    for index in range(120):
        seq.make("state.setPanel", {"n": index})
    assert len(seq.ring._events) == 50
    assert seq.ring.since(0) is None, "a gap older than the ring must ask for a resync"
    assert len(seq.ring.since(100) or []) == 20


def test_replay_ring_is_bounded_by_time() -> None:
    seq = Sequencer("sess_time", max_events=2000, max_seconds=0.01)
    seq.make("state.setPanel", {"n": 1})
    time.sleep(0.05)
    seq.make("state.setPanel", {"n": 2})
    assert len(seq.ring._events) == 1


def test_high_frequency_events_are_unsequenced() -> None:
    seq = Sequencer("sess_stream")
    level = seq.make("state.setLevel", {"level": 0.4})
    delta = seq.make("state.appendAssistant", {"delta": "hi"})
    panel = seq.make("state.setPanel", {"slot": "media"})
    assert level.seq is None and delta.seq is None
    assert panel.seq == 1, "only state truth consumes a sequence number"
    assert not is_sequenced("state.setLevel") and is_sequenced("turn.done")


def test_binary_frame_round_trip() -> None:
    raw = binary_frame(0x01, 1234, b"\x00\x01" * 10)
    kind, ts, body = parse_binary_frame(raw)
    assert kind == 0x01 and ts == 1234 and body == b"\x00\x01" * 10
    with pytest.raises(ValueError):
        parse_binary_frame(b"\x01")


def test_breaker_opens_and_cools_down() -> None:
    breaker = Breaker("test", threshold=3, cooldown_s=0.05)
    for _ in range(3):
        breaker.record_failure()
    assert breaker.is_open
    time.sleep(0.06)
    assert not breaker.is_open, "the breaker must close again after its cooldown"
    breaker.record_ok()
    assert breaker.failures == 0


def test_rate_limiter_bursts_then_stops() -> None:
    limiter = RateLimiter(rate=1.0, burst=5)
    allowed = [limiter.allow("dev") for _ in range(8)]
    assert allowed.count(True) == 5
    assert limiter.allow("other") is True, "limits are per key"


def test_backup_retention_ladder() -> None:
    """15-minute copies, hourly for a week, daily for a month, then gone."""
    from jarvis_v6.backups import BackupFile, parse_stamp, select_backups_to_delete

    now = 1_800_000_000.0
    day, hour = 86400.0, 3600.0

    recent = [BackupFile(f"new-{i}", age_s=i * 900) for i in range(20)]        # < 5 h
    hourly = [BackupFile(f"h-{i}", age_s=2 * day + 1800 + i * 60) for i in range(8)]   # one hour bucket
    daily = [BackupFile(f"d-{i}", age_s=10 * day + 1800 + i * 600) for i in range(6)]  # one day bucket
    ancient = [BackupFile("old", age_s=40 * day)]

    doomed = set(select_backups_to_delete(recent + hourly + daily + ancient, now))
    assert not doomed & {item.path for item in recent}, "recent copies are never pruned"
    assert "old" in doomed, "older than 30 days goes"
    assert len(doomed & {item.path for item in hourly}) == len(hourly) - 1
    assert len(doomed & {item.path for item in daily}) == len(daily) - 1


def test_backup_name_parsing() -> None:
    from jarvis_v6.backups import parse_stamp

    assert parse_stamp("jarvis-20261206T213000Z.sqlite3.zst") is not None
    assert parse_stamp("jarvis-20261206T213000.sqlite3") is not None
    assert parse_stamp("notes.txt") is None
    assert parse_stamp("jarvis-nonsense.sqlite3") is None
