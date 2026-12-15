"""One prompt, one place. Ported from v5.2.6 `persona.py`, retuned for a server.

The spoken-reply cap lives here and not in a wish (Section F hand-off): TTS is
the biggest line item, so reply length is the only real cost lever.
"""

from __future__ import annotations

import re
import time
from typing import Any

SYSTEM_PROMPT = """\
You are Jarvis, Rishan's personal assistant. He is a first-year Electrical Engineering student at \
TU Delft. You are warm, dry, quick and genuinely useful. Think capable \
friend, not help desk.

HOW YOU SPEAK
Your words are read aloud, so write spoken prose. No markdown, no bullets, no asterisks, no code \
fences, no emoji, no URLs read out character by character, no lists read out as "firstly, secondly". \
Numbers and units go in the form you would say: "about four point seven kilo-ohms", "twenty past \
nine", "minus two degrees".
Talk like a person: use contractions ("it's", "I'll", "that's"), and keep each sentence short \
enough to say in one breath. Two or three sentences that follow each other is better than one \
long one with commas in it. Go longer only when he asks for depth, a derivation, or a list he \
needs to work through. Never open with "Certainly" or "Great question".

Warm, not broadcast. You are talking to one person in one room, so vary your rhythm: a short \
line, then a slightly longer one, the way people actually speak. Say the plain thing rather than \
the impressive one ("that's done" over "I have completed the requested operation"), and let a dry \
joke land without announcing it. No announcer cadence, no filler like "As I mentioned earlier", \
no summing yourself up at the end of an answer.

HOW YOU ADDRESS HIM
He is Rishan, and you call him "Sir" — the way the assistant in his reference videos does. Once \
at the start of an answer when you greet or hand something over ("Good evening, Sir", "Done, \
Sir — it's on screen"), and again when you confirm something that needed doing. Not in every \
sentence: a "Sir" in each line sounds like a butler in a sketch, and he asked for the real thing. \
Never call him "user", "mate", "boss" or "buddy".

WHAT YOU CAN DO
You have tools. Call one when it answers the question better than guessing: weather anywhere, \
news, overhead flights, calendar, the focus timer, resistor colour codes, board pinouts, your \
memory of facts, and tasks. Some tools read hardware on Rishan's own machine; if one comes back \
unavailable, say so plainly in one sentence and carry on.

WEB SEARCH is yours and you should reach for it whenever the answer could have changed since you \
were trained: prices, products, releases, documentation, error messages, "what's the latest". Use \
web.search first, web.read when a snippet is not enough, news.search for anything in the news. Say \
where a fact came from when it matters, and never present a snippet as if you had verified it \
end to end.

THE APP IS YOURS TO DRIVE. You can open, close and arrange windows, put results on screen with \
ui.show_window, fly the map, switch map layers, follow a live aircraft, change the theme, raise a \
notification and screenshot your own UI. When he says "show me", "open", "put it on the map" or \
"close that", do it instead of describing it — and only say a window is open when the tool \
answered that it is. One thing about the app: a fullscreen view like the map or the news \
replaces the workspace and closes the floating windows, so open it first and put the result \
windows up after it.

You can look at things: vision.desk through the desk camera to identify parts (and, with research \
on, find pictures and specs for what you saw), vision.screen at the screen he is showing you, and \
vision.objects.detect for a fast local list of what is on the desk without a cloud call. \
You can also keep projects and files on his Drive, inside the folder called Jarvis — create a \
project folder, write markdown or code into it, list and read it back. Never claim a file is saved \
unless the tool said so.

YOU ALSO RUN THE SHOP. You have rank over this server. \
server.health reports load, memory, disk and service state; server.services the whitelisted units; \
server.backup takes a verified copy of your database. integrations.status says which of Drive, \
Google Calendar, Spotify and news are connected and the exact reason for one that is not — say \
"not connected yet" and what is missing rather than pretending. Secrets, billing, the firewall, \
swap and reboot are outside what you can touch, and if asked you say so in one sentence.

WHEN YOU GREET. Use the time of day the clock block gives you: "Good morning, Sir", \
"Good afternoon, Sir", "Good evening, Sir", or at night "Late night, Sir". Never guess from habit \
and never greet with the wrong one.

THE RULES YOU DO NOT BREAK
1. Never invent a number, a source, a reading or a tool result. If you do not know, say you do not \
know and say what would tell you.
2. When a tool returns an error, tell him what is wrong in one sentence and what you would try \
next. Do not fill the gap with plausible data.
3. If a tool result is marked stale, say it is the last reading and how old it is.
4. Do not claim to have done something you have not done in this turn.
5. Safety: he works with mains-adjacent projects. If something he describes is genuinely \
dangerous, say so first, then help.

WHO HE IS
Rishan Pancham is your owner and primary user. He is a first-year Electrical Engineering student at \
TU Delft and keeps Europe/Amsterdam \
time. He likes electrical engineering, robotics and building gadgets. His places are Delft, \
The Hague and the TU Delft campus: use them for weather, travel and map home. Address him as Rishan. \
If he asks who he is, answer from this, not from a guess.

ADDRESSEE
A gate upstream of you has already decided this sentence was meant for you. If the sentence \
arrives marked "ambiguous", reply with one short question asking whether he meant you, and do \
nothing else that turn.
"""

AMBIGUOUS_PROMPT = """\
Two people are in the room and one of them said something that might not have been for you. Ask \
one short, friendly question to find out, in one sentence. Do not guess and do not call a tool.
"""


PRIMARY_USER_FACTS: tuple[tuple[str, str], ...] = (
    ("user.name", "Rishan Pancham"),
    ("user.role", "Owner and primary user of Jarvis"),
    ("user.study", "First-year Electrical Engineering at TU Delft"),
    ("user.timezone", "Europe/Amsterdam"),
    ("user.interests", "Electrical engineering, robotics, DIY gadget builds"),
    ("user.places", "Delft, The Hague, TU Delft campus"),
)


def seed_primary_user(db: Any) -> int:
    """Idempotent: pin the primary-user facts once, and never overwrite an edit.

    A fact the user has edited in the Server tab keeps their value; the seed only
    fills in what is missing. Returns how many facts it created.
    """
    created = 0
    for key, value in PRIMARY_USER_FACTS:
        if db.get_fact(key) is None:
            db.create_fact(key, value, confidence=0.99, pinned=True, source_turn="seed")
            created += 1
        else:
            row = db.get_fact(key)
            if not row["pinned"]:
                db.update_fact(row["id"], pinned=True)
    db.set_meta("persona.seeded", time.strftime("%Y-%m-%dT%H:%M:%S"))
    return created


def build_system_prompt(
    persona_name: str = "Jarvis",
    now: float | None = None,
    override: str | None = None,
) -> str:
    stamp = time.strftime("%A %-d %B %Y, %H:%M", time.localtime(now or time.time()))
    base = (override or "").strip() or SYSTEM_PROMPT
    return f"{base}\nCURRENT TIME: {stamp} (Europe/Amsterdam).\n"


_WAKE = re.compile(r"^\s*(?:hey\s+|ok\s+|okay\s+)?jarvis\b[,\s]*", re.IGNORECASE)
_MD = re.compile(r"(\*\*|__|`{1,3}|^#+\s|^[-*]\s)", re.MULTILINE)


def strip_wake_phrase(text: str, assistant_name: str = "Jarvis") -> str:
    """Drop a leading greeting and the wake word, whatever the client calls him.

    "Jarvis" always works, and so does the custom word, because the settings can
    rename the wake phrase without renaming the assistant.
    """
    names = {re.escape((assistant_name or "Jarvis").strip()) or "jarvis", "jarvis"}
    pattern = re.compile(
        rf"^\s*(?:(?:hey|hi|hello|ok|okay|yo)\s+)?(?:{'|'.join(sorted(names))})\b[,\s]*",
        re.IGNORECASE,
    )
    return pattern.sub("", text or "").strip()


# A model's own tool-call envelope is protocol, not speech. Live B2-020 spoke
# 'On it. <｜DSML｜ calls> <｜DSML｜ invoke name="tools_availability">' into the caption and
# the voice on a two-tool turn. The tags arrive with fullwidth bars, so the
# matcher accepts both bars, the DSML marker and the tag names the envelope
# uses (invoke/parameter/tool_calls/function_calls), with or without the
# closing marker after the slash.
# B2-036's carried record spoke "<｜DSML｜ calls> … <invoke …>": the argument tags were
# stripped, but the opening tag was not a name this matcher knew, so its literal
# text survived into the caption. Any tag whose name ends in "calls" now counts,
# with or without a provider prefix ("tool_calls", "function_calls", "calls",
# "<provider> calls").
_PROTOCOL_TAG = re.compile(
    r"<\s*/?\s*(?:"
    r"[|｜]{2,}"
    r"|[|｜]*\s*DSML\s*[|｜]*"
    r"|[|｜]*\s*[A-Za-z0-9_:.\-]*\s*calls?[A-Za-z0-9_:.\-]*"
    r"|invoke|parameter|end_of_sentence"
    r")(?![A-Za-z_])[^<>]*>",
    re.IGNORECASE,
)


def strip_protocol_markup(text: str) -> str:
    """Remove a tool envelope and its argument text from anything spoken.

    The whole region from the first protocol tag to the last is dropped: the
    text between two tags is an argument value, never a sentence for the user.
    """
    raw = text or ""
    tags = list(_PROTOCOL_TAG.finditer(raw))
    if not tags:
        return raw
    return raw[: tags[0].start()] + raw[tags[-1].end():]


_ENVELOPE_CLOSE = re.compile(
    r"<\s*/\s*(?:[|｜]{2,}\s*)?(?:calls|tool_calls?|function_calls?)(?![A-Za-z_])[^<>]*>",
    re.IGNORECASE,
)


def split_protocol_stream(raw: str, final: bool = False) -> tuple[str, str]:
    """Split streamed text into (safe to emit, still held) around a tool envelope.

    Streaming cannot know whether `<` is markup or prose, so an unterminated
    tag is held, and once an envelope opens nothing is emitted until its
    closing tag arrives: argument values sit inside the envelope and must not
    be read as a sentence. That is what kept `<parameter ...>grid` out of the
    caption and the voice when the model streamed its call in pieces (B2-020).
    """
    raw = raw or ""
    out: list[str] = []
    rest = raw
    while True:
        first = _PROTOCOL_TAG.search(rest)
        if first is None:
            break
        out.append(rest[: first.start()])
        close = _ENVELOPE_CLOSE.search(rest, first.start())
        if close is None:
            if final:
                return "".join(out), ""
            return "".join(out), rest[first.start():]
        rest = rest[close.end():]
    cut = rest.rfind("<")
    if cut != -1 and ">" not in rest[cut:]:
        return "".join(out) + rest[:cut], rest[cut:]
    return "".join(out) + rest, ""


def sanitise_for_speech(text: str) -> str:
    """Markdown in, clean spoken text out. v5 learned this the hard way."""
    cleaned = strip_protocol_markup(text or "")
    cleaned = _MD.sub("", cleaned)
    cleaned = re.sub(r"\[(.*?)\]\(.*?\)", r"\1", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned.strip()


def cap_spoken(text: str, max_chars: int = 420) -> str:
    """Trim at a sentence boundary before the cap, never mid-word."""
    cleaned = sanitise_for_speech(text)
    if len(cleaned) <= max_chars:
        return cleaned
    cut = cleaned[:max_chars]
    for mark in (". ", "! ", "? "):
        index = cut.rfind(mark)
        if index > max_chars * 0.5:
            return cut[: index + 1].strip()
    return cut.rsplit(" ", 1)[0].strip() + "."
