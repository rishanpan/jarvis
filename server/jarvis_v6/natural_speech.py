"""Turn a written reply into something that sounds spoken (v8 P0-2 FINAL).

Two things make synthesised speech sound like a machine reading a page, and
neither is the voice model:

1. **Long clauses delivered in one breath.** A 30-word sentence with three
   commas is read as one unbroken run. Splitting at clause boundaries and
   leaving a short pause lets the listener parse it the way they would speech.
2. **Symbols and abbreviations.** "R&D", "4.7kΩ", "e.g.", "#3" and a stray
   em-dash are fine to read, awful to hear.

So this module does the text half of naturalness, and only the text half:

  units(text)  -> [(phrase, pause_after_ms), ...]  speech-sized, not sentences
  pace(text)   -> [(phrase, pause_after_ms, speed), ...] the same, with the
                  small unevenness that makes a person sound like one
  normalise()  -> symbols and abbreviations as words

The audio half is a pitch-preserving speed change in `audio_time.py`, and the
style half is in the system prompt (contractions, short sentences, address him
as Sir occasionally). Keeping them apart means a change to one cannot silently
change the others.
"""

from __future__ import annotations

import hashlib
import re
from typing import Iterable, List, Sequence, Tuple

# Pauses are short on purpose. Rishan's second pass asked for them shorter still
# ("slightly faster than 1.0", "100 ms at a stop, 50 ms at a comma"): a real
# pause of 100 ms reads as a breath, 300 ms reads as a gap in a phone call.
SENTENCE_PAUSE_MS = 100
CLAUSE_PAUSE_MS = 50
# How much the delivered speed may wander around the setting. A metronome reads
# as a machine however good the voice is; +/- 3 % is audible as life and not as
# an accent.
PACE_VARIATION = 0.03
MIN_UNIT_CHARS = 24  # do not split a sentence into two-word fragments
MAX_UNIT_CHARS = 150

_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
_CLAUSE = re.compile(r"(?<=[,;:])\s+")

_EXPANSIONS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\be\.g\.\s*", re.I), "for example, "),
    (re.compile(r"\bi\.e\.\s*", re.I), "that is, "),
    (re.compile(r"\betc\.", re.I), "and so on"),
    (re.compile(r"\bvs\.?\b", re.I), "versus"),
    (re.compile(r"\bw/\b", re.I), "with"),
    (re.compile(r"\bw/o\b", re.I), "without"),
    (re.compile(r"\bapprox\.?\s*", re.I), "about "),
    (re.compile(r"\s*&\s*"), " and "),
    (re.compile(r"\s*→\s*"), " to "),
    (re.compile(r"\s*=\s*"), " equals "),
    (re.compile(r"\s*%\s*"), " percent "),
    (re.compile(r"\s*#(?=\d)"), " number "),
    (re.compile(r"(?<=\w)#"), " number "),
    (re.compile(r"\s*[—–]\s*"), ", "),
    (re.compile(r"\s*\+\s*"), " plus "),
    (re.compile(r"\s{2,}"), " "),
]


def normalise(text: str) -> str:
    """Symbols and abbreviations as words. Deliberately conservative.

    It does not try to spell out mathematics: the model is told to write numbers
    the way they are said, and a normaliser that "helpfully" rewrites "3.3 V" into
    "three point three volts" is a second source of truth that will disagree.
    """
    cleaned = (text or "").strip()
    for pattern, replacement in _EXPANSIONS:
        cleaned = pattern.sub(replacement, cleaned)
    cleaned = cleaned.replace('"', "").replace("\u201c", "").replace("\u201d", "")
    return re.sub(r"\s+", " ", cleaned).strip()


def _split_keep(text: str, pattern: re.Pattern[str]) -> List[str]:
    parts: List[str] = []
    start = 0
    for match in pattern.finditer(text):
        parts.append(text[start : match.start()].strip())
        start = match.end()
    parts.append(text[start:].strip())
    return [part for part in parts if part]


def units(text: str) -> List[Tuple[str, int]]:
    """Speech-sized phrases with the pause that should follow each.

    A sentence is the unit unless it is long, in which case its clauses are. The
    pause is returned rather than inserted so the caller can put it in the audio
    (a real silence) instead of hoping the voice pauses.
    """
    speech: List[Tuple[str, int]] = []
    for sentence in _split_keep(normalise(text), _SENTENCE_END):
        stripped = sentence.strip()
        if not stripped:
            continue
        if len(stripped) <= MAX_UNIT_CHARS:
            speech.append((stripped, SENTENCE_PAUSE_MS))
            continue
        # Long enough that one breath will not do: split at every clause mark and
        # merge only fragments too short to be worth a breath of their own.
        buffer = ""
        for clause in _split_keep(stripped, _CLAUSE):
            candidate = f"{buffer} {clause}".strip() if buffer else clause
            if len(candidate) < MIN_UNIT_CHARS:
                buffer = candidate
                continue
            # `candidate`, not `buffer`: with a buffered short fragment the old
            # line appended only the fragment and dropped the clause that made
            # it long enough ("read files," + "write new ones," lost the second
            # half). That is a silent drop of spoken words.
            speech.append((candidate, CLAUSE_PAUSE_MS))
            buffer = ""
        if buffer:
            if speech and speech[-1][1] == CLAUSE_PAUSE_MS:
                speech[-1] = (f"{speech[-1][0]} {buffer}".strip(), CLAUSE_PAUSE_MS)
            else:
                speech.append((buffer, CLAUSE_PAUSE_MS))
        if speech:
            last_text, _ = speech[-1]
            speech[-1] = (last_text, SENTENCE_PAUSE_MS)
    return speech


def _jitter(seed: str) -> float:
    """A stable number in [-1, 1] for a piece of text.

    Deterministic on purpose: the same reply must sound the same on every play,
    and a test that samples the distribution must not flake. `random` would give
    both an unpredictable delivery and a flaky suite.
    """
    digest = hashlib.sha1(seed.encode("utf-8")).digest()
    return (int.from_bytes(digest[:4], "big") % 2001) / 1000.0 - 1.0


def pace(
    text: str | Sequence[Tuple[str, int]],
    base_speed: float = 1.05,
    variation: float = PACE_VARIATION,
) -> List[Tuple[str, int, float]]:
    """Phrases with a pause and a speed each, uneven the way speech is.

    The speed setting is the centre, not a constant: each phrase lands slightly
    faster or slower, and the first phrase of a reply is nudged slower so the
    opening is warm rather than clipped. Pauses wander by 15 % for the same
    reason. Both are seeded from the phrase text, so they are stable per reply.

    `variation=0` disables the wander entirely, which is what a latency or
    fidelity test wants.
    """
    phrases = units(text) if isinstance(text, str) else list(text)
    base_speed = max(0.5, min(2.0, float(base_speed)))
    variation = max(0.0, min(0.15, float(variation)))
    paced: List[Tuple[str, int, float]] = []
    for index, (phrase, pause_ms) in enumerate(phrases):
        jitter = _jitter(phrase)
        if index == 0:
            # The opening phrase is where the voice has to sound like it is
            # talking to him and not announcing the news, so it lands slightly
            # under the setting whatever the jitter says.
            speed = base_speed * (1.0 - variation / 2.0 + 0.4 * variation * jitter)
        else:
            speed = base_speed * (1.0 + variation * jitter)
        gap = int(round(pause_ms * (1.0 + 0.15 * _jitter(phrase + "#pause")) / 5.0)) * 5
        paced.append((phrase, max(20, gap), round(max(0.5, min(2.0, speed)), 3)))
    return paced


def total_ms(paced: Iterable[Tuple[str, int, float]]) -> int:
    """Rough spoken length of paced phrases at 150 words per minute, incl. pauses."""
    ms = 0
    for phrase, pause_ms, speed in paced:
        words = max(1, len(phrase.split()))
        ms += int((words / 150.0) * 60_000 / max(0.5, speed)) + pause_ms
    return ms


def as_text(text: str) -> str:
    """The same content with single spaces, for logs and for the `spoken` field."""
    return " ".join(unit for unit, _pause in units(text)).strip()
