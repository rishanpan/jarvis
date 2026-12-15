"""Pitch-preserving speed for the spoken reply (v8 P0-2 FINAL).

The point of WSOLA rather than a resample: the same voice, slower. These tests
pin duration, pitch and level, which is everything a listener would notice if it
went wrong.
"""

from __future__ import annotations

import array
import math

from jarvis_v6.audio_time import duration_ms, stretch_pcm16

RATE = 24_000


def tone(seconds: float, hz: float = 220.0, amplitude: float = 0.4) -> bytes:
    samples = array.array(
        "h", (int(amplitude * 32767 * math.sin(2 * math.pi * hz * i / RATE)) for i in range(int(RATE * seconds)))
    )
    return samples.tobytes()


def rms(pcm: bytes) -> float:
    data = array.array("h")
    data.frombytes(pcm)
    return math.sqrt(sum(float(value) ** 2 for value in data) / max(1, len(data)))


def dominant_hz(pcm: bytes) -> float:
    """Zero-crossing rate is enough to catch a pitch shift on a pure tone."""
    data = array.array("h")
    data.frombytes(pcm)
    crossings = sum(1 for a, b in zip(data, data[1:]) if (a < 0) != (b < 0))
    return crossings / 2 / (len(data) / RATE)


def test_speed_one_is_a_no_op() -> None:
    pcm = tone(0.5)
    assert stretch_pcm16(pcm, RATE, 1.0) is pcm


def test_slower_is_longer_by_the_right_amount() -> None:
    pcm = tone(1.0)
    for speed in (0.92, 0.96, 0.98):
        stretched = stretch_pcm16(pcm, RATE, speed)
        expected = 1000 / speed
        assert abs(duration_ms(stretched, RATE) - expected) < 40, (speed, duration_ms(stretched, RATE))


def test_pitch_does_not_move() -> None:
    pcm = tone(1.0, hz=220.0)
    stretched = stretch_pcm16(pcm, RATE, 0.92)
    assert abs(dominant_hz(stretched) - 220.0) < 6.0, dominant_hz(stretched)


def test_level_is_preserved_not_halved() -> None:
    """A windowed overlap-add without weight normalisation makes it quieter."""
    pcm = tone(0.6)
    stretched = stretch_pcm16(pcm, RATE, 0.94)
    before, after = rms(pcm), rms(stretched)
    assert 0.85 < after / before < 1.15, (before, after)


def test_nothing_clips() -> None:
    loud = tone(0.5, amplitude=0.95)
    stretched = stretch_pcm16(loud, RATE, 0.9)
    data = array.array("h")
    data.frombytes(stretched)
    assert max(abs(value) for value in data) <= 32767


def test_a_tiny_clip_is_left_alone() -> None:
    tiny = tone(0.05)
    assert stretch_pcm16(tiny, RATE, 0.9) == tiny
