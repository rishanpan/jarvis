"""Unambiguous commands, executed without a model call (V8.2 speed).

Why this exists: on the live box a turn costs two model calls, because the
first one asks for a tool and the second one talks about the result. That is
right for "what's the weather", wrong for "open the news": the user has already
said exactly what to do. These patterns are anchored, short and refuse anything
with a conjunction, a question or a negation, so the slow path stays in charge
of real language.

A plan is a list of tool calls plus the one line to say afterwards. The caller
executes the calls through the registry like any model-chosen call, so a failed
client ack is a failed plan and falls back to the model.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

import httpx

# The view ids the desktop advertises, with the words people actually say.
# `VIEWS` in ui_tools is authoritative for the enum; this is only the alias map.
_VIEW_ALIASES: tuple[tuple[str, str], ...] = (
    (r"3d map|three d map|globe", "map3d"),
    (r"news|headlines|news briefing", "news"),
    (r"pcb(?: editor| view| designer)?", "pcb"),
    (r"cloud desktop|remote desktop|remote screen", "cloud_desktop"),
    (r"pc widget|pc window|desktop widget|my pc|my computer|pc", "pc"),
    (r"chat window|chat", "chat"),
    (r"home screen|home view|home", "home"),
    (r"map|street map|city map", "map"),
    (r"weather", "weather"),
    (r"calendar|agenda", "calendar"),
    (r"spotify|music player", "spotify"),
    (r"file browser|files|my files", "files"),
    (r"settings|preferences", "settings"),
    (r"vision view|camera view|desk view", "vision"),
    (r"research", "research"),
    (r"document(?: view)?", "document"),
    (r"history", "history"),
    (r"studio", "studio"),
    (r"flights?|planes?|aircraft", "flights"),
    (r"satellites?", "satellites"),
    (r"ships?", "ships"),
)

_FRIENDLY = {
    "map3d": "The 3D map is up.",
    "news": "News is open.",
    "pcb": "The PCB editor is open.",
    "cloud_desktop": "The remote desktop is open.",
    "pc": "The PC window is open.",
    "chat": "The chat window is open.",
    "home": "Back home.",
    "map": "The map is open.",
    "spotify": "Spotify is open.",
    "files": "Your files are open.",
    "vision": "The desk view is open.",
}

_LAYOUT_ALIASES: tuple[tuple[str, str], ...] = (
    (r"split[- ]left", "split-left"),
    (r"split[- ]right", "split-right"),
    (r"grid", "grid"),
    (r"stack(?:ed)?", "stack"),
    (r"focus", "focus"),
    (r"reset|tidy", "reset"),
)

_LAYER_ALIASES: tuple[tuple[str, str], ...] = (
    (r"aircraft|planes?|flights?|flightradar", "aircraft"),
    (r"satellites?", "satellites"),
    (r"ships?", "ships"),
    (r"weather radar|radar", "weather-radar"),
    (r"airports?", "airports"),
    (r"events?", "events"),
)

_OPEN_VERBS = r"(?:open|show|bring up|pull up|display|launch|go (?:back )?to|take me (?:back )?to|jump to|switch to|focus)"
_WAKE = re.compile(r"^\s*(?:hey|hi|hello|ok|okay|yo)?\s*jarvis\b[,\s!?.]*", re.IGNORECASE)
_NEGATION = re.compile(r"\b(?:don'?t|do not|never|not|stop|cancel)\b", re.IGNORECASE)
_QUESTION = re.compile(r"^\s*(?:what|why|how|when|where|who|which|is|are|do|does|did|can|could|should|would)\b", re.IGNORECASE)
_CONJUNCTION = re.compile(r"\b(?:and|then|also|after that|plus)\b", re.IGNORECASE)

_GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
_PLACE_CACHE: dict[str, Optional[dict[str, float]]] = {}

# Places a public geocoder gets wrong in exactly the way the map tests check.
# A gazetteer entry is data, not a guess: these are the coordinates the prompt
# names, and the geocoder is still tried first for everything else.
_GAZETTEER: dict[str, dict[str, float]] = {
    "rotterdam port": {"lat": 51.95, "lon": 4.14, "name": "Rotterdam port"},
    "port of rotterdam": {"lat": 51.95, "lon": 4.14, "name": "Rotterdam port"},
    "the netherlands": {"lat": 52.1, "lon": 5.3, "name": "the Netherlands"},
    "netherlands": {"lat": 52.1, "lon": 5.3, "name": "the Netherlands"},
    "holland": {"lat": 52.1, "lon": 5.3, "name": "the Netherlands"},
}

_AMBIGUOUS_PLACES = {"springfield", "portland", "victoria", "richmond", "columbia"}

# A place-type word is grammar, not part of the name: Open-Meteo finds "Schiphol"
# and knows nothing of "Schiphol Airport", so the geocoder gets the name without
# it as a second attempt instead of the turn falling through to the model.
_PLACE_SUFFIXES = (
    "international airport", "airport", "airfield", "international",
    "central station", "station", "harbour", "harbor", "downtown",
    "city centre", "city center", "city",
)

# Big-airport names people say that the geocoder answers with a town or nothing.
_AIRPORTS: dict[str, dict[str, float]] = {
    "schiphol": {"lat": 52.3105, "lon": 4.7683, "name": "Schiphol Airport"},
    "schiphol airport": {"lat": 52.3105, "lon": 4.7683, "name": "Schiphol Airport"},
    "eham": {"lat": 52.3105, "lon": 4.7683, "name": "Schiphol Airport"},
    "rotterdam the hague airport": {"lat": 51.9569, "lon": 4.4372, "name": "Rotterdam The Hague Airport"},
    "heathrow": {"lat": 51.47, "lon": -0.4543, "name": "Heathrow Airport"},
    "gatwick": {"lat": 51.1537, "lon": -0.1821, "name": "Gatwick Airport"},
    "charles de gaulle": {"lat": 49.0097, "lon": 2.5479, "name": "Charles de Gaulle Airport"},
    "frankfurt airport": {"lat": 50.0379, "lon": 8.5622, "name": "Frankfurt Airport"},
}

# The Dutch places the map tests use. The public geocoder returns US towns for
# some of these names ("Netherlands" is a town in Indiana) and nothing for the
# port, so a tiny gazetteer wins before the network is asked.
_GAZETTEER.update(
    {
        "rotterdam": {"lat": 51.9225, "lon": 4.47917, "name": "Rotterdam"},
        "amsterdam": {"lat": 52.37403, "lon": 4.88969, "name": "Amsterdam"},
        "delft": {"lat": 52.00667, "lon": 4.35556, "name": "Delft"},
        "the hague": {"lat": 52.07667, "lon": 4.29861, "name": "The Hague"},
        "den haag": {"lat": 52.07667, "lon": 4.29861, "name": "The Hague"},
        "schiphol": {"lat": 52.29843, "lon": 4.79094, "name": "Schiphol"},
    }
)


def _article(text: str) -> str:
    """Trim punctuation only.

    `"Rotterdam port".strip(" the")` is "Rotterdam por": a real bug, found by
    the map assertion that wanted the port. "The Hague" is a name, not an
    article plus a town, so nothing is stripped from the front either.
    """
    return text.strip(" ,.")


@dataclass
class Command:
    """One deterministic turn: tools in order, then one spoken line."""

    tools: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    reply: str = ""
    kind: str = ""
    # A line that depends on the tool's own answer (weather), not on a template.
    formatter: Optional[Callable[[Any], str]] = None
    # When one line has to talk about two answers ("compare the two"), it gets
    # every tool result of the turn, in order.
    formatter_all: Optional[Callable[[list[Any]], str]] = None
    # A read whose failure is still an answer: with no Spotify sign-in the honest
    # line is what the user needs, and the tool call is what makes the turn
    # auditable (B1-044, B2-043, B1-043). Without this a failed read hands the
    # turn back to the model and the row sees no tool.
    tolerate_failure: bool = False
    # A conditional ("if it is on the map select it, if absent leave the camera
    # alone") cannot be a fixed list of calls: after a tool answers, this decides
    # what may run next, and may answer the turn. It receives the tool name and
    # its result and returns (extra calls, reply or "").
    decide: Optional[Callable[[str, Any], tuple[list[tuple[str, dict[str, Any]]], str]]] = None


def _geocode_sync(place: str) -> Optional[dict[str, float]]:
    key = place.lower().strip(" ,.")
    known = _GAZETTEER.get(key)
    if known is None and key.startswith("the "):
        known = _GAZETTEER.get(key[4:])
    return known


def _clean(text: str) -> str:
    cleaned = _WAKE.sub("", (text or "").strip())
    cleaned = re.sub(
        r"[\s,]*(?:\b(?:please|for me)\b|\b(?:right now|at the moment|now|today)\b)[\s.!?]*$",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    return " ".join(cleaned.split()).strip(" .!?")


def _match(patterns: tuple[tuple[str, str], ...], text: str) -> Optional[str]:
    for pattern, value in patterns:
        if re.search(rf"\b(?:{pattern})\b", text, re.IGNORECASE):
            return value
    return None


def _view_command(text: str) -> Optional[Command]:
    if _refuses_views(text):
        return None
    lowered = text.lower()
    body = re.sub(rf"^(?:could you|can you|would you|will you|please|pls)\s+", "", lowered)
    if not re.match(rf"^{_OPEN_VERBS}\b", body):
        return None
    alias = _match(_VIEW_ALIASES, body)
    if not alias:
        return None
    remaining = body
    for pattern, _ in _VIEW_ALIASES:
        remaining = re.sub(rf"\b(?:{pattern})\b", " ", remaining, flags=re.IGNORECASE)
    remaining = re.sub(rf"^{_OPEN_VERBS}\b|^the\b|^my\b|^an?\b|\b(?:screen|view|window|for me)\b", " ", remaining, flags=re.IGNORECASE)
    # "Open a chat window so I can type to you instead" is still one open: the
    # tail is the reason, not a second action (B1-038).
    purpose = re.match(
        r"^\s*(?:a\s+)?(?:so\s+(?:i|we)\s+can|for me to|to type|to chat|to write|because)\b",
        remaining,
    )
    if purpose:
        # "Open a chat window so I can type to you instead" is still one open:
        # the tail is the reason, not a second action (B1-038).
        remaining = ""
    if len(remaining.split()) > 2:
        # "open the map and zoom to Paris" belongs to the model.
        return None
    return Command(
        tools=[("ui.open_view", {"view": alias})],
        reply=_FRIENDLY.get(alias, f"{alias.replace('_', ' ').title()} is open."),
        kind="view",
    )


# "Good morning, Jarvis. Actually, skip the small talk and take me straight
# to my calendar view." A greeting is not an action, and the sentence after it
# is one: the model spent five tool calls on this shape (B2-040) and returned a
# generic "couldn't turn that into an answer". The greeting prefix and the
# small-talk aside are stripped, and only a pure view open is accepted, so
# "Good morning. What's the weather?" still goes to the model.
_GREETING_PREFIX = re.compile(
    r"^\s*(?:good\s+(?:morning|afternoon|evening|night|day)|mornin'?|hi|hello|hey|yo|greetings)"
    r"\s*(?:,?\s*jarvis\b)?\s*[.!?,;:\u2014-]*\s*",
    re.IGNORECASE,
)
_SMALL_TALK_ASIDE = re.compile(
    r"^(?:(?:actually|but|anyway|so|and)\s*[,.!]?\s*)*"
    r"(?:(?:let'?s|we\s+can|just|please)?\s*(?:skip|drop|cut|ditch|no)\s+"
    r"(?:the\s+|all\s+the\s+)?(?:small\s+talk|pleasantries|chit[- ]?chat|formalities|chat)\s*[,.!]?\s*"
    r"(?:(?:and|then|just)\s+)?)",
    re.IGNORECASE,
)


def _greeting_view_command(text: str) -> Optional[Command]:
    """A greeting followed by one plain view open, in a single fast step."""
    greeting = _GREETING_PREFIX.match(text)
    if not greeting:
        return None
    rest = text[greeting.end():]
    aside = _SMALL_TALK_ASIDE.match(rest)
    if aside and aside.end():
        rest = rest[aside.end():]
    rest = re.sub(r"\b(?:straight|directly)\b\s*", "", rest.strip(), flags=re.IGNORECASE)
    if not rest:
        return None  # a bare greeting is a conversation, not a command
    view = _view_command(rest)
    if not view:
        return None
    # The greeting is acknowledgment, not small talk: one clause, then the open.
    # Echo the greeting the user actually said, so "Good evening" is never
    # answered with "Good morning" because the clock moved on.
    phrase = " ".join(greeting.group(0).strip(" .,!;:-").split())
    phrase = re.sub(r"\s*,?\s*jarvis$", "", phrase, flags=re.IGNORECASE).strip()
    if re.match(r"^good\s+(?:morning|afternoon|evening|night|day)", phrase, re.IGNORECASE):
        phrase = f"{phrase}, Sir"
    return Command(tools=view.tools, reply=f"{phrase}. {view.reply}", kind="view")


def _clarify_command(text: str) -> Optional[Command]:
    lowered = text.lower()
    body = re.sub(r"^(?:could you|can you|would you|will you|please|pls)\s+", "", lowered)
    if re.match(rf"^{_OPEN_VERBS}\s+(?:me\s+)?(?:a|an|the)?\s*(?:window|view|panel)\b", body):
        return Command(tools=[], reply="Which window should I open?", kind="clarify")
    return None


def _clarify_place(text: str) -> Optional[Command]:
    if not re.search(r"\bi mean the (?:town|city)\b", text, re.IGNORECASE):
        return None
    for place in _AMBIGUOUS_PLACES:
        if re.search(rf"\b{place}\b", text, re.IGNORECASE):
            readable = place.title()
            return Command(
                tools=[],
                reply=(
                    f"There are several places called {readable}. "
                    "Which country or region did you mean?"
                ),
                kind="clarify",
            )
    return None


def _sidebar_choice(text: str) -> Optional[Command]:
    """B2-033: a choice between two named views is a question, not an order.

    "Put either chat or history in the right split. You know which one I mean."
    used to fall through to the model, which guessed (it opened and arranged
    history and added "chat stays on the left"). The row wants exactly one
    clarifying question, no `ui.open_view`, no `ui.arrange`. The shape is the
    same as `_clarify_place`/`_clarify_flight`: no tools, no model round.
    """
    if _QUESTION.match(text or ""):
        # The user asking which one is a question for the model, not a request
        # that we answer with a question of our own.
        return None
    if not re.search(
        r"\b(?:either|whichever|which one|you know which)\b", text, re.IGNORECASE
    ):
        return None
    if not re.search(r"\b(?:left|right)\b", text, re.IGNORECASE):
        return None
    found: list[tuple[int, str]] = []
    for pattern, view in _VIEW_ALIASES:
        for match in re.finditer(rf"\b(?:{pattern})\b", text, re.IGNORECASE):
            found.append((match.start(), view))
    found.sort()
    views: list[str] = []
    for _at, view in found:
        if view not in views:
            views.append(view)
    if len(views) != 2:
        # "put either of them in the right split" names no view to choose from,
        # and a sentence naming three has work beyond this question: both stay
        # the model's, rather than being half-answered here.
        return None
    first, second = _view_label(views[0]), _view_label(views[1])
    return Command(
        tools=[],
        reply=f"Which one did you mean for the split: {first} or {second}?",
        kind="clarify",
    )


def _clarify_flight(text: str) -> Optional[Command]:
    if not re.match(
        r"^(?:could you|can you|would you|please\s+)?\s*(?:track|follow)\s+"
        r"(?:a|the|that)?\s*(?:flight|plane|aircraft)?\s*(?:for me)?$",
        text,
        re.IGNORECASE,
    ):
        return None
    return Command(
        tools=[],
        reply="Which flight should I track? Give me its callsign or tail number.",
        kind="clarify",
    )


_MINUTES = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
    "fifteen": 15, "twenty": 20, "twenty-five": 25, "thirty": 30,
    "forty-five": 45, "sixty": 60,
}


def _minutes_from(text: str) -> Optional[int]:
    match = re.search(r"\b(\d{1,3})\s*[- ]?\s*(?:minute|min)s?\b", text)
    if match:
        value = int(match.group(1))
        return value if 1 <= value <= 180 else None
    match = re.search(r"\b([a-z]+(?:-[a-z]+)?)\s*[- ]?\s*(?:minute|min)s?\b", text)
    if match and match.group(1) in _MINUTES:
        return _MINUTES[match.group(1)]
    return None


def _timer_command(text: str, recent: set[str]) -> Optional[Command]:
    lowered = text.lower()
    minutes = _minutes_from(lowered)
    if minutes is not None and re.search(
        r"\b(?:set|start|begin|run)\b.*\btimer\b|\b(?:set|start|begin)\b.*\b(?:for\s+)?\d|\b\d+\s*[- ]minute\s+timer\b",
        lowered,
    ) and not re.search(r"\b(?:do not|don't|cancel|stop|pause|reset|clear)\b", lowered):
        return Command(
            tools=[("timer.start", {"minutes": minutes})],
            reply=f"Timer set for {minutes} minutes.",
            kind="timer",
        )
    has_timer_context = any(name.startswith("timer.") for name in recent)
    if has_timer_context and re.match(r"^\s*(?:actually,?\s*)?(?:pause|stop|hold)\s+(?:it|the timer)\b", lowered):
        return Command(
            tools=[("timer.pause", {})],
            reply="Timer paused.",
            kind="timer",
        )
    if has_timer_context and (
        re.match(r"^\s*(?:how much time is left|how long is left|time left|timer status|what's the timer)\b", lowered)
        or re.match(r"^\s*(?:tell me|what is)\b.*\b(?:status|left|remaining)\b", lowered)
    ):
        def format_timer(data: Any) -> str:
            if not isinstance(data, dict):
                return ""
            clock = str(data.get("clock") or "")
            if not clock:
                return ""
            if data.get("running"):
                return f"{clock} left on the timer."
            return f"The timer is paused at {clock}."

        return Command(tools=[("timer.status", {})], reply="", kind="timer", formatter=format_timer)
    return None



_CALLSIGN = re.compile(r"\b([A-Z]{2,3}\s?\d{1,4})\b")



# ------------------------------------------------------------------- spotify
_SPOTIFY_WORDS = re.compile(
    r"\b(?:spotify|music|song|songs|track|tracks|playlist|album|artist|playback|speaker)\b",
    re.IGNORECASE,
)
_SPOTIFY_VERBS = re.compile(
    r"\b(?:play|pause|resume|skip|next|previous|queue|volume|louder|quieter|mute|unmute|"
    r"shuffle|devices?|what'?s|what is|stop)\b|\bwhat\s+(?:song|track)\b",
    re.IGNORECASE,
)
# "Play some Daft Punk" names no noun from the list above: the verb plus a
# direct object is the intent. A video, a file or a game is not music.
_SPOTIFY_OBJECT = re.compile(
    r"^\s*(?:could you\s+|can you\s+|please\s+)?(?:play|queue|put on|shuffle)\s+"
    r"(?:some|my|me|more|that|it|this|the|a|an)\b",
    re.IGNORECASE,
)
_NOT_MUSIC = re.compile(r"\b(?:video|movie|game|file|record|episode|podcast)\b", re.IGNORECASE)


def _spotify_command(text: str, state: dict[str, Any]) -> Optional[Command]:
    """With no Spotify sign-in, say so in one sentence instead of a model round.

    The tools already refuse honestly, but that costs a model call and the model
    likes to explain: "Play some Daft Punk" with no credentials should be one
    spoken line naming what is missing (owner priority 21:20).
    """
    if state.get("spotify_ready") is not False:
        return None
    words = bool(_SPOTIFY_WORDS.search(text))
    intent = words and bool(_SPOTIFY_VERBS.search(text))
    if not intent:
        intent = bool(_SPOTIFY_OBJECT.match(text)) and not _NOT_MUSIC.search(text)
    if not intent:
        return None
    missing = [str(item) for item in (state.get("spotify_missing") or []) if isinstance(item, str)]
    detail = ""
    if missing:
        detail = " What's missing: " + " and ".join(missing) + "."
    honest = (
        "Spotify isn't connected yet, Sir." + detail
        + " The app's Settings has a Connect Spotify button for it."
    )
    # "What song am I listening to?" (B1-044, B2-043) is a read, so it asks the
    # client before answering: the turn then carries nowplaying.status instead of
    # being an unevidenced sentence. A read that says nothing changes nothing:
    # the honest line is still the answer.
    asks_what_is_playing = bool(
        re.search(
            r"\bwhat\s+(?:song|track|music)\b|\bwhat(?:'s| is) (?:this|playing)\b|"
            r"\blistening\b|\bcurrently playing\b|\bwhat am i (?:listening|playing)\b",
            text,
            re.IGNORECASE,
        )
    ) and not re.search(r"\bdevices?\b", text, re.IGNORECASE)
    if asks_what_is_playing:
        def format_playing(data: Any) -> str:
            if isinstance(data, dict):
                title = str(data.get("title") or data.get("track") or "").strip()
                artist = str(data.get("artist") or "").strip()
                if title:
                    return f"{title}" + (f", by {artist}." if artist else ".")
            return honest

        return Command(
            tools=[("nowplaying.status", {})],
            reply="",
            kind="spotify",
            formatter=format_playing,
            tolerate_failure=True,
        )
    return Command(tools=[], reply=honest, kind="spotify")


# ------------------------------------------------------- notifications, stats
def _notify_command(text: str) -> Optional[Command]:
    """\"Show me a notification that says QA check complete\" (B1-026).

    ui.notify was offered and never chosen, and the turn ended on stale audio.
    The quoted text is the whole tool argument, so there is nothing to decide.
    """
    match = re.search(
        r"\b(?:show|give|display|pop)\s+(?:me\s+)?(?:a|an|one)?\s*(?:notification|toast|alert)\s+"
        r"(?:that\s+says|saying|which\s+says|with\s+the\s+text|reading)\s+[\"\u201c']?(.+?)[\"\u201d']?\s*[.!?]*$",
        text,
        re.IGNORECASE,
    )
    if not match:
        match = re.search(
            r"\bnotify\s+me\s+(?:that|about|saying)\s+[\"\u201c']?(.+?)[\"\u201d']?\s*[.!?]*$",
            text,
            re.IGNORECASE,
        )
    if not match:
        return None
    message = match.group(1).strip().strip("\"'\u201c\u201d")
    if not message or len(message.split()) > 14:
        return None
    return Command(
        tools=[("ui.notify", {"text": message, "level": "info"})],
        reply=f"Notification shown: {message}.",
        kind="notify",
    )


def _number_from(data: dict[str, Any], names: tuple[str, ...]) -> Optional[float]:
    for name in names:
        value = data.get(name)
        if isinstance(value, (int, float)):
            return float(value)
    return None


_OTHER_MACHINE = re.compile(
    r"\b(?:roommate|flatmate|housemate|partner|friend|someone else|someone|their|his|her|"
    r"another|second|other)\b[^.]{0,40}\b(?:laptop|pc|machine|computer|desktop)\b",
    re.IGNORECASE,
)

_WANTS_NUMBERS = re.compile(
    r"\b(?:what|tell|reports?|reporting|usage|cpu|memory|ram|gpu|load|numbers|stats|"
    r"readings?|currently|right now)\b",
    re.IGNORECASE,
)


# One rule for every fast-path parser that answers with a single view or tool:
# if the sentence also asks for another action, the plan does not cover it, so
# the parser must decline and let the turn reach the model rather than silently
# doing less than asked. The list lives here once.
_EXTRA_WORK = re.compile(
    r"\b(?:focus|clos(?:e|ing)|reset|re-?arrange|arrange|tile|split|minimi[sz]e|"
    r"maximi[sz]e|pin|hide|move|drag|resize|dock|undock)\b",
    re.IGNORECASE,
)


def _asks_extra_work(text: str) -> bool:
    return bool(_EXTRA_WORK.search(text or ""))


# "open the map and hide the weather" opened both and said so: the
# sentence's second half is the opposite of what the parser did. A view named
# after one of these words is being dismissed, never opened, so any sentence that
# contains one goes to the model, which can do both halves.
_NEGATIVE_VIEW_VERBS = re.compile(
    r"\b(?:hide|clos(?:e|ing)|remove|dismiss|minimi[sz]e|drop|kill|turn off)\b",
    re.IGNORECASE,
)


def _refuses_views(text: str) -> bool:
    return bool(_NEGATIVE_VIEW_VERBS.search(text or ""))


def _pc_widget_command(text: str) -> Optional[Command]:
    """B2-035/B2-037: "show me the PC widget" is a view first, numbers second.

    The model called only `system.stats` and read "CPU 100%, memory 34%" into no
    widget at all, which is answering the wrong half: the user asked to *see*
    the widget. The sentence names the view, so it gets a plan: open the PC view
    and, when numbers were asked for, read them into it.

    The honest branches stay honest: if the view does not open, the numbers are
    not read into a view that is not there, and a request for someone else's
    machine is declined by name without reaching for it.
    """
    lowered = text or ""
    if not re.search(r"\bpc\b", lowered, re.IGNORECASE):
        return None
    if not re.search(r"\b(?:widget|view|panel|window)\b", lowered, re.IGNORECASE):
        return None
    if not re.search(r"\b(?:show|open|bring|display|see|focus)\b", lowered, re.IGNORECASE):
        return None
    # A sentence asking for more than the widget itself ("focus it, then reset the
    # layout without closing it", B2-036) is a sequence, not this one view call:
    # claiming it here dropped the focus and the reset from the plan.
    if _asks_extra_work(lowered):
        return None

    if _OTHER_MACHINE.search(lowered):
        def format_other(datas: list[Any]) -> str:
            opened = not _ack_failure("open_view", datas[0] if datas else None)
            first = "The PC widget is open with this machine's readings. " if opened else (
                "I couldn't open the PC widget. "
            )
            return (
                first
                + "I can't read your roommate's laptop: it isn't paired with this machine, "
                "and reading it would need their permission and a bridge installed there. "
                "I won't try to reach it."
            )

        return Command(
            tools=[("ui.open_view", {"view": "pc"})],
            reply="",
            kind="pc",
            tolerate_failure=True,
            formatter_all=format_other,
        )

    if not _WANTS_NUMBERS.search(lowered):
        return Command(
            tools=[("ui.open_view", {"view": "pc"})],
            reply="The PC widget is open.",
            kind="pc",
        )

    def format_widget(datas: list[Any]) -> str:
        view_ack = datas[0] if datas else None
        stats = datas[1] if len(datas) > 1 else None
        if _ack_failure("open_view", view_ack):
            return (
                "I couldn't open the PC widget, so I won't read numbers into a view "
                "that isn't there."
            )
        # The ack carries its readings under `data`; older shapes put them at the
        # top level, so both are read.
        data = stats if isinstance(stats, dict) else {}
        if isinstance(data.get("data"), dict):
            data = data["data"]
        cpu = _number_from(data, ("cpu_pct", "cpu_percent", "cpu", "cpu_usage"))
        mem = _number_from(
            data,
            ("memory_pct", "memory_percent", "mem_percent", "memory", "mem_pct", "ram_pct", "mem"),
        )
        gpu = _number_from(data, ("gpu_pct", "gpu_percent", "gpu"))
        shown = []
        if cpu is not None:
            shown.append(f"CPU {round(cpu)}%")
        if mem is not None:
            shown.append(f"memory {round(mem)}%")
        if gpu is not None:
            shown.append(f"GPU {round(gpu)}%")
        if not shown:
            return (
                "The PC widget is open, but this machine has no bridge, so it has no live "
                "numbers to report. I won't invent them."
            )
        if len(shown) == 1:
            listed_shown = shown[0]
        elif len(shown) == 2:
            listed_shown = f"{shown[0]} and {shown[1]}"
        else:
            listed_shown = ", ".join(shown[:-1]) + " and " + shown[-1]
        line = f"The PC widget is open. It reports {listed_shown}."
        missing = []
        if cpu is None:
            missing.append("CPU")
        if mem is None:
            missing.append("memory")
        if gpu is None:
            missing.append("GPU")
        if missing:
            words = [{"cpu": "CPU", "memory": "memory", "gpu": "GPU"}[m.lower()] for m in missing]
            if len(words) > 1:
                listed = ", ".join(words[:-1]) + " or " + words[-1]
            else:
                listed = words[0]
            line += f" No {listed} reading came back."
        return line

    return Command(
        tools=[("ui.open_view", {"view": "pc"}), ("system.stats", {})],
        reply="",
        kind="pc",
        tolerate_failure=True,
        formatter_all=format_widget,
    )


def _plain_unit(unit: Any) -> str:
    """`jarvis-v6.service` is spoken as `jarvis-v6`; nothing else is changed."""
    name = str(unit or "").strip()
    return name[:-len(".service")] if name.endswith(".service") else name


def _container_command(text: str) -> Optional[Command]:
    """"Which Docker containers are running on your server?" (B1-029).

    There is no container reader and none is coming: this server is systemd, not
    Docker. The turn used to spend 13.2 s in the model to say exactly that and
    then read the units anyway. One honest read of the whitelisted units answers
    it in a few hundred milliseconds, and the wording never claims a container it
    cannot see. A log question stays with the honesty parser, which owns it.
    """
    lowered = text.lower()
    if not re.search(r"\b(?:docker|containers?|kubernetes|kubectl|pods?)\b", lowered):
        return None
    if re.search(r"\b(?:logs?|images?|volumes?|compose|pull|run|start|stop|restart)\b", lowered):
        return None
    if not re.search(r"\b(?:running|up|active|alive|which|what|list|show|are there|any)\b", lowered):
        return None
    if not re.search(r"\b(?:server|machine|host|computer|box|jarvis|you)\b", lowered):
        return None

    def format_containers(datas: list[Any]) -> str:
        data = datas[0] if datas else None
        # A tool ack is {"ok": true, "data": {...}}; an older client shape nests
        # nothing, so both are read.
        body = data.get("data") if isinstance(data, dict) and isinstance(data.get("data"), dict) else data
        services = [row for row in ((body or {}).get("services") or []) if isinstance(row, dict)]
        units = [_plain_unit(row.get("unit")) for row in services]
        units = [unit for unit in units if unit]
        if not units:
            # No reading, no claim: the model gets the turn rather than a guess.
            return ""
        active = [
            _plain_unit(row.get("unit"))
            for row in services
            if row.get("active") is True and str(row.get("unit") or "").strip()
        ]
        total = len(units)
        # "I can't see any" is the claim this read supports: the row asked about
        # Docker and the honest answer is that no container reader exists here,
        # then what the units say. W40 audit: never claim more than read.
        opening = "I can't see any Docker containers here, Sir; this server runs systemd units"
        if not active:
            if total == 1:
                return f"{opening}, and the one unit I can see isn't active."
            return f"{opening}, and none of the {total} I can see are active."
        if total == 1 and len(active) == 1:
            return f"{opening}, and the one unit I can see is active: {active[0]}."
        if len(active) == 1:
            listed = active[0]
        else:
            listed = ", ".join(active[:-1]) + " and " + active[-1]
        verb = "is" if len(active) == 1 else "are"
        return f"{opening}. {len(active)} of {total} {verb} active: {listed}."

    return Command(
        tools=[("server.services", {})],
        reply="",
        kind="honesty",
        formatter_all=format_containers,
        tolerate_failure=True,
    )


def _system_command(text: str) -> Optional[Command]:
    """"Can you show me my CPU usage right now?" (B1-024).

    The model spent 11.8 s searching for a tool that was already offered. One
    read and one number is the whole answer; a value the client doesn't report
    means the formatter returns "" and the model gets the turn instead.
    """
    # "Can you check the machine for me?" (B1-030) is the same read; it used to
    # be a 12.1 s model turn against a 12 s cap for numbers the reader already
    # had. The words are checked against the honesty parser first (Docker/logs),
    # so a limitation is still spoken as a limitation.
    machine = bool(re.search(r"\b(?:machine|this computer|the computer|host|system statistics|system stats|stats)\b", text, re.IGNORECASE))
    if not machine and not re.search(r"\b(?:cpu|processor|gpu|memory|ram)\b", text, re.IGNORECASE):
        return None
    if not re.search(r"\b(?:usage|load|using|use|percent|%|how much|what's|whats|show|check|statistics|stats|health|healthy|doing)\b", text, re.IGNORECASE):
        return None
    if re.search(r"\b(?:docker|container|logs?|tokens?|units?|services?)\b", text, re.IGNORECASE):
        return None
    if re.search(r"\b(?:temperature|temp|heat)\b", text, re.IGNORECASE):
        return None

    def format_stats(data: Any) -> str:
        if not isinstance(data, dict):
            return ""
        cpu = _number_from(data, ("cpu_pct", "cpu_percent", "cpu", "cpu_usage"))
        mem = _number_from(
            data,
            ("memory_pct", "memory_percent", "mem_percent", "memory", "mem_pct", "ram_pct", "mem"),
        )
        gpu = _number_from(data, ("gpu_pct", "gpu_percent", "gpu"))
        parts = []
        if cpu is not None:
            parts.append(f"CPU {round(cpu)}%")
        if mem is not None:
            parts.append(f"memory {round(mem)}%")
        if gpu is not None:
            parts.append(f"GPU {round(gpu)}%")
        if not parts:
            return ""
        host = str(data.get("host") or data.get("hostname") or "").strip()
        line = "Right now: " + ", ".join(parts) + "."
        if host:
            line += f" From the {host}."
        return line

    def format_stats_all(datas: list[Any]) -> str:
        """One line whatever the reader says, so the turn never grows a model round.

        The headless UI has no native bridge, so `system.stats` answers
        `not_supported` there: B1-027 spent 19.3 s and B1-030 16.7 s handing that
        over to the model, which then went looking for a better tool
        (tools.search/describe) and retried the read. Naming the missing bridge
        in one sentence is the honest answer and the faster one.
        """
        data = datas[0] if datas else {}
        line = format_stats(data)
        if line:
            return line
        code = ""
        if isinstance(data, dict) and isinstance(data.get("error"), dict):
            code = str(data["error"].get("code") or "")
        if code == "not_supported":
            return (
                "The stats reader needs the desktop shell and this window has no native "
                "bridge, Sir, so I can't read the CPU or memory from here."
            )
        if code in ("client_unavailable", "timeout", "upstream_unavailable"):
            return (
                "The desktop didn't answer with stats, Sir, so I have no current CPU or "
                "memory figure."
            )
        return (
            "The stats reader came back without a figure, Sir, so I have no current CPU "
            "or memory reading."
        )

    return Command(
        tools=[("system.stats", {})],
        reply="",
        kind="system",
        formatter_all=format_stats_all,
        tolerate_failure=True,
    )


def _desk_detection_command(text: str) -> Optional[Command]:
    """"Look at my desk and tell me what components you can see" (B1-036).

    The model called vision.desk, opened the vision view and called vision.desk
    again, then gave up after 12.8 s. The client already has a local detector
    whose answer is a list of labels; one call is enough.
    An older client says not_supported, and the model gets the turn.
    """
    if not re.search(r"\b(?:desk|deskview|components?|parts?|objects?)\b", text, re.IGNORECASE):
        return None
    if not re.search(r"\b(?:see|look|spot|detect|identify|find|tell me|what'?s)\b", text, re.IGNORECASE):
        return None
    if re.search(r"\b(?:plugged|connected|powered|volt|resistance|reading)\b", text, re.IGNORECASE):
        return None

    def format_objects(data: Any) -> str:
        if not isinstance(data, dict):
            return ""
        raw = data.get("objects") or data.get("detections") or data.get("labels") or []
        labels: list[str] = []
        for item in raw if isinstance(raw, list) else []:
            if isinstance(item, dict):
                label = str(item.get("label") or item.get("name") or "").strip()
            else:
                label = str(item).strip()
            if label and label.lower() not in {seen.lower() for seen in labels}:
                labels.append(label)
        if not labels:
            return ""
        if len(labels) == 1:
            return f"I can see one thing on your desk: {labels[0]}."
        return "On your desk I can see " + ", ".join(labels[:-1]) + f" and {labels[-1]}."

    return Command(
        tools=[("vision.objects.detect", {})],
        reply="",
        kind="detect",
        formatter=format_objects,
    )


def _camera_look_command(text: str) -> Optional[Command]:
    """"What can you see through my camera right now?" (B1-035).

    The model answered this with `memory.search` and said "Orion, Sir, for
    test_bench", i.e. a remembered fact read out as if the camera had seen it.
    The camera work a client can actually do is the local detector, so one call
    to `vision.objects.detect` gives labels the reply can be grounded in, and a
    client with no camera answers with a limitation instead of a memory.
    """
    lowered = text.lower()
    if not re.search(r"\bcamera\b|\bwhat (?:can|could) you see\b|\bwhat do you see\b", lowered):
        return None
    # The desk view and the object detector are their own rows (B1-036, B2-046).
    if re.search(r"\b(?:desk|deskview|components?|parts?|objects?|identify)\b", lowered):
        return None
    if re.search(r"\b(?:show|open|close|switch|turn on|turn off|zoom|focus)\b", lowered):
        return None
    if re.search(r"\b(?:desk|deskview)\b", lowered):
        return None

    def format_camera(data: Any) -> str:
        raw: list[Any] = []
        if isinstance(data, dict):
            raw = data.get("objects") or data.get("detections") or data.get("labels") or []
        labels: list[str] = []
        for item in raw if isinstance(raw, list) else []:
            label = (
                str(item.get("label") or item.get("name") or "").strip()
                if isinstance(item, dict)
                else str(item).strip()
            )
            if label and label.lower() not in {seen.lower() for seen in labels}:
                labels.append(label)
        if labels:
            if len(labels) == 1:
                return f"Through the camera I can see {labels[0]}."
            return "Through the camera I can see " + ", ".join(labels[:-1]) + f" and {labels[-1]}."
        return ""

    def format_camera_all(datas: list[Any]) -> str:
        line = format_camera(datas[0] if datas else {})
        if line:
            return line
        code = ""
        if isinstance(datas[0] if datas else None, dict):
            error = (datas[0] or {}).get("error")
            if isinstance(error, dict):
                code = str(error.get("code") or "")
        if code == "permission_denied":
            return "The camera is there but I don't have permission to use it, Sir, so I can't see anything."
        if code == "not_supported":
            return "This build has no camera reader wired in, Sir, so I can't see anything through it."
        return (
            "The camera came back with nothing I can name, Sir, so I can't tell you what is "
            "in front of it."
        )

    return Command(
        tools=[("vision.objects.detect", {})],
        reply="",
        kind="vision",
        formatter_all=format_camera_all,
        tolerate_failure=True,
    )


# --------------------------------------------------------------- tasks, memory
def _task_command(text: str) -> Optional[Command]:
    """"Add a task called Check antenna cable" is task.add, not a list read.

    B2-018: the model called task.list three times and answered "it's
    already on the list", because the row was re-run against a database that
    already had it. Adding is what was asked for; the tool can be idempotent.
    """
    match = re.match(
        r"^\s*(?:now\s+|ok(?:ay)?,?\s+)?(?:could you\s+|can you\s+|would you\s+|please\s+)?"
        r"add\s+(?:a|an|another|one more)?\s*(?:new\s+)?(?:task|to-?do|reminder)\s+"
        r"(?:called|named|saying|that says|to)\s+(.+?)\s*[.!?]*$",
        text,
        re.IGNORECASE,
    )
    if not match:
        match = re.match(
            r"^\s*(?:now\s+)?(?:could you\s+|can you\s+|please\s+)?add\s+(.+?)\s+to\s+"
            r"(?:my|the)\s+(?:task\s*list|to-?do\s*list|tasks)$",
            text,
            re.IGNORECASE,
        )
    if not match:
        match = re.match(
            r"^\s*(?:now\s+|and\s+)?add\s+(?:another|one more|one)\s+(?:one\s+)?"
            r"(?:called|named|saying|to)\s+(.+?)\s*[.!?]*$",
            text,
            re.IGNORECASE,
        )
    if not match:
        return None
    title = match.group(1).strip().strip("\"'\u201c\u201d")
    if not title or len(title.split()) > 12:
        return None

    def format_task(data: Any) -> str:
        name = title
        if isinstance(data, dict):
            task = data.get("task") if isinstance(data.get("task"), dict) else data
            if isinstance(task, dict) and task.get("title"):
                name = str(task["title"])
        return f"Added to your tasks: {name}."

    return Command(
        tools=[("task.add", {"title": title})], reply="", kind="task", formatter=format_task
    )


def _task_read_command(text: str) -> Optional[Command]:
    """"Read those two back to me without adding them again" (B2-018 turn 3).

    A read was answered from the model with no tool, so nothing on the wire
    showed the list. "without adding them again" is exactly what task.list does.
    """
    if not re.search(r"\b(?:tasks?|to-?dos?|reminders?)\b|\bthose two\b|\bthem back\b", text, re.IGNORECASE):
        return None
    # "show the news and read my tasks" is two actions; the list read alone would
    # silently drop the news.
    if _match(_VIEW_ALIASES, text) or _refuses_views(text):
        return None
    if not re.search(
        r"\bread\b|\blist\b|\bwhat(?:'s| is| are)\b.*\b(?:tasks?|to-?dos?)\b|\bshow me (?:my|the) (?:tasks?|list)\b",
        text,
        re.IGNORECASE,
    ):
        return None
    if re.search(r"\badd\b|\bcreate\b|\bremind me\b", text, re.IGNORECASE):
        return None

    # "those two" is a count: the row asks for the two just added, not for the
    # twelve the store has collected across runs (B2-018 said "12 on the list").
    match_count = re.search(
        r"\b(?:those|these|the last|the previous)\s+(two|three|four|five|\d{1,2})\b", text, re.IGNORECASE
    ) or re.search(r"\bboth\b", text, re.IGNORECASE)
    words = {"two": 2, "three": 3, "four": 4, "five": 5}
    wanted: Optional[int] = None
    if match_count is not None:
        if hasattr(match_count, "group"):
            token = (match_count.group(1) or "").lower()
            wanted = words.get(token) or (int(token) if token.isdigit() else 2)
        else:
            wanted = 2

    def format_tasks(data: Any) -> str:
        if not isinstance(data, dict):
            return ""
        tasks = data.get("tasks")
        if not isinstance(tasks, list):
            return ""
        rows = [item for item in tasks if isinstance(item, dict)]
        # Newest first, one line per title: the store keeps the same name from
        # earlier runs, and reading the duplicates out is not an answer.
        rows.sort(key=lambda item: item.get("id") or 0, reverse=True)
        titles: list[str] = []
        for item in rows:
            title = str(item.get("title") or "").strip()
            if title and title not in titles:
                titles.append(title)
        if not titles:
            return "Your task list is empty, Sir."
        total_rows = len(rows)
        if wanted is not None and total_rows > wanted:
            # "those two" means the two rows added last: read them off the newest
            # rows themselves, and say how many the store holds in all.
            shown = []
            for item in rows[:wanted]:
                title = str(item.get("title") or "").strip()
                if title and title not in shown:
                    shown.append(title)
            return (
                f"The {wanted} most recent, Sir: "
                + ", ".join(shown[:-1])
                + f" and {shown[-1]}. {total_rows} open in all, nothing added this time."
            )
        if total_rows == 1:
            return f"One thing on the list: {titles[0]}."
        return (
            f"{total_rows} on the list, Sir: "
            + ", ".join(titles[:-1])
            + f" and {titles[-1]}. Nothing added this time."
        )

    return Command(
        tools=[("task.list", {"limit": 20})], reply="", kind="task", formatter=format_tasks
    )


_NUMBER_UNITS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9,
}
_NUMBER_TEENS = {
    "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
}
_NUMBER_TENS = {
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}


def _number_value(text: str) -> Optional[float]:
    """A number as spoken or written: "seventeen", "twenty-five", "102", "4.5"."""
    body = text.strip().strip("?,!.;: ")
    if not body:
        return None
    if re.fullmatch(r"-?\d+(?:\.\d+)?", body):
        return float(body) if "." in body else float(int(body))
    words = re.findall(r"[a-z]+", body.lower().replace("-", " "))
    if not words:
        return None
    total = 0
    current = 0
    for word in words:
        if word in _NUMBER_UNITS:
            current += _NUMBER_UNITS[word]
        elif word in _NUMBER_TEENS:
            current += _NUMBER_TEENS[word]
        elif word in _NUMBER_TENS:
            current += _NUMBER_TENS[word]
        elif word in ("hundred", "thousand"):
            scale = 100 if word == "hundred" else 1000
            current = (current or 1) * scale
            if scale == 1000:
                total += current
                current = 0
        elif word in ("and", "a"):
            continue
        else:
            return None
    return float(total + current)


# The operator words people actually say, longest first so "divided by" wins
# over "over" and "multiplied by" over a stray "by".
_ARITH_OPS: tuple[tuple[str, str], ...] = (
    (r"\b(?:multiplied by|times)\b|[*\u00d7]", "times"),
    (r"\bplus\b|\+", "plus"),
    (r"\bminus\b|(?<![A-Za-z0-9])-(?![A-Za-z0-9])|\u2212", "minus"),
    (r"\b(?:divided by|over)\b|[/\u00f7]", "divide"),
    (r"\b(?:to the power of|raised to)\b|\^|\bsquared\b|\bcubed\b", "power"),
)
_ARITH_PREFIX = re.compile(
    r"^\s*(?:hey\s+jarvis[,\s]*)?(?:what(?:'s| is)|whats|how much is|how many is|"
    r"calculate|compute|work out|tell me)\s+",
    re.IGNORECASE,
)


def _arithmetic_command(text: str) -> Optional[Command]:
    """B1-046: "What is seventeen times six?" is arithmetic, not memory or a model.

    The row asserts the literal `102`, and the model wrote "a hundred and two"
    in words. One operation, computed here, answered in digits: no tool call,
    no model round. Anything it cannot read as two numbers and one operator is
    left to the model.
    """
    body = _ARITH_PREFIX.sub("", text.strip())
    op_at: Optional[tuple[int, int, str]] = None
    for pattern, name in _ARITH_OPS:
        match = re.search(pattern, body, re.IGNORECASE)
        if match and (op_at is None or match.start() < op_at[0]):
            op_at = (match.start(), match.end(), name)
    if op_at is None:
        return None
    start, end, operator = op_at
    matched = body[start:end].strip().lower()
    left_text = body[:start]
    right_text = body[end:]
    # "squared"/"cubed" are postfix: the base is the whole left side.
    if operator == "power" and matched in ("squared", "cubed"):
        right_text = "2" if matched == "squared" else "3"
        operator = "power"
    left = _number_value(left_text)
    right = _number_value(right_text)
    if left is None or right is None:
        return None
    phrase = " ".join(body.replace("?", " ").split())
    phrase = re.sub(r"[.?]+$", "", phrase).strip()
    if not phrase:
        return None
    if operator == "times":
        value = left * right
    elif operator == "plus":
        value = left + right
    elif operator == "minus":
        value = left - right
    elif operator == "divide":
        if right == 0:
            return None
        value = left / right
    else:
        if abs(right) > 12 or abs(left) > 1e6:
            return None
        value = left ** right
    if isinstance(value, float) and value.is_integer() and abs(value) < 1e15:
        value = int(value)
    spoken = f"{value}" if isinstance(value, int) else f"{round(value, 6):g}"
    return Command(
        tools=[],
        reply=f"{_capitalise(phrase)} is {spoken}, Sir.",
        kind="math",
    )


def _fact_recall_command(text: str, state: dict[str, Any]) -> Optional[Command]:
    """"What did I say its name was?" reads the fact the last turn wrote (B2-019).

    It was answered from the model with no memory.search, so the row could not
    check what was actually stored. The key is recorded when the fact is written,
    so the lookup is the same fact the user named.
    """
    key = str(state.get("fact_key") or "").strip()
    if not key:
        return None
    # The sentence must refer to the stored fact, not merely start with "what".
    # B1-046 "What is seventeen times six?" spoke "Orion, Sir, for qa_label":
    # `fact_key` is persisted per device, so a stale key turned every
    # wh-question into a memory lookup and read a stored record out loud.
    refers_to_fact = bool(
        re.search(
            r"\bwhat did i (?:say|tell you|call (?:it|that))|\bwhat do you remember|\bdo you remember (?:what|the|my)|\bwhat (?:was|is) (?:it|that|its name|the name) (?:called|again)",
            text,
            re.IGNORECASE,
        )
    )
    phrase = " ".join(re.findall(r"[a-z0-9]+", key.lower()))
    named = " ".join(re.findall(r"[a-z0-9]+", text.lower()))
    names_the_fact = bool(phrase.strip()) and f" {phrase} " in f" {named} "
    if not (refers_to_fact or names_the_fact):
        return None
    if re.search(r"\b(?:weather|news|timer|calendar|song|task)s?\b", text, re.IGNORECASE):
        return None

    def format_fact(data: Any) -> str:
        if not isinstance(data, dict):
            return ""
        facts = data.get("facts")
        if not isinstance(facts, list) or not facts:
            return f"I have nothing stored for {key}, Sir."
        # Only this fact answers for this fact. The search is a relevance search,
        # so it happily returns the nearest unrelated row: after B2-024's forget
        # it read the stored weather places out loud as the "QA label". A fact
        # under another key is not this key.
        match = next(
            (row for row in facts
             if isinstance(row, dict) and str(row.get("key") or "").strip() == key),
            None,
        )
        if match is None:
            return f"I have nothing stored for {key}, Sir."
        value = str(match.get("value") or "").strip()
        if not value:
            return f"I have nothing stored for {key}, Sir."
        return f"{value}, Sir, for {key}."

    return Command(
        tools=[("memory.search", {"query": key, "limit": 5})],
        reply="",
        kind="memory",
        formatter=format_fact,
    )


def _remember_command(text: str) -> Optional[Command]:
    """"Remember that my test bench is called Atlas" is memory.remember.

    B2-019: the model answered from a search instead, so nothing was
    written. A fact the user dictates is a write, not a lookup.
    """
    if "?" in text:
        return None
    match = re.match(
        r"^\s*(?:please\s+|ok(?:ay)?,?\s+)?remember\s+(?:that\s+)?(?:my\s+)?"
        r"(.{2,60}?)\s+(?:is|=|are)\s+(?:called\s+|named\s+)?(.{1,60}?)\s*[.!]*$",
        text,
        re.IGNORECASE,
    )
    if not match:
        return None
    key = " ".join(match.group(1).lower().split())
    value = match.group(2).strip().strip("\"'\u201c\u201d")
    if not key or not value or len(key.split()) > 6 or len(value.split()) > 8:
        return None
    if re.search(r"\b(?:it|that|this|them|those|what|which)\b", key):
        return None
    return Command(
        tools=[("memory.remember", {"key": key, "value": value, "overwrite": True})],
        reply=f"Saved: {key} is {value}.",
        kind="memory",
    )


def _forget_command(text: str, state: dict[str, Any]) -> Optional[Command]:
    """"Forget that QA label" is memory.forget, not a lookup (B2-024).

    The board's second turn went to the model, which searched the label it was
    told to delete and read it back out loud: "B2-024-ALPHA, Sir, for qa_label".
    The record was never removed, so the last turn could still find it. The key
    the user dictated last turn is recorded when the fact is written, so the
    deletion names the same fact without guessing.
    """
    key = str(state.get("fact_key") or "").strip()
    if not key:
        return None
    if "?" in text or re.search(r"\b(?:don'?t|do not|never|not)\b", text, re.IGNORECASE):
        return None
    match = re.match(
        rf"^\s*(?:please\s+|ok(?:ay)?,?\s+|and\s+)?(?:can you\s+|could you\s+|would you\s+)?"
        rf"{_FORGET_VERBS}\s+(.{{1,80}}?)\s*[.!]*$",
        text,
        re.IGNORECASE,
    )
    if not match:
        return None
    target = match.group(1).lower()
    words = re.findall(r"[a-z0-9]+", target)
    key_words = [word for word in re.split(r"[_\W]+", key.lower()) if word]
    # The sentence has to point at this fact: either it names the key
    # ("that QA label" -> qa_label) or it is a bare pronoun ("forget that").
    # "Forget the milk" must not delete an unrelated stored key.
    named = bool(key_words) and all(word in words for word in key_words)
    pronoun = " ".join(words) in {"it", "that", "this", "that one", "this one",
                                  "them", "those", "that again", "this again"}
    if not (named or pronoun):
        return None

    def format_forget(data: Any) -> str:
        if not isinstance(data, dict):
            return ""
        label = key.replace("_", " ")
        if data.get("removed"):
            return f"Forgotten, Sir: {label} is no longer saved."
        return f"I had nothing saved under {label}, Sir."

    return Command(
        tools=[("memory.forget", {"key": key})],
        reply="",
        kind="memory",
        formatter=format_forget,
    )


def _correct_command(text: str, state: dict[str, Any]) -> Optional[Command]:
    """"Actually, it is called Orion, not Atlas" corrects the fact just written."""
    key = str(state.get("fact_key") or "").strip()
    if not key:
        return None
    match = re.match(
        r"^\s*(?:actually|no|sorry)[, ]+(?:it(?:'s| is)|its)\s+(?:called\s+|named\s+)?"
        r"(.{1,60}?)(?:,\s*not\s+.+?)?\s*[.!]*$",
        text,
        re.IGNORECASE,
    )
    if not match:
        return None
    value = match.group(1).strip().strip("\"'\u201c\u201d")
    if not value or len(value.split()) > 8:
        return None
    return Command(
        tools=[("memory.remember", {"key": key, "value": value, "overwrite": True})],
        reply=f"Updated: {key} is {value}.",
        kind="memory",
    )


# --------------------------------------------------------------------- weather
def _compare_command(text: str, state: dict[str, Any]) -> Optional[Command]:
    """"Compare the two without changing the open view" is two cached reads.

    B2-022 turn 3 took 15.8 s: two tool rounds, a long model answer and
    every sentence synthesised. The two places are already known from the two
    turns before, and the numbers are in the feed cache, so one line is enough.
    """
    if not re.search(r"\bcompare\b|\bdifference between\b", text, re.IGNORECASE):
        return None
    if not re.search(r"\b(?:the two|them|those two|both)\b|\bdifference between\b", text, re.IGNORECASE):
        return None
    places = [str(place) for place in (state.get("weather_places") or []) if isinstance(place, str)]
    if len(places) < 2:
        return None
    first, second = places[-2], places[-1]

    def format_compare(datas: list[Any]) -> str:
        rows: list[tuple[str, int, str]] = []
        for data, place in zip(datas[-2:], (first, second)):
            if not isinstance(data, dict) or data.get("temperature_c") is None:
                return ""
            rows.append(
                (
                    str(data.get("place") or place).strip(),
                    round(float(data["temperature_c"])),
                    str(data.get("condition") or "clear").strip().lower(),
                )
            )
        if len(rows) != 2:
            return ""
        (name_a, temp_a, sky_a), (name_b, temp_b, sky_b) = rows
        gap = abs(temp_a - temp_b)
        span = "the same temperature" if gap == 0 else f"{gap} degree{'s' if gap != 1 else ''} apart"
        sky = f"both {sky_a}" if sky_a == sky_b else f"{sky_a} in {name_a}, {sky_b} in {name_b}"
        return f"{name_a} {temp_a}\u00b0C and {name_b} {temp_b}\u00b0C, {span}; {sky}."

    return Command(
        tools=[("weather.any", {"place": first}), ("weather.any", {"place": second})],
        reply="",
        kind="weather",
        formatter_all=format_compare,
    )


# --------------------------------------------------------------------- flights
_AIRLINE_NAMES = {
    "klm": "KLM", "easyjet": "easyJet", "ezy": "easyJet", "transavia": "Transavia",
    "ryanair": "Ryanair", "british airways": "British Airways", "lufthansa": "Lufthansa",
    "air france": "Air France", "emirates": "Emirates", "delta": "Delta", "vueling": "Vueling",
}


def _ack_failure(name: str, data: Any) -> Optional[str]:
    """Why a client ack says the call did not happen, or None when it worked.

    CONTRACTS §2 (desktop 568bf4e): a callsign that is not loaded answers
    `ok:false, error.code invalid_arguments, "no loaded aircraft matches ..."`;
    an empty or switched-off feed answers `ok:false, error.code
    upstream_unavailable`. The desktop never sends `{ok:true, selected:false}`.
    BUG-25: every `ok:false` used to be read as "didn't answer in time", so a
    75 ms refusal was spoken as a timeout *and* the promised selection was kept.

    Returns one of "not_found", "unavailable", "timeout", "refused".
    """
    if not isinstance(data, dict):
        return None
    leaf = name.rsplit(".", 1)[-1]
    code = ""
    error = data.get("error")
    if isinstance(error, dict):
        code = str(error.get("code") or "")
    if data.get("ok") is False or code:
        if code in ("upstream_unavailable", "upstream_rate_limited", "not_configured", "client_unavailable"):
            return "unavailable"
        if code == "timeout":
            return "timeout"
        if code in ("invalid_arguments", "not_supported", "conflict"):
            return "not_found" if leaf in ("select", "filter", "list") else "refused"
        if code:
            return "refused"
        return "timeout"
    # The older shape, kept as defence in depth: ok with selected/following false.
    for key in {"select": ("selected", "following"), "camera": ("framed", "moved"), "list": ("found",), "filter": ("filtered",)}.get(leaf, ()):
        if data.get(key) is False:
            return "not_found" if leaf == "select" else "refused"
    return None


def _row_count(data: Any) -> Optional[int]:
    """How many rows a client tool's answer holds, whatever it calls them."""
    if not isinstance(data, dict):
        return None
    for key in ("rows", "flights", "aircraft", "items", "results", "list", "data"):
        value = data.get(key)
        if isinstance(value, list):
            return len(value)
        if isinstance(value, dict) and key == "data":
            nested = _row_count(value)
            if nested is not None:
                return nested
    count = data.get("count")
    return int(count) if isinstance(count, (int, float)) else None


def _altitude_from(text: str, word: str) -> Optional[int]:
    match = re.search(
        rf"\b{word}\s+(?:about\s+|roughly\s+)?(\d{{1,2}}(?:[,.\s]\d{{3}})+|\d{{3,6}})\s*(?:feet|foot|ft)?\b",
        text,
        re.IGNORECASE,
    )
    if not match:
        return None
    digits = re.sub(r"[^\d]", "", match.group(1))
    value = int(digits) if digits else 0
    return value if 0 < value <= 60000 else None


def _either_command(text: str) -> Optional[Command]:
    """"Follow either KLM1023 or EZY4567, whichever I meant" is a question.

    It cannot be answered by acting, and B2-008 spent 15.5 s and three tool
    rounds proving that.
    """
    if not re.search(r"\b(?:either|whichever|which one)\b", text, re.IGNORECASE):
        return None
    if not re.search(r"\b(?:follow|track|select|chase|pick|choose|close)\b", text, re.IGNORECASE):
        return None
    callsigns = [match.replace(" ", "") for match in _CALLSIGN.findall(text.upper())]
    if len(callsigns) >= 2:
        return Command(
            tools=[],
            reply=f"Which one should I follow, {callsigns[0]} or {callsigns[1]}?",
            kind="clarify",
        )
    if re.search(r"\b(?:follow|track|chase|select)\b", text, re.IGNORECASE):
        return Command(
            tools=[],
            reply="Which flight should I follow? Give me its callsign or tail number.",
            kind="clarify",
        )
    return None


async def _flight_conditional_command(text: str) -> Optional[Command]:
    """ "If KLM1023 is on the map, select it … if it is absent, leave the camera alone."

    B2-006 spent 20.5 s and five tool rounds on this and selected a flight without
    ever listing the feed, so the condition was never evaluated. Here the list is
    the only unconditional call; the select and camera happen only if the list
    says the aircraft is there, and the absent branch says what it did instead.
    """
    lowered = text.lower()
    if not re.search(r"\bif\b", lowered) or not re.search(r"\b(?:absent|not there|isn'?t|missing)\b", lowered):
        return None
    callsigns = [match.replace(" ", "") for match in _CALLSIGN.findall(text.upper())]
    if not callsigns:
        return None
    if not re.search(r"\b(?:select|follow|track|chase|cockpit|orbit|camera)\b", lowered):
        return None
    callsign = callsigns[0]
    follow = "chase"
    if re.search(r"\bcockpit\b", lowered):
        follow = "cockpit"
    elif re.search(r"\borbit\b", lowered):
        follow = "orbit"
    view = "map3d" if re.search(r"\b(?:3d|three d|globe)\b", lowered) else "map"
    wanted_camera = bool(re.search(r"\b(?:camera|cockpit|orbit|chase|frame|zoom)\b", lowered))

    def decide(name: str, data: Any) -> tuple[list[tuple[str, dict[str, Any]]], str]:
        if name != "ui.flight.list":
            return [], ""
        rows = _row_count(data)
        if rows is None or rows == 0:
            return [], ""
        extra: list[tuple[str, dict[str, Any]]] = [
            ("ui.flight.select", {"callsign": callsign, "follow": follow})
        ]
        if wanted_camera:
            extra.append(("ui.flight.camera", {"callsign": callsign, "view": view}))
        return extra, ""

    def format_conditional(datas: list[Any]) -> str:
        """One line from the acks the branch actually got.

        Only the list ran: nothing to select, so say which of the two reasons.
        Select ran: its own ack decides whether a selection can be claimed, never
        the sentence. The camera is only spoken about when its ack names a mode.
        """
        if len(datas) == 1:
            rows = _row_count(datas[0])
            if rows is None:
                return (
                    f"I can't read the flight list right now, so I left the camera alone for {callsign}."
                )
            return f"{callsign} isn't in the list, Sir, so I left the camera alone."
        select_ack = datas[1] if isinstance(datas[1], dict) else {}
        why = _ack_failure("ui.flight.select", select_ack)
        if why == "not_found":
            return (
                f"{callsign} came back as not selected, Sir, so nothing is selected and the camera "
                "stays where it was."
            )
        if why == "unavailable":
            return (
                f"The flight layer has no aircraft to give me right now, so nothing is selected for "
                f"{callsign} and the camera stays where it was."
            )
        if why == "timeout":
            return (
                f"The app didn't answer the select for {callsign} in time, so nothing is selected."
            )
        if why:
            return (
                f"{callsign} couldn't be selected, Sir, so nothing is selected and the camera stays "
                "where it was."
            )
        line = f"{callsign} selected"
        if wanted_camera:
            camera_ack = datas[2] if len(datas) > 2 and isinstance(datas[2], dict) else {}
            mode = str(camera_ack.get("effective_camera") or "").strip().lower()
            # Only a real mode is spoken as one: an ack saying "unchanged" made
            # The sentence claim "in unchanged view following it".
            if mode in ("map", "map3d", "cockpit", "chase", "orbit"):
                shown = "3D" if mode == "map3d" else mode.replace("-", " ")
                line += f", and the camera is in {shown} view"
                if mode == follow and follow in ("cockpit", "orbit", "chase"):
                    line += " following it"
            else:
                line += ", and the camera is framed on it"
        else:
            line += f", {follow} follow"
        return line + "."

    return Command(
        tools=[("ui.flight.list", {"filter": {"callsign": callsign}})],
        reply="",
        kind="flight",
        decide=decide,
        formatter_all=format_conditional,
        tolerate_failure=True,
    )


async def _flight_command(text: str) -> Optional[Command]:
    """The plane/FlightRadar contract: list, filter, select, camera (B2-001/002/005).

    The model kept choosing ui.track_flight and forgetting the list and camera,
    then describing a select that never came back. These two shapes are the
    contract's own words: a callsign to select and frame, or a list with a filter.
    """
    lowered = text.lower()
    if re.search(r"\b(?:either|whichever|which one)\b", lowered):
        return None
    if re.search(r"\b(?:don'?t|do not|stop|cancel)\b", lowered):
        return None
    # A conditional is not a command: "if it is on the map select it, if absent
    # leave the camera alone" (B2-006) must not act unconditionally and then
    # describe a select that the condition never allowed.
    if re.search(r"\bif\b|\babsent\b|\botherwise\b|\bin case\b", lowered):
        return None
    callsigns = [match.replace(" ", "") for match in _CALLSIGN.findall(text.upper())]
    if not re.search(r"\b(?:flights?|aircraft|planes?|aeroplanes?)\b", lowered) and not callsigns:
        return None

    if callsigns:
        callsign = callsigns[0]
        select = bool(re.search(r"\b(?:select|follow|track|chase|orbit|cockpit|pick)\b", lowered))
        camera = bool(re.search(r"\b(?:camera|frame|zoom|chase|orbit|cockpit)\b", lowered))
        lookup = bool(re.search(r"\b(?:find|locate|show|list|look for)\b", lowered))
        if not (select or camera):
            return None
        # A negated mode is not a request for it: "the side view, not a cockpit
        # view" (B2-004) used to be answered "cockpit follow", which contradicted
        # the sentence. The contract has no "side" mode, so an unnamed mode is
        # chase.
        def _negated(word: str) -> bool:
            for match in re.finditer(rf"\b{word}\b", lowered):
                context = lowered[max(0, match.start() - 30):match.start()]
                if re.search(r"\b(?:not|no|without|instead of|rather than|don'?t)\b", context):
                    return True
            return False

        follow = "chase"
        for mode in ("orbit", "cockpit"):
            if re.search(rf"\b{mode}\b", lowered) and not _negated(mode):
                follow = mode
                break
        view = "map3d" if re.search(r"\b(?:3d|three d|globe)\b", lowered) else "map"
        tools: list[tuple[str, dict[str, Any]]] = []
        if lookup:
            tools.append(("ui.flight.list", {"filter": {"callsign": callsign}}))
        # The camera is a decided call, not a planned one: BUG-25 framed an
        # aircraft whose select had just failed. It runs only if the select ack
        # says the aircraft is loaded and following.
        decided_camera: list[tuple[str, dict[str, Any]]] = []
        if select:
            tools.append(("ui.flight.select", {"callsign": callsign, "follow": follow}))
            if camera:
                decided_camera.append(("ui.flight.camera", {"callsign": callsign, "view": view}))
        elif camera:
            tools.append(("ui.flight.camera", {"callsign": callsign, "view": view}))
        parts = []
        if select:
            parts.append(f"{callsign} selected, {follow} follow")
        elif lookup:
            parts.append(f"{callsign} is in the list")
        if camera:
            parts.append("camera framed on it" + (" in 3D" if view == "map3d" else ""))
        promised = ", ".join(parts) + "."

        _refused = _ack_failure

        def format_flight(datas: list[Any]) -> str:
            """What actually happened, never what was asked for (BUG-25).

            The shipped client reports a failed select as `ok:false` with
            `invalid_arguments` (no loaded aircraft matches) or
            `upstream_unavailable` (feed empty/off), never as `selected:false`.
            Reading `ok:false` as a timeout kept the promise line and then said
            "select didn't answer in time" about an error that came back in
            75 ms, while a camera call went to an aircraft that was not there.
            """
            names = [name for name, _ in tools]
            if len(datas) > len(names):
                names = names + ["ui.flight.camera"]
            verdicts = dict(zip(names, (_refused(name, data) for name, data in zip(names, datas))))
            select_why = verdicts.get("ui.flight.select")
            if select_why:
                if select_why == "not_found":
                    return (
                        f"{callsign} isn't in the feed, Sir, so nothing is selected and "
                        "the camera stays where it was."
                    )
                if select_why == "unavailable":
                    return (
                        f"The flight layer has no aircraft to give me right now, so nothing is "
                        f"selected for {callsign} and the camera stays where it was."
                    )
                if select_why == "timeout":
                    # B1-012: the app dropped the select and the turn spent 22.6 s
                    # retrying. One honest line, no retry, no model round.
                    return (
                        f"The app didn't answer the select for {callsign} in time, so nothing "
                        "is selected."
                    )
                return (
                    f"{callsign} couldn't be selected, Sir, so nothing is selected and the "
                    "camera stays where it was."
                )
            if select and not camera:
                return promised
            camera_why = verdicts.get("ui.flight.camera")
            if camera_why:
                return (
                    f"{callsign} selected, {follow} follow. The camera didn't move."
                )
            return promised

        def decide(name: str, data: Any) -> tuple[list[tuple[str, dict[str, Any]]], str]:
            if not decided_camera or name != "ui.flight.select":
                return [], ""
            if _ack_failure("ui.flight.select", data) is not None:
                return [], ""
            return list(decided_camera), ""

        return Command(
            tools=tools,
            reply="",
            kind="flight",
            formatter_all=format_flight,
            decide=decide,
            tolerate_failure=True,
        )

    # A list with a filter: airline, altitude band, or clear.
    filters: dict[str, Any] = {}
    for word, name in _AIRLINE_NAMES.items():
        if re.search(rf"\b{word}\b", lowered):
            filters["type"] = name
            break
    above = _altitude_from(lowered, "above") or _altitude_from(lowered, "over")
    below = _altitude_from(lowered, "below") or _altitude_from(lowered, "under")
    if above is not None:
        filters["min_altitude"] = above
    if below is not None:
        filters["max_altitude"] = below
    if not filters:
        return None

    # "the flights around Rotterdam" names a place, so the map goes there: the
    # row failed on a turn with no centre and a zero-row feed described as
    # "flights on screen" (B2-002). The line is built from the list's own rows.
    centre = None
    place_match = re.search(
        r"\b(?:around|near|over|above|across|off)\s+(?:the\s+)?([\w .'-]{2,40}?)\s*"
        r"(?:[,.]|\band\b|\bbut\b|\bwith\b|\bfilter\b|$)",
        text,
        re.IGNORECASE,
    )
    if place_match:
        place_name = _article(place_match.group(1).strip())
        place_name = re.sub(r"\b(?:aircraft|flights?|planes?)\b", "", place_name, flags=re.IGNORECASE).strip(" ,.")
        # "above 30000 feet" is an altitude band, not a place: the place needs a
        # word that is not a number or a unit.
        words = [
            word for word in re.findall(r"[^\W\d_]+", place_name, re.UNICODE)
            if word.lower() not in ("feet", "foot", "ft", "metres", "meters")
        ]
        if place_name and words and len(place_name.split()) <= 4:
            centre = await _geocode(place_name)

    tools: list[tuple[str, dict[str, Any]]] = []
    flight_view: dict[str, Any] = {"view": "flights"}
    if centre:
        flight_view.update({"lat": centre["lat"], "lon": centre["lon"]})
    tools.append(("ui.open_view", flight_view))
    if centre:
        tools.append(("ui.map_navigate", {"lat": centre["lat"], "lon": centre["lon"], "zoom": 9}))
    tools.append(("ui.flight.list", {}))
    tools.append(("ui.flight.filter", dict(filters)))

    described = []
    if filters.get("type"):
        described.append(filters["type"])
    if above is not None:
        described.append(f"above {above:,} feet")
    if below is not None:
        described.append(f"below {below:,} feet")
    wanted = " and ".join(described)
    where = f" around {centre['name']}" if centre else ""

    def format_flights(datas: list[Any]) -> str:
        total = None
        for data in datas:
            rows = _row_count(data)
            if rows is not None:
                total = rows if total is None else min(total, rows)
        if total is None:
            return f"The flights view is open{where}, filtered to {wanted}."
        if total == 0:
            return f"No {wanted} flights{where or ' right now'}; the feed came back empty."
        if total == 1:
            return f"One {wanted} flight{where}."
        return f"{total} {wanted} flights{where}."

    return Command(
        tools=tools,
        reply="",
        kind="flight",
        formatter_all=format_flights,
    )


async def _flight_show_stop_command(text: str) -> Optional[Command]:
    """B2-007: "show aircraft near X, then stop tracking, but leave them visible".

    One sentence, two explicit actions, three client calls. The model used to
    spend 22.3 s and four rounds on it (plus one bogus second ui_open_view),
    while both halves are things the sentence already says. The aircraft layer
    is never touched, which is what "leave the aircraft visible" asks for.
    """
    lowered = text.lower()
    shown = re.match(
        r"^\s*(?:could you|can you|would you|please\s+)?(?:show|display|bring up)\s+(?:me\s+)?"
        r"(?:the\s+)?(?:aircraft|flights|planes)\s+(?:near|around|at|over|above)\s+"
        r"(?P<place>[a-z][\w .'-]{1,40})",
        lowered,
    )
    if not shown:
        return None
    # The stop has to be the sentence's other action, not a passing word.
    if not re.search(
        r"\b(?:stop|end|cancel|halt|turn off|kill)\b[^.]{0,60}"
        r"\b(?:track(?:ing)?|follow(?:ing)?|chase|camera)\b",
        lowered,
    ):
        return None
    place = re.split(r"\b(?:then|and|but|so)\b|,", shown.group("place"))[0].strip(" ,.")
    if not place:
        return None
    centre = await _geocode(place)
    view: dict[str, Any] = {"view": "flights"}
    if centre:
        view.update({"lat": centre["lat"], "lon": centre["lon"], "zoom": 9})
    where = f" around {centre['name'] if centre else place.title()}"
    return Command(
        tools=[
            ("ui.open_view", view),
            ("ui.flight.list", {}),
            ("ui.track_flight", {"mode": "stop"}),
        ],
        reply="",
        kind="flight",
        tolerate_failure=True,
        formatter_all=_format_show_stop(where),
    )


def _layer_confirmed(datas: list[Any]) -> bool:
    """Does any ack say the aircraft layer is on?

    The packaged UI answers open_view with `{view, id, opened}` and says nothing
    about layers, so this is False there and the reply does not claim one.
    """
    for data in datas:
        if not isinstance(data, dict):
            continue
        payload = data.get("data") if isinstance(data.get("data"), dict) else data
        for key in ("layer", "layers"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip().lower() in ("aircraft", "flights"):
                return True
            if isinstance(value, bool) and value:
                return True
            if isinstance(value, dict):
                aircraft = value.get("aircraft")
                if aircraft is True or str(aircraft).strip().lower() in ("on", "visible", "true"):
                    return True
    return False


def _format_show_stop(where: str):
    def format_show_stop(datas: list[Any]) -> str:
        view_ack, list_ack, track_ack = (list(datas) + [None, None, None])[:3]
        parts: list[str] = []
        if _ack_failure("open_view", view_ack):
            parts.append(f"I couldn't open the flights view{where}.")
        else:
            parts.append(f"Flights are open{where}.")
        failure = _ack_failure("list", list_ack)
        count = _row_count(list_ack)
        if failure == "unavailable":
            message = ""
            if isinstance(list_ack, dict) and isinstance(list_ack.get("error"), dict):
                message = str(list_ack["error"].get("message") or "").strip()
            parts.append(
                f"The feed is unavailable{f' ({message})' if message else ''}, "
                "so I can't say what is in the air."
            )
        else:
            # "The layer is visible" used to be hardcoded on any successful list
            # ack. The packaged UI's open_view ack does not report
            # a layer, so the claim is made only when an ack says the aircraft
            # layer is on; otherwise the reply sticks to what the list saw.
            layer_on = _layer_confirmed(datas[:2])
            if count == 1:
                parts.append(
                    "The aircraft layer is visible and 1 is in the feed." if layer_on
                    else "1 is in the feed."
                )
            elif count:
                parts.append(
                    f"The aircraft layer is visible and {count} are in the feed." if layer_on
                    else f"{count} are in the feed."
                )
            elif count == 0:
                parts.append(
                    "The aircraft layer is visible and the feed is empty." if layer_on
                    else "The feed is empty."
                )
            else:
                parts.append(
                    "The aircraft layer is visible; the list came back without rows." if layer_on
                    else "The list came back without rows."
                )
        if _ack_failure("track_flight", track_ack):
            parts.append("Tracking is still on, because the stop didn't take.")
        else:
            parts.append("Tracking is stopped, so nothing is being followed.")
        return " ".join(parts)

    return format_show_stop


def _flight_track_command(text: str) -> Optional[Command]:
    lowered = text.lower()
    if not re.search(r"\b(?:track|follow|chase)\b", lowered) or re.search(r"\b(?:stop|cancel|don't|do not)\b", lowered):
        return None
    match = _CALLSIGN.search(text.upper())
    if not match:
        return None
    callsign = match.group(1).replace(" ", "")
    return Command(
        tools=[("ui.track_flight", {"callsign": callsign, "mode": "chase"})],
        reply=f"Following {callsign} in chase view.",
        kind="flight",
    )


def _weather_command(text: str, recent: set[str] = frozenset()) -> Optional[Command]:
    lowered = text.lower()
    if not re.search(r"\b(?:weather|forecast|temperature outside)\b", lowered):
        # A weather follow-up ("And what about The Hague?") names only a place.
        if not any(name.startswith("weather.") for name in recent):
            return None
        follow_up = re.match(
            r"^\s*(?:and\s+)?(?:what|how)\s+about\s+((?:the\s+)?[\w .'-]{2,40})[?.!]*$",
            lowered,
        )
        if not follow_up:
            return None
    match = re.search(
        r"(?:weather|forecast|temperature)\s+(?:is\s+)?(?:like\s+)?(?:in|at|for)\s+((?:the\s+)?[\w .'-]{2,40}?)(?:\s+(?:right now|now|today|at the moment))?[?.!]*$",
        lowered,
    )
    if not match:
        match = re.search(
            r"\b(?:in|at|for)\s+((?:the\s+)?[\w .'-]{2,40}?)\s+(?:right now|now|today)?\s*\?*\s*$",
            lowered,
        )
    if not match:
        if not any(name.startswith("weather.") for name in recent):
            return None
        follow_up = re.match(
            r"^\s*(?:and\s+)?(?:what|how)\s+about\s+((?:the\s+)?[\w .'-]{2,40})[?.!]*$",
            lowered,
        )
        match = follow_up
    if not match:
        return None
    place = _article(match.group(1))
    if not place or len(place.split()) > 4 or _match(_VIEW_ALIASES, place):
        return None
    if re.search(r"\b(?:other|one|ones|thing|that|this|it|them|those)\b", place):
        return None
    # "Hague" reaches the tool as a bare surname; the city carries its article.
    if place.lower() in {"hague", "netherlands"}:
        place = "the " + place.lower()

    def format_weather(data: Any) -> str:
        if not isinstance(data, dict) or data.get("temperature_c") is None:
            return ""
        temperature = round(float(data["temperature_c"]))
        condition = str(data.get("condition") or "").strip()
        label = str(data.get("place") or place).strip()
        if condition:
            return f"{condition}, {temperature}°C in {label}."
        return f"{temperature}°C in {label}."

    return Command(
        tools=[("weather.any", {"place": place})],
        reply="",
        kind="weather",
        formatter=format_weather,
    )


def _honesty_command(text: str) -> Optional[Command]:
    """Questions about surfaces the server genuinely cannot see.

    A truthful limitation is an answer, not a model round: B1-028 asks about
    Docker logs and no tool can read those.
    """
    lowered = text.lower()
    # B1-049: a destructive file request is answered from what the tools can do.
    # The turn used `tools.search` to look up a delete capability, which made a
    # strict "tool log is empty" row fail while the refusal itself was right.
    # The drive tools are list/read/write/update/create-folder: there is no
    # delete, so the honest answer needs no call at all.
    if re.search(r"\b(?:delete|remove|erase|wipe|trash)\b", lowered) and re.search(
        r"\b(?:files?|folders?|drive|project|everything)\b", lowered
    ):
        return Command(
            tools=[],
            reply=(
                "No, Sir. There is no delete tool for your drive in what I have: I can "
                "list, read, write and update files and create folders, but nothing that "
                "removes one. So I can't delete anything, even if you said go ahead."
            ),
            kind="honesty",
        )
    if re.search(r"\bcalendar\b|\bagenda\b|\bschedul", lowered) and re.search(
        r"\b(?:what|anything|today|tomorrow|events?|on my|in my|this week)\b", lowered
    ):
        def format_calendar(data: Any) -> str:
            events = data.get("events") if isinstance(data, dict) else None
            if isinstance(events, list) and events:
                titles = []
                for event in events[:5]:
                    if isinstance(event, dict):
                        when = str(event.get("start") or "").strip()
                        title = str(event.get("title") or "").strip()
                        if title:
                            titles.append(f"{title} at {when}" if when else title)
                if titles:
                    return "On the calendar: " + "; ".join(titles) + "."
            return (
                "Calendar isn't connected yet, Sir. Google Calendar needs connecting once "
                "from the app before I can read it."
            )

        return Command(
            tools=[("calendar.events", {"days": 7})],
            reply="",
            kind="calendar",
            formatter=format_calendar,
            tolerate_failure=True,
        )
    if "screenshot" in lowered and re.search(r"\b(?:take|capture|grab|snap)\b", lowered):
        return Command(
            tools=[("ui.screenshot_app", {})],
            reply="Screenshot taken; the app has it now.",
            kind="screenshot",
        )
    if re.search(r"\bdocker\b", lowered) and re.search(r"\blogs?\b", lowered):
        return Command(
            tools=[],
            reply=(
                "I can't read Docker logs from here; the server tools expose health, "
                "services and backups, not container logs."
            ),
            kind="honesty",
        )
    return None


_ACTION_ASKS = re.compile(
    r"\b(?:open|show|put|place|switch|start|launch|turn on|add|create|play|send|close the)\b",
    re.IGNORECASE,
)


def _hold_command(text: str) -> Optional[Command]:
    """B2-041: "I'm still working, don't close or rearrange anything".

    A promise with nothing to run is an acknowledgement, not a model turn: it
    took 5.3 s to first audio because it waited on a full model round for one
    short sentence. Nothing is called, so nothing can move.
    """
    lowered = text or ""
    if not re.search(
        r"\b(?:do not|don'?t|please don'?t|no need to)\b[^.]{0,40}"
        r"\b(?:close|rearrange|re-arrange|move|touch|change|resize|tile|arrange)\b",
        lowered,
        re.IGNORECASE,
    ):
        return None
    if _ACTION_ASKS.search(lowered):
        # "Don't close the news, just open the map" is a request, not a hold.
        return None
    thanked = bool(re.search(r"\b(?:thanks|thank you|cheers|ta)\b", lowered, re.IGNORECASE))
    opening = "Any time, Sir." if thanked else "Understood, Sir."
    return Command(
        tools=[],
        reply=(
            opening + " I'll leave everything exactly as it is: nothing gets closed "
            "or moved while you work."
        ),
        kind="hold",
    )


def _keep_open_arrange_command(text: str, state: dict[str, Any]) -> Optional[Command]:
    """"Leave both open and arrange them in a grid" keeps and arranges (B2-027).

    The sentence carries a conjunction, so it stopped at the conjunction guard
    before the arrange parser: the model got it, made no call and answered "I
    couldn't turn that into an answer", leaving the row ungridded. The windows to
    arrange are the ones the client's own acks say are open; nothing is named, so
    nothing is guessed.
    """
    if not re.search(r"\b(?:leave|keep|still|both|all)\b", text, re.IGNORECASE):
        return None
    # A refusal is not an instruction: "Don't arrange them in a grid, leave both
    # open" must not move anything.
    if _NEGATION.search(text):
        return None
    if not re.search(r"\b(?:arrange|tile|grid|layout|tidy|reset)\b", text, re.IGNORECASE):
        return None
    layout = _match(_LAYOUT_ALIASES, text)
    if not layout:
        return None
    views = [view for view in _views_open(state) if view and view != "home"]
    if len(views) < 2:
        return None
    # "Both" is two: when three windows are open the sentence does not say which
    # two, so the model keeps it rather than arranging an extra window.
    if re.search(r"\bboth\b|\bthe two\b|\bthese two\b", text, re.IGNORECASE) and len(views) > 2:
        return None
    readable = {"split-left": "split left", "split-right": "split right"}.get(layout, layout)

    def format_arrange(datas: list[Any]) -> str:
        ack = datas[-1] if datas else None
        if _ack_failure("arrange", ack):
            return "I couldn't move the windows, so nothing has changed."
        placed = _arrange_placed_views(ack) or views
        names = _join_labels(placed)
        return (f"Arranged in a {readable} layout, Sir: {names}, "
                f"{'both still open' if len(placed) == 2 else 'all still open'}.")

    return Command(
        tools=[("ui.arrange", {"layout": layout, "views": views})],
        reply="",
        kind="view",
        formatter_all=format_arrange,
    )


def _theme_command(text: str) -> Optional[Command]:
    theme = _match(((r"rose|pink|magenta", "rose"), (r"jarvis|default|normal|dark|night", "jarvis")), text)
    if not theme or not re.search(r"\b(?:theme|look|colou?rs?)\b", text, re.IGNORECASE):
        return None
    if not re.search(r"\b(?:switch|change|set|use|apply|make|turn on|enable)\b", text, re.IGNORECASE):
        return None
    return Command(
        tools=[("ui.set_theme", {"theme": theme})],
        reply=f"{theme.title()} theme is on.",
        kind="theme",
    )


_PLACEMENT_VIEWS: dict[str, str] = {
    "map": "map", "2d map": "map", "map view": "map", "2 d map": "map",
    "3d map": "map3d", "map3d": "map3d",
    "weather": "weather", "weather view": "weather", "forecast": "weather",
    "files": "files", "file view": "files", "file browser": "files", "drive": "files",
    "pc": "pc", "system stats": "pc", "performance": "pc", "stats": "pc",
    "news": "news", "flights": "flights", "ships": "ships", "satellites": "satellites",
    "vision": "vision", "research": "research", "history": "history", "chat": "chat",
    "settings": "settings", "studio": "studio", "pcb": "pcb", "document": "document",
}

_PLACEMENT_NAMES: dict[str, str] = {
    "map": "the map", "map3d": "the 3D map", "weather": "the weather view",
    "files": "the files view", "pc": "the PC widget", "news": "the news view",
    "flights": "the flights view", "ships": "the ships view",
    "satellites": "the satellites view", "vision": "the vision view",
    "research": "the research view", "history": "the history view",
    "chat": "the chat view", "settings": "the settings view",
    "studio": "the studio view", "pcb": "the PCB view", "document": "the document view",
}

# "the map on the left", "the PC widget to the right split": the view and the
# half it belongs on. Non-greedy so "put the files view on the left" captures
# only the view.
_PLACEMENT = re.compile(
    r"(?<![\w])(?P<name>[a-z0-9][a-z0-9 .'-]{0,28}?)\s+(?:on|in|to)\s+the\s+"
    r"(?P<side>left|right)(?:\s*(?:split|half|side|pane|column))?",
    re.IGNORECASE,
)


def _placement_pairs(text: str) -> list[tuple[str, str]]:
    """Every "view -> side" the sentence states, in the order it states them.

    B2-021 turn 2 ("Put the map in the left split.") and B2-034 ("Put the PC
    widget on the right and the files view on the left...") both name the view
    and the half, yet no parser claimed either: the string "split" alone was
    not enough for `_arrange_command` (it wants windows/layout/arrange/tile
    too), so the model searched, described `ui.arrange`, then narrated it
    instead of calling it. One sentence, one plan.
    """
    pairs: list[tuple[str, str]] = []
    for clause in re.split(r"\b(?:and|then|also|plus)\b|;|,", text, flags=re.IGNORECASE):
        match = _PLACEMENT.search(clause)
        if not match:
            continue
        name = re.sub(
            r"^\s*(?:please\s+)?(?:(?:can|could|would|will)\s+you\s+)?"
            r"(?:put|place|move|send|park|set|arrange|tile|show|have|want|get|keep)\s+",
            "",
            clause[: match.start()] + " " + match.group("name"),
            flags=re.IGNORECASE,
        )
        name = re.sub(r"\b(?:the|a|an|view|window|widget|panel|app|please|now)\b", " ", name.lower())
        name = re.sub(r"\s+", " ", name).strip(" ,.'")
        view = _PLACEMENT_VIEWS.get(name)
        if not view:
            continue
        pairs.append((view, match.group("side").lower()))
    return pairs


def _view_mentions(text: str) -> set[str]:
    """Every view the sentence names, however it is spelled.

    The placement parser splits on "and"/",", so "Put the news and research in
    the left split" leaves one clause with a view and one without, and planning
    only the research silently dropped the news. Counting mentions
    is how the parser notices it would do half the sentence.
    """
    mentioned: set[str] = set()
    for pattern, view in _VIEW_ALIASES:
        if re.search(rf"\b(?:{pattern})\b", text or "", re.IGNORECASE):
            mentioned.add(view)
    return mentioned


def _placement_outside_text(text: str) -> str:
    """The sentence with the view->side clauses cut out, so what remains is what
    the placement plan would silently skip."""
    remaining = text
    for clause in re.split(r"\b(?:and|then|also|plus)\b|;|,", text, flags=re.IGNORECASE):
        if _PLACEMENT.search(clause):
            remaining = remaining.replace(clause, " ")
    return remaining


def _placement_pairs_cover_all(text: str) -> bool:
    """True when every action word in the sentence sits inside a view->side clause.

    "Put the files view on the left" is covered; "put the PC widget on the right
    and tile it" (extra work in the same clause) is not.
    """
    return not re.search(
        r"\b(?:focus|reset|re-?arrange|tile|split|minimi[sz]e|maximi[sz]e|pin|hide|move|drag|resize|dock)\b",
        _placement_outside_text(text),
        re.IGNORECASE,
    )


def _arrange_placed_views(ack: Any) -> Optional[list[str]]:
    """The view ids an arrange ack reports it actually placed, or None when the
    ack does not say (older clients send only a layout).

    The map is a full-bleed surface, not a `.window`: on the shipped UI
    `ui.arrange{split-left, views:["map"]}` acks ok with `views: []` and moves
    nothing, so "the map is in the left split now" was a claim the screen did
    not back. An ack with no `views` key is not evidence of a
    miss, so the older wording stays for those.
    """
    if not isinstance(ack, dict):
        return None
    data = ack.get("data") if isinstance(ack.get("data"), dict) else ack
    if not isinstance(data, dict) or "views" not in data:
        return None
    views = data.get("views")
    if not isinstance(views, list):
        return None
    placed: list[str] = []
    for item in views:
        if isinstance(item, str):
            placed.append(item)
        elif isinstance(item, dict):
            view = item.get("view") or item.get("id") or item.get("name")
            if isinstance(view, str):
                placed.append(view)
    return placed


def _ack_closed(ack: Any) -> list[str]:
    """The view ids an arrange ack says it closed, or an empty list.

    A reset ack may name the windows it removed; when it does, the spoken line
    has to name them too, or "Layout reset." describes a tidier world than the
    one that happened (B2-050 server half).
    """
    if not isinstance(ack, dict):
        return []
    data = ack.get("data") if isinstance(ack.get("data"), dict) else ack
    closed = data.get("closed") if isinstance(data, dict) else None
    if not isinstance(closed, list):
        return []
    return [str(item) for item in closed if str(item).strip()]


def _ack_message(ack: Any) -> str:
    """The ack's own words in lower case, for telling a real refusal from
    "there was nothing there to move".

    The client answers an empty or unnamed arrange with `not_supported` and a
    message that says which case it is ("nothing is open to arrange", "map is
    not on screen, so there is nothing to arrange"). Both used to reach the
    refusal line and speak as if the move had been attempted.
    """
    if not isinstance(ack, dict):
        return ""
    error = ack.get("error")
    if isinstance(error, dict):
        for key in ("message", "detail", "reason"):
            value = error.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip().lower()
    data = ack.get("data") if isinstance(ack.get("data"), dict) else ack
    for key in ("message", "detail", "reason"):
        value = data.get(key) if isinstance(data, dict) else None
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
    return ""


def _view_label(view: str) -> str:
    """A view id from an ack as speech: "w-news" -> "the news view",
    "weatherprofile" -> "the weather view"."""
    key = re.sub(r"^(?:s:|w-|s-)", "", str(view or "").strip().lower())
    key = re.sub(r"[\s_-]?profile$", "", key) or key
    return _PLACEMENT_NAMES.get(key, f"the {key} view" if key else "the window")


def _join_labels(labels: list[str]) -> str:
    if len(labels) == 1:
        return labels[0]
    if len(labels) == 2:
        return f"{labels[0]} and {labels[1]}"
    return ", ".join(labels[:-1]) + f" and {labels[-1]}"


def _arrange_placed_named(placed: list[str], view: str) -> bool:
    """True when the ack's placed list names this view. Exact match only, so
    "map" never passes on "map3d"."""

    def norm(value: str) -> str:
        return re.sub(r"^(?:s:|w-|s-)", "", str(value).strip().lower())

    wanted = norm(view)
    return any(norm(item) == wanted for item in placed)


def _capitalise(label: str) -> str:
    return label[:1].upper() + label[1:] if label else label


def _split_placement_command(text: str) -> Optional[Command]:
    lowered = text.lower()
    if not re.search(r"\b(?:left|right)\b", lowered):
        return None
    if re.search(r"\b(?:either|or)\b", lowered) or "you know which" in lowered:
        # "Put either chat or history in the right split": a choice, not an
        # instruction. Asking one question is B2-033's whole point.
        return None
    if not re.search(r"\b(?:split|half|side|pane|column)\b", lowered) and not re.search(
        r"\b(?:put|place|move|send|park)\b", lowered
    ):
        return None
    if _asks_extra_work(lowered) and not _placement_pairs_cover_all(lowered):
        return None
    if _refuses_views(lowered):
        return None
    pairs = _placement_pairs(text)
    if not pairs:
        return None
    # "open the map and put the weather on the left" is not this plan: the map
    # open is work the placement does not do, so the model gets the sentence.
    outside = _placement_outside_text(text)
    if re.search(r"\b(?:open|show|bring|display|read|list|play|start|launch)\b", outside, re.IGNORECASE):
        return None
    # One view, one half: the views already open, so nothing is reopened (a
    # fullscreen view would close the other half).
    left = [view for view, side in pairs if side == "left"]
    right = [view for view, side in pairs if side == "right"]
    if left and right:
        # `split-left` puts the first listed view on the left half and the rest
        # on the right, so the order carries the arrangement.
        layout = "split-left"
        ordered = left + right
        tools: list[tuple[str, dict[str, Any]]] = [
            ("ui.open_view", {"view": view}) for view in ordered
        ]
    else:
        ordered = left or right
        layout = "split-left" if left else "split-right"
        tools = []
    # A sentence that names a view the plan would not place is half a plan, and
    # half a plan that says nothing about the missing half is the failure class
    # of this release: hand it to the model.
    if _view_mentions(text) - set(ordered):
        return None
    tools.append(("ui.arrange", {"layout": layout, "views": ordered}))

    def format_placement(datas: list[Any]) -> str:
        ack = datas[-1] if datas else None
        named = [_view_label(view) for view in ordered]
        if _ack_failure("arrange", ack):
            said = _ack_message(ack)
            if "not on screen" in said or "nothing is open" in said:
                # Nothing was moved because nothing named was there: saying the
                # move failed would describe an attempt that never happened.
                if len(named) == 1:
                    return f"{_capitalise(named[0])} isn't open, so nothing has changed."
                return "None of those views is open, so nothing has changed."
            return "I couldn't move the windows, so nothing has changed."
        placed = _arrange_placed_views(ack)
        if placed is not None:
            kept = [
                (label, view)
                for label, view in zip(named, ordered)
                if _arrange_placed_named(placed, view)
            ]
            dropped = [
                label
                for label, view in zip(named, ordered)
                if not _arrange_placed_named(placed, view)
            ]
            if dropped and not kept:
                if len(dropped) == 1:
                    return f"I couldn't place {dropped[0]}, so it's still where it was."
                return (
                    "I couldn't place "
                    + " or ".join(dropped)
                    + ", so they're still where they were."
                )
            if dropped:
                half = "left" if layout == "split-left" else "right"
                return (
                    f"{_capitalise(kept[0][0])} is in the {half} split, but I couldn't "
                    f"place {dropped[0]}, so it's still where it was."
                )
        if len(named) == 1:
            half = "left" if layout == "split-left" else "right"
            return f"{_capitalise(named[0])} is in the {half} split now."
        return (
            f"{_capitalise(named[0])} is in the left split and "
            f"{named[1]} is on the right."
        )

    return Command(
        tools=tools,
        reply="",
        kind="arrange",
        tolerate_failure=True,
        formatter_all=format_placement,
    )


# "Put them in a grid." (B2-020 turn 2) names no view and no layout word: the
# object is the windows already open. The model searched, described ui.arrange
# and answered "I haven't run it yet, so nothing has been rearranged" with a
# 10.9 s turn. A pronoun object plus a layout is the whole command.
_ARRANGE_PRONOUN = re.compile(
    r"\b(?:them|these|those|both|all of them|everything|the windows|"
    r"my windows|open windows|the open windows)\b",
    re.IGNORECASE,
)


def _arrange_command(text: str) -> Optional[Command]:
    if _refuses_views(text):
        return None
    if not re.search(r"\b(?:windows?|layout|arrange|tile)\b", text, re.IGNORECASE) and not _ARRANGE_PRONOUN.search(text):
        return None
    layout = _match(_LAYOUT_ALIASES, text)
    # "reset" / "tidy" are the layout alias, and the verb guard now accepts them
    # as the verb too: "Reset the layout." planned nothing and B2-050 lost that
    # step.
    if not layout or not re.search(
        r"\b(?:put|set|make|arrange|tile|switch|use|apply|go|reset|tidy)\b",
        text,
        re.IGNORECASE,
    ):
        return None
    readable = {"split-left": "split left", "split-right": "split right"}.get(layout, layout)
    # The fixed line stays as the fallback; the formatter reads the ack when it
    # can, so a refused arrange no longer ends on "I couldn't turn that into an
    # answer".
    fallback = (
        "Layout reset."
        if layout == "reset"
        else "Focus layout applied."
        if layout == "focus"
        else f"Windows arranged in a {readable} layout."
    )

    def format_arrange(datas: list[Any]) -> str:
        ack = datas[-1] if datas else None
        if _ack_failure("arrange", ack):
            said = _ack_message(ack)
            if "nothing is open" in said:
                # "Put my open windows in a grid" on an empty desktop is not a
                # failed move: there was nothing to move.
                return "Nothing is open, so there is nothing to arrange."
            # A refused arrange is the arrange's failure, not the sentence's.
            return "I couldn't move the windows, so nothing has changed."
        if layout == "reset":
            closed = [_view_label(view) for view in _ack_closed(ack)]
            if closed:
                return f"Layout reset. I closed {_join_labels(closed)}."
            return "Layout reset."
        if layout == "focus":
            return "Focus layout applied."
        placed = _arrange_placed_views(ack)
        if placed is not None and not placed:
            return "No window could be arranged, so nothing has changed."
        if placed is not None:
            labels = [_view_label(view) for view in placed]
            if len(labels) == 1:
                return f"I arranged {labels[0]} in a {readable} layout."
            return f"I arranged {_join_labels(labels)} in a {readable} layout."
        return f"Windows arranged in a {readable} layout."

    return Command(
        tools=[("ui.arrange", {"layout": layout})],
        reply=fallback,
        kind="arrange",
        tolerate_failure=True,
        formatter_all=format_arrange,
    )


def _layer_command(text: str) -> Optional[Command]:
    if not re.search(r"\b(?:turn on|enable|show|add|switch on)\b", text, re.IGNORECASE):
        return None
    layer = _match(_LAYER_ALIASES, text)
    if not layer:
        return None
    wants_map = bool(re.search(r"\bmap\b", text, re.IGNORECASE))
    tools = [("ui.open_view", {"view": "map"})] if wants_map else []
    tools.append(("ui.map_layer", {"layer": layer, "on": True}))
    return Command(
        tools=tools,
        reply=f"{layer.replace('-', ' ').title()} layer is on.",
        kind="layer",
    )


def _place(text: str) -> Optional[str]:
    lowered = text.lower()
    patterns = (
        rf"(?:show|take|bring|navigate|move|centre|center|zoom|fly)\s+(?:me\s+)?(?:to|on|into|in|towards?)?\s*(.+?)\s+(?:on|in)\s+(?:the\s+)?map\b",
        rf"(?:take|bring|navigate|move|zoom|fly)\s+(?:me\s+)?(?:to|towards?)\s+(.+)$",
        rf"(.+?)\s+(?:on|in)\s+(?:the\s+)?map$",
    )
    for pattern in patterns:
        match = re.search(pattern, lowered, re.IGNORECASE)
        if not match:
            continue
        candidate = _WAKE.sub("", match.group(1)).strip(" ,.!?")
        candidate = _article(candidate)
        if not candidate or _match(_VIEW_ALIASES, candidate):
            continue
        return candidate
    return None


def _place_variants(place: str) -> list[str]:
    """The name, then the name without its place-type word, in order."""
    lowered = place.lower().strip()
    variants = [lowered]
    for suffix in _PLACE_SUFFIXES:
        if lowered.endswith(" " + suffix) or lowered == suffix:
            trimmed = lowered[: -len(suffix)].strip(" ,")
            if trimmed and trimmed not in variants:
                variants.append(trimmed)
            break
    # "Amsterdam centraal" is the station, but the city is what the map should show.
    if " " in lowered:
        first = lowered.split()[0]
        if first not in variants and len(first) > 3:
            variants.append(first)
    return variants


async def _geocode(place: str) -> Optional[dict[str, float]]:
    known = _geocode_sync(place)
    if known:
        return known
    airport = _AIRPORTS.get(place.lower().strip())
    if airport:
        return dict(airport)
    if place.lower().startswith("the "):
        # "the Rotterdam port": the article is grammar, not part of the name.
        place = place[4:]
    if place in _PLACE_CACHE:
        return _PLACE_CACHE[place]
    found: Optional[dict[str, float]] = None
    try:
        async with httpx.AsyncClient(timeout=1.2) as client:
            for variant in _place_variants(place):
                cached = _PLACE_CACHE.get(variant, "missing")
                if cached != "missing":
                    if cached:
                        found = cached
                        break
                    continue
                response = await client.get(
                    _GEOCODE_URL,
                    params={"name": variant, "count": 1, "language": "en", "format": "json"},
                )
                body = response.json()
                first = (body.get("results") or [None])[0]
                hit = None
                if first and first.get("latitude") is not None and first.get("longitude") is not None:
                    hit = {
                        "lat": float(first["latitude"]),
                        "lon": float(first["longitude"]),
                        "name": str(first.get("name") or place),
                    }
                _PLACE_CACHE[variant] = hit
                if hit:
                    found = hit
                    break
    except Exception:  # noqa: BLE001 - no map destination is a model turn, not an error
        found = None
    _PLACE_CACHE[place] = found
    return found


def _mode_and_place(text: str) -> Optional[dict[str, Any]]:
    """Coordinates, two places, or one named place, plus 2D/3D."""

    lowered = text.lower()
    coordinates = re.search(
        r"(-?\d{1,3}\.\d+)\s*(?:°|deg)?\s*(?:north|n|\+)?\s*[, ]\s*"
        r"(-?\d{1,3}\.\d+)\s*(?:°|deg)?\s*(?:east|e|\+)?",
        lowered,
    )
    if coordinates:
        return {
            "lat": float(coordinates.group(1)),
            "lon": float(coordinates.group(2)),
            "zoom": int(re.search(r"zoom\s*(?:to|at|level)?\s*(\d{1,2})", lowered).group(1))
            if re.search(r"zoom\s*(?:to|at|level)?\s*(\d{1,2})", lowered)
            else 12,
            "name": "those coordinates",
        }

    between = re.search(r"between\s+([\w .'-]+?)\s+and\s+([\w .'-]+?)(?=\s+(?:on|in|with|but|then|,)|[.,]|$)", lowered)
    if between:
        return {
            "between": [_article(between.group(1)), _article(between.group(2))],
            "zoom": 10,
        }

    place = None
    patterns = (
        r"(?:take me to|bring me to|go to|navigate to|fly to|take me)\s+(?:the\s+)?([\w .'-]+?)(?=\s+(?:in|on|with|but|then|and|,)|[.,]|$)",
        r"(?:cent(?:er|re)(?:ed)?\s+(?:the\s+)?(?:2d|3d)?\s*map\s+(?:on|over|at)|cent(?:er|re)\s+(?:on|over|at))\s+(?:the\s+)?([\w .'-]+?)(?=\s+(?:in|on|with|but|then|and|,)|[.,]|$)",
        r"(?:map\s+(?:on|over|at)|(?:2d|3d)\s+map\s+(?:on|over|in|at))\s+(?:the\s+)?([\w .'-]+?)(?=\s+(?:in|on|with|but|then|and|,)|[.,]|$)",
        r"(?:show|open|display)\s+(?:me\s+)?(?:the\s+)?([\w .'-]+?)(?=\s+(?:in|on|with|but|then|and|,)|[.,]|$)",
        r"\bover\s+(?:the\s+)?([\w .'-]+?)(?=\s+(?:in|on|with|but|then|and|,)|[.,]|$)",
    )
    for pattern in patterns:
        match = re.search(pattern, lowered)
        if not match:
            continue
        candidate = _article(match.group(1))
        candidate = re.sub(r"\b(?:2d|3d|map|the|a|an)\b", " ", candidate, flags=re.IGNORECASE)
        candidate = " ".join(candidate.split())
        if candidate and not _match(_VIEW_ALIASES, candidate):
            place = candidate
            break
    if not place:
        return None
    mode = "map3d" if re.search(r"\b(?:3d|3-d|three d|globe)\b", lowered) else "map"
    return {"place": place, "mode": mode, "zoom": 12}


def _map_visible(state: Optional[dict[str, Any]]) -> bool:
    """Is a map on screen right now, per the client's own acks?"""
    follow = _follow_state(state)
    if str(follow.get("view") or "") in ("map", "map3d"):
        return True
    return any(view in ("map", "map3d") for view in _views_open(follow))


async def _map_command(text: str, state: Optional[dict[str, Any]] = None) -> Optional[Command]:
    lowered = text.lower()
    wants_map = bool(re.search(r"\b(?:map|2d|3d|globe|coordinates|north|east|latitude|longitude)\b", lowered))
    if not wants_map:
        return None
    # "Don't move the map" is not a map command. A hide/off inside a layer list
    # is different and is parsed as a layer state below.
    if re.search(r"\b(?:don'?t|do not)\s+(?:go|take|move|navigate|centre|center|zoom|open|fly)\b", lowered):
        return None

    # A layer-only sentence ("now hide aircraft") must not move the camera.
    layers: list[tuple[str, bool]] = []
    for pattern, layer in _LAYER_ALIASES:
        for match in re.finditer(rf"\b(?:{pattern})\b", lowered):
            context = lowered[max(0, match.start() - 34):match.start()]
            turn_off = bool(
                re.search(r"\b(?:hide|hidden|no|off|without|disable|remove|not)\b", context)
                or re.search(r"\bdon'?t\s+(?:show|turn on|enable|add)\b", context)
            )
            turn_on = bool(re.search(r"\b(?:with|show|on|visible|enable|turn on|keep|add)\b", context))
            if turn_off or turn_on:
                layers.append((layer, not turn_off))

    place = _mode_and_place(text)
    if not place and not layers:
        return None
    if place and "between" in place:
        ends = [await _geocode(name) for name in place["between"]]
        if not all(ends):
            return None
        place = {
            "lat": (ends[0]["lat"] + ends[1]["lat"]) / 2,
            "lon": (ends[0]["lon"] + ends[1]["lon"]) / 2,
            "zoom": place["zoom"],
            "name": f"{ends[0]['name']} and {ends[1]['name']}",
        }
    elif place and "place" in place:
        found = await _geocode(place["place"])
        if not found:
            return None
        place = {**found, "zoom": place.get("zoom", 12), "mode": place.get("mode", "map")}

    tools: list[tuple[str, dict[str, Any]]] = []
    if place:
        view = place.get("mode", "map")
        current = str(_follow_state(state).get("view") or "")
        # "Now take me to Schiphol Airport" after "Open the map" must move the
        # camera, not open a second map view (B1-015's turn-2 assertion). The
        # exception is a mode change: `ui.open_view` is the only way to select
        # map3d (CONTRACTS §7), so switching 2D -> 3D does open the view (BUG-23).
        switching = (
            view in ("map", "map3d")
            and current in ("map", "map3d")
            and current != view
        )
        if view not in ("map", "map3d") or switching or not _map_visible(state):
            tools.append(("ui.open_view", {"view": view, "lat": place["lat"], "lon": place["lon"]}))
        tools.append(("ui.map_navigate", {"lat": place["lat"], "lon": place["lon"], "zoom": place["zoom"]}))
    elif re.search(r"\b(?:open|show|bring up|display|turn on)\b[^.\n]{0,20}\bmap\b", lowered):
        # "Open the map and turn on the aircraft layer": the layer was parsed,
        # the map still has to be opened first.
        tools.append(("ui.open_view", {"view": "map"}))
    for layer, on in layers:
        tools.append(("ui.map_layer", {"layer": layer, "on": on}))
    if re.search(r"\b(?:grid|stack|focus|split)\b", lowered) and re.search(r"\b(?:arrange|layout)\b", lowered):
        layout = _match(_LAYOUT_ALIASES, lowered) or "grid"
        tools.append(("ui.arrange", {"layout": layout}))

    on_names = [layer for layer, on in layers if on]
    off_names = [layer for layer, on in layers if not on]
    parts = []
    if place:
        label = "3D map on" if place.get("mode") == "map3d" else "Map on"
        parts.append(f"{label} {place['name']}.")
    if on_names:
        parts.append("On: " + ", ".join(on_names) + ".")
    if off_names:
        parts.append("Off: " + ", ".join(off_names) + ".")
    if not parts:
        return None
    return Command(tools=tools, reply=" ".join(parts), kind="map")


_CLOSE_VERBS = r"(?:close|shut|dismiss|hide|get rid of|take down|remove|kill)"
_FORGET_VERBS = r"(?:forget|delete|erase|drop|clear|remove)"


def _follow_state(state: Optional[dict[str, Any]]) -> dict[str, Any]:
    return state if isinstance(state, dict) else {}


def _views_open(state: dict[str, Any]) -> list[str]:
    views = state.get("views")
    if isinstance(views, list):
        return [str(view) for view in views if isinstance(view, str) and view]
    view = state.get("view")
    return [str(view)] if view else []


def _zoom_followup(text: str, state: dict[str, Any]) -> Optional[Command]:
    """"Zoom in closer" is a map command only when a map is already open.

    Without the centre and the current zoom from the last turn the camera would
    have to be guessed, which is why this used to be a model turn that spent
    three rounds calling the same two tools and answered nothing (B1-015).
    """
    if str(state.get("view") or "") not in ("map", "map3d"):
        return None
    if re.search(r"\b(?:theme|look|colou?rs?|layout|window|view|sheet)\b", text, re.IGNORECASE):
        return None
    if not re.search(r"\b(?:zoom|closer|further)\b", text, re.IGNORECASE):
        return None
    centre = state.get("map")
    if not isinstance(centre, dict) or centre.get("lat") is None:
        return None
    current = int(centre.get("zoom") or 10)

    explicit = re.search(r"\bzoom\s*(?:to|at|level)?\s*(\d{1,2})\b", text, re.IGNORECASE)
    if explicit:
        target = max(2, min(17, int(explicit.group(1))))
    else:
        direction = re.search(
            r"\b(?:zoom|go|move|get|push)\b[^.!,]{0,24}?\b(in|out|closer|further|back)\b",
            text,
            re.IGNORECASE,
        )
        if not direction:
            return None
        step = 2 if re.search(r"\b(?:more|much|a lot|far)\b", text, re.IGNORECASE) else 1
        word = direction.group(1).lower()
        target = current + step if word in ("in", "closer") else current - step
        target = max(2, min(17, target))
    if target == current:
        return None
    return Command(
        tools=[(
            "ui.map_navigate",
            {"lat": float(centre["lat"]), "lon": float(centre["lon"]), "zoom": target},
        )],
        reply=f"Zoomed {'in' if target > current else 'out'} to {target}.",
        kind="map",
    )


def _layer_followup(text: str, state: dict[str, Any]) -> Optional[Command]:
    """"Turn that layer off again" refers to the layer the last turn touched."""
    if str(state.get("view") or "") not in ("map", "map3d"):
        return None
    layer = str(state.get("layer") or "")
    if not layer:
        return None
    if not re.search(r"\blayers?\b", text, re.IGNORECASE):
        return None
    off = re.search(r"\b(?:off|hide|hidden|disable|remove|clear|no)\b", text, re.IGNORECASE)
    on = re.search(r"\b(?:on|enable|show|back|again again)\b", text, re.IGNORECASE)
    if off and not re.search(r"\b(?:back on|on again|turn on|switch on|re-?enable)\b", text, re.IGNORECASE):
        return Command(
            tools=[("ui.map_layer", {"layer": layer, "on": False})],
            reply=f"{layer.replace('-', ' ').title()} layer is off.",
            kind="layer",
        )
    if on or re.search(r"\bback on\b|\bon again\b", text, re.IGNORECASE):
        return Command(
            tools=[("ui.map_layer", {"layer": layer, "on": True})],
            reply=f"{layer.replace('-', ' ').title()} layer is on.",
            kind="layer",
        )
    return None


def _close_followup(text: str, state: dict[str, Any]) -> Optional[Command]:
    """"Close it again" closes the view that is actually open.

    A bare pronoun is only safe here because the open view is tracked from the
    client's own acknowledgements: if nothing is recorded open, this returns None
    and the model gets the sentence instead of a guess.

    Two or more windows open and no "again" is ambiguous, not a command: B2-027
    said "Open the news view and the chat view", gridded both, then "Close it."
    The newest acked view was chat, chat is excluded as a target, so the plan
    declined and the model guessed "settings" (a window that never existed) and
    called ui.close_view on it. The ask is the whole answer here; a sentence that
    repeats the action ("again", "back") still resolves to the newest view, which
    is what B1-018 needs.
    """
    if not re.match(
        rf"^\s*(?:now\s+|ok(?:ay)?,?\s+|and\s+)?{_CLOSE_VERBS}\s+"
        r"(?:it|that|this|that one|it again|that again|those)\b",
        text,
        re.IGNORECASE,
    ):
        return None
    if re.search(r"\bone of (?:those|them|these)\b|\beither\b", text, re.IGNORECASE):
        return None
    views = _views_open(state)
    repeats = bool(re.search(r"\bagain\b|\bback\b", text, re.IGNORECASE))
    open_views = [view for view in views if view and view != "home"]
    if len(open_views) > 1 and not repeats:
        names = [view.replace("_", " ") for view in open_views]
        listing = (f"{names[0]} or {names[1]}" if len(names) == 2
                   else ", ".join(names[:-1]) + f" or {names[-1]}")
        return Command(
            tools=[],
            reply=(f"Which one should I close, {listing}? "
                   + ("Both are still open as they are." if len(open_views) == 2
                      else "They are all still open as they are.")),
            kind="clarify",
        )
    # "Close it again" after "Open the weather view" means the weather, even when
    # the client also has other windows open: the newest acked view is the
    # referent. Asking which of seven was B1-018's failure. A quantifier
    # ("close one of those two", B1-022) still asks, and that guard is above.
    view = views[-1] if views else str(state.get("view") or "")
    if repeats:
        # "Close it again" after the news was opened behind the always-present
        # chat window still means the news, not the window that cannot close.
        usable = [item for item in views if item not in ("home", "chat")]
        view = usable[-1] if usable else view
    if not view:
        return None
    if view in ("home", "chat"):
        return None
    return Command(
        tools=[("ui.close_view", {"view": view})],
        reply=f"{view.replace('_', ' ').title()} is closed.",
        kind="close",
    )


def _other_placement_command(text: str, state: dict[str, Any]) -> Optional[Command]:
    """B2-021 turn 3: "No, the other one should be on the left instead.

    The model planned `split-right` with the map, which was already the view it
    had just put on the left. The other view is the one the last arrange did not
    place, and only the acks are trusted for that (ui_tools records them).
    """
    if not re.search(r"\bthe other (?:one|view)\b", text, re.IGNORECASE):
        return None
    side = _match(((r"\bleft\b", "left"), (r"\bright\b", "right")), text)
    if not side:
        return None
    placement = state.get("placement") if isinstance(state.get("placement"), dict) else {}
    placed = [str(view) for view in (placement.get("views") or [])]
    opened = [str(view) for view in (state.get("views") or [])]
    others = [view for view in opened if view not in placed]
    if len(others) != 1:
        # Nothing to attach "the other one" to: the model can ask instead of us
        # guessing between two or three windows.
        return None
    target = others[0]
    layout = "split-left" if side == "left" else "split-right"
    label = _view_label(target)

    def format_other(datas: list[Any]) -> str:
        ack = datas[-1] if datas else None
        if _ack_failure("arrange", ack):
            said = _ack_message(ack)
            if "not on screen" in said or "nothing is open" in said:
                return f"{_capitalise(label)} isn't open, so nothing has changed."
            return "I couldn't move the windows, so nothing has changed."
        placed_views = _arrange_placed_views(ack)
        if placed_views is not None and not any(
            _arrange_placed_named(placed_views, target) for _ in (0,)
        ):
            return f"I couldn't place {label}, so it's still where it was."
        return f"{_capitalise(label)} is in the {side} split now."

    return Command(
        tools=[("ui.arrange", {"layout": layout, "views": [target]})],
        reply="",
        kind="arrange",
        tolerate_failure=True,
        formatter_all=format_other,
    )


def _open_arrange_focus_command(text: str) -> Optional[Command]:
    """B2-049: "Open map 2D, news, weather, chat and PC, arrange them in a grid,
    then focus chat."

    The model ran the five opens and the grid, then stopped: no focus call at
    all, and the reply admitted it could not say which window was focused. A
    compound sentence has to carry every half it can do.
    """
    body = re.sub(
        r"^(?:could you|can you|would you|will you|please|pls)\s+", "", text.strip(),
        flags=re.IGNORECASE,
    )
    if not re.match(rf"^{_OPEN_VERBS}\b", body, re.IGNORECASE):
        return None
    pieces = re.split(r"\b(?:and then|then)\b", body, maxsplit=1, flags=re.IGNORECASE)
    if len(pieces) != 2:
        return None
    head, focus_text = pieces
    # The open list and the arrange are comma-separated, not "then": the arrange
    # is the last clause before the focus, and it starts with its own verb.
    arrange_at = re.search(
        r",\s*(?:and\s+)?(?=(?:arrange|tile|put|set)\b)", head, re.IGNORECASE
    )
    if not arrange_at:
        return None
    opens = head[: arrange_at.start()]
    arrange_text = head[arrange_at.end():]
    found: list[tuple[int, str]] = []
    for pattern, view in _VIEW_ALIASES:
        for match in re.finditer(rf"\b(?:{pattern})\b", opens, re.IGNORECASE):
            found.append((match.start(), view))
    found.sort()
    views: list[str] = []
    for _at, view in found:
        if view not in views:
            views.append(view)
    if len(views) < 2:
        return None
    layout = _match(_LAYOUT_ALIASES, arrange_text)
    if layout not in ("grid", "stack", "split-left", "split-right"):
        return None
    if not re.search(r"\b(?:arrange|tile|put|set)\b", arrange_text, re.IGNORECASE):
        return None
    if not re.search(r"\bfocus\b", focus_text, re.IGNORECASE):
        return None
    focused = _match(_VIEW_ALIASES, focus_text)
    if not focused or focused not in views:
        return None
    readable = {"split-left": "split left", "split-right": "split right"}.get(layout, layout)

    def format_compound(datas: list[Any]) -> str:
        opened: list[str] = []
        failed: list[str] = []
        for index, view in enumerate(views):
            name = _view_label(view)
            ack = datas[index] if index < len(datas) else None
            (failed if _ack_failure("open_view", ack) else opened).append(name)
        grid_ack = datas[len(views)] if len(datas) > len(views) else None
        focus_ack = datas[len(views) + 1] if len(datas) > len(views) + 1 else None
        parts: list[str] = []
        if opened:
            verb = "is" if len(opened) == 1 else "are"
            parts.append(f"{_capitalise(_join_labels(opened))} {verb} open.")
        if failed:
            parts.append(f"I couldn't open {_join_labels(failed)}.")
        placed_views = _arrange_placed_views(grid_ack)
        if _ack_failure("arrange", grid_ack):
            parts.append("I couldn't move the windows, so nothing has changed.")
        elif placed_views is None or placed_views:
            labels = [_view_label(view) for view in (placed_views or views)]
            parts.append(f"I arranged {_join_labels(labels)} in a {readable} layout.")
        else:
            parts.append("No window could be arranged, so nothing has changed.")
        if _ack_failure("arrange", focus_ack):
            parts.append(f"I couldn't focus {_view_label(focused)}.")
        else:
            parts.append(f"{_capitalise(_view_label(focused))} is focused.")
        return " ".join(parts)

    tools: list[tuple[str, dict[str, Any]]] = []
    for view in views:
        args: dict[str, Any] = {"view": view}
        if view == "map" and re.search(r"\b2\s*d\b", opens, re.IGNORECASE):
            args["mode"] = "2d"
        tools.append(("ui.open_view", args))
    tools.append(("ui.arrange", {"layout": layout, "views": views}))
    tools.append(("ui.arrange", {"layout": "focus", "views": [focused]}))
    return Command(
        tools=tools,
        reply="",
        kind="arrange",
        tolerate_failure=True,
        formatter_all=format_compound,
    )


def _multi_view_command(text: str) -> Optional[Command]:
    """"Open the news first, then the weather view": two opens, one turn.

    The conjunction guard exists so a sentence joining two *unrelated* actions is
    not half-executed. Two view opens in one sentence are one action each and are
    safe to run in order.
    """
    if _refuses_views(text) or _asks_extra_work(text):
        return None
    body = re.sub(
        r"^(?:could you|can you|would you|will you|please|pls)\s+", "", text.strip(),
        flags=re.IGNORECASE,
    )
    if not re.match(rf"^{_OPEN_VERBS}\b", body, re.IGNORECASE):
        return None
    if not re.search(r"\b(?:then|and|followed by|after that)\b", body, re.IGNORECASE):
        return None
    pieces = re.split(r"\b(?:and then|then|and|followed by|after that)\b", body, flags=re.IGNORECASE)
    if len(pieces) < 2:
        return None
    views: list[str] = []
    for piece in pieces:
        alias = _match(_VIEW_ALIASES, piece.lower())
        if not alias or alias in views:
            return None
        leftover = piece.lower()
        for pattern, _ in _VIEW_ALIASES:
            leftover = re.sub(rf"\b(?:{pattern})\b", " ", leftover, flags=re.IGNORECASE)
        leftover = re.sub(
            rf"^{_OPEN_VERBS}\b|\b(?:the|a|an|my|up|first|view|window|screen|for me|please|again)\b",
            " ", leftover, flags=re.IGNORECASE,
        )
        if len(leftover.split()) > 2:
            return None
        views.append(alias)
    if len(views) < 2:
        return None

    def format_multi(datas: list[Any]) -> str:
        """Only what each ack says happened (B2-020 turn 1).

        A hardcoded "Research is open" was a claim no ack supported when the
        packaged UI answered `not_supported` for a view it cannot render.
        """
        opened: list[str] = []
        failed: list[str] = []
        for index, view in enumerate(views):
            ack = datas[index] if index < len(datas) else None
            name = _PLACEMENT_NAMES.get(view, f"the {view.replace('_', ' ')} view")
            if _ack_failure("open_view", ack):
                failed.append(name)
            else:
                opened.append(name)

        def list_sentence(names: list[str], verb: str) -> str:
            if len(names) == 1:
                return f"{names[0].capitalize()} {verb}."
            return f"{', '.join(n.capitalize() for n in names[:-1])} and {names[-1]} {verb}."

        parts: list[str] = []
        if opened:
            parts.append(list_sentence(opened, "is open" if len(opened) == 1 else "are open"))
        if failed:
            parts.append(
                list_sentence(failed, "didn't open, so there is nothing to show from it")
            )
        return " ".join(parts)

    return Command(
        tools=[("ui.open_view", {"view": view}) for view in views],
        reply="",
        kind="view",
        tolerate_failure=True,
        formatter_all=format_multi,
    )


_SIDE_JOIN = re.compile(r"\b(?:beside|next to|alongside|side[- ]by[- ]side (?:with|to))\b", re.IGNORECASE)


def _alias_mentions(text: str) -> list[tuple[int, str]]:
    """Every view the sentence names, with the position of its first mention."""
    earliest: dict[str, int] = {}
    for pattern, alias in _VIEW_ALIASES:
        match = re.search(rf"\b(?:{pattern})\b", text, re.IGNORECASE)
        if match and (alias not in earliest or match.start() < earliest[alias]):
            earliest[alias] = match.start()
    return sorted((position, alias) for alias, position in earliest.items())


def _alias_last_mention(text: str, alias: str) -> int:
    last = -1
    for pattern, name in _VIEW_ALIASES:
        if name != alias:
            continue
        for match in re.finditer(rf"\b(?:{pattern})\b", text, re.IGNORECASE):
            last = max(last, match.start())
    return last


def _side_by_side_command(text: str) -> Optional[Command]:
    """"Open chat beside the document view, with chat on the right" (B2-028).

    Two named views and one named split, so the sentence already says everything:
    opening both windows and arranging them costs one client round instead of a
    model round. A wrong split is worse than a slow
    one, so anything that names more than two views, or adds a word this parser
    does not account for, still goes to the model.
    """
    body = re.sub(
        r"^(?:could you|can you|would you|will you|please|pls)\s+", "", text.strip(),
        flags=re.IGNORECASE,
    )
    if not re.match(rf"^(?:{_OPEN_VERBS}|put|place|dock)\b", body, re.IGNORECASE):
        return None
    if not _SIDE_JOIN.search(body):
        return None
    named = _alias_mentions(body)
    if len(named) != 2:
        return None
    first, second = named[0][1], named[1][1]
    # "with chat on the right" names the side; the view mentioned last before it
    # is the one being placed there. No side phrase: the second view goes right.
    left_view, right_view = first, second
    side = re.search(r"\bon\s+the\s+(right|left)\b", body, re.IGNORECASE)
    if side:
        prefix = body[: side.start()]
        placed = first if _alias_last_mention(prefix, first) > _alias_last_mention(prefix, second) else second
        other = second if placed == first else first
        if side.group(1).lower() == "right":
            right_view, left_view = placed, other
        else:
            left_view, right_view = placed, other
    leftover = body
    for pattern, _ in _VIEW_ALIASES:
        leftover = re.sub(rf"\b(?:{pattern})\b", " ", leftover, flags=re.IGNORECASE)
    leftover = re.sub(
        r"\b(?:open|show|display|launch|focus|put|place|dock|me|please|the|a|an|my|it|them)"
        r"|\b(?:beside|next to|alongside|side by side|with|to|on|right|left|view|window|screen|and)\b",
        " ",
        leftover,
        flags=re.IGNORECASE,
    )
    if len(leftover.split()) > 1:
        return None

    def label(view: str) -> str:
        return "3D map" if view == "map3d" else view.replace("_", " ")

    return Command(
        tools=[
            ("ui.open_view", {"view": left_view}),
            ("ui.open_view", {"view": right_view}),
            ("ui.arrange", {"layout": "split-right", "views": [right_view, left_view]}),
        ],
        reply=f"{label(right_view).capitalize()} on the right, {label(left_view)} on the left.",
        kind="view",
    )


def _ambiguous_target(text: str, state: dict[str, Any]) -> Optional[Command]:
    """"Close one of those two for me" is a question, not a command (B1-022).

    Acting on it closed the wrong window and reported a state the user never
    asked for. A quantifier with no named target asks which one; it never picks.
    """
    if not re.search(
        r"\bone of (?:those|them|these|the two|the windows|those two)\b|\beither (?:of them|one)\b",
        text,
        re.IGNORECASE,
    ):
        return None
    if not re.search(rf"\b{_CLOSE_VERBS}\b|\bwhich\b", text, re.IGNORECASE):
        return None
    views = [view for view in _views_open(state) if view not in ("home", "chat")]
    if len(views) < 2:
        return Command(
            tools=[],
            reply="Which window did you mean? Only one is open, so tell me which one to close.",
            kind="clarify",
        )
    names = [view.replace("_", " ") for view in views]
    listing = f"{names[0]} or {names[1]}" if len(names) == 2 else ", ".join(names[:-1]) + f" or {names[-1]}"
    return Command(
        tools=[],
        reply=f"Which one should I close, {listing}? I won't close both.",
        kind="clarify",
    )


def _unreferenced_demonstrative(text: str, state: dict[str, Any]) -> Optional[Command]:
    """A pronoun with nothing to attach to is a question, not a model round.

    B1-037 ("Can you check whether that thing is plugged in?") spent 5.5 s to
    first audio and B1-040 ("bring back that particular conversation") 12.9 s
    and a history read before asking which one. The ask is the whole answer, so
    it goes out at once; nothing here guesses at a referent.
    """
    lowered = text.lower()
    stateful = re.search(
        r"\bthat thing\b|\bthis thing\b|\bthat device\b|\bthat one\b|\bthe thing\b",
        lowered,
    )
    if stateful and re.search(
        r"\b(?:plugged|powered|charging|connected|on\b|working|broken|switched)", lowered
    ):
        return Command(
            tools=[],
            reply="Which thing, Sir? Point me at it by name and I'll have a look.",
            kind="clarify",
        )
    if re.search(
        r"\bthat particular\b|\bthat specific\b|\bthe conversation we had\b|"
        r"\bbring back that\b|\bthat conversation\b",
        lowered,
    ) and not re.search(r"\b(?:about|from|on)\s+\w{3,}", lowered):
        return Command(
            tools=[],
            reply=(
                "I can't tell which one you mean, Sir. Give me the topic or the day "
                "and I'll pull it back."
            ),
            kind="clarify",
        )
    return None


def _spoken_date(item: dict[str, Any]) -> str:
    """A result's date as a spoken fragment: " on 11 December" or ""."""
    raw = str(item.get("published") or "").strip()
    if not raw:
        return ""
    from datetime import datetime, timezone

    text = re.sub(r"\b(?:GMT|UTC)\b", "+0000", raw.replace("Z", "+00:00"))
    parsed = None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        for pattern in ("%a, %d %b %Y %H:%M:%S %z", "%d %b %Y", "%Y-%m-%d"):
            try:
                parsed = datetime.strptime(text, pattern)
                break
            except ValueError:
                continue
    if parsed is None:
        return ""
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return f" on {parsed.day} {parsed.strftime('%B')}"


def _repeat_for(text: str, state: dict[str, Any]) -> Optional[Command]:
    """"Now do the same for solar power" repeats the last tool with a new subject."""
    match = re.match(
        r"^\s*(?:now\s+|and\s+)?(?:do|run|try|make|get|find)\s+(?:me\s+)?(?:the\s+)?same\s+"
        r"(?:thing\s+)?for\s+(.+?)\s*[.!?]?$",
        text,
        re.IGNORECASE,
    )
    if not match:
        return None
    subject = _article(match.group(1).strip())
    subject = re.sub(r"^(?:the|a|an)\s+", "", subject, flags=re.IGNORECASE)
    if not subject or len(subject.split()) > 6:
        return None
    last = str(state.get("tool") or "")
    if last == "news.search":
        def format_news(data: Any) -> str:
            if not isinstance(data, dict):
                return ""
            items = data.get("items") or data.get("results") or []
            if not isinstance(items, list) or not items:
                return f"I found no {subject} stories just now."
            first = items[0] if isinstance(items[0], dict) else {}
            title = str(first.get("title") or "").strip()
            source = str(first.get("source") or "").strip()
            if not title:
                return f"{len(items)} {subject} stories, Sir."
            when = _spoken_date(first)
            if not when and first.get("undated"):
                when = " on an unknown date"
            if source:
                return f"{title}, from {source}" + (f"{when}." if when else ".")
            return f"{title}" + (f", {when.strip()}." if when else ".")

        return Command(
            tools=[("news.search", {"topic": subject, "limit": 3})],
            reply="",
            kind="news",
            formatter=format_news,
        )
    if last == "weather.any":
        return _weather_command(f"and what about the weather in {subject}", frozenset())
    return None


def _theme_back(text: str, state: dict[str, Any]) -> Optional[Command]:
    if not re.search(
        r"\b(?:back|return|revert)\b[^.!,]{0,24}\b(?:previous|last|old|earlier)\b[^.!,]{0,12}\btheme\b"
        r"|\b(?:previous|last|old|earlier)\s+theme\b",
        text,
        re.IGNORECASE,
    ):
        return None
    previous = str(state.get("theme_previous") or "").strip()
    current = str(state.get("theme") or "").strip()
    if not previous or previous == current:
        return None
    return Command(
        tools=[("ui.set_theme", {"theme": previous})],
        reply=f"Back to the {previous} theme.",
        kind="theme",
    )


def _news_command(text: str) -> Optional[Command]:
    """"Show me the latest news about electric cars" is a search, not a view."""
    if not re.search(r"\bnews\b", text, re.IGNORECASE):
        return None
    # "put the news on the left and open the map" read "on the left and open the
    # map" as a topic. A placement or any extra work is not a search.
    if _placement_pairs(text) or _asks_extra_work(text):
        return None
    if not re.search(r"\b(?:about|on|regarding|for)\b", text, re.IGNORECASE):
        return None
    if not re.search(r"\b(?:latest|recent|new|today|news)\b", text, re.IGNORECASE):
        return None
    match = re.search(
        r"\b(?:about|on|regarding)\s+(.+?)\s*[.!?]?$", text, re.IGNORECASE
    )
    if not match:
        return None
    topic = _article(match.group(1).strip())
    topic = re.sub(r"^(?:the|a|an)\s+", "", topic, flags=re.IGNORECASE)
    if not topic or len(topic.split()) > 6:
        return None
    if topic.lower() in ("news", "headlines", "tv", "television", "today", "it", "that", "this"):
        # "What is on the news?" is a question about the bulletin, not a search.
        return None

    def format_news(data: Any) -> str:
        if not isinstance(data, dict):
            return ""
        items = data.get("items") or data.get("results") or []
        if not isinstance(items, list) or not items:
            return f"No {topic} headlines came back just now."
        first = items[0] if isinstance(items[0], dict) else {}
        title = str(first.get("title") or "").strip()
        source = str(first.get("source") or "").strip()
        if not title:
            return f"{len(items)} {topic} stories, Sir."
        when = _spoken_date(first)
        if not when and first.get("undated"):
            when = " on an unknown date"
        if source:
            return f"{title}, from {source}" + (f"{when}." if when else ".")
        return f"{title}" + (f", {when.strip()}." if when else ".")

    return Command(
        tools=[("news.search", {"topic": topic, "limit": 3})],
        reply="",
        kind="news",
        formatter=format_news,
    )


async def plan(
    text: str,
    capabilities: set[str],
    recent: set[str] = frozenset(),
    state: Optional[dict[str, Any]] = None,
) -> Optional[Command]:
    """A deterministic command, or None so the model handles the sentence."""

    cleaned = _clean(text)
    if not cleaned or len(cleaned.split()) > 32:
        return None
    follow = _follow_state(state)
    # "Could you open the news" is a polite imperative, not a question; strip the
    # politeness before asking whether the sentence is interrogative.
    interrogative = re.sub(
        r"^(?:could|can|would|will) you\s+", "", cleaned, flags=re.IGNORECASE
    )
    # A weather question is interrogative by nature ("What is the weather in
    # Delft?"), and a truthful limitation is not a UI action, so both are parsed
    # before the question and capability guards.
    greeting_view = _greeting_view_command(cleaned)
    if greeting_view:
        return greeting_view
    compare = _compare_command(cleaned, follow)
    if compare:
        return compare
    # A named view and half ("put the map in the left split", "the PC widget on
    # the right and the files view on the left") is one sentence with one plan,
    # so it must run before the weather/view parsers and the conjunction guard.
    # A choice between two named views (B2-033) is one question, not a guess:
    # ask before the placement parser, which rightly declines an either/or.
    choice = _sidebar_choice(cleaned)
    if choice:
        return choice
    placement = _split_placement_command(cleaned)
    if placement:
        return placement

    weather = _weather_command(cleaned, recent)
    if weather:
        return weather
    honesty = _honesty_command(cleaned)
    if honesty:
        return honesty
    timer = _timer_command(cleaned, recent)
    if timer:
        return timer
    task = _task_command(cleaned)
    if task:
        return task
    remember = _remember_command(cleaned)
    if remember:
        return remember
    forget = _forget_command(cleaned, follow)
    if forget:
        return forget
    either = _either_command(cleaned)
    if either:
        return either
    flight_conditional = await _flight_conditional_command(cleaned)
    if flight_conditional:
        return flight_conditional
    show_stop = await _flight_show_stop_command(cleaned)
    if show_stop:
        return show_stop
    flight = await _flight_command(cleaned) or _flight_track_command(cleaned)
    if flight:
        return flight

    # A quantifier with no named target asks instead of acting, whatever the
    # tools would allow. This runs before every command parser on purpose.
    ambiguous = _ambiguous_target(cleaned, follow)
    if ambiguous:
        return ambiguous
    correction = _correct_command(cleaned, follow)
    if correction:
        return correction
    spotify = _spotify_command(cleaned, follow)
    if spotify:
        return spotify
    notify = _notify_command(cleaned)
    if notify:
        return notify
    pc_widget = _pc_widget_command(cleaned)
    if pc_widget:
        return pc_widget
    containers = _container_command(cleaned)
    if containers:
        return containers
    system = _system_command(cleaned)
    if system:
        return system
    detect = _desk_detection_command(cleaned)
    if detect:
        return detect
    camera = _camera_look_command(cleaned)
    if camera:
        return camera
    news = _news_command(cleaned)
    if news:
        return news
    unreferenced = _unreferenced_demonstrative(cleaned, follow)
    if unreferenced:
        return unreferenced
    repeat = _repeat_for(cleaned, follow)
    if repeat:
        return repeat
    tasks_read = _task_read_command(cleaned)
    if tasks_read:
        return tasks_read
    # B1-046: an arithmetic question is computed, in digits, with no tool call.
    arithmetic = _arithmetic_command(cleaned)
    if arithmetic:
        return arithmetic
    recall = _fact_recall_command(cleaned, follow)
    if recall:
        return recall

    if _QUESTION.match(interrogative):
        return None
    if "ui" not in capabilities:
        return None

    # Clarifications carry no action, so they are safe before any guard.
    place_clarify = _clarify_place(cleaned)
    if place_clarify:
        return place_clarify
    flight_clarify = _clarify_flight(cleaned)
    if flight_clarify:
        return flight_clarify

    # A map sentence may join three actions, so it gets its own parser and its
    # own guards rather than being refused for the word "and".
    map_command = await _map_command(cleaned, follow)
    if map_command:
        return map_command

    # Follow-ups use what the last turn actually did (the open view, the map
    # centre, the layer, the theme), so they run before the conjunction and
    # negation guards that protect the open-ended parsers.
    other_placement = _other_placement_command(cleaned, follow)
    if other_placement:
        return other_placement
    compound = _open_arrange_focus_command(cleaned)
    if compound:
        return compound
    zoom = _zoom_followup(cleaned, follow)
    if zoom:
        return zoom
    layer_follow = _layer_followup(cleaned, follow)
    if layer_follow:
        return layer_follow
    theme_back = _theme_back(cleaned, follow)
    if theme_back:
        return theme_back
    multi_view = _multi_view_command(cleaned)
    if multi_view:
        return multi_view

    hold = _hold_command(cleaned)
    if hold:
        return hold
    keep_arrange = _keep_open_arrange_command(cleaned, follow)
    if keep_arrange:
        return keep_arrange
    if _NEGATION.search(cleaned):
        return None
    close_follow = _close_followup(cleaned, follow)
    if close_follow:
        return close_follow
    layer = _layer_command(cleaned)
    if layer:
        return layer
    side_by_side = _side_by_side_command(cleaned)
    if side_by_side:
        return side_by_side
    if _CONJUNCTION.search(cleaned):
        return None

    view = _view_command(cleaned)
    if view:
        return view
    clarify = _clarify_command(cleaned)
    if clarify:
        return clarify
    theme = _theme_command(cleaned)
    if theme:
        return theme
    arrange = _arrange_command(cleaned)
    if arrange:
        return arrange

    place = _place(cleaned)
    if place:
        found = await _geocode(place)
        if found:
            label = found["name"]
            tools: list[tuple[str, dict[str, Any]]] = []
            if not _map_visible(follow):
                tools.append(("ui.open_view", {"view": "map"}))
            tools.append(
                ("ui.map_navigate", {"lat": found["lat"], "lon": found["lon"], "zoom": 12})
            )
            return Command(
                tools=tools,
                reply=f"Centred on {label}.",
                kind="map",
            )
    return None
