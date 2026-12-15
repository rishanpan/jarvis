"""Pure tools: resistor and pinout. No network, no state, no failure modes.

Both are ported from v5.2.6 (`widgets/resistor.py`, `widgets/pinout.py`) with the
UI wrapper dropped and the same tables kept, because those tables are the useful
part and re-typing an Arduino pinout is how you invent a wrong pin.
"""

from __future__ import annotations

from typing import Any

from ..errors import ToolError
from . import pinout_data, resistor_code
from .base import ToolContext, ToolResult


async def resistor_read(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    value = args.get("value")
    bands = args.get("bands")
    band_count = int(args.get("band_count") or 4)

    if value is not None and bands:
        raise ToolError("invalid_arguments", "Give me either a value or a band list, not both.")

    if value is not None:
        parsed = resistor_code.parse_value(str(value))
        if parsed is None:
            raise ToolError(
                "invalid_arguments",
                f"I couldn't read '{value}' as a resistance. Try 4700, 4k7 or 220R.",
            )
        reading = resistor_code.value_to_reading(parsed, band_count)
        if reading is None:
            raise ToolError("invalid_arguments", "That value is outside the four-band colour range.")
        data = reading.as_payload()
        data["direction"] = "value_to_bands"
        return ToolResult(ok=True, data=data)

    if bands:
        reading = resistor_code.bands_to_reading(list(bands))
        if reading is None:
            raise ToolError(
                "invalid_arguments",
                "Those colours aren't a valid four or five band code.",
            )
        data = reading.as_payload()
        data["direction"] = "bands_to_value"
        return ToolResult(ok=True, data=data)

    examples = [
        reading.as_payload()
        for reading in (resistor_code.value_to_reading(v) for v in (220, 1_000, 4_700, 10_000))
        if reading
    ]
    return ToolResult(ok=True, data={"examples": examples, "direction": "examples"})


async def pinout_lookup(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    board = str(args.get("board") or "uno")
    query = str(args.get("pin") or "")
    name = pinout_data.normalise_board(board)
    rows = pinout_data.lookup(name, query)
    data = {
        "board": name,
        "boards": sorted(pinout_data.BOARDS),
        "query": query,
        "rows": rows,
        "matched": bool(query) and len(rows) < len(pinout_data.BOARDS[name]),
        "warnings": [row["warn"] for row in rows if row.get("warn")],
    }
    return ToolResult(ok=True, data=data)
