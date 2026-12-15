"""A pomodoro timer that survives being glanced at, not a stopwatch app."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional

PHASES = ("work", "short_break", "long_break")


@dataclass
class Pomodoro:
    work_min: int = 50
    short_break_min: int = 10
    long_break_min: int = 25
    cycles_before_long: int = 2
    phase: str = "work"
    remaining_s: float = 0.0
    running: bool = False
    completed: int = 0  # finished work blocks today
    _last_tick: Optional[float] = None
    _started_total: float = 0.0

    def __post_init__(self) -> None:
        if self.remaining_s <= 0:
            self.remaining_s = self.phase_seconds(self.phase)

    # ------------------------------------------------------------------ timing
    def phase_seconds(self, phase: str) -> float:
        if phase == "short_break":
            return self.short_break_min * 60.0
        if phase == "long_break":
            return self.long_break_min * 60.0
        return self.work_min * 60.0

    def tick(self, now: Optional[float] = None) -> bool:
        """Advance the clock. Returns True when a phase completed."""
        now = time.monotonic() if now is None else now
        if not self.running:
            self._last_tick = now
            return False
        if self._last_tick is None:
            self._last_tick = now
            return False

        elapsed = max(0.0, now - self._last_tick)
        self._last_tick = now
        self.remaining_s = max(0.0, self.remaining_s - elapsed)
        if self.remaining_s > 0:
            return False
        return self._advance()

    def _advance(self, credited: bool = True) -> bool:
        if self.phase == "work":
            if credited:  # a skipped block was not a completed one
                self.completed += 1
            # The break that follows still follows the cycle pattern: the block
            # being left counts for the decision, just not in the tally.
            position = self.completed if credited else self.completed + 1
            if position % max(1, self.cycles_before_long) == 0:
                next_phase = "long_break"
            else:
                next_phase = "short_break"
        else:
            next_phase = "work"
        self.phase = next_phase
        self.remaining_s = self.phase_seconds(next_phase)
        # Start the break for him; never auto-start the next focus block.
        self.running = next_phase != "work"
        self._last_tick = time.monotonic() if self.running else None
        return True

    # ----------------------------------------------------------------- actions
    def start(self) -> None:
        self.running = True
        self._last_tick = time.monotonic()

    def pause(self) -> None:
        self.running = False
        self._last_tick = None

    def toggle(self) -> bool:
        if self.running:
            self.pause()
        else:
            self.start()
        return self.running

    def reset(self) -> None:
        self.phase = "work"
        self.remaining_s = self.phase_seconds("work")
        self.running = False
        self.completed = 0
        self._last_tick = None

    def skip(self) -> None:
        self._advance(credited=False)

    # ------------------------------------------------------------------ reading
    def clock(self) -> str:
        total = int(round(self.remaining_s))
        return f"{total // 60:02d}:{total % 60:02d}"

    def progress(self) -> float:
        span = self.phase_seconds(self.phase)
        if span <= 0:
            return 0.0
        return max(0.0, min(1.0, 1.0 - self.remaining_s / span))

    def ends_at(self) -> str:
        finish = time.time() + self.remaining_s
        return time.strftime("%H:%M", time.localtime(finish))

    def as_payload(self) -> Dict[str, object]:
        return {
            "phase": self.phase,
            "label": {
                "work": "FOCUS",
                "short_break": "BREAK",
                "long_break": "LONG BREAK",
            }[self.phase],
            "clock": self.clock(),
            "running": self.running,
            "progress": round(self.progress(), 3),
            "completed": self.completed,
            "cycle_target": self.cycles_before_long,
            "ends_at": self.ends_at() if self.running else "",
            "next_break_min": self.long_break_min
            if (self.completed + 1) % max(1, self.cycles_before_long) == 0
            else self.short_break_min,
        }
