"""Word timings for the typewriter (v8 P0-9: text appears as he says it).

The problem: the reply text is known before the audio, the audio is synthesised
a sentence at a time, and the typewriter has to reveal each word when it is
*heard*, not when it was generated. Nothing in Piper or Kokoro returns word
alignment, and running forced alignment would need another model on a box that
already cannot keep up.

So the timing is estimated, then corrected against the audio we actually made:

1. spread the sentence's duration over its words by syllable weight (vowel
   groups, plus a pause after , ; : . ? !) — cheap and close for speech;
2. for each boundary, search ±120 ms of the estimate for the quietest 10 ms
   frame and move the boundary there — word onsets after a stop consonant are
   short silences, so this snaps most boundaries onto something real;
3. keep the result monotonic with a 40 ms floor, so a bad snap can never make
   the typewriter stutter or run backwards.

It is an estimate and it is labelled as one: the accuracy that matters is
"the word appears while the word is being said", not a phoneme timestamp. The
measured check is in `scripts/typewriter_evidence.py`: boundary energy versus
the pure proportional guess, and a picture in `evidence/P0-9/`.
"""

from __future__ import annotations

import array
import math
import re
from dataclasses import dataclass
from typing import Optional

FRAME_MS = 10
SEARCH_MS = 120
MIN_WORD_MS = 40

_TOKEN = re.compile(r"\S+")
_VOWELS = re.compile(r"[aeiouy]+", re.IGNORECASE)


@dataclass(frozen=True)
class Word:
    text: str
    start_ms: int
    end_ms: int

    def as_dict(self) -> dict:
        return {"t": self.text, "s": self.start_ms, "e": self.end_ms}


def split_words(text: str) -> list[str]:
    """Display words. Whitespace-separated, punctuation kept on the word."""
    return [token for token in _TOKEN.findall(text or "") if token]


def _weight(word: str) -> float:
    """Syllables plus a little for punctuation pausing."""
    clean = re.sub(r"[^\w'’-]", "", word)
    syllables = max(1, len(_VOWELS.findall(clean)))
    weight = float(syllables)
    if len(clean) > 9:
        weight += 0.5
    if re.search(r"[,;:]$", word):
        weight += 0.4
    if re.search(r"[.?!]$", word):
        weight += 0.8
    return weight


def _energies(pcm: bytes, rate: int) -> list[float]:
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    if not samples or rate <= 0:
        return []
    frame = max(1, int(rate * FRAME_MS / 1000))
    out = []
    for start in range(0, len(samples) - frame + 1, frame):
        total = 0.0
        for value in samples[start : start + frame]:
            total += float(value) * float(value)
        out.append(math.sqrt(total / frame))
    return out


def _quietest_near(energies: list[float], target_frame: int, spread: int) -> int:
    low = max(1, target_frame - spread)
    high = min(len(energies) - 1, target_frame + spread)
    if low >= high:
        return max(0, min(target_frame, len(energies) - 1))
    best = low
    best_value = energies[low]
    for index in range(low, high + 1):
        if energies[index] < best_value:
            best = index
            best_value = energies[index]
    return best


def align(text: str, pcm: bytes, rate: int, offset_ms: int = 0) -> list[Word]:
    """Timings for `text` inside `pcm`, shifted by `offset_ms`.

    `offset_ms` is the position of this clip's first sample inside the whole
    reply, so a client that received three sentence chunks gets one monotonic
    list rather than three lists that each start at zero.
    """
    words = split_words(text)
    if not words:
        return []
    duration_ms = int(len(pcm) / 2 / rate * 1000) if rate else 0
    if duration_ms <= 0:
        return [Word(word, offset_ms, offset_ms) for word in words]

    weights = [_weight(word) for word in words]
    total = sum(weights)
    energies = _energies(pcm, rate)
    spread = max(1, SEARCH_MS // FRAME_MS)

    boundaries = [0]
    running = 0.0
    for weight in weights[:-1]:
        running += weight
        estimate_ms = duration_ms * running / total
        frame = int(estimate_ms / FRAME_MS)
        snapped = _quietest_near(energies, frame, spread) if energies else frame
        boundaries.append(int(snapped * FRAME_MS))
    boundaries.append(duration_ms)

    # Monotonic with a floor: an estimate may be wrong, it may not go backwards.
    for index in range(1, len(boundaries)):
        boundaries[index] = max(boundaries[index], boundaries[index - 1] + MIN_WORD_MS)
    if boundaries[-1] < duration_ms:
        boundaries[-1] = duration_ms
    if boundaries[-1] <= boundaries[-2]:
        boundaries[-1] = boundaries[-2] + MIN_WORD_MS

    return [
        Word(words[index], offset_ms + boundaries[index], offset_ms + boundaries[index + 1])
        for index in range(len(words))
    ]


def proportional(text: str, duration_ms: int) -> list[Word]:
    """The un-snapped estimate, kept for the test that proves snapping helps."""
    words = split_words(text)
    if not words or duration_ms <= 0:
        return [Word(word, 0, 0) for word in words]
    weights = [_weight(word) for word in words]
    total = sum(weights)
    out = []
    running = 0.0
    for word, weight in zip(words, weights):
        start = int(duration_ms * running / total)
        running += weight
        out.append(Word(word, start, int(duration_ms * running / total)))
    return out


def boundary_energy(words: list[Word], pcm: bytes, rate: int) -> Optional[float]:
    """Mean frame energy at the internal boundaries, in sample units.

    Lower is better: a real word boundary sits in a dip. Returns None when
    there is nothing to measure.
    """
    energies = _energies(pcm, rate)
    if not energies or len(words) < 2:
        return None
    values = []
    for word in words[1:]:
        frame = int(word.start_ms / FRAME_MS)
        if 0 <= frame < len(energies):
            values.append(energies[frame])
    return sum(values) / len(values) if values else None
