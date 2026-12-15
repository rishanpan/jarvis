"""Is this sentence meant for Jarvis, or about him? (Section C §2)

Rules decide most of it. The model is only consulted in the 0.35-0.65 band,
which is why `about_jarvis` costs nothing and a side-effecting tool is never run
on a guess. Every decision is logged with its features.

The asymmetry is deliberate: when the band is genuinely uncertain the answer is
`ambiguous`, and the orchestrator asks once rather than acting.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Optional

logger = logging.getLogger("jarvis.addressee")

TO_JARVIS = "to_jarvis"
ABOUT_JARVIS = "about_jarvis"
AMBIGUOUS = "ambiguous"

LOW_BAND = 0.35
HIGH_BAND = 0.65

# I7: the assistant answers to "Jarvis" by default, and to whatever wake word the
# app was configured with. The name is data, not a constant, so the patterns are
# built per (set of names) instead of once at import.
DEFAULT_WAKE_WORD = "jarvis"
GREETINGS = r"(?:hey|hi|hello|ok|okay|yo)"
_THIRD_PERSON_VERBS = (
    r"is|isn't|was|wasn't|does|doesn't|did|didn't|said|says|thinks|likes|knows|can|can't|"
    r"could|should|would|will|won't|has|had|plays|runs|sounds|seems|gets|works|needs|wants|keeps|"
    r"tries|looks|feels|talks|answers|asks|tells|reads"
)
_WAKE_WORD_OK = re.compile(r"^[a-z][a-z0-9 '\-]{3,23}$")


def normalise_wake(wake: Optional[dict] = None) -> dict:
    """The client's wake word, cleaned, or the default. Never raises.

    Accepts `{"word": "computer"}` (also `phrase` or `name`), with an optional
    `detected` flag from the wake engine. Anything unreasonable - shorter than
    four characters ("jar" must not wake him), digits-only, punctuation, a
    paragraph - falls back to "jarvis" rather than leaving the assistant deaf.
    """
    source = wake if isinstance(wake, dict) else {}
    raw = source.get("word") or source.get("phrase") or source.get("name") or ""
    word = " ".join(str(raw).strip().lower().split())
    if not _WAKE_WORD_OK.match(word):
        word = DEFAULT_WAKE_WORD
    names: tuple[str, ...] = (
        (word,) if word == DEFAULT_WAKE_WORD else tuple(dict.fromkeys((word, DEFAULT_WAKE_WORD)))
    )
    return {"detected": bool(source.get("detected")), "word": word, "names": names}


@lru_cache(maxsize=32)
def _patterns(names: tuple[str, ...]) -> tuple[re.Pattern[str], ...]:
    alt = "|".join(re.escape(name) for name in sorted(names, key=len, reverse=True))
    vocative = re.compile(rf"^\s*(?:{GREETINGS}\s+)?(?:{alt})\b[,\s!?.]*", re.IGNORECASE)
    vocative_comma = re.compile(rf"^\s*(?:{GREETINGS}\s+)?(?:{alt})\s*[,:!?]", re.IGNORECASE)
    mentions = re.compile(rf"\b(?:{alt})\b", re.IGNORECASE)
    third_person = re.compile(rf"\b(?:{alt})\s+(?:{_THIRD_PERSON_VERBS})\b", re.IGNORECASE)
    indefinite = re.compile(rf"\b(?:a|another|one)\s+(?:{alt})\b", re.IGNORECASE)
    return vocative, vocative_comma, mentions, third_person, indefinite
_HE_SAID = re.compile(r"\b(he|she)\s+(?:said|thinks|reckons|told)\b", re.IGNORECASE)
_IMPERATIVE = re.compile(
    r"^\s*(?:(?:now|and|also|ok(?:ay)?|so|right|then)\b[,]?\s*)?"
    r"(?:can you|could you|would you|will you|please|pls)?\s*"
    r"(show|tell|give|play|set|start|stop|pause|open|close|check|find|look|search|add|remind|"
    r"say|count|describe|explain|spell|translate|name|answer|list|read|repeat|summarise|summarize|"
    r"what|what's|whats|how|how's|hows|when|where|who|why|which|is|are|do|does|did|"
    r"turn|make|put|get|read|calculate|convert|run|list|clear|reset|skip|toggle|mute|"
    # V8.2 P0: everyday UI verbs scored 0.50 "no evidence", so the
    # gate spent a second model call and then asked a pointless question.
    r"switch|bring|arrange|track|follow|zoom|change|dock|focus|filter|select|hide|"
    r"mute|unmute|pause|resume|close|delete|remove|move|rename|sort|sync|update|"
    r"install|launch|upload|download|lock|unlock|take|capture|screenshot|display|leave|"
    # "Go back to the previous theme" scored 0.50 and asked "were you speaking
    # to me?" straight after the user had switched to rose (B1-021).
    r"go|go back|return|revert|undo|restore)\b",
    re.IGNORECASE,
)
_YOU = re.compile(r"\b(you|your|yourself)\b", re.IGNORECASE)
_FIRST_PERSON = re.compile(r"\b(i|i'm|im|my|me|mine)\b", re.IGNORECASE)
_QUOTED = re.compile(r"[\"\u201c\u2018']([^\"\u201d\u2019']{4,})[\"\u201d\u2019']")
_REPORTING = re.compile(
    r"\b(he|she|they|mum|dad|my friend|the lecturer|professor|teacher)\s+(?:said|says|asked|thinks|told)\b",
    re.IGNORECASE,
)
_TO_SOMEONE_ELSE = re.compile(
    r"\b(?:pass|hand|give)\s+me\s+the\b|\bexcuse me\b|\bthanks?\s+(?:mate|love|dear)\b", re.IGNORECASE
)
_QUESTION_TO_PERSON = re.compile(r"\b(?:did you|are you|have you|do you)\s+\w+.*\?", re.IGNORECASE)
# "If KLM1023 is on the map, select it ... Otherwise leave it alone" is one
# instruction whose first clause is conditional, not reported speech.
_CONDITIONAL_COMMAND = re.compile(
    r"^\s*if\b[^,]{0,160},\s*(?:then\s+)?(?:please\s+)?"
    r"(?:select|switch|open|close|show|hide|zoom|follow|track|turn|set|start|stop|"
    r"play|pause|arrange|focus|filter|bring|move|leave|take|screenshot)\b",
    re.IGNORECASE,
)


@dataclass
class Verdict:
    label: str
    score: float  # P(to_jarvis)
    source: str  # "rules" | "model" | "fallback"
    features: dict[str, float] = field(default_factory=dict)
    reason: str = ""

    def as_payload(self) -> dict:
        return {
            "label": self.label,
            "score": round(self.score, 3),
            "source": self.source,
            "reason": self.reason,
        }


def features(text: str, wake: Optional[dict] = None) -> dict[str, float]:
    cleaned = (text or "").strip()
    normalised = normalise_wake(wake)
    vocative, vocative_comma, mentions, third_person, indefinite = _patterns(normalised["names"])
    found = {
        "vocative": 1.0 if vocative.match(cleaned) else 0.0,
        "vocative_comma": 1.0 if vocative_comma.match(cleaned) else 0.0,
        "mentions_jarvis": 1.0 if mentions.search(cleaned) else 0.0,
        "third_person": 1.0 if third_person.search(cleaned) else 0.0,
        "indefinite": 1.0 if indefinite.search(cleaned) else 0.0,
        "reported": 1.0 if _REPORTING.search(cleaned) or _HE_SAID.search(cleaned) else 0.0,
        "imperative": 1.0 if _IMPERATIVE.match(cleaned) else 0.0,
        "second_person": 1.0 if _YOU.search(cleaned) else 0.0,
        "first_person": 1.0 if _FIRST_PERSON.search(cleaned) else 0.0,
        "quoted": 1.0 if _QUOTED.search(cleaned) else 0.0,
        "to_someone_else": 1.0 if _TO_SOMEONE_ELSE.search(cleaned) else 0.0,
        "question_to_person": 1.0 if _QUESTION_TO_PERSON.search(cleaned) else 0.0,
        "ends_question": 1.0 if cleaned.endswith("?") else 0.0,
        "short": 1.0 if len(cleaned.split()) <= 4 else 0.0,
        "wake": 1.0 if (wake or {}).get("detected") else 0.0,
    }
    return found


# Weights are the "biased toward to_me" policy: a bare imperatives question goes
# to Jarvis, and only explicit third-person or reported speech pulls it away.
_WEIGHTS = {
    "vocative": 4.2,
    "mentions_jarvis": 0.6,
    "third_person": -4.0,
    "indefinite": -3.0,
    "reported": -2.2,
    "imperative": 2.0,
    "second_person": 1.4,
    "first_person": 0.8,
    "quoted": -1.4,
    "to_someone_else": -2.0,
    "question_to_person": -1.6,
    "ends_question": 0.5,
    "short": 0.3,
    "wake": 1.8,
}
_BIAS = 0.9


def _sigmoid(x: float) -> float:
    import math

    return 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, x))))


def rule_score(found: dict[str, float]) -> float:
    total = _BIAS + sum(_WEIGHTS.get(name, 0.0) * value for name, value in found.items())
    return _sigmoid(total)


def detect_wake(text: str, wake: Optional[dict] = None) -> tuple[bool, dict[str, float]]:
    """Did this sentence *call* the assistant by name?

    Not the same question as `classify`. "Present the report" is addressed to
    Jarvis but does not wake him; "okay, wake up, Jarvis" wakes him and is not
    a command on its own. So the test here is narrower and stricter:

      * the name must appear as a word (``computerised`` never matches), and
      * it must not be the subject of a third-person verb or an indefinite
        reference ("the computer is on my desk", "Jarvis is good at pinouts").

    The name may sit anywhere in the sentence — real clips say "okay, wake up,
    Jarvis" and "hey Rose, can you …" — which is why this does not reuse the
    start-anchored vocative regex alone.
    """
    found = features(text, wake)
    mentioned = found["mentions_jarvis"] > 0 or found["vocative"] > 0
    used_as_subject = found["third_person"] > 0 or found["indefinite"] > 0
    return bool(mentioned and not used_as_subject), found


def classify(text: str, wake: Optional[dict] = None) -> Verdict:
    found = features(text, wake)

    # The client saying "this came from a wake-word capture" (`directed` on the
    # wire, `addressed` here) is the strongest evidence there is: the words were
    # aimed at the assistant on purpose. Asking "did you mean me?" after that is
    # The gate arguing with the user.
    if isinstance(wake, dict) and wake.get("addressed") is True:
        found["imperative"] = found.get("imperative", 0.0) or 1.0
        return Verdict(TO_JARVIS, 0.99, "rules", found, "the client marked this as directed at the assistant")

    # Order matters. "Jarvis is good at pinouts" starts with the name but is not
    # addressed to it, so third-person evidence is checked before the vocative.
    if found["third_person"] and not found["vocative_comma"]:
        return Verdict(ABOUT_JARVIS, 0.08, "rules", found, "talks about Jarvis in the third person")
    if found["indefinite"]:
        return Verdict(ABOUT_JARVIS, 0.1, "rules", found, "refers to a Jarvis rather than this one")
    if found["reported"] and not found["vocative"]:
        return Verdict(ABOUT_JARVIS, 0.12, "rules", found, "reported speech to somebody else")
    if found["vocative"]:
        return Verdict(TO_JARVIS, 0.96, "rules", found, "addressed by name")
    if _CONDITIONAL_COMMAND.match(text):
        found["imperative"] = 1.0
        return Verdict(TO_JARVIS, 0.9, "rules", found, "conditional instruction to the assistant")
    if found["to_someone_else"] and not found["imperative"]:
        return Verdict(ABOUT_JARVIS, 0.22, "rules", found, "talking to a person nearby")

    # A bare imperative with no third party in it is a command, even if the
    # phrasing was not in the verb list. Asking "did you mean..." after "zoom in
    # on Schiphol" is indistinguishable from being ignored, and the action it
    # would take is one undo away.
    if found["imperative"]:
        return Verdict(
            TO_JARVIS,
            max(rule_score(found), 0.8),
            "rules",
            found,
            "bare imperative, no other addressee",
        )

    # With no positive evidence either way, the honest answer is "ask", not a
    # coin flip that can run a side-effecting tool.
    evidence = found["imperative"] or found["second_person"] or found["ends_question"] or found["first_person"]
    score = rule_score(found)
    if not evidence:
        return Verdict(AMBIGUOUS, min(score, 0.5), "rules", found, "no clear evidence either way")
    if score >= HIGH_BAND:
        return Verdict(TO_JARVIS, score, "rules", found, "addressed like a command")
    if score <= LOW_BAND:
        return Verdict(ABOUT_JARVIS, score, "rules", found, "not addressed to the assistant")
    return Verdict(AMBIGUOUS, score, "rules", found, "unclear whether that was for me")


ADDRESSEE_PROMPT = (
    "You decide whether a spoken sentence is addressed to a voice assistant called Jarvis, "
    "or is said to somebody else (possibly about Jarvis). Answer with one word only: "
    "TO if it is addressed to Jarvis, ABOUT otherwise."
)


def band_prompt(text: str) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": ADDRESSEE_PROMPT},
        {"role": "user", "content": text[:300]},
    ]


def parse_band_answer(answer: str) -> Optional[str]:
    cleaned = (answer or "").strip().upper()
    if cleaned.startswith("TO"):
        return TO_JARVIS
    if cleaned.startswith("ABOUT"):
        return ABOUT_JARVIS
    return None


class AddresseeGate:
    """Rules, then one cheap model call in the band. Bias: ask, never guess."""

    def __init__(self, llm=None, ask_on_ambiguous: bool = True) -> None:
        self.llm = llm
        self.ask_on_ambiguous = ask_on_ambiguous

    async def decide(self, text: str, wake: Optional[dict] = None) -> Verdict:
        verdict = classify(text, wake)
        if verdict.label != AMBIGUOUS or self.llm is None:
            logger.debug("addressee %s %.2f (%s)", verdict.label, verdict.score, verdict.reason)
            return verdict
        try:
            response = await self.llm.complete(band_prompt(text), max_tokens=2, temperature=0.0, timeout=4.0)
            label = parse_band_answer(response.text) if response.finish_reason != "error" else None
        except Exception as exc:  # noqa: BLE001 - a gate that raises is worse than a gate that asks
            logger.debug("addressee model failed: %s", exc)
            label = None
        if label is None:
            return Verdict(AMBIGUOUS, verdict.score, "fallback", verdict.features, "couldn't tell; will ask")
        return Verdict(
            label,
            0.8 if label == TO_JARVIS else 0.2,
            "model",
            verdict.features,
            "decided by the small model in the uncertain band",
        )
