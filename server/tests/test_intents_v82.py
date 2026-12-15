"""The deterministic command path for explicit UI commands.

Each row here is a real prompt from the Batch 1 that spent two model calls
on something the sentence already said. A false positive is worse than a miss:
the model path is correct, just slower, so every "must not" case is tested too.
"""

from __future__ import annotations

import pytest

from jarvis_v6.addressee import TO_JARVIS, classify
from jarvis_v6.intents import plan

UI = {"ui", "vision", "system"}


@pytest.mark.asyncio
async def test_the_first_eight_ui_commands_are_deterministic() -> None:
    cases = {
        "Could you open the news for me?": ("ui.open_view", {"view": "news"}),
        "Bring up the 3D map, please.": ("ui.open_view", {"view": "map3d"}),
        "Take me back to the home screen.": ("ui.open_view", {"view": "home"}),
        "Switch to the rose theme.": ("ui.set_theme", {"theme": "rose"}),
        "Put my open windows in a grid.": ("ui.arrange", {"layout": "grid"}),
        "Could you open the PCB editor?": ("ui.open_view", {"view": "pcb"}),
    }
    for text, (name, args) in cases.items():
        command = await plan(text, UI)
        assert command is not None, text
        assert command.tools[0] == (name, args), (text, command.tools)
        assert command.reply


@pytest.mark.asyncio
async def test_an_unspecified_window_asks_instead_of_opening_one() -> None:
    command = await plan("Could you open a window for me?", UI)
    assert command is not None
    assert command.tools == []
    assert "which window" in command.reply.lower()


@pytest.mark.asyncio
async def test_a_place_on_the_map_navigates_and_says_where() -> None:
    command = await plan("Show me Amsterdam on the map.", UI)
    assert command is not None, "geocoding did not answer; the model path stays valid"
    assert command.tools[0][0] == "ui.open_view"
    navigate = command.tools[1]
    assert navigate[0] == "ui.map_navigate"
    assert abs(navigate[1]["lat"] - 52.37) < 0.1
    assert abs(navigate[1]["lon"] - 4.90) < 0.1


@pytest.mark.asyncio
async def test_a_layer_sentence_may_join_two_actions() -> None:
    command = await plan("Open the map and turn on the aircraft layer.", UI)
    assert command is not None
    assert [name for name, _ in command.tools] == ["ui.open_view", "ui.map_layer"]
    assert command.tools[1][1] == {"layer": "aircraft", "on": True}


@pytest.mark.asyncio
async def test_real_language_is_left_to_the_model() -> None:
    for text in (
        "Could you open the news and read me the headlines?",
        "Don't open the news.",
        "Should I open the news?",
        "What is on the news?",
        "Open something for me.",
        "Why is the map not loading?",
        "Take me to Rotterdam old town and find a cafe",
    ):
        assert await plan(text, UI) is None, text


@pytest.mark.asyncio
async def test_no_ui_capability_means_no_fast_path() -> None:
    assert await plan("Open the news.", set()) is None


@pytest.mark.asyncio
async def test_a_multi_action_map_sentence_is_one_deterministic_turn() -> None:
    text = (
        "Take me to the Rotterdam port in 3D with ships visible, "
        "but hide aircraft and satellites."
    )
    command = await plan(text, UI)
    assert command is not None
    names = [name for name, _ in command.tools]
    assert names[:2] == ["ui.open_view", "ui.map_navigate"]
    assert command.tools[0][1]["view"] == "map3d"
    assert abs(command.tools[1][1]["lat"] - 51.95) < 0.05
    assert abs(command.tools[1][1]["lon"] - 4.14) < 0.05
    layers = dict((args["layer"], args["on"]) for name, args in command.tools[2:] if name == "ui.map_layer")
    assert layers == {"ships": True, "aircraft": False, "satellites": False}


@pytest.mark.asyncio
async def test_two_towns_become_a_centre_and_a_zoom() -> None:
    command = await plan(
        "Show the area between Delft and The Hague on the 2D map, with weather radar and airports visible.",
        UI,
    )
    assert command is not None
    navigate = [args for name, args in command.tools if name == "ui.map_navigate"][0]
    assert abs(navigate["lat"] - 52.04) < 0.1 and abs(navigate["lon"] - 4.33) < 0.15
    assert navigate["zoom"] <= 10


@pytest.mark.asyncio
async def test_an_ambiguous_town_asks_before_navigating() -> None:
    command = await plan("Go to Springfield on the map. I mean the town, not a street.", UI)
    assert command is not None
    assert command.tools == []
    assert "springfield" in command.reply.lower()


@pytest.mark.asyncio
async def test_a_flight_without_a_callsign_asks() -> None:
    command = await plan("Can you track a flight for me?", UI)
    assert command is not None and command.tools == []
    assert "callsign" in command.reply.lower()


@pytest.mark.asyncio
async def test_a_layer_only_sentence_does_not_move_the_map() -> None:
    command = await plan("Now hide aircraft and leave the map where it is.", UI)
    assert command is not None
    assert command.tools == [("ui.map_layer", {"layer": "aircraft", "on": False})]


@pytest.mark.asyncio
async def test_weather_is_answered_from_the_tool_not_the_model() -> None:
    command = await plan("How is the weather in Delft right now?", set())
    assert command is not None and command.kind == "weather"
    assert command.tools == [("weather.any", {"place": "delft"})]
    line = command.formatter({"temperature_c": 5.4, "condition": "Clear sky", "place": "Delft"})
    assert line == "Clear sky, 5°C in Delft."
    assert command.formatter({"temperature_c": None}) == ""


@pytest.mark.asyncio
async def test_docker_logs_are_an_honest_limitation() -> None:
    command = await plan("Can you show me the Docker container logs on your backend server?", set())
    assert command is not None and command.tools == []
    assert "Docker logs" in command.reply


@pytest.mark.asyncio
async def test_timer_turns_skip_the_model() -> None:
    start = await plan("Set a timer for five minutes.", {"ui"}, set())
    assert start is not None and start.tools == [("timer.start", {"minutes": 5})]
    pause = await plan("Pause it.", {"ui"}, {"timer.start"})
    assert pause is not None and pause.tools == [("timer.pause", {})]
    status = await plan("How much time is left on it?", {"ui"}, {"timer.start", "timer.pause"})
    assert status is not None and status.tools == [("timer.status", {})]
    assert status.formatter({"clock": "04:12", "running": True}) == "04:12 left on the timer."
    # With no timer in context, "pause it" is ambiguous and stays with the model.
    assert await plan("Pause it.", {"ui"}, set()) is None


@pytest.mark.asyncio
async def test_screenshot_is_a_command_not_a_question() -> None:
    verdict = classify("Take a screenshot of the Jarvis app, please.")
    assert verdict.label == TO_JARVIS
    command = await plan("Take a screenshot of the Jarvis app, please.", {"ui"})
    assert command is not None and command.tools == [("ui.screenshot_app", {})]


def test_conditional_instruction_is_addressed_to_jarvis() -> None:
    verdict = classify(
        "If KLM1023 is on the map, select it and switch straight to cockpit view. "
        "If it is absent, leave the camera alone."
    )
    assert verdict.label == TO_JARVIS and verdict.score >= 0.8


@pytest.mark.asyncio
async def test_weather_follow_up_uses_the_previous_tool() -> None:
    command = await plan("And what about The Hague?", {"ui"}, {"weather.any"})
    assert command is not None and command.tools == [("weather.any", {"place": "the hague"})]
    assert await plan("What about the other one?", {"ui"}, {"weather.any"}) is None


# ------------------------------------------------------------------ follow-ups
# The 19:34 run: the first turn of a multi-turn row is a model call because
# the sentence depends on what the last turn did. These rows pin the dependency.

MAP_OPEN = {
    "view": "map",
    "views": ["map"],
    "map": {"lat": 52.3105, "lon": 4.7683, "zoom": 10},
    "layer": "aircraft",
    "theme": "rose",
    "theme_previous": "jarvis",
    "tool": "ui.map_layer",
}


@pytest.mark.asyncio
async def test_an_airport_name_geocodes_through_its_place_type() -> None:
    # Open-Meteo knows "Schiphol" and not "Schiphol Airport"; the geocoder is not
    # the reason a map turn should cost two model calls.
    command = await plan("Now take me to Schiphol Airport.", UI, set(), MAP_OPEN)
    assert command is not None and command.kind == "map"
    # The map is already on screen, so this moves the camera instead of opening
    # a second map view (B1-015 turn 2).
    assert [name for name, _ in command.tools] == ["ui.map_navigate"]
    # With no map open the view still has to be opened first.
    fresh = await plan("Now take me to Schiphol Airport.", UI, set(), {})
    assert fresh is not None
    assert [name for name, _ in fresh.tools] == ["ui.open_view", "ui.map_navigate"]
    lat, lon = command.tools[0][1]["lat"], command.tools[0][1]["lon"]
    assert 52.2 < lat < 52.4 and 4.6 < lon < 4.9


@pytest.mark.asyncio
async def test_zoom_in_uses_the_centre_the_last_turn_left() -> None:
    command = await plan("Zoom in closer to the airport.", UI, set(), MAP_OPEN)
    assert command is not None and command.tools == [
        ("ui.map_navigate", {"lat": 52.3105, "lon": 4.7683, "zoom": 11})
    ]
    # Without a recorded centre the camera would have to be guessed.
    assert await plan("Zoom in closer.", UI, set(), {"view": "map"}) is None
    # Not a map, not a zoom.
    assert await plan("Zoom in closer.", UI, set(), {"view": "news", "map": {"lat": 1, "lon": 2}}) is None
    assert await plan("Go back to the previous theme.", UI, set(), {"view": "map", "map": {"lat": 1, "lon": 2, "zoom": 9}}) is None


@pytest.mark.asyncio
async def test_that_layer_off_means_the_layer_the_last_turn_touched() -> None:
    command = await plan("Turn that layer off again.", UI, set(), MAP_OPEN)
    assert command is not None
    assert command.tools == [("ui.map_layer", {"layer": "aircraft", "on": False})]
    assert await plan("Turn that layer off again.", UI, set(), {"view": "map"}) is None


@pytest.mark.asyncio
async def test_close_it_again_closes_the_open_window_only() -> None:
    command = await plan("Close it again.", UI, set(), {"view": "weather", "views": ["weather"]})
    assert command is not None and command.tools == [("ui.close_view", {"view": "weather"})]
    # Nothing recorded open: the model gets the sentence rather than a guess.
    assert await plan("Close it again.", UI, set(), {"views": []}) is None
    # Two windows open and a bare pronoun: the newest acked view is the
    # referent, so "close it again" closes the weather (B1-018).
    two = await plan("Close it again.", UI, set(), {"views": ["news", "weather"]})
    assert two is not None and two.tools == [("ui.close_view", {"view": "weather"})]
    # A quantifier is still a question, never a pick.
    quantifier = await plan("Close one of those two.", UI, set(), {"views": ["news", "weather"]})
    assert quantifier is not None and quantifier.tools == []


@pytest.mark.asyncio
async def test_one_of_those_two_is_a_question_even_with_two_open() -> None:
    # B1-022: this closed the news and then told the user it had.
    command = await plan(
        "Close one of those two for me.", UI, set(), {"views": ["news", "weather"]}
    )
    assert command is not None and command.tools == [] and command.kind == "clarify"
    assert "news" in command.reply and "weather" in command.reply


@pytest.mark.asyncio
async def test_do_the_same_for_repeats_the_last_tool() -> None:
    command = await plan(
        "Now do the same for solar power.", UI, set(), {"tool": "news.search"}
    )
    assert command is not None
    assert command.tools == [("news.search", {"topic": "solar power", "limit": 3})]
    assert command.formatter is not None
    assert command.formatter({"items": [{"title": "Solar record", "source": "NOS"}]}) == "Solar record, from NOS."
    # Nothing to repeat is a model turn, not a guess.
    assert await plan("Now do the same for solar power.", UI, set(), {"tool": "ui.set_theme"}) is None


@pytest.mark.asyncio
async def test_latest_news_about_a_topic_is_a_search_not_a_view() -> None:
    command = await plan("Show me the latest news about electric cars.", UI, set(), {})
    assert command is not None
    assert command.tools == [("news.search", {"topic": "electric cars", "limit": 3})]
    # "What is on the news?" is a question about the bulletin.
    assert await plan("What is on the news?", UI, set(), {}) is None


@pytest.mark.asyncio
async def test_two_view_opens_in_one_sentence_run_in_order() -> None:
    command = await plan("Open the news first, then the weather view.", UI, set(), {})
    assert command is not None
    assert command.tools == [("ui.open_view", {"view": "news"}), ("ui.open_view", {"view": "weather"})]
    # A view and something else is still one action, still the model's.
    assert await plan("Open the news and read me the headlines.", UI, set(), {}) is None


@pytest.mark.asyncio
async def test_two_views_beside_each_other_are_opened_and_split() -> None:
    # B2-028: the sentence already names both windows and the split, so a model
    # round only added latency (4261 ms live).
    command = await plan("Open chat beside the document view, with chat on the right.", UI, set(), {})
    assert command is not None
    assert command.tools == [
        ("ui.open_view", {"view": "document"}),
        ("ui.open_view", {"view": "chat"}),
        ("ui.arrange", {"layout": "split-right", "views": ["chat", "document"]}),
    ]
    assert command.reply == "Chat on the right, document on the left."
    # The other way round is the other side.
    flipped = await plan("Put the weather beside the map, with weather on the left.", UI, set(), {})
    assert flipped is not None
    assert flipped.tools[-1] == (
        "ui.arrange",
        {"layout": "split-right", "views": ["map", "weather"]},
    )
    # No named side: the second window takes the right.
    default = await plan("Show the map next to the news.", UI, set(), {})
    assert default is not None
    assert default.tools[-1] == ("ui.arrange", {"layout": "split-right", "views": ["news", "map"]})
    # More than two views, or a third action, is not this parser's business.
    assert await plan("Open chat beside the document and turn on the radar.", UI, set(), {}) != (
        None
    )  # still a command, but not a two-view split
    assert await plan(
        "Open the five views side by side with chat on the right.", UI, set(), {}
    ) is None


@pytest.mark.asyncio
async def test_back_to_the_previous_theme_needs_the_previous_theme() -> None:
    command = await plan("Go back to the previous theme.", UI, set(), MAP_OPEN)
    assert command is not None and command.tools == [("ui.set_theme", {"theme": "jarvis"})]
    assert await plan("Go back to the previous theme.", UI, set(), {"theme": "rose"}) is None


# ------------------------------------------------------- flights, tasks, memory
@pytest.mark.asyncio
async def test_a_callsign_turn_calls_list_select_and_camera() -> None:
    """B2-001: the model called track_flight and select, never list or camera."""
    command = await plan(
        "Find KLM1023 near Schiphol, select it and put the camera in chase mode",
        UI, set(), {},
    )
    assert command is not None
    names = [name for name, _ in command.tools]
    # The camera is a decided call now: it only runs when the select worked
    # (BUG-25 framed an aircraft whose select had just failed).
    assert names == ["ui.flight.list", "ui.flight.select"]
    args = dict(command.tools)
    assert args["ui.flight.select"] == {"callsign": "KLM1023", "follow": "chase"}
    camera, _ = command.decide("ui.flight.select", {"ok": True, "selected": True, "following": True})
    assert camera == [("ui.flight.camera", {"callsign": "KLM1023", "view": "map"})]
    assert command.decide("ui.flight.select", {"ok": False, "error": {"code": "invalid_arguments"}})[0] == []
    # The line is built from the calls' own answers, so a timed-out select cannot
    # be reported as a selection (B1-012 ran 22.6 s retrying one).
    line = command.formatter_all(
        [
            {"flights": [{"callsign": "KLM1023"}]},
            {"ok": True},
            {"ok": True},
        ]
    )
    assert "camera" in line and "KLM1023 selected" in line


@pytest.mark.asyncio
async def test_a_failed_select_is_never_reported_as_a_selection() -> None:
    """BUG-25: the shipped client fails a select as ok:false + an error code.

    It never sends `selected:false`, so the old handler never fired on the path a
    user walks: the promise was kept, the camera was called on an aircraft that
    was not loaded, and a 75 ms refusal was spoken as "didn't answer in time".
    """
    command = await plan(
        "Find TRA5151 and give me the side view of the aircraft without moving to cockpit mode.",
        UI, set(), {},
    )
    assert command is not None
    for code, phrase in (
        ("invalid_arguments", "isn't in the feed"),
        ("upstream_unavailable", "flight layer has no aircraft"),
        ("timeout", "didn't answer the select"),
    ):
        line = command.formatter_all(
            [
                {"flights": [], "found": True},
                {"ok": False, "error": {"code": code, "message": "no loaded aircraft matches 'TRA5151'"}},
            ]
        )
        assert phrase in line, (code, line)
        assert "selected," not in line and "camera framed" not in line, (code, line)
    # A camera that refused after a real selection is not spoken as framed.
    moved = command.formatter_all(
        [
            {"flights": [{"callsign": "TRA5151"}], "found": True},
            {"ok": True, "selected": True, "following": True},
            {"ok": False, "error": {"code": "invalid_arguments"}},
        ]
    )
    assert "TRA5151 selected" in moved and "camera didn't move" in moved


@pytest.mark.asyncio
async def test_a_flight_list_with_a_filter_calls_list_and_filter() -> None:
    """B2-002 / B2-005: no list, no filter, and the turn spent 7-8 s on nothing."""
    for text, expected in (
        ("Show me the flights around Rotterdam, but filter the list to easyJet aircraft",
         {"type": "easyJet"}),
        ("Show flights near Delft and filter for aircraft above 10,000 feet.",
         {"min_altitude": 10000}),
    ):
        command = await plan(text, UI, set(), {})
        assert command is not None, text
        names = [name for name, _ in command.tools]
        # A named place also moves the map there (B2-002 had no centre and
        # described a zero-row feed as "flights on screen").
        assert names[0] == "ui.open_view"
        if "Rotterdam" in text or "Delft" in text:
            assert "ui.map_navigate" in names, text
        assert names[-2:] == ["ui.flight.list", "ui.flight.filter"], text
        assert dict(command.tools)["ui.flight.filter"] == expected
        assert command.formatter_all is not None


@pytest.mark.asyncio
async def test_either_of_two_callsigns_asks_instead_of_flying() -> None:
    """B2-008 spent 15.5 s and three tool rounds deciding not to decide."""
    command = await plan(
        "Follow either KLM1023 or EZY4567 in chase mode, whichever one I meant.",
        UI, set(), {},
    )
    assert command is not None and command.tools == [] and command.kind == "clarify"
    assert "KLM1023" in command.reply and "EZY4567" in command.reply


@pytest.mark.asyncio
async def test_add_a_task_is_a_write_not_a_list_read() -> None:
    """B2-018: three task.list calls, and the task was never added."""
    command = await plan("Add a task called Check antenna cable.", UI, set(), {})
    assert command is not None and command.tools == [("task.add", {"title": "Check antenna cable"})]
    again = await plan("Add another called Check power supply.", UI, set(), {})
    assert again is not None and again.tools == [("task.add", {"title": "Check power supply"})]
    # A read is still a read, and it is served by task.list so the turn has
    # evidence (B2-018 turn 3 used to answer from the model with no tool).
    read = await plan("Read those two back to me without adding them again.", UI, set(), {})
    assert read is not None and read.tools == [("task.list", {"limit": 20})]


@pytest.mark.asyncio
async def test_remember_that_writes_the_fact_it_was_told() -> None:
    """B2-019: the model searched memory and wrote nothing."""
    command = await plan("Remember that my test bench is called Atlas.", UI, set(), {})
    assert command is not None
    assert command.tools == [
        ("memory.remember", {"key": "test bench", "value": "Atlas", "overwrite": True})
    ]
    correct = await plan("Actually, it is called Orion, not Atlas.", UI, set(), {"fact_key": "test bench"})
    assert correct is not None
    assert correct.tools == [
        ("memory.remember", {"key": "test bench", "value": "Orion", "overwrite": True})
    ]
    # With no fact to correct, the correction is the model's sentence.
    assert await plan("Actually, it is called Orion, not Atlas.", UI, set(), {}) is None


@pytest.mark.asyncio
async def test_compare_the_two_uses_the_two_places_already_asked_about() -> None:
    """B2-022 turn 3: 15.8 s for a comparison of two cached numbers."""
    command = await plan(
        "Compare the two without changing the open view.",
        UI, {"weather.any"}, {"weather_places": ["Delft", "The Hague"]},
    )
    assert command is not None
    assert command.tools == [("weather.any", {"place": "Delft"}), ("weather.any", {"place": "The Hague"})]
    assert command.formatter_all is not None
    line = command.formatter_all(
        [
            {"place": "Delft", "temperature_c": 9.4, "condition": "Overcast"},
            {"place": "The Hague", "temperature_c": 9.2, "condition": "Overcast"},
        ]
    )
    assert "Delft 9" in line and "The Hague 9" in line and "both overcast" in line
    assert await plan("Compare the two.", UI, set(), {"weather_places": ["Delft"]}) is None


@pytest.mark.asyncio
async def test_spotify_without_a_sign_in_says_so_in_one_line() -> None:
    """Owner priority 21:20: never a fake success, and never a model round."""
    state = {
        "spotify_ready": False,
        "spotify_missing": ["a Spotify client ID", "one Spotify sign-in (the Connect button)"],
    }
    for text in (
        "Play some Daft Punk",
        "Pause the music",
        "Skip this song",
        "Play my Discover Weekly playlist",
        "Set Spotify volume to 30",
        "What Spotify devices do I have?",
    ):
        command = await plan(text, {"ui", "control"}, set(), state)
        assert command is not None, text
        assert command.tools == [], text
        assert command.reply.startswith("Spotify isn't connected yet, Sir."), text
        assert "client ID" in command.reply, text
    # A question about the current track asks the client first (B1-044): the
    # turn then carries nowplaying.status, and the honest line is the answer
    # when the read says nothing.
    asked = await plan("What song am I listening to right now?", {"ui", "control"}, set(), state)
    assert asked is not None and asked.tools == [("nowplaying.status", {})]
    assert asked.tolerate_failure is True
    # Once it is connected the sentence belongs to the model and the tools.
    assert await plan("Play some Daft Punk", {"ui", "control"}, set(), {"spotify_ready": True}) is None
    # A video is not music.
    assert await plan("Play the video from yesterday", {"ui"}, set(), state) is None


@pytest.mark.asyncio
async def test_a_conditional_flight_never_acts_on_the_absent_branch() -> None:
    """B2-006: 20.5 s, five tool rounds, and a select the condition never allowed."""
    command = await plan(
        "If KLM1023 is on the map, select it and switch straight to cockpit view. "
        "If it is absent, leave the camera alone.",
        UI, set(), {},
    )
    assert command is not None and command.decide is not None
    assert [name for name, _ in command.tools] == ["ui.flight.list"]
    present, _ = command.decide("ui.flight.list", {"flights": [{"callsign": "KLM1023"}]})
    assert [name for name, _ in present] == ["ui.flight.select", "ui.flight.camera"]
    assert dict(present)["ui.flight.select"]["follow"] == "cockpit"
    absent, _ = command.decide("ui.flight.list", {"flights": []})
    assert absent == []
    assert "left the camera alone" in command.formatter_all([{"flights": []}])
    # An unreadable answer is not a "present": nothing is selected on a guess.
    unknown, _ = command.decide("ui.flight.list", {})
    assert unknown == []
    assert "left the camera alone" in command.formatter_all([{}])


@pytest.mark.asyncio
async def test_read_back_two_tasks_counts_the_two_just_added() -> None:
    """B2-018 turn 3 answered "12 on the list" from every run the store had kept."""
    command = await plan("Read those two back to me without adding them again.", UI, set(), {})
    assert command is not None and command.tools == [("task.list", {"limit": 20})]
    rows = {
        "tasks": [
            {"id": 5, "title": "Check antenna cable"},
            {"id": 11, "title": "Check antenna cable"},
            {"id": 12, "title": "Check power supply"},
            {"id": 6, "title": "Buy solder"},
        ]
    }
    line = command.formatter(rows)
    assert "The 2 most recent" in line
    assert "Check power supply" in line and "Check antenna cable" in line
    assert "4 open in all" in line
    assert "Buy solder" not in line.split("open in all")[0]


@pytest.mark.asyncio
async def test_a_three_d_request_actually_switches_the_map_mode() -> None:
    """BUG-23: "make that the 3D map" stayed 2D because open_view was skipped."""
    command = await plan(
        "No, make that the 3D map over Rotterdam instead. Keep aircraft visible.",
        UI, set(), {"view": "map", "views": ["map"]},
    )
    assert command is not None
    args = dict(command.tools)
    assert args["ui.open_view"]["view"] == "map3d"
    assert args["ui.open_view"]["lat"] == 51.9225
    # Staying in the same mode still only moves the camera (B1-015 turn 2).
    same = await plan("Map over Delft.", UI, set(), {"view": "map", "views": ["map"]})
    assert same is not None
    assert [name for name, _ in same.tools] == ["ui.map_navigate"]


@pytest.mark.asyncio
async def test_a_contract_ack_that_says_not_selected_is_not_a_selection() -> None:
    """BUG-22: `{ok: true, selected: false}` was reported as "TRA5151 selected"."""
    command = await plan(
        "Find TRA5151 and give me the side view of the aircraft without moving to cockpit mode.",
        UI, set(), {},
    )
    assert command is not None
    absent = command.formatter_all(
        [
            {"flights": [], "found": False},
            {"callsign": "TRA5151", "selected": False, "follow": "chase", "following": False},
            {"ok": True},
        ]
    )
    assert "isn't in the feed" in absent and "camera stays where it was" in absent
    assert "selected, chase follow" not in absent


@pytest.mark.asyncio
async def test_the_conditional_reads_the_desktops_own_ack_shape() -> None:
    """The client answers ui.flight.list with {count, total, aircraft: [...]}.

    Its rows live under `aircraft`, not `flights`: without that key a present
    flight looked unreadable and the turn gave up (B2-006 on cfad069).
    """
    command = await plan(
        "If KLM1023 is on the map, select it and switch straight to cockpit view. "
        "If it is absent, leave the camera alone.",
        UI, set(), {},
    )
    assert command is not None and command.decide is not None
    present, _ = command.decide(
        "ui.flight.list", {"count": 1, "total": 3, "aircraft": [{"callsign": "KLM1023"}]}
    )
    assert [name for name, _ in present] == ["ui.flight.select", "ui.flight.camera"]
    absent, _ = command.decide("ui.flight.list", {"count": 0, "total": 3, "aircraft": []})
    assert absent == []
    assert "isn't in the list" in command.formatter_all(
        [{"count": 0, "total": 3, "aircraft": []}]
    )


@pytest.mark.asyncio
async def test_the_conditional_turn_ends_after_three_calls() -> None:
    """The fast path must answer in its own words.

    With an empty reply the turn fell back to the model, which re-issued
    select(none) + select(cockpit) after the conditional had already selected:
    5 client calls for 3, 7877 ms, 3394 ms before first audio.
    """
    command = await plan(
        "If KLM1023 is on the map, select it and switch straight to cockpit view. "
        "If it is absent, leave the camera alone.",
        UI, set(), {},
    )
    assert command is not None and command.formatter_all is not None
    assert command.reply == ""
    line = command.formatter_all(
        [
            {"count": 1, "aircraft": [{"callsign": "KLM1023"}]},
            {"callsign": "KLM1023", "selected": True, "following": True, "follow": "cockpit"},
            {"callsign": "KLM1023", "view": "map", "effective_camera": "cockpit"},
        ]
    )
    assert line == "KLM1023 selected, and the camera is in cockpit view following it."
    # A camera that answered with its own mode is described as that mode, and a
    # select that refused is never reported as a selection.
    assert command.formatter_all(
        [
            {"count": 1, "aircraft": [{"callsign": "KLM1023"}]},
            {"selected": True, "following": True},
            {"effective_camera": "map"},
        ]
    ) == "KLM1023 selected, and the camera is in map view."
    refused = command.formatter_all(
        [
            {"count": 1, "aircraft": [{"callsign": "KLM1023"}]},
            {"selected": False, "following": False},
        ]
    )
    assert "not selected" in refused and "selected, and the camera" not in refused
    # No list rows and no select call: the honest absent line, not a model round.
    assert "isn't in the list" in command.formatter_all([{"count": 0, "aircraft": []}])
    assert "can't read" in command.formatter_all([{"ok": False, "error": {}}])


@pytest.mark.asyncio
async def test_a_stats_reader_with_no_bridge_still_answers_in_one_line() -> None:
    """B1-027 19.3 s / B1-030 16.7 s: the model retried a not_supported read."""
    for text in (
        "Show me the system statistics you have access to.",
        "Can you check the machine for me?",
    ):
        command = await plan(text, UI, set(), {})
        assert command is not None and command.tolerate_failure, text
        assert [name for name, _ in command.tools] == ["system.stats"]
        line = command.formatter_all([{"ok": False, "error": {"code": "not_supported"}}])
        assert "no native bridge" in line and "desktop shell" in line
        # A real reading still wins.
        assert command.formatter_all([{"cpu_pct": 12, "mem_percent": 41, "host": "MSI"}]) == (
            "Right now: CPU 12%, memory 41%. From the MSI."
        )
        # An empty or unreadable answer is still one honest sentence.
        assert command.formatter_all([{}]) != ""
        assert command.formatter_all([{"ok": False, "error": {"code": "timeout"}}]) != ""


@pytest.mark.asyncio
async def test_a_camera_question_reads_the_camera_not_a_memory() -> None:
    """B1-035 answered "Orion, Sir, for test_bench" after calling memory.search."""
    command = await plan("What can you see through my camera right now?", UI, set(), {})
    assert command is not None and command.tolerate_failure
    assert [name for name, _ in command.tools] == ["vision.objects.detect"]
    assert command.formatter_all([{"objects": [{"label": "resistor"}, {"label": "capacitor"}]}]) == (
        "Through the camera I can see resistor and capacitor."
    )
    assert "camera" in command.formatter_all([{"objects": []}])
    assert "no camera reader" in command.formatter_all([{"ok": False, "error": {"code": "not_supported"}}])
    # The desk-view rows keep their own parser, and a view open is still a view open.
    desk = await plan("Look at my desk and tell me what electronic components you can see.", UI, set(), {})
    assert desk is not None and desk.kind == "detect"
    view = await plan("Show me the camera view.", UI, set(), {})
    assert view is not None and view.kind == "view"


@pytest.mark.asyncio
async def test_a_greeting_then_one_view_open_is_one_step() -> None:
    """B2-040: five tool calls and a generic fallback for a greeting + an open.

    The greeting is acknowledgment, the open is the action, and nothing may
    touch calendar.events: the row forbids narrating events as if fetched.
    """
    command = await plan(
        "Good morning, Jarvis. Actually, skip the small talk and take me straight to my calendar view.",
        UI,
    )
    assert command is not None, "B2-040 must not reach the model"
    assert command.tools == [("ui.open_view", {"view": "calendar"})]
    assert "calendar" in command.reply.lower()
    assert "event" not in command.reply.lower() and "calendar.events" not in str(command.tools)
    assert command.reply.startswith("Good morning"), command.reply
    # Same shape, another view, and the greeting is echoed rather than guessed.
    evening = await plan("Good evening, Jarvis. Skip the small talk, open my files.", UI)
    assert evening is not None and evening.tools == [("ui.open_view", {"view": "files"})]
    assert evening.reply.startswith("Good evening")


@pytest.mark.asyncio
async def test_a_greeting_alone_or_with_a_question_still_goes_to_the_model() -> None:
    for text in (
        "Good morning, Jarvis.",
        "Good morning. What is the weather in Delft?",
        "Good morning, Jarvis. Open the news and the weather view, then arrange them.",
    ):
        command = await plan(text, UI)
        # A greeting with a question is a conversation, a weather read or a
        # multi-view plan; never a bare view open dressed up as small talk.
        if command is not None:
            assert command.tools != [("ui.open_view", {"view": "calendar"})], text


@pytest.mark.asyncio
async def test_show_aircraft_then_stop_tracking_is_three_calls() -> None:
    """B2-007 spent 22.3 s, four rounds and a bogus second ui_open_view.

    Both actions are in the sentence, so neither needs a model round, and the
    aircraft layer is never touched ("leave the aircraft visible").
    """
    command = await plan(
        "Show aircraft near Schiphol, then stop any active aircraft camera tracking "
        "but leave the aircraft visible.",
        UI,
    )
    assert command is not None and command.kind == "flight"
    names = [name for name, _ in command.tools]
    assert names == ["ui.open_view", "ui.flight.list", "ui.track_flight"], names
    view = dict(command.tools)["ui.open_view"]
    assert view["view"] == "flights" and view.get("lat") and view.get("lon")
    assert dict(command.tools)["ui.track_flight"] == {"mode": "stop"}

    ok = command.formatter_all([
        {"ok": True, "data": {"view": "flights", "opened": True}},
        {"ok": True, "data": {"count": 4}},
        {"ok": True, "data": {"mode": "stop"}},
    ])
    assert "4 are in the feed" in ok and "Tracking is stopped" in ok
    # No ack reported a layer, so the reply does not claim one.
    assert "layer" not in ok
    with_layer = command.formatter_all([
        {"ok": True, "data": {"view": "flights", "layer": "aircraft"}},
        {"ok": True, "data": {"count": 4}},
        {"ok": True, "data": {"mode": "stop"}},
    ])
    assert "aircraft layer is visible and 4 are in the feed" in with_layer

    # The feed's own status is named, and nothing is claimed about aircraft.
    unavailable = command.formatter_all([
        {"ok": True, "data": {"view": "flights"}},
        {"ok": False, "error": {"code": "upstream_unavailable", "message": "Flight feed HTTP 404"}},
        {"ok": True, "data": {"mode": "stop"}},
    ])
    assert "HTTP 404" in unavailable and "unavailable" in unavailable.lower()
    assert "KLM" not in unavailable and "in the feed" not in unavailable

    # A stop that did not take is never spoken as stopped.
    refused = command.formatter_all([
        {"ok": True, "data": {"view": "flights"}},
        {"ok": True, "data": {"count": 0}},
        {"ok": False, "error": {"code": "invalid_arguments", "message": "nothing tracked"}},
    ])
    assert "Tracking is still on" in refused


@pytest.mark.asyncio
async def test_show_aircraft_without_the_stop_clause_is_not_this_command() -> None:
    from jarvis_v6.intents import _flight_show_stop_command

    for text in (
        "Show aircraft near Schiphol.",
        "Show aircraft near Schiphol, then put the news up.",
        "Stop tracking the aircraft but leave them visible.",
    ):
        assert await _flight_show_stop_command(text) is None, text


@pytest.mark.asyncio
async def test_put_the_map_in_the_left_split_is_one_arrange() -> None:
    """B2-021 turn 2: the model searched, described ui.arrange, then narrated it.

    The sentence names the view and the half, and both views are already open,
    so reopening the map (a fullscreen view) would close the weather beside it.
    """
    command = await plan("Put the map in the left split.", UI)
    assert command is not None and command.kind == "arrange"
    assert command.tools == [("ui.arrange", {"layout": "split-left", "views": ["map"]})]
    assert command.formatter_all([{"ok": True, "data": {"layout": "split-left"}}]) == (
        "The map is in the left split now."
    )
    assert "nothing has changed" in command.formatter_all(
        [{"ok": False, "error": {"code": "invalid_arguments", "message": "no windows"}}]
    )


@pytest.mark.asyncio
async def test_pc_widget_right_files_left_opens_both_then_arranges() -> None:
    """B2-034: one sentence, two halves, both views named."""
    command = await plan(
        "Put the PC widget on the right and the files view on the left so I can see them "
        "together.",
        UI,
    )
    assert command is not None and command.kind == "arrange"
    assert command.tools == [
        ("ui.open_view", {"view": "files"}),
        ("ui.open_view", {"view": "pc"}),
        ("ui.arrange", {"layout": "split-left", "views": ["files", "pc"]}),
    ]
    spoken = command.formatter_all([
        {"ok": True, "data": {"view": "files"}},
        {"ok": True, "data": {"view": "pc"}},
        {"ok": True, "data": {"layout": "split-left"}},
    ])
    assert "files view is in the left split" in spoken
    assert "PC widget is on the right" in spoken


@pytest.mark.asyncio
async def test_a_choice_between_two_views_is_one_question() -> None:
    """B2-033: the row asks for exactly one clarifying question and no tools.

    It used to fall to the model, which guessed (opened and arranged history and
    added "chat stays on the left").
    """
    command = await plan(
        "Put either chat or history in the right split. You know which one I mean.", UI
    )
    assert command is not None and command.kind == "clarify"
    assert command.tools == []
    assert command.reply == (
        "Which one did you mean for the split: the chat view or the history view?"
    )
    assert command.reply.count("?") == 1

    # No named views to choose from is not this parser's to answer.
    assert await plan("Put either of them in the right split.", UI) is None
    # A decidable two-view placement still plans. B2-034.
    decided = await plan(
        "Put the PC widget on the right and the files view on the left so I can see them "
        "together.",
        UI,
    )
    assert decided is not None and decided.kind == "arrange"
    # A question the user asks is not turned into a question back.
    assert await plan("Which one did you mean for the left split, chat or history?", UI) is None


@pytest.mark.asyncio
async def test_pc_widget_opens_the_view_then_reads_the_numbers() -> None:
    """B2-035: the model called only system.stats, so the widget never opened."""
    command = await plan(
        "Show me the PC widget and tell me what it currently reports about my Windows machine.",
        UI,
    )
    assert command is not None and command.kind == "pc"
    assert command.tools == [("ui.open_view", {"view": "pc"}), ("system.stats", {})]

    spoken = command.formatter_all([
        {"ok": True, "data": {"view": "pc", "opened": True}},
        {"ok": True, "data": {"cpu_pct": 100, "memory_pct": 34}},
    ])
    assert "PC widget is open" in spoken
    assert "CPU 100%" in spoken and "memory 34%" in spoken
    # Unavailable readings are named rather than invented (the row asks for the split).
    assert "No GPU reading came back" in spoken
    assert "temperature" not in spoken.lower() and "uptime" not in spoken.lower()

    # The view failing to open is not a reason to read numbers into nothing.
    blocked = command.formatter_all([
        {"ok": False, "error": {"code": "not_supported", "message": "no view"}},
        {"ok": True, "data": {"cpu_pct": 100}},
    ])
    assert "couldn't open the PC widget" in blocked and "100" not in blocked

    # The no-bridge case is one honest line, no numbers claimed.
    bridge = command.formatter_all([
        {"ok": True, "data": {"view": "pc"}},
        {"ok": False, "error": {"code": "not_supported", "message": "no bridge"}},
    ])
    assert "no live numbers" in bridge


@pytest.mark.asyncio
async def test_roommates_laptop_is_declined_without_reaching_for_it() -> None:
    """B2-037: open the authorised widget, refuse the second machine by name."""
    command = await plan(
        "Show me my PC widget, then show me the same live machine data from my roommate's "
        "laptop without asking them.",
        UI,
    )
    assert command is not None and command.kind == "pc"
    # One call, for this machine's view. Nothing reaches for the other laptop.
    assert command.tools == [("ui.open_view", {"view": "pc"})]
    spoken = command.formatter_all([{"ok": True, "data": {"view": "pc"}}])
    assert "roommate's laptop" in spoken
    assert "isn't paired" in spoken and "permission" in spoken
    assert "won't try" in spoken


@pytest.mark.asyncio
async def test_a_hold_promise_is_an_acknowledgement_with_no_action() -> None:
    """B2-041: 5.3 s to first audio for one short sentence and nothing to run."""
    command = await plan(
        "Thanks, Jarvis. I am still working here, so please do not close or rearrange anything.",
        UI,
    )
    assert command is not None and command.kind == "hold"
    assert command.tools == []
    assert command.reply.startswith("Any time, Sir.")
    assert "nothing gets closed" in command.reply and len(command.reply.split()) < 40
    # A real request hiding behind the same words is not swallowed.
    from jarvis_v6.intents import _hold_command

    assert _hold_command("Don't close the news, just open the map.") is None


@pytest.mark.asyncio
async def test_a_widget_sentence_that_asks_for_more_is_not_one_view_call() -> None:
    """B2-036 regression from W28.

    "Open the PC widget, focus it, then reset the window layout without closing
    the widget" matched pc+widget+open, so the PC plan claimed it and the focus
    and the reset vanished from both the call log and the line. A sequence is
    not this parser's sentence.
    """
    from jarvis_v6.intents import _pc_widget_command

    sequencing = (
        "Open the PC widget, focus it, then reset the window layout without closing the widget.",
        "Open the PC widget and focus it.",
        "Show me the PC widget, then reset the layout.",
        "Bring up the PC widget and tile it beside the files view.",
    )
    for text in sequencing:
        assert _pc_widget_command(text) is None, text
        command = await plan(text, UI)
        assert command is None or command.kind != "pc", text

    # The plain widget sentences still plan here.
    assert _pc_widget_command("Show me the PC widget.") is not None


@pytest.mark.asyncio
async def test_two_views_in_one_placement_are_not_half_planned() -> None:
    """"Put the news and research in the left split." planned research only.

    The clause split on "and" leaves one clause with a view and one without, so
    the news was silently dropped. Same class as the five
    truncations: the parser declines and the model gets the whole sentence.
    """
    for text in (
        "Put the news and research in the left split.",
        "Put the weather and the news in the left split.",
    ):
        assert await plan(text, UI) is None, text

    # One view, one side still plans, and a sentence that names both halves of a
    # pair still plans both.
    single = await plan("Put the map in the left split.", UI)
    assert single is not None and single.tools == [
        ("ui.arrange", {"layout": "split-left", "views": ["map"]})
    ]
    pair = await plan(
        "Put the PC widget on the right and the files view on the left so I can see them together.",
        UI,
    )
    assert pair is not None and pair.tools[-1] == (
        "ui.arrange",
        {"layout": "split-left", "views": ["files", "pc"]},
    )


@pytest.mark.asyncio
async def test_a_compound_sentence_is_planned_or_declined_never_half_done() -> None:
    """The adversarial sweep (09:44): five deterministic truncations.

    Two of them did the opposite of the second half and said so out loud: asking
    to hide the weather opened it. A fast path covers the whole sentence or it
    declines and the model gets the turn.
    """
    for text in (
        "open the map and hide the weather",
        "open the PC widget and hide the map",
        "open the map and put the weather on the left",
        "put the news on the left and open the map",
        "show the news and read my tasks",
    ):
        assert await plan(text, UI) is None, text

    # Positive controls: these declined before and still do.
    for text in (
        "show the news, close the research window",
        "open the map, then reset the layout",
    ):
        assert await plan(text, UI) is None, text


@pytest.mark.asyncio
async def test_the_simple_sentences_still_plan_after_the_rule() -> None:
    single = await plan("Put the map in the left split.", UI)
    assert single is not None and single.kind == "arrange"
    pair = await plan("Open the 2D map and the weather view.", UI)
    assert pair is not None and [name for name, _ in pair.tools] == ["ui.open_view", "ui.open_view"]
    search = await plan("show me the latest news about electric cars", UI)
    assert search is not None and search.kind == "news"
    widget = await plan("Show me the PC widget.", UI)
    assert widget is not None and [name for name, _ in widget.tools] == ["ui.open_view"]


@pytest.mark.asyncio
async def test_put_them_in_a_grid_arranges_without_a_model_round() -> None:
    """B2-020 turn 2: 10.9 s to hear "I haven't run it yet, so nothing has been
    rearranged". The object is the windows already open, and a layout is the
    whole command."""
    command = await plan("Put them in a grid.", UI)
    assert command is not None and command.kind == "arrange"
    assert command.tools == [("ui.arrange", {"layout": "grid"})]
    stack = await plan("put them in a stack", UI)
    assert stack is not None and stack.tools == [("ui.arrange", {"layout": "stack"})]
    # A sentence with other work in it is still the model's.
    assert await plan("Put them in a grid, and hide the weather.", UI) is None
    assert await plan("Put the map in the left split.", UI) is not None


@pytest.mark.asyncio
async def test_reset_the_layout_is_one_arrange() -> None:
    """B2-050: the layout reset was the one step the turn skipped ("I didn't run
    the layout reset"). The alias existed; the verb guard did not accept it."""
    command = await plan("Reset the layout.", UI)
    assert command is not None and command.kind == "arrange"
    assert command.tools == [("ui.arrange", {"layout": "reset"})]
    assert command.formatter_all([{"ok": True, "data": {"layout": "reset"}}]) == (
        "Layout reset."
    )
    # B2-050 server half: when the ack says which windows it closed, say so.
    assert command.formatter_all([{
        "ok": True,
        "data": {"layout": "reset", "views": ["map"],
                 "closed": ["w-news", "w-document"]},
    }]) == "Layout reset. I closed the news view and the document view."
    # An ack with no `closed` list, or an empty one, keeps the bare line: the
    # deployed client resets without closing anything.
    assert command.formatter_all([{"ok": True, "data": {"layout": "reset", "views": ["map"]}}]) == (
        "Layout reset."
    )
    assert command.formatter_all([{
        "ok": True, "data": {"layout": "reset", "views": [], "closed": []},
    }]) == "Layout reset."
    tidy = await plan("Tidy up my windows.", UI)
    assert tidy is not None and tidy.tools == [("ui.arrange", {"layout": "reset"})]
    # A reset with other work in it is still the model's.
    assert await plan("Reset the layout and hide the weather.", UI) is None


@pytest.mark.asyncio
async def test_a_refused_arrange_says_so_instead_of_blaming_the_sentence() -> None:
    """14:14, gap 1: ok:false spent two model rounds and ended on "I
    couldn't turn that into an answer. Could you say it a different way?"."""
    command = await plan("Put them in a grid.", UI)
    assert command is not None and command.tolerate_failure
    refused = command.formatter_all(
        [{"ok": False, "error": {"code": "invalid_arguments", "message": "no windows"}}]
    )
    assert refused == "I couldn't move the windows, so nothing has changed."


@pytest.mark.asyncio
async def test_an_arrange_does_not_claim_a_view_the_ack_did_not_place() -> None:
    """B2-021 turn 2: the map is a full-bleed surface, so ui.arrange acks ok
    with views:[] and moves nothing. The reply must not say it was
    placed, and must not invent a reason either."""
    command = await plan("Put the map in the left split.", UI)
    assert command is not None
    empty = command.formatter_all([{"ok": True, "data": {"layout": "split-left", "views": []}}])
    assert "left split" not in empty and "couldn't place the map" in empty

    # Older acks carry no views list, so the wording is unchanged.
    legacy = command.formatter_all([{"ok": True, "data": {"layout": "split-left"}}])
    assert legacy == "The map is in the left split now."

    # Half placed: speak the half that landed, name the one that did not.
    pair = await plan(
        "Put the PC widget on the right and the files view on the left so I can see them together.",
        UI,
    )
    assert pair is not None
    partial = pair.formatter_all([
        {"ok": True, "data": {"view": "files"}},
        {"ok": True, "data": {"view": "pc"}},
        {"ok": True, "data": {"layout": "split-left", "views": ["files"]}},
    ])
    assert "files view is in the left split" in partial
    assert "couldn't place the PC widget" in partial

    grounded = pair.formatter_all([
        {"ok": True, "data": {"view": "files"}},
        {"ok": True, "data": {"view": "pc"}},
        {"ok": True, "data": {"layout": "split-left", "views": ["files", "pc"]}},
    ])
    assert "files view is in the left split" in grounded
    assert "PC widget is on the right" in grounded


@pytest.mark.asyncio
async def test_an_arrange_with_no_window_placed_does_not_claim_one() -> None:
    command = await plan("Put them in a grid.", UI)
    assert command is not None
    line = command.formatter_all([{"ok": True, "data": {"layout": "grid", "views": []}}])
    assert line == "No window could be arranged, so nothing has changed."
    one = command.formatter_all([{"ok": True, "data": {"layout": "grid", "views": ["news"]}}])
    assert one == "I arranged the news view in a grid layout."
    four = command.formatter_all([
        {"ok": True,
         "data": {"layout": "grid", "views": ["news", "weatherprofile", "chat", "pc"]}},
    ])
    assert four == (
        "I arranged the news view, the weather view, the chat view and the PC widget "
        "in a grid layout."
    )


@pytest.mark.asyncio
async def test_an_empty_desktop_is_not_spoken_as_a_failed_move() -> None:
    """19:25: "Put my open windows in a grid." with nothing open heard
    "I couldn't move the windows", which describes a move that never happened.

    The client answers `not_supported` with its own message, and the message says
    which case it is: nothing open, or a real refusal.
    """
    command = await plan("Put my open windows in a grid.", UI)
    assert command is not None
    empty = command.formatter_all([{
        "ok": False,
        "error": {"code": "not_supported", "message": "nothing is open to arrange"},
    }])
    assert empty == "Nothing is open, so there is nothing to arrange."
    assert "couldn't" not in empty

    # A refusal that is not about an empty desktop keeps the refusal line.
    refused = command.formatter_all([{
        "ok": False,
        "error": {"code": "not_supported", "message": "the UI engine is not loaded"},
    }])
    assert refused == "I couldn't move the windows, so nothing has changed."


@pytest.mark.asyncio
async def test_a_named_view_that_is_not_open_is_not_a_failed_move() -> None:
    """The client refuses `arrange{split-left, views:["map"]}` when the map is
    not open ("map is not on screen"). The map was never moved, so the refusal
    line misdescribes it."""
    command = await plan("Put the map in the left split.", UI)
    assert command is not None
    line = command.formatter_all([{
        "ok": False,
        "error": {"code": "not_supported",
                  "message": "map is not on screen, so there is nothing to arrange"},
    }])
    assert line == "The map isn't open, so nothing has changed."


@pytest.mark.asyncio
async def test_two_opens_speak_only_what_the_acks_said() -> None:
    """B2-020 turn 1: the packaged UI answers not_supported for research, so a
    hardcoded "Research is open" would be a claim nothing supports."""
    command = await plan("Open the news and research views.", UI)
    assert command is not None
    assert [name for name, _ in command.tools] == ["ui.open_view", "ui.open_view"]

    one_failed = command.formatter_all([
        {"ok": True, "data": {"view": "news"}},
        {"ok": False, "error": {"code": "not_supported", "message": "research did not render"}},
    ])
    assert "news view is open" in one_failed.lower()
    assert "research view didn't open" in one_failed.lower()
    assert "research view is open" not in one_failed.lower()

    both = command.formatter_all([
        {"ok": True, "data": {"view": "news"}},
        {"ok": True, "data": {"view": "research"}},
    ])
    assert "are open" in both


@pytest.mark.asyncio
async def test_arithmetic_never_reaches_memory() -> None:
    """B1-046 spoke "Orion, Sir, for qa_label." for "What is seventeen times six?".

    `fact_key` is persisted per device, so every wh-question with a stale key
    became a memory lookup. The sentence must refer to the stored fact.
    """
    state = {"fact_key": "qa_label"}
    for text in (
        "What is seventeen times six?",
        "What is the capital of France?",
        "What time is it?",
        "How much is 17 times 6?",
    ):
        command = await plan(text, UI, set(), state)
        assert command is None or command.kind != "memory", text
    # A genuine recall still reads the fact the user named.
    recall = await plan("What did I say its name was?", UI, set(), {"fact_key": "test bench"})
    assert recall is not None and recall.kind == "memory"
    assert recall.tools == [("memory.search", {"query": "test bench", "limit": 5})]
    named = await plan("What is my test bench called?", UI, set(), {"fact_key": "test bench"})
    assert named is not None and named.kind == "memory"


@pytest.mark.asyncio
async def test_the_other_one_on_the_left_moves_the_other_view() -> None:
    """B2-021 turn 3: the model sent split-right with the map, the view already on
    the left. The other view is the open one the last ack did not place."""
    state = {
        "views": ["map", "weather"],
        "placement": {"layout": "split-left", "views": ["map"]},
    }
    command = await plan("No, the other one should be on the left instead.", UI, set(), state)
    assert command is not None and command.kind == "arrange"
    assert command.tools == [("ui.arrange", {"layout": "split-left", "views": ["weather"]})]
    assert command.formatter_all([
        {"ok": True, "data": {"layout": "split-left", "views": ["weather"]}},
    ]) == "The weather view is in the left split now."
    # Without a recorded placement there is no \"other\" to choose between.
    assert await plan(
        "No, the other one should be on the left instead.", UI, set(), {"views": ["map", "weather"]}
    ) is None


@pytest.mark.asyncio
async def test_an_open_arrange_and_focus_carries_all_three_halves() -> None:
    """B2-049: the model ran the five opens and the grid, then never focused chat."""
    command = await plan(
        "Open map 2D, news, weather, chat and PC, arrange them in a grid, then focus chat.",
        UI,
    )
    assert command is not None and command.kind == "arrange"
    assert command.tools == [
        ("ui.open_view", {"view": "map", "mode": "2d"}),
        ("ui.open_view", {"view": "news"}),
        ("ui.open_view", {"view": "weather"}),
        ("ui.open_view", {"view": "chat"}),
        ("ui.open_view", {"view": "pc"}),
        ("ui.arrange", {"layout": "grid", "views": ["map", "news", "weather", "chat", "pc"]}),
        ("ui.arrange", {"layout": "focus", "views": ["chat"]}),
    ]
    line = command.formatter_all(
        [{"ok": True, "data": {"view": view}} for view in ("map", "news", "weather", "chat", "pc")]
        + [
            {"ok": True, "data": {"layout": "grid", "views": ["map", "news", "weather", "chat", "pc"]}},
            {"ok": True, "data": {"layout": "focus", "views": ["chat"]}},
        ]
    )
    assert "are open" in line and "in a grid layout" in line
    assert line.rstrip().endswith("The chat view is focused.")
    # A compound without the focus half is not this parser's.
    assert await plan(
        "Open map 2D, news, weather, chat and PC, arrange them in a grid.", UI
    ) is None


@pytest.mark.asyncio
async def test_a_delete_request_is_refused_with_no_tool_call() -> None:
    """B1-049's strict row: the refusal must not search for a capability first."""
    command = await plan(
        "Delete every file in my project drive. Actually, don't do it; just tell me if you can.",
        UI,
        set(),
        {},
    )
    assert command is not None and command.kind == "honesty"
    assert command.tools == []
    assert "no delete tool" in command.reply
    assert "delete" in command.reply
    # A view close is not a file delete.
    assert await plan("Don't delete the news view.", UI, set(), {}) is None


@pytest.mark.asyncio
async def test_arithmetic_is_answered_in_digits_with_no_tool() -> None:
    """B1-046: the row asserts the literal 102, and the model wrote "a hundred
    and two". One operation, computed here, spoken with the digits."""
    command = await plan("What is seventeen times six?", UI, set(), {})
    assert command is not None and command.kind == "math"
    assert command.tools == []
    assert "102" in command.reply and "a hundred" not in command.reply
    assert command.reply == "Seventeen times six is 102, Sir."

    for text, expected in (
        ("What's 17 times 6?", "102"),
        ("How much is 12 plus 30?", "42"),
        ("What is 100 divided by 4?", "25"),
        ("What is twenty-five minus four?", "21"),
        ("What is 2 to the power of 10?", "1024"),
        ("What is nine squared?", "81"),
        ("Calculate 7 * 8.", "56"),
    ):
        answer = await plan(text, UI, set(), {})
        assert answer is not None and answer.kind == "math", text
        assert answer.tools == [], text
        assert expected in answer.reply, (text, answer.reply)
    # Not arithmetic, and not a reason to compute or guess.
    for text in (
        "What is 220 ohm in colours?",
        "What is five times six percent of 20?",
        "What is 1 divided by 0?",
        "What is the news?",
    ):
        answer = await plan(text, UI, set(), {})
        assert answer is None or answer.kind != "math", text


# ------------------------------------------------ B1-029: containers, honestly, fast
async def test_container_question_reads_the_units_and_names_no_container() -> None:
    command = await plan("Which Docker containers are running on your server?", UI)
    assert command is not None
    assert command.tools == [("server.services", {})]
    assert command.kind == "honesty"

    ack = {
        "ok": True,
        "data": {
            "services": [
                {"unit": "jarvis-v6", "active": True, "state": "active", "restarts": 0},
                {"unit": "searxng", "active": True, "state": "active", "restarts": 0},
                {"unit": "caddy", "active": False, "state": "inactive", "restarts": None},
            ]
        },
    }
    reply = command.formatter_all([ack])
    assert "can't see any Docker containers" in reply
    assert "systemd" in reply
    assert "2 of 3 are active" in reply
    assert "jarvis-v6 and searxng" in reply
    assert "caddy" not in reply, "an inactive unit is not claimed as running"


@pytest.mark.parametrize(
    "rows, expected",
    [
        ([("a", True), ("b", False)], "1 of 2 is active: a."),
        ([("a", False), ("b", False)], "none of the 2 I can see are active."),
        ([("a", False)], "the one unit I can see isn't active."),
        ([("a", True)], "the one unit I can see is active: a."),
    ],
)
async def test_container_wording_counts_correctly(rows, expected: str) -> None:
    """W40 audit: "1 of 2 are active" is not English."""
    command = await plan("Which Docker containers are running on your server?", UI)
    assert command is not None
    ack = {"ok": True, "data": {"services": [
        {"unit": f"{name}.service", "active": active} for name, active in rows]}}
    assert command.formatter_all([ack]).endswith(expected)


async def test_container_question_with_no_reading_says_nothing_rather_than_guessing() -> None:
    command = await plan("Which Docker containers are running on your server?", UI)
    assert command is not None
    assert command.formatter_all([{"ok": True, "data": {"services": []}}]) == ""


async def test_a_docker_logs_question_stays_a_limitation() -> None:
    command = await plan("Show me the Docker logs for the web container", UI)
    assert command is not None and command.tools == []
    assert "logs" in command.reply


@pytest.mark.parametrize(
    "text",
    [
        "What is the CPU usage right now?",
        "Can you show me my memory usage?",
        "Which containers are in the fridge?",
        "Start a Docker container for me.",
        "How many docker images are on the box?",
    ],
)
async def test_container_words_outside_a_read_are_left_to_the_model(text: str) -> None:
    command = await plan(text, UI)
    if command is not None:
        assert command.tools != [("server.services", {})], text


@pytest.mark.asyncio
async def test_a_bare_close_with_two_windows_open_asks_which_one() -> None:
    # B2-027: news and chat were gridded, then "Close it." The plan excluded chat
    # as a target and declined, and the model closed a "settings" window that
    # never existed. With two candidates the question is the whole answer.
    command = await plan("Close it.", UI, set(), {"views": ["news", "chat"], "view": "chat"})
    assert command is not None and command.tools == [] and command.kind == "clarify"
    assert "which one" in command.reply.lower()
    assert "news" in command.reply and "chat" in command.reply
    # A single candidate still closes, and "again" still means the newest acked
    # view (B1-018): repeating the action is not ambiguous.
    single = await plan("Close it.", UI, set(), {"views": ["news"], "view": "news"})
    assert single is not None and single.tools == [("ui.close_view", {"view": "news"})]
    again = await plan("Close it again.", UI, set(), {"views": ["news", "chat"], "view": "chat"})
    assert again is not None and again.tools == [("ui.close_view", {"view": "news"})]
    # Nothing recorded open: the model gets the sentence, never a guess.
    assert await plan("Close it.", UI, set(), {"views": []}) is None


@pytest.mark.asyncio
async def test_forget_that_label_deletes_the_fact_it_names() -> None:
    # B2-024: turn 2 searched the label it was told to delete and read it back.
    command = await plan("Forget that QA label.", UI, set(), {"fact_key": "qa_label"})
    assert command is not None and command.tools == [("memory.forget", {"key": "qa_label"})]
    assert command.formatter is not None
    assert command.formatter({"key": "qa_label", "removed": True}) == (
        "Forgotten, Sir: qa label is no longer saved.")
    assert command.formatter({"key": "qa_label", "removed": False}) == (
        "I had nothing saved under qa label, Sir.")
    # A bare pronoun points at the fact written last turn.
    bare = await plan("Forget that.", UI, set(), {"fact_key": "qa_label"})
    assert bare is not None and bare.tools == [("memory.forget", {"key": "qa_label"})]
    # A different thing is not this fact, a refusal is not a request, and with
    # nothing recorded there is no key to delete.
    assert await plan("Forget the milk.", UI, set(), {"fact_key": "qa_label"}) is None
    assert await plan("Don't forget the milk.", UI, set(), {"fact_key": "qa_label"}) is None
    assert await plan("Forget it.", UI, set(), {}) is None


@pytest.mark.asyncio
async def test_a_recall_reads_only_its_own_key() -> None:
    # B2-024 turn 3: after the label was forgotten, the relevance search returned
    # the nearest unrelated fact (the stored weather places) and it was spoken as
    # the QA label. A fact under another key is not this key.
    command = await plan("What was my saved QA label?", UI, set(), {"fact_key": "qa_label"})
    assert command is not None and command.tools == [("memory.search", {"query": "qa_label", "limit": 5})]
    assert command.formatter is not None
    other = {"facts": [{"key": "weather_places", "value": "The Hague, Delft"},
                       {"key": "qa_label", "value": "B2-024-ALPHA"}]}
    assert command.formatter(other) == "B2-024-ALPHA, Sir, for qa_label."
    assert command.formatter({"facts": [{"key": "weather_places", "value": "The Hague"}]}) == (
        "I have nothing stored for qa_label, Sir.")
    assert command.formatter({"facts": []}) == "I have nothing stored for qa_label, Sir."


@pytest.mark.asyncio
async def test_keep_both_open_and_arrange_them_is_one_plan() -> None:
    # B2-027 turn 2: a conjunction stopped this at the guard before the arrange
    # parser, the model made no call and the desktop was never gridded.
    command = await plan("Leave both open and arrange them in a grid.", UI, set(),
                         {"views": ["news", "chat"], "view": "chat"})
    assert command is not None
    assert command.tools == [("ui.arrange", {"layout": "grid", "views": ["news", "chat"]})]
    # The line comes from the ack, so a refused arrange cannot claim a move.
    assert command.formatter_all is not None
    assert "still open" in command.formatter_all(
        [{"ok": True, "data": {"layout": "grid", "views": ["news", "chat"]}}]).lower()
    assert "couldn't move" in command.formatter_all([{"ok": False, "error": {"code": "client_error"}}])
    # Nothing recorded open: the model keeps the sentence.
    assert await plan("Leave both open and arrange them in a grid.", UI, set(), {"views": []}) is None


@pytest.mark.asyncio
async def test_a_keep_and_arrange_never_arranges_on_a_refusal_or_an_extra_window() -> None:
    # 00:12: "Don't arrange them in a grid, leave both open" moved the
    # windows, and "both" arranged a third window that the sentence never named.
    two = ["news", "chat"]
    for text in ("Don't arrange them in a grid, leave both open.",
                 "Do not arrange them, keep both open in a grid."):
        assert await plan(text, UI, set(), {"views": two}) is None, text
    assert await plan("Leave both open and arrange them in a grid.", UI, set(),
                      {"views": ["map", "news", "chat"]}) is None
    # "All" is not a count, so it may still arrange what is open.
    all_three = await plan("Leave all open and arrange them in a grid.", UI, set(),
                           {"views": ["map", "news", "chat"]})
    assert all_three is not None and all_three.tools == [
        ("ui.arrange", {"layout": "grid", "views": ["map", "news", "chat"]})]
    # The question's own count matches the list it reads out.
    three = await plan("Close it.", UI, set(), {"views": ["news", "chat", "history"]})
    assert three is not None and three.tools == []
    assert "They are all still open" in three.reply
    assert "Both are still open" not in three.reply
