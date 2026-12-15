"""M2 gate: addressee accuracy >= 90% on 40 labelled utterances."""

from __future__ import annotations

import pytest

from jarvis_v6.addressee import ABOUT_JARVIS, AMBIGUOUS, TO_JARVIS, classify

TO = [
    "Jarvis, what's the weather in Delft?",
    "hey jarvis play something calm",
    "show me the pinout for the esp32",
    "what time is it",
    "start a fifty minute focus block",
    "how hot is it going to be tomorrow",
    "set a timer for ten minutes",
    "tell me the headlines",
    "what's the resistor for four point seven k",
    "can you check the flights overhead",
    "remind me about the exam on the nineteenth",
    "what did I say about the breadboard ground rail",
    "how many milliamps can A4 supply",
    "pause the timer",
    "read me the news",
    "what's on my calendar tomorrow",
    "convert 220 ohms to colours",
    "give me the pinout for an arduino nano",
    "Jarvis, are you there",
    "what's my next class",
]

ABOUT = [
    "Jarvis is pretty good at pinouts",
    "I told mum that Jarvis can read resistors",
    "he said Jarvis would know",
    "Jarvis said the weather would be fine",
    "my friend thinks Jarvis is creepy",
    "Jarvis is not as clever as he thinks he is",
    "she asked whether Jarvis runs on the laptop",
    "Jarvis likes the cyan theme",
    "I was telling Sam that Jarvis does the timers now",
    "the lecturer said Jarvis is just a chatbot",
    "he reckons Jarvis is overkill for a timer",
    "Jarvis was down yesterday",
    "everyone keeps asking me if Jarvis is real",
    "I explained to Dad that Jarvis is server side",
    "Jarvis should probably stop interrupting",
    "they said Jarvis sounds like the films",
    "my brother wants a Jarvis of his own",
    "Jarvis can do flights apparently",
    "she thinks Jarvis is listening all the time",
    "Jarvis did that thing again yesterday",
]


@pytest.mark.parametrize("utterance", TO)
def test_addressed_to_jarvis(utterance: str) -> None:
    assert classify(utterance).label == TO_JARVIS


@pytest.mark.parametrize("utterance", ABOUT)
def test_about_jarvis(utterance: str) -> None:
    assert classify(utterance).label == ABOUT_JARVIS


def test_accuracy_gate() -> None:
    labelled = [(text, TO_JARVIS) for text in TO] + [(text, ABOUT_JARVIS) for text in ABOUT]
    correct = sum(1 for text, label in labelled if classify(text).label == label)
    accuracy = correct / len(labelled)
    assert len(labelled) == 40
    assert accuracy >= 0.90, f"addressee accuracy {accuracy:.0%} is below the 90% gate"


def test_ambiguous_is_a_real_outcome() -> None:
    """A sentence with no evidence either way must not be guessed."""
    verdict = classify("mm, maybe later")
    assert verdict.label in {AMBIGUOUS, ABOUT_JARVIS}
    assert 0.0 <= verdict.score <= 1.0


def test_wake_flag_biases_towards_jarvis() -> None:
    plain = classify("what's the time")
    woken = classify("what's the time", wake={"detected": True})
    assert woken.score > plain.score


def test_features_are_logged() -> None:
    verdict = classify("Jarvis, show me the weather")
    assert verdict.features["vocative"] == 1.0
    assert verdict.source in {"rules", "model", "fallback"}
    assert verdict.as_payload()["label"] == TO_JARVIS


@pytest.mark.parametrize(
    "utterance",
    [
        "Say only the word: online.",
        "Count slowly from one to sixty.",
        "describe the room",
        "explain why the sky is blue",
        "spell schematic",
        "translate that into Dutch",
        "answer in one sentence",
        "repeat the last thing you said",
        # G1: all of these were ambiguous 0.50 on 147fea9.
        "Arrange the windows in a grid.",
        "Track KLM1023.",
        "Zoom in on Schiphol.",
        "Bring the news back up.",
        "Switch the theme to rose.",
        "Follow that plane.",
    ],
)
def test_ordinary_commands_are_not_ambiguous(utterance: str) -> None:
    """The P1: these scored ambiguous, so a voice client heard silence.

    The imperative list had no say/count/describe/explain, so a plain order
    looked like no evidence at all.
    """
    assert classify(utterance).label == TO_JARVIS


# ---------------------------------------------------------------- I7: wake word
# Note: plain "Jarvis" is the wake phrase, not "Hey Jarvis". A custom word from
# the app settings must work too, and neither may wake on a fragment like "jar".

@pytest.mark.parametrize(
    "utterance",
    [
        "Jarvis",
        "jarvis",
        "JARVIS",
        "Jarvis.",
        "Jarvis!",
        "Jarvis?",
        "Jarvis,",
        "  Jarvis  ",
        "Hey Jarvis",
        "hey jarvis",
        "ok jarvis",
        "okay jarvis",
        "hello Jarvis",
    ],
)
def test_plain_jarvis_alone_addresses_him(utterance: str) -> None:
    verdict = classify(utterance)
    assert verdict.label == TO_JARVIS, (utterance, verdict.as_payload())
    assert verdict.score >= 0.9


@pytest.mark.parametrize("utterance", ["jar", "jarv", "jarvi", "the jar", "java"])
def test_a_fragment_of_the_name_is_not_a_wake(utterance: str) -> None:
    assert classify(utterance).label != TO_JARVIS


def test_plain_jarvis_with_a_command_still_addresses_him() -> None:
    assert classify("Jarvis what's the weather").label == TO_JARVIS
    assert classify("Jarvis, open the map").label == TO_JARVIS


class TestCustomWakeWord:
    WORD = {"word": "computer"}

    @pytest.mark.parametrize(
        "utterance",
        [
            "computer",
            "Computer",
            "computer!",
            "Computer, what's the weather in Delft",
            "hey computer",
            "hey computer, show me the map",
            "okay computer, start a timer",
            "computer, are you there",
        ],
    )
    def test_custom_word_is_a_vocative(self, utterance: str) -> None:
        verdict = classify(utterance, self.WORD)
        assert verdict.label == TO_JARVIS, (utterance, verdict.as_payload())

    def test_default_word_still_works_when_a_custom_one_is_set(self) -> None:
        assert classify("Jarvis, what's the weather", self.WORD).label == TO_JARVIS

    def test_custom_word_in_the_third_person_is_not_addressed(self) -> None:
        assert classify("the computer is on my desk", self.WORD).label == ABOUT_JARVIS
        assert classify("my computer is broken", self.WORD).label == ABOUT_JARVIS

    def test_custom_word_does_not_match_inside_another_word(self) -> None:
        assert classify("computerised control systems are fun", self.WORD).label != TO_JARVIS

    def test_a_detected_wake_with_no_name_in_the_transcript(self) -> None:
        verdict = classify("what's the weather", {"word": "computer", "detected": True})
        assert verdict.label == TO_JARVIS
        assert verdict.features["wake"] == 1.0

    @pytest.mark.parametrize("bad", ["jar", "12", "", "   ", "a" * 40, "what!", None, 7])
    def test_an_unusable_custom_word_falls_back_to_jarvis(self, bad) -> None:
        from jarvis_v6.addressee import normalise_wake

        assert normalise_wake({"word": bad})["word"] == "jarvis"
        assert classify("Jarvis, what's the weather", {"word": bad}).label == TO_JARVIS

    def test_two_word_and_hyphenated_wake_words(self) -> None:
        assert classify("computer one, what's the weather", {"word": "computer one"}).label == TO_JARVIS
        assert classify("big-red, what's the weather", {"word": "big-red"}).label == TO_JARVIS

    def test_normalise_accepts_phrase_and_name_keys(self) -> None:
        from jarvis_v6.addressee import normalise_wake

        assert normalise_wake({"phrase": "Computer"})["word"] == "computer"
        assert normalise_wake({"name": "  COMPUTER  "})["word"] == "computer"
        assert normalise_wake(None) == {"detected": False, "word": "jarvis", "names": ("jarvis",)}


# ------------------------------------------------------- I7: over the wire
def _token(client) -> dict[str, str]:
    from jarvis_v6.auth import AuthService

    state = client.app.state.jarvis
    code, _ = AuthService(state.db, state.settings).start_pairing()
    paired = client.post("/v1/pair", json={"code": code, "device_name": "wake test", "platform": "desktop"})
    issued = client.post("/v1/auth/token", json={"device_token": paired.json()["device_token"]})
    return {"Authorization": f"Bearer {issued.json()['access_token']}"}


def test_turn_accepts_a_custom_wake_word_from_the_client(client) -> None:
    headers = _token(client)
    response = client.post(
        "/v1/turns",
        headers=headers,
        json={"text": "computer, what's the weather in Delft", "wake_word": "computer"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["addressee"]["label"] == TO_JARVIS


def test_turn_without_the_wake_word_is_not_addressed(client) -> None:
    headers = _token(client)
    response = client.post(
        "/v1/turns", headers=headers, json={"text": "computer, what's the weather in Delft"}
    )
    assert response.status_code == 200
    assert response.json()["addressee"]["label"] != TO_JARVIS


def test_turn_accepts_the_wake_dictionary_form(client) -> None:
    headers = _token(client)
    response = client.post(
        "/v1/turns",
        headers=headers,
        json={"text": "Jarvis", "wake": {"word": "computer"}},
    )
    assert response.status_code == 200
    assert response.json()["addressee"]["label"] == TO_JARVIS


def test_plain_jarvis_over_http_is_addressed(client) -> None:
    headers = _token(client)
    response = client.post("/v1/turns", headers=headers, json={"text": "Jarvis"})
    assert response.status_code == 200
    assert response.json()["addressee"]["label"] == TO_JARVIS


def test_socket_hello_carries_the_wake_word(client) -> None:
    """The app sends its configured word once at hello; every later turn uses it."""
    from starlette.testclient import TestClient

    headers = _token(client)
    with client.websocket_connect("/v1/ws", headers=headers) as ws:
        ws.send_json({"type": "sys.hello", "client_type": "desktop", "client_version": "test",
                      "capabilities": ["system"], "wake_word": "computer"})
        hello = ws.receive_json()
        assert hello["type"] == "sys.hello"
        conns = client.app.state.jarvis.hub.connections(client.app.state.jarvis.db.list_devices()[0]["id"])
        assert conns and conns[0].wake_word == "computer"


# ----------------------------------------------------------------- v8 wake
def test_a_wake_word_in_the_middle_of_a_sentence_still_wakes_him() -> None:
    """Real clips say "okay, wake up, Jarvis" and "hey Rose, can you …".

    A start-anchored vocative misses both, so wake detection is a name test,
    not the addressing test.
    """
    from jarvis_v6.addressee import detect_wake

    for text in (
        "Okay, wake up, Jarvis.",
        "Okay, Jarvis, are you up?",
        "Hey Jarvis, open the news.",
        "Jarvis?",
        "jarvis open the map",
    ):
        hit, _found = detect_wake(text)
        assert hit is True, text


def test_the_name_used_about_him_does_not_wake_him() -> None:
    from jarvis_v6.addressee import detect_wake

    for text in (
        "Jarvis is good at pinouts.",
        "The computer is on my desk.",
        "A computer can do that faster.",
        "I read a comparison of computer models.",
        "computerised",
        "Take a look at my desk.",
    ):
        hit, _found = detect_wake(text)
        assert hit is False, text


def test_a_custom_wake_word_is_detected_the_same_way() -> None:
    from jarvis_v6.addressee import detect_wake

    assert detect_wake("Hey computer, show me the map.", {"word": "computer"})[0] is True
    assert detect_wake("Hey computer, show me the map.")[0] is False
    assert detect_wake("The computer is on my desk.", {"word": "computer"})[0] is False


def test_a_directed_message_does_not_get_asked_who_it_was_for() -> None:
    """The client's `directed` flag is evidence, not a hint (B1-021).

    "Go back to the previous theme" is two words of context and no vocative, so
    the rules alone called it ambiguous and the gate spent a model call on it,
    then asked "were you speaking to me?". A message the client captured on the
    wake word cannot be somebody else's sentence.
    """
    verdict = classify("Go back to the previous theme.", {"addressed": True})
    assert verdict.label == TO_JARVIS and verdict.score >= 0.8
    # Without that flag the third-person case is still not a command.
    assert classify("He said switch it on.").label == ABOUT_JARVIS
    # And the verbs themselves now carry it unaided.
    assert classify("Go back to the previous theme.").label == TO_JARVIS
