"""Resistor colour code, both directions.

Type a value and it draws the bands (snapped to the nearest E24 step and says
so); name the bands and it gives value and tolerance. Values are SI, the display
string is what a student would say out loud.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

E24 = [
    1.0, 1.1, 1.2, 1.3, 1.5, 1.6, 1.8, 2.0, 2.2, 2.4, 2.7, 3.0,
    3.3, 3.6, 3.9, 4.3, 4.7, 5.1, 5.6, 6.2, 6.8, 7.5, 8.2, 9.1,
]

DIGIT_COLOURS = [
    ("black", 0),
    ("brown", 1),
    ("red", 2),
    ("orange", 3),
    ("yellow", 4),
    ("green", 5),
    ("blue", 6),
    ("violet", 7),
    ("grey", 8),
    ("white", 9),
]
DIGIT_VALUE = {name: value for name, value in DIGIT_COLOURS}
VALUE_DIGIT = {value: name for name, value in DIGIT_COLOURS}
MULTIPLIER = {
    "black": 1,
    "brown": 10,
    "red": 100,
    "orange": 1_000,
    "yellow": 10_000,
    "green": 100_000,
    "blue": 1_000_000,
    "violet": 10_000_000,
    "grey": 100_000_000,
    "white": 1_000_000_000,
    "gold": 0.1,
    "silver": 0.01,
}
TOLERANCE = {
    "brown": 1.0,
    "red": 2.0,
    "green": 0.5,
    "blue": 0.25,
    "violet": 0.1,
    "grey": 0.05,
    "gold": 5.0,
    "silver": 10.0,
    "none": 20.0,
}
COLOUR_HEX = {
    "black": "#0b0b0b", "brown": "#6b4423", "red": "#c62828", "orange": "#ef6c00",
    "yellow": "#f9d423", "green": "#2e7d32", "blue": "#1565c0", "violet": "#6a1b9a",
    "grey": "#7b7b7b", "white": "#f5f5f5", "gold": "#c9a227", "silver": "#b0b3b8",
}


def format_ohms(value: float) -> str:
    if value >= 1_000_000:
        return f"{value / 1_000_000:g} MΩ"
    if value >= 1_000:
        return f"{value / 1_000:g} kΩ"
    return f"{value:g} Ω"


MULTIPLIER_BY_EXP = {
    -2: "silver", -1: "gold", 0: "black", 1: "brown", 2: "red", 3: "orange",
    4: "yellow", 5: "green", 6: "blue", 7: "violet", 8: "grey", 9: "white",
}


def parse_value(text: str) -> Optional[float]:
    """Accept 4700, 4k7, 4.7k, 220R, 1M, 2m2 (case-insensitive k/m)."""
    raw = (text or "").strip().replace("Ω", "").replace(" ", "")
    raw = re.sub(r"(?i)ohms?", "", raw)
    if not raw:
        return None
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([kKmMrR]?)(\d*)", raw)
    if not match:
        return None
    number, unit, tail = match.groups()
    if tail:
        number = f"{number}.{tail}"  # 4k7 -> 4.7k
    try:
        value = float(number)
    except ValueError:
        return None
    if unit == "k":
        value *= 1_000
    elif unit == "M":
        value *= 1_000_000
    elif unit == "m":
        value *= 0.001  # milliohms, as in 2m2
    return value


def snap_e24(value: float) -> Tuple[float, bool]:
    """Nearest E24 value in the same decade; second item is True when moved."""
    if value <= 0:
        return value, False
    import math

    decade = 10 ** math.floor(math.log10(value))
    normalised = value / decade
    candidates = [series * decade for series in E24] + [10 * decade]
    best = min(candidates, key=lambda candidate: abs(candidate - value))
    return best, abs(best - value) > 1e-9


@dataclass
class ResistorReading:
    value: float
    bands: List[str] = field(default_factory=list)
    display: str = ""
    tolerance: str = ""
    band_count: int = 4
    note: str = ""
    hexes: List[str] = field(default_factory=list)

    def as_payload(self) -> dict:
        return {
            "value": self.value,
            "display": self.display,
            "bands": self.bands,
            "band_count": self.band_count,
            "tolerance": self.tolerance,
            "note": self.note,
            "hexes": self.hexes,
        }


def digits_for(value: float, band_count: int = 4) -> Optional[Tuple[List[str], int]]:
    """Return (digit colour names, multiplier exponent) for a value.

    A 4-band code carries two significant digits, a 5-band code three, so the
    multiplier is ten to the power of the remaining exponent.
    """
    if value <= 0:
        return None
    import math

    exponent = int(math.floor(math.log10(value)))
    if band_count >= 5:
        digits_value = int(round(value / 10 ** (exponent - 2)))
        if digits_value >= 1000:
            digits_value //= 10
            exponent += 1
        m = exponent - 2
        text = f"{digits_value:03d}"
    else:
        digits_value = int(round(value / 10 ** (exponent - 1)))
        if digits_value >= 100:
            digits_value //= 10
            exponent += 1
        m = exponent - 1
        text = f"{digits_value:02d}"

    if m not in MULTIPLIER_BY_EXP:
        return None
    return [VALUE_DIGIT[int(d)] for d in text], m


def value_to_reading(value: float, band_count: int = 4, tolerance_colour: str = "gold") -> Optional[ResistorReading]:
    snapped, changed = snap_e24(value)
    parts = digits_for(snapped, band_count)
    if parts is None:
        return None
    digits, exponent = parts
    bands = digits + [MULTIPLIER_BY_EXP[exponent]]
    if band_count >= 5:
        bands.append(tolerance_colour)
    else:
        bands.append(tolerance_colour)
    tolerance = TOLERANCE.get(tolerance_colour, 5.0)
    note = ""
    if changed:
        note = f"Not an E24 value; nearest is {format_ohms(snapped)}."
    return ResistorReading(
        value=snapped,
        bands=bands,
        display=format_ohms(snapped),
        tolerance=f"±{tolerance:g}%",
        band_count=band_count if band_count >= 5 else 4,
        note=note,
        hexes=[COLOUR_HEX[b] for b in bands],
    )


def bands_to_reading(colours: List[str]) -> Optional[ResistorReading]:
    names = [c.strip().lower() for c in colours if c and c.strip()]
    if len(names) not in (4, 5):
        return None
    digit_names = names[: len(names) - 2]
    # Only real digit colours may sit in the digit positions: gold and silver
    # are multipliers, and a camera misread must not raise KeyError.
    if any(name not in DIGIT_VALUE for name in digit_names):
        return None
    if names[-1] not in TOLERANCE and names[-1] not in MULTIPLIER:
        return None
    digits = [DIGIT_VALUE[name] for name in digit_names]
    multiplier = MULTIPLIER.get(names[-2])
    if multiplier is None:
        return None
    value = 0.0
    for digit in digits:
        value = value * 10 + digit
    value *= multiplier
    tolerance = TOLERANCE.get(names[-1], 20.0)
    return ResistorReading(
        value=value,
        bands=names,
        display=format_ohms(value),
        tolerance=f"±{tolerance:g}%",
        band_count=len(names),
        note="" if len(names) == 5 else "4-band: 5% is the usual tolerance.",
        hexes=[COLOUR_HEX.get(name, "#888") for name in names],
    )


class ResistorWidget:
    """Stateless adapter so the panel and the tests share one implementation."""

    kind = "resistor"
    title = "Resistor"

    def for_value(self, text: str, band_count: int = 4) -> Optional[dict]:
        value = parse_value(text)
        if value is None:
            return None
        reading = value_to_reading(value, band_count)
        return reading.as_payload() if reading else None

    def for_bands(self, names: List[str]) -> Optional[dict]:
        reading = bands_to_reading(names)
        return reading.as_payload() if reading else None

    def as_widget(self) -> dict:
        """Default card: a value that is on his bench constantly, plus examples."""
        examples = []
        for value in (220, 1_000, 4_700, 10_000):
            reading = value_to_reading(value)
            if reading:
                examples.append(reading.as_payload())
        return {"examples": examples}
