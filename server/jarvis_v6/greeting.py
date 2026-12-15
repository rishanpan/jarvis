"""Time-of-day greetings, in Rishan's timezone (Europe/Berlin).

One source for both halves of the feature. The client draws the greeting it
shows at wake, and the prompt tells the model what greeting is correct right
now, so a reply at 23:40 cannot say "Good morning, Sir" because the model
guessed from a training distribution. The boundary is local wall-clock time,
not UTC: in summer the two differ by two hours and a 07:00 greeting must not
become 09:00.

The four bands are the ones Rishan asked for:
    05:00-11:59  morning     "Good morning, Sir"
    12:00-17:59  afternoon   "Good afternoon, Sir"
    18:00-22:59  evening     "Good evening, Sir"
    23:00-04:59  late night  "Late night, Sir"
"""

from __future__ import annotations

from datetime import datetime, tzinfo
from typing import Optional
from zoneinfo import ZoneInfo

BERLIN = ZoneInfo("Europe/Berlin")

MORNING = "morning"
AFTERNOON = "afternoon"
EVENING = "evening"
LATE_NIGHT = "late_night"

GREETINGS = {
    MORNING: "Good morning, Sir",
    AFTERNOON: "Good afternoon, Sir",
    EVENING: "Good evening, Sir",
    LATE_NIGHT: "Late night, Sir",
}


def now(tz: Optional[tzinfo] = None) -> datetime:
    return datetime.now(tz or BERLIN)


def period_for(when: Optional[datetime] = None) -> str:
    moment = when or now()
    hour = moment.hour
    if 5 <= hour < 12:
        return MORNING
    if 12 <= hour < 18:
        return AFTERNOON
    if 18 <= hour < 23:
        return EVENING
    return LATE_NIGHT


def greeting_for(when: Optional[datetime] = None) -> str:
    return GREETINGS[period_for(when)]


def clock_line(when: Optional[datetime] = None) -> str:
    """The prompt's one paragraph about right now."""
    moment = when or now()
    period = period_for(moment)
    spoken = moment.strftime("%H:%M")
    day = moment.strftime("%A %-d %B %Y")
    return (
        f"RIGHT NOW It is {spoken} on {day}, Europe/Berlin time. "
        f"The correct greeting for this time of day is \"{GREETINGS[period]}\" "
        f"({period.replace('_', ' ')}). Use it only when a greeting is natural, "
        "never as a filler at the start of every answer."
    )


def greeting_payload(when: Optional[datetime] = None) -> dict[str, object]:
    moment = when or now()
    period = period_for(moment)
    return {
        "period": period,
        "text": GREETINGS[period],
        "hour": moment.hour,
        "minute": moment.minute,
        "timezone": "Europe/Berlin",
        "iso": moment.isoformat(),
    }
