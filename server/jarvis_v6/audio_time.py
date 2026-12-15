"""Pitch-preserving speed change for spoken replies (v8 P0-2 FINAL).

Rishan asked for a slower, more natural `bm_george`. Kokoro's OpenRouter
endpoints take no `speed` parameter (`supported_parameters: []`), so a speed
setting has to be applied to the audio we already have — and a plain resample
would drop the pitch and make him sound like someone else. That is the "bad
voice" complaint all over again.

WSOLA (waveform-similarity overlap-add) is the small, boring answer: copy
overlapping frames at a different rate and search ±12 ms for the offset whose
waveform best matches the previous frame's tail, so the joins land on a period
and do not click. Speech tolerates this well; it is not a phase vocoder and it
is not for music.

Everything is unit-tested against a tone and against real synthesis
(`test_audio_time.py`): duration scales as asked, the spectral centroid stays
put (i.e. the pitch did not move), and no sample clips.
"""

from __future__ import annotations

import array
import math

FRAME_MS = 32.0
OVERLAP_MS = 10.0
SEARCH_MS = 12.0


def _hann(length: int) -> list[float]:
    return [0.5 - 0.5 * math.cos(2 * math.pi * index / max(1, length - 1)) for index in range(length)]


def stretch_pcm16(pcm: bytes, rate: int, speed: float) -> bytes:
    """Return PCM16 mono at `rate`, played at `speed` (0.9 = slower, 1.0 = same).

    Length changes by 1/speed: 0.96 makes a 4 s sentence 4.17 s. Content and
    pitch stay put.
    """
    if not pcm or abs(speed - 1.0) < 1e-3:
        return pcm
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    if len(samples) < rate // 10:  # under 100 ms: not worth the joins
        return pcm
    speed = max(0.5, min(2.0, float(speed)))

    frame = max(64, int(rate * FRAME_MS / 1000))
    overlap = max(16, int(rate * OVERLAP_MS / 1000))
    hop_out = frame - overlap
    hop_in = hop_out * speed
    search = max(1, int(rate * SEARCH_MS / 1000))
    window = _hann(frame)

    out = [0.0] * (frame + int(len(samples) * (1.0 / speed)) + frame)
    # A running sum of the window weights, so the overlap is normalised instead
    # of dipping: Hann at 10/32 overlap sums well below one, which would make the
    # slower voice quieter as well as slower.
    weights = [0.0] * len(out)
    write = 0
    position = 0.0
    tail_start = 0
    while True:
        start = int(round(position))
        if start + frame > len(samples):
            break
        best = start
        if write > 0:
            # Match the next frame's head to what we just wrote, so the join is
            # periodic instead of an audible step.
            best_score = None
            low = max(0, start - search)
            high = min(len(samples) - frame, start + search)
            probe = out[tail_start : tail_start + overlap]
            for candidate in range(low, high + 1, 4):
                score = 0.0
                for index in range(0, overlap, 8):
                    score += probe[index] * samples[candidate + index]
                if best_score is None or score > best_score:
                    best_score, best = score, candidate
        for index in range(frame):
            value = samples[best + index] * window[index]
            out[write + index] += value
            weights[write + index] += window[index]
        tail_start = write + hop_out
        write += hop_out
        position += hop_in
        if write + frame >= len(out):
            break

    length = min(len(out), int(len(samples) / speed))
    converted = array.array("h")
    for index in range(length):
        weight = weights[index]
        value = out[index] / weight if weight > 1e-3 else out[index]
        converted.append(int(round(max(-32768.0, min(32767.0, value)))))
    return converted.tobytes()


def duration_ms(pcm: bytes, rate: int) -> int:
    return int(len(pcm) / 2 / rate * 1000)
