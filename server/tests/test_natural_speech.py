"""Spoken-shaped text (v8 P0-2 FINAL) and the Sir rule (P0-12).

Naturalness is not only the voice: a 30-word sentence read in one breath sounds
like a machine even with a good model, and symbols are read badly. These tests
pin the split, the pauses and the conservative expansions.
"""

from __future__ import annotations

from jarvis_v6.natural_speech import (
    CLAUSE_PAUSE_MS,
    MAX_UNIT_CHARS,
    PACE_VARIATION,
    SENTENCE_PAUSE_MS,
    normalise,
    pace,
    units,
)


def test_symbols_and_abbreviations_become_words() -> None:
    assert normalise("R&D and R&D again") == "R and D and R and D again"
    assert "for example" in normalise("use a Zener, e.g. the 1N4148")
    assert "percent" in normalise("about 5% of the time")
    assert "versus" in normalise("Schottky vs Zener")
    assert normalise("room 12 \u2014 the lab") == "room 12, the lab"


def test_it_does_not_rewrite_the_maths() -> None:
    """The model already writes "four point seven kilo-ohms"; a second opinion here
    would disagree with it."""
    assert normalise("about 4.7 kilo-ohms") == "about 4.7 kilo-ohms"


def test_short_sentences_are_one_unit_each() -> None:
    text = "Good evening, Sir. Done — it's on screen."
    speech = units(text)
    assert [unit for unit, _ in speech] == ["Good evening, Sir.", "Done, it's on screen."]
    assert all(pause == SENTENCE_PAUSE_MS for _, pause in speech)
    assert SENTENCE_PAUSE_MS == 100, "a 100 ms stop, not a phone-call gap"


def test_a_long_sentence_is_split_at_its_clauses() -> None:
    text = (
        "The briefing has three parts, the first on the South China Sea, the second on the "
        "cruise ship and its virus outbreak, and the third on the markets closing up."
    )
    speech = units(text)
    assert len(speech) >= 3, speech
    assert all(len(unit) <= MAX_UNIT_CHARS + 40 for unit, _ in speech)
    assert all(pause in {CLAUSE_PAUSE_MS, SENTENCE_PAUSE_MS} for _, pause in speech)


def test_it_never_emits_a_two_word_fragment() -> None:
    text = "A very long opening clause that runs on, and then: yes."
    assert all(len(unit) > 10 for unit, _ in units(text))


def test_empty_text_is_no_units() -> None:
    assert units("") == []
    assert units("   ") == []


"""P0-2 natural-v2: the same text, delivered by someone rather than something."""


def test_pacing_wanders_around_the_setting_and_stays_near_it() -> None:
    text = (
        "Good evening, Sir. The South China Sea briefing is ready: three parts, twelve blocks, "
        "forty-two sources. I'd start with the cruise ship, but I wouldn't book the buffet."
    )
    paced = pace(text, 1.05)
    speeds = [speed for _text, _pause, speed in paced]
    assert len(paced) == len(units(text))
    assert min(speeds) < 1.05 < max(speeds), "a constant speed is the narrator he complained about"
    assert all(abs(speed - 1.05) <= 1.05 * PACE_VARIATION for speed in speeds)
    assert paced[0][2] < 1.05, "the opening phrase lands a touch slower"
    gaps = [pause for _text, pause, _speed in paced]
    assert all(20 <= gap <= 130 for gap in gaps)
    assert len(set(gaps)) > 1 or len(paced) == 1


def test_pacing_is_stable_for_the_same_reply() -> None:
    """Same text, same delivery: a random seed would make the suite flake and
    make him sound different every time he is told the same thing."""
    text = "Done, Sir. It's on screen, with the sources behind it."
    assert pace(text, 1.05) == pace(text, 1.05)


def test_variation_zero_is_a_flat_setting_for_measurement() -> None:
    text = "One thing. And then another thing, which is longer than it needs to be."
    assert {round(speed, 6) for _text, _pause, speed in pace(text, 1.1, variation=0.0)} == {1.1}


def test_an_even_faster_voice_than_the_setting_is_refused() -> None:
    """The speech client is told a rate; asking for 4x is a bug, not a preference."""
    assert all(speed <= 2.0 for _text, _pause, speed in pace("Hello there, Sir.", 9.0))
    assert all(speed >= 0.5 for _text, _pause, speed in pace("Hello there, Sir.", 0.01))


def test_the_prompt_tells_him_to_say_sir_and_not_to_overdo_it() -> None:
    from jarvis_v6.persona import SYSTEM_PROMPT

    assert "Sir" in SYSTEM_PROMPT
    assert "Not in every sentence" in SYSTEM_PROMPT
    assert "contractions" in SYSTEM_PROMPT
    assert "announcer" in SYSTEM_PROMPT, "P0-2 natural-v2 asked for warm, not broadcast"
    for banned in ("user", "mate", "boss", "buddy"):
        assert banned in SYSTEM_PROMPT  # named as forbidden, not used as a greeting
    assert "firstly" in SYSTEM_PROMPT  # no list-reading


def test_no_spoken_word_is_dropped_when_short_clauses_are_merged() -> None:
    """The merge step lost the clause that completed it.

    A fragment under MIN_UNIT_CHARS is buffered, and the next clause should be
    emitted with it. The old line appended the buffer alone, so "read files,"
    plus "write new ones," became "read files," and the second half was never
    spoken. Spoken words must be written words (after normalise), always.
    """
    texts = (
        "There's no delete in my toolset: I can list what's in the Jarvis folder, "
        "read files, write new ones, replace the contents of existing ones, and make "
        "project folders.",
        "The map is open, the weather is beside it, the news is on the right, and the "
        "research view is loading, so wait a moment before you read anything on it.",
        "One, two, three, four, five, six, seven, eight, nine, ten, eleven, twelve, "
        "thirteen, fourteen, fifteen, sixteen, seventeen, eighteen, nineteen, twenty.",
    )
    for text in texts:
        units = [unit for unit, _pause, _speed in pace(text, 1.05, variation=0.0)]
        assert " ".join(units).split() == text.split(), units
