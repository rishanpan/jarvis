"""Word-by-word timing for the typewriter (v8 P0-9).

The claim to defend is not "phoneme accurate" — it is "each word appears while
it is being said, and the list never goes backwards". These tests check the
properties the client depends on, plus that the energy snap actually improves
on the plain proportional guess.
"""

from __future__ import annotations

import array
import math

from jarvis_v6.word_timing import align, boundary_energy, proportional, split_words


def bursts(spans: list[tuple[float, float]], rate: int = 24_000, total: float = 1.3) -> bytes:
    """A clip with a 300 Hz tone inside each span and silence elsewhere."""
    out = array.array("h")
    for index in range(int(rate * total)):
        seconds = index / rate
        inside = any(start <= seconds < end for start, end in spans)
        out.append(int(9000 * math.sin(2 * math.pi * 300 * seconds)) if inside else 0)
    return out.tobytes()


def test_split_words_keeps_punctuation_on_the_word() -> None:
    assert split_words("Good evening, Rishan. The briefing is ready.") == [
        "Good",
        "evening,",
        "Rishan.",
        "The",
        "briefing",
        "is",
        "ready.",
    ]


def test_align_covers_the_clip_and_never_overlaps() -> None:
    text = "One two three four"
    pcm = bursts([(0.0, 0.3), (0.5, 0.8), (1.0, 1.3)])
    words = align(text, pcm, 24_000)
    assert [word.text for word in words] == ["One", "two", "three", "four"]
    assert words[0].start_ms == 0
    assert words[-1].end_ms == 1300
    for earlier, later in zip(words, words[1:]):
        assert earlier.end_ms == later.start_ms, "the typewriter must not skip or repeat a moment"
        assert later.start_ms > earlier.start_ms


def test_the_snap_lands_in_a_dip_more_often_than_the_guess() -> None:
    """Two equal words, a 60 ms gap where the estimate says "still speaking".

    The proportional guess puts the boundary at 650 ms, inside the first burst;
    the 10 ms-frame dip at 700-760 ms is the real boundary and the snap must
    find it.
    """
    text = "Two four"
    pcm = bursts([(0.0, 0.70), (0.76, 1.3)])
    snapped = boundary_energy(align(text, pcm, 24_000), pcm, 24_000)
    guessed = boundary_energy(proportional(text, 1300), pcm, 24_000)
    assert snapped is not None and guessed is not None
    assert snapped < guessed, (snapped, guessed)


def test_an_offset_moves_the_whole_sentence() -> None:
    pcm = bursts([(0.0, 0.3), (0.5, 0.8)], total=0.9)
    words = align("One two", pcm, 24_000, offset_ms=5000)
    assert words[0].start_ms == 5000
    assert words[-1].end_ms == 5900


def test_a_floor_stops_absurdly_short_words() -> None:
    # Nine words in 200 ms would give ~22 ms each without the floor.
    pcm = b"\x00\x00" * (24_000 // 5)
    words = align("one two three four five six seven eight nine", pcm, 24_000)
    assert all((word.end_ms - word.start_ms) >= 40 for word in words[:-1])


def test_no_text_or_no_audio_is_an_empty_list_not_an_error() -> None:
    assert align("", b"", 24_000) == []
    assert len(align("hello", b"", 24_000)) == 1
