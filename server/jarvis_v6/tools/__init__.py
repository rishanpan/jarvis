"""One registry, generated clients (Section F hand-off line 3).

`GET /v1/tools` returns exactly `Registry.entries()`, so the TypeScript and
Kotlin SDKs are generated from the same source the model reads. No hand-written
tool name survives in a client.

Tool choice accuracy falls as the list grows, so the prompt never gets all of
them: `route_tools()` scores them against the sentence and fits a schema budget
(V8.1, F05), and `tools.search`/`tools.describe` are always in the prompt so a
missed tool is one discovery call away instead of unreachable for the turn.
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterable, Optional

from . import discovery
from .base import (
    Registry,
    ToolContext,
    ToolResult,
    ToolSpec,
    idempotency_key,
    tokenize,
    validate,
)

_OBJECT = {"type": "object", "properties": {}, "additionalProperties": False}


def _schema(properties: dict[str, Any], required: Optional[list[str]] = None) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required or [],
        "additionalProperties": False,
    }


def _ui_flight(name: str):
    """Delegate a flight control call to the desktop client, like the ui.* set."""
    from . import ui_tools

    async def handler(args: dict[str, Any], ctx: Any) -> ToolResult:
        return await ui_tools._call(name, args, ctx, 4000)

    return handler


def build_registry() -> Registry:
    from . import client, drive, feeds, memory_tools, pure, timer, ui_tools, vision, web
    from .client import vision_objects_detect as _vision_objects_detect

    registry = Registry()

    registry.register(
        ToolSpec(
            name="weather.now",
            description="Current weather and a three-day outlook for The Hague or Delft.",
            handler=feeds.weather_now,
            scopes=("read",),
            input_schema=_schema(
                {
                    "place": {"type": "string", "enum": ["the_hague", "delft"]},
                }
            ),
            output_schema=_OBJECT,
            cache_ttl_s=600.0,
            timeout_s=8.0,
        )
    )
    registry.register(
        ToolSpec(
            name="news.headlines",
            description="Today's top headlines from the first news feed that answers.",
            handler=feeds.news_headlines,
            scopes=("read",),
            input_schema=_schema({"limit": {"type": "integer", "minimum": 1, "maximum": 10}}),
            output_schema=_OBJECT,
            cache_ttl_s=600.0,
            timeout_s=8.0,
        )
    )
    registry.register(
        ToolSpec(
            name="flights.overhead",
            description="Aircraft currently within about a hundred kilometres of The Hague.",
            handler=feeds.flights_overhead,
            scopes=("read",),
            input_schema=_schema(
                {
                    "limit": {"type": "integer", "minimum": 1, "maximum": 20},
                    "span_deg": {"type": "number", "minimum": 0.1, "maximum": 3.0},
                }
            ),
            output_schema=_OBJECT,
            cache_ttl_s=60.0,
            timeout_s=6.0,
        )
    )
    registry.register(
        ToolSpec(
            name="map.view",
            description="Map view state: centre, zoom, tile template and attribution.",
            handler=feeds.map_view,
            scopes=("read",),
            input_schema=_schema(
                {
                    "lat": {"type": "number", "minimum": -90, "maximum": 90},
                    "lon": {"type": "number", "minimum": -180, "maximum": 180},
                    "zoom": {"type": "integer", "minimum": 1, "maximum": 19},
                }
            ),
            output_schema=_OBJECT,
            cache_ttl_s=60.0,
            timeout_s=2.0,
        )
    )
    registry.register(
        ToolSpec(
            name="calendar.events",
            description="Everything scheduled in the next few days.",
            handler=feeds.calendar_events,
            scopes=("read",),
            input_schema=_schema({"days": {"type": "integer", "minimum": 1, "maximum": 30}}),
            output_schema=_OBJECT,
            cache_ttl_s=900.0,
            timeout_s=4.0,
        )
    )
    registry.register(
        ToolSpec(
            name="resistor.read",
            description="Turn a resistance into colour bands, or colour bands into a resistance.",
            handler=pure.resistor_read,
            scopes=("read",),
            input_schema=_schema(
                {
                    "value": {"type": "string"},
                    "bands": {
                        "type": "array",
                        "items": {"type": "string"},
                        "maxItems": 5,
                    },
                    "band_count": {"type": "integer", "enum": [4, 5]},
                }
            ),
            output_schema=_OBJECT,
            timeout_s=1.0,
        )
    )
    registry.register(
        ToolSpec(
            name="pinout.lookup",
            description="Pinout rows for an Arduino Uno, Nano or an ESP32, with the traps in words.",
            handler=pure.pinout_lookup,
            scopes=("read",),
            input_schema=_schema(
                {
                    "board": {"type": "string", "enum": ["uno", "nano", "esp32"]},
                    "pin": {"type": "string"},
                }
            ),
            output_schema=_OBJECT,
            timeout_s=1.0,
        )
    )
    for name, handler, description in (
        ("timer.start", timer.timer_start, "Start or resume the focus timer."),
        ("timer.pause", timer.timer_pause, "Pause the focus timer."),
        ("timer.reset", timer.timer_reset, "Reset the focus timer to a fresh block."),
        ("timer.skip", timer.timer_skip, "Skip to the next phase; the block is not credited."),
        ("timer.status", timer.timer_status, "Read the focus timer's phase and clock."),
    ):
        registry.register(
            ToolSpec(
                name=name,
                description=description,
                handler=handler,
                scopes=("control",),
                side_effecting=name != "timer.status",
                idempotent=True,
                input_schema=_schema({"minutes": {"type": "integer", "minimum": 1, "maximum": 120}}),
                output_schema=_OBJECT,
                timeout_s=1.0,
            )
        )
    registry.register(
        ToolSpec(
            name="memory.remember",
            description="Store a durable fact about Rishan. Fails with a conflict rather than overwriting.",
            handler=memory_tools.memory_remember,
            scopes=("control",),
            side_effecting=True,
            idempotent=True,
            input_schema=_schema(
                {
                    "key": {"type": "string", "maxLength": 60},
                    "value": {"type": "string", "maxLength": 200},
                    "confidence": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                    "overwrite": {"type": "boolean"},
                },
                required=["key", "value"],
            ),
            output_schema=_OBJECT,
            timeout_s=2.0,
        )
    )
    registry.register(
        ToolSpec(
            name="memory.search",
            description="Search stored facts and recent conversation for something already known.",
            handler=memory_tools.memory_search,
            scopes=("read",),
            input_schema=_schema(
                {
                    "query": {"type": "string", "maxLength": 200},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 20},
                },
                required=["query"],
            ),
            output_schema=_OBJECT,
            timeout_s=2.0,
        )
    )
    registry.register(
        ToolSpec(
            name="memory.forget",
            description="Delete a stored fact permanently.",
            handler=memory_tools.memory_forget,
            scopes=("control",),
            side_effecting=True,
            idempotent=True,
            input_schema=_schema({"key": {"type": "string", "maxLength": 60}}, required=["key"]),
            output_schema=_OBJECT,
            timeout_s=2.0,
        )
    )
    registry.register(
        ToolSpec(
            name="task.add",
            description="Add something Rishan has to do, optionally with a due date.",
            handler=memory_tools.task_add,
            scopes=("control",),
            side_effecting=True,
            idempotent=True,
            input_schema=_schema(
                {
                    "title": {"type": "string", "maxLength": 120},
                    "due": {"type": "string", "maxLength": 40},
                    "notes": {"type": "string", "maxLength": 200},
                },
                required=["title"],
            ),
            output_schema=_OBJECT,
            timeout_s=2.0,
        )
    )
    registry.register(
        ToolSpec(
            name="task.list",
            description="List the open tasks.",
            handler=memory_tools.task_list,
            scopes=("read",),
            input_schema=_schema({"limit": {"type": "integer", "minimum": 1, "maximum": 20}}),
            output_schema=_OBJECT,
            timeout_s=2.0,
        )
    )
    registry.register(
        ToolSpec(
            name="system.stats",
            description="CPU, memory and GPU load on the computer the client is running on.",
            handler=client.system_stats,
            class_="client",
            capability="system",
            scopes=("read",),
            input_schema=_schema({}),
            output_schema=_OBJECT,
            timeout_s=3.5,
        )
    )
    registry.register(
        ToolSpec(
            name="nowplaying.status",
            description="What is playing on the client machine right now.",
            handler=client.nowplaying_status,
            class_="client",
            capability="nowplaying",
            scopes=("read",),
            input_schema=_schema({}),
            output_schema=_OBJECT,
            timeout_s=3.5,
        )
    )
    registry.register(
        ToolSpec(
            name="vision.look",
            description="One camera frame from the client, described. Never a video stream.",
            handler=client.vision_look,
            class_="client",
            capability="vision",
            runs_on_server=True,
            scopes=("read",),
            input_schema=_schema({"question": {"type": "string", "maxLength": 200}}),
            output_schema=_OBJECT,
            timeout_s=21.0,
        )
    )

    # ---------------------------------------------------------------- v7: web
    registry.register(
        ToolSpec(
            name="web.search",
            description=(
                "Search the web, news or images. Use it for anything current, for prices, "
                "products, documentation, or when you are not sure. Returns titles, links and "
                "snippets with the engine that answered."
            ),
            handler=web.web_search,
            scopes=("read",),
            input_schema=_schema(
                {
                    "query": {"type": "string", "maxLength": 200},
                    "kind": {"type": "string", "enum": list(web.KINDS)},
                    "n": {"type": "integer", "minimum": 1, "maximum": 10},
                },
                required=["query"],
            ),
            output_schema=_OBJECT,
            timeout_s=14.0,
        )
    )
    registry.register(
        ToolSpec(
            name="web.read",
            description="Open one link and return its readable text and links. Use after web.search.",
            handler=web.web_read,
            scopes=("read",),
            input_schema=_schema(
                {"url": {"type": "string", "maxLength": 200}}, required=["url"]
            ),
            output_schema=_OBJECT,
            cache_ttl_s=300.0,
            timeout_s=12.0,
        )
    )
    registry.register(
        ToolSpec(
            name="news.search",
            description="News about a topic, from the news search engines, with the RSS feeds as backup.",
            handler=feeds.news_search,
            scopes=("read",),
            input_schema=_schema(
                {
                    "topic": {"type": "string", "maxLength": 120},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 10},
                },
                required=["topic"],
            ),
            output_schema=_OBJECT,
            cache_ttl_s=600.0,
            timeout_s=14.0,
        )
    )
    registry.register(
        ToolSpec(
            name="weather.any",
            description="Current weather and a three-day outlook for any place on earth.",
            handler=feeds.weather_any,
            scopes=("read",),
            input_schema=_schema({"place": {"type": "string", "maxLength": 80}}),
            output_schema=_OBJECT,
            cache_ttl_s=600.0,
            timeout_s=10.0,
        )
    )

    # -------------------------------------------------------------- v7: drive
    registry.register(
        ToolSpec(
            name="drive.create_project",
            description="Make a new project folder on Rishan's Drive inside the Jarvis folder, with a README.",
            handler=drive.drive_create_project,
            scopes=("control",),
            side_effecting=True,
            idempotent=True,
            input_schema=_schema({"name": {"type": "string", "maxLength": 80}}, required=["name"]),
            output_schema=_OBJECT,
            timeout_s=12.0,
        )
    )
    registry.register(
        ToolSpec(
            name="drive.write_file",
            description="Write a text, markdown or code file into the Jarvis folder on Drive.",
            handler=drive.drive_write_file,
            scopes=("control",),
            side_effecting=True,
            idempotent=True,
            input_schema=_schema(
                {
                    "path": {"type": "string", "maxLength": 200},
                    "content": {"type": "string", "maxLength": 200},
                    "mime": {"type": "string", "maxLength": 60},
                },
                required=["path", "content"],
            ),
            output_schema=_OBJECT,
            timeout_s=14.0,
        )
    )
    registry.register(
        ToolSpec(
            name="drive.update_file",
            description="Replace the contents of a file that already exists in the Jarvis folder.",
            handler=drive.drive_update_file,
            scopes=("control",),
            side_effecting=True,
            idempotent=True,
            input_schema=_schema(
                {
                    "path": {"type": "string", "maxLength": 200},
                    "content": {"type": "string", "maxLength": 200},
                    "mime": {"type": "string", "maxLength": 60},
                },
                required=["path", "content"],
            ),
            output_schema=_OBJECT,
            timeout_s=14.0,
        )
    )
    registry.register(
        ToolSpec(
            name="drive.list",
            description="List what is in a folder of the Jarvis Drive folder.",
            handler=drive.drive_list,
            scopes=("read",),
            input_schema=_schema({"path": {"type": "string", "maxLength": 200}}),
            output_schema=_OBJECT,
            timeout_s=10.0,
        )
    )
    registry.register(
        ToolSpec(
            name="drive.read",
            description="Read a text file from the Jarvis Drive folder.",
            handler=drive.drive_read,
            scopes=("read",),
            input_schema=_schema({"path": {"type": "string", "maxLength": 200}}, required=["path"]),
            output_schema=_OBJECT,
            timeout_s=12.0,
        )
    )

    # ------------------------------------------------------------- v7: vision
    registry.register(
        ToolSpec(
            name="vision.desk",
            description=(
                "Look through the desk camera: identifies parts and boards and boxes them. "
                "With research true it also finds pictures and specs for what it saw."
            ),
            handler=vision.vision_desk,
            class_="client",
            capability="vision",
            runs_on_server=True,
            scopes=("read",),
            input_schema=_schema(
                {
                    "research": {"type": "boolean"},
                    "max_width": {"type": "integer", "minimum": 256, "maximum": 1600},
                }
            ),
            output_schema=_OBJECT,
            timeout_s=vision.VISION_TOOL_TIMEOUT_S,
        )
    )
    registry.register(
        ToolSpec(
            name="vision.screen",
            description=(
                "Look at the user's own screen: what is open, what a window says, what is "
                "on it. Use it for \"my screen\", \"the screen\", \"what's open\", a screenshot "
                "or a shared screen. It asks the app for one frame; it is not the camera."
            ),
            handler=vision.vision_screen,
            class_="client",
            capability="vision",
            runs_on_server=True,
            scopes=("read",),
            input_schema=_schema(
                {"max_width": {"type": "integer", "minimum": 256, "maximum": 1920}}
            ),
            output_schema=_OBJECT,
            timeout_s=24.0,
        )
    )

    # ---------------------------------------------------------- v7: native UI
    registry.register(
        ToolSpec(
            name="ui.open_view",
            description=("Open or focus a view in the app: news, map, research, vision, history, pcb, studio, settings…"),
            handler=ui_tools.ui_open_view,
            class_="client",
            capability=ui_tools.CAPABILITY,
            scopes=("control",),
            side_effecting=True,
            idempotent=True,
            input_schema=_schema(
                {
                    "view": {"type": "string", "enum": list(ui_tools.VIEWS)},
                    "lat": {"type": "number", "minimum": -90, "maximum": 90},
                    "lon": {"type": "number", "minimum": -180, "maximum": 180},
                    "zoom": {"type": "integer", "minimum": 1, "maximum": 19},
                    # CONTRACTS-v82 §1.4: mode is 2D<->3D, pitch/bearing tilt and
                    # rotate. Without these the camera contract cannot be called.
                    "pitch": {"type": "number", "minimum": -90, "maximum": 90},
                    "bearing": {"type": "number", "minimum": 0, "maximum": 360},
                    "mode": {"type": "string", "enum": ["2d", "3d"]},
                    "title": {"type": "string", "maxLength": 120},
                    "source": {"type": "string", "maxLength": 60},
                    "text": {"type": "string", "maxLength": 200},
                    "request_id": {"type": "string", "maxLength": 60},
                },
                required=["view"],
            ),
            output_schema=_OBJECT,
            timeout_s=4.5,
        )
    )
    registry.register(
        ToolSpec(
            name="ui.close_view",
            description="Close one view, or every contextual window when no view is given.",
            handler=ui_tools.ui_close_view,
            class_="client",
            capability=ui_tools.CAPABILITY,
            scopes=("control",),
            side_effecting=True,
            idempotent=True,
            input_schema=_schema({"view": {"type": "string", "enum": list(ui_tools.VIEWS)}}),
            output_schema=_OBJECT,
            timeout_s=4.5,
        )
    )
    registry.register(
        ToolSpec(
            name="ui.arrange",
            description="Tile or reset the open windows on screen.",
            handler=ui_tools.ui_arrange,
            class_="client",
            capability=ui_tools.CAPABILITY,
            scopes=("control",),
            side_effecting=True,
            idempotent=True,
            input_schema=_schema(
                {
                    "layout": {"type": "string", "enum": list(ui_tools.LAYOUTS)},
                    "views": {
                        "type": "array",
                        "items": {"type": "string", "enum": list(ui_tools.VIEWS)},
                        "maxItems": 8,
                    },
                },
                required=["layout"],
            ),
            output_schema=_OBJECT,
            timeout_s=4.5,
        )
    )
    registry.register(
        ToolSpec(
            name="ui.show_window",
            description=(
                "Show a result window with titled sections. Same id updates the existing window, "
                "so use it for research, datasheets and anything he should see rather than hear."
            ),
            handler=ui_tools.ui_show_window,
            class_="client",
            capability=ui_tools.CAPABILITY,
            scopes=("control",),
            side_effecting=True,
            idempotent=True,
            input_schema=_schema(
                {
                    "id": {"type": "string", "maxLength": 60},
                    "title": {"type": "string", "maxLength": 120},
                    "source": {"type": "string", "maxLength": 60},
                    "text": {"type": "string", "maxLength": 200},
                    "sections": {
                        "type": "array",
                        "maxItems": 12,
                        "items": {
                            "type": "object",
                            "properties": {
                                "label": {"type": "string", "maxLength": 40},
                                "text": {"type": "string", "maxLength": 200},
                                "url": {"type": "string", "maxLength": 200},
                            },
                            "required": ["label", "text"],
                        },
                    },
                },
                required=["id", "title", "sections"],
            ),
            output_schema=_OBJECT,
            timeout_s=4.5,
        )
    )
    registry.register(
        ToolSpec(
            name="ui.map_navigate",
            description="Fly the map to a place and zoom.",
            handler=ui_tools.ui_map_navigate,
            class_="client",
            capability=ui_tools.CAPABILITY,
            scopes=("control",),
            side_effecting=True,
            idempotent=True,
            input_schema=_schema(
                {
                    "lat": {"type": "number", "minimum": -90, "maximum": 90},
                    "lon": {"type": "number", "minimum": -180, "maximum": 180},
                    "zoom": {"type": "integer", "minimum": 1, "maximum": 19},
                    "pitch": {"type": "number", "minimum": 0, "maximum": 85},
                    "bearing": {"type": "number", "minimum": 0, "maximum": 360},
                },
                required=["lat", "lon"],
            ),
            output_schema=_OBJECT,
            timeout_s=4.5,
        )
    )
    registry.register(
        ToolSpec(
            name="ui.map_layer",
            description="Turn a map layer on or off: aircraft, satellites, ships, weather radar, airports, events.",
            handler=ui_tools.ui_map_layer,
            class_="client",
            capability=ui_tools.CAPABILITY,
            scopes=("control",),
            side_effecting=True,
            idempotent=True,
            input_schema=_schema(
                {
                    "layer": {"type": "string", "enum": list(ui_tools.LAYERS)},
                    "on": {"type": "boolean"},
                },
                required=["layer", "on"],
            ),
            output_schema=_OBJECT,
            timeout_s=4.5,
        )
    )
    registry.register(
        ToolSpec(
            name="ui.track_flight",
            description="Follow one live aircraft: chase, orbit or cockpit camera, or stop following.",
            handler=ui_tools.ui_track_flight,
            class_="client",
            capability=ui_tools.CAPABILITY,
            scopes=("control",),
            side_effecting=True,
            idempotent=True,
            input_schema=_schema(
                {
                    "callsign": {"type": "string", "maxLength": 10},
                    "icao24": {"type": "string", "maxLength": 8},
                    "mode": {"type": "string", "enum": list(ui_tools.TRACK_MODES)},
                },
                required=["mode"],
            ),
            output_schema=_OBJECT,
            timeout_s=4.5,
        )
    )
    registry.register(
        ToolSpec(
            name="ui.set_theme",
            description="Switch the app theme between jarvis and rose.",
            handler=ui_tools.ui_set_theme,
            class_="client",
            capability=ui_tools.CAPABILITY,
            scopes=("control",),
            side_effecting=True,
            idempotent=True,
            input_schema=_schema(
                {"theme": {"type": "string", "enum": list(ui_tools.THEMES)}}, required=["theme"]
            ),
            output_schema=_OBJECT,
            timeout_s=4.5,
        )
    )
    registry.register(
        ToolSpec(
            name="ui.notify",
            description="Raise a small notification in the app, for something that finished after the reply.",
            handler=ui_tools.ui_notify,
            class_="client",
            capability=ui_tools.CAPABILITY,
            scopes=("control",),
            side_effecting=True,
            idempotent=True,
            input_schema=_schema(
                {
                    "text": {"type": "string", "maxLength": 200},
                    "level": {"type": "string", "enum": list(ui_tools.LEVELS)},
                },
                required=["text"],
            ),
            output_schema=_OBJECT,
            timeout_s=4.5,
        )
    )
    registry.register(
        ToolSpec(
            name="ui.screenshot_app",
            description="Capture the app window as an image, so you can look at what you just drew.",
            handler=ui_tools.ui_screenshot_app,
            class_="client",
            capability=ui_tools.CAPABILITY,
            scopes=("read",),
            input_schema=_schema(
                {
                    "view": {"type": "string", "enum": list(ui_tools.VIEWS)},
                    "max_width": {"type": "integer", "minimum": 320, "maximum": 1600},
                }
            ),
            output_schema=_OBJECT,
            timeout_s=7.0,
        )
    )
    registry.register(
        ToolSpec(
            name="ui.vision.annotate",
            description="Draw labelled boxes on the frame you just looked at, with an expiry.",
            handler=ui_tools.ui_vision_annotate,
            class_="client",
            capability=ui_tools.CAPABILITY,
            scopes=("control",),
            side_effecting=False,
            input_schema=_schema(
                {
                    "frame_id": {"type": "string", "maxLength": 32},
                    "ttl_ms": {"type": "integer", "minimum": ui_tools.REGION_TTL_MS[0],
                               "maximum": ui_tools.REGION_TTL_MS[1]},
                    "regions": {
                        "type": "array",
                        "maxItems": ui_tools.MAX_REGIONS,
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string", "maxLength": 32},
                                "label": {"type": "string", "maxLength": 80},
                                "x": {"type": "number", "minimum": 0, "maximum": 1},
                                "y": {"type": "number", "minimum": 0, "maximum": 1},
                                "w": {"type": "number", "minimum": 0, "maximum": 1},
                                "h": {"type": "number", "minimum": 0, "maximum": 1},
                                "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                            },
                            "required": ["x", "y", "w", "h"],
                            "additionalProperties": False,
                        },
                    },
                },
                required=["frame_id", "regions"],
            ),
            output_schema=_OBJECT,
            timeout_s=3.5,
        )
    )
    # ------------------------------------------------- v8.1: discovery (F05)
    # Always in the prompt, never evicted, never charged. See discovery.py for
    # why a fixed shortlist could not reach `ui.track_flight`.
    registry.register(
        ToolSpec(
            name="tools.search",
            description=(
                "Find the tools for a capability you do not have in front of you: "
                "search the registry by what the user wants."
            ),
            handler=discovery.tools_search,
            scopes=("read",),
            title="Search tools",
            groups=("meta",),
            input_schema=_schema(
                {
                    "query": {"type": "string", "maxLength": 200},
                    "namespace": {"type": "string", "maxLength": 40},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 20},
                },
                required=["query"],
            ),
            output_schema=_OBJECT,
            timeout_s=2.0,
        )
    )
    registry.register(
        ToolSpec(
            name="tools.describe",
            description="Read the full schema for tools you found, so you can call them in this turn.",
            handler=discovery.tools_describe,
            scopes=("read",),
            title="Describe tools",
            groups=("meta",),
            input_schema=_schema(
                {
                    "names": {
                        "type": "array",
                        "items": {"type": "string", "maxLength": 64},
                        "maxItems": 20,
                    }
                },
                required=["names"],
            ),
            output_schema=_OBJECT,
            timeout_s=2.0,
        )
    )
    registry.register(
        ToolSpec(
            name="tools.availability",
            description="Why a tool is not usable right now: configured off, policy, or down.",
            handler=discovery.tools_availability,
            scopes=("read",),
            title="Tool availability",
            groups=("meta",),
            input_schema=_schema(
                {
                    "names": {
                        "type": "array",
                        "items": {"type": "string", "maxLength": 64},
                        "maxItems": 20,
                    }
                }
            ),
            output_schema=_OBJECT,
            timeout_s=2.0,
        )
    )
    # ------------------------- v8.2: plane/FlightRadar control
    # The client owns the aircraft layer; these four are the server half of
    # CONTRACTS-v82. The manifest pins `additionalProperties: false` for every
    # tool, so the schema is the four arguments the contract names; a refined
    # client contract is a server change either way.
    for name, title, description, props in (
        (
            "ui.flight.list",
            "List aircraft",
            "Aircraft the flight layer is currently showing: callsign, altitude, heading, speed.",
            {
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
                "filter": {
                    "type": "object",
                    "properties": {
                        "callsign": {"type": "string"},
                        "type": {"type": "string"},
                        "min_altitude": {"type": "integer"},
                        "max_altitude": {"type": "integer"},
                        "bound_to_view": {"type": "boolean"},
                    },
                    "additionalProperties": False,
                },
            },
        ),
        (
            "ui.flight.select",
            "Select aircraft",
            "Select one aircraft on the flight layer by callsign or icao24 and show its detail.",
            {
                "callsign": {"type": "string"},
                "icao24": {"type": "string"},
                "follow": {"type": "string", "enum": ["chase", "orbit", "cockpit", "none"]},
            },
        ),
        (
            "ui.flight.camera",
            "Aircraft camera",
            "Frame one aircraft: zoom/range, and which map the camera should use.",
            {
                "callsign": {"type": "string"},
                "icao24": {"type": "string"},
                "view": {"type": "string", "enum": ["map", "map3d"]},
                "zoom": {"type": "integer", "minimum": 1, "maximum": 19},
                "range_nm": {"type": "number", "minimum": 1, "maximum": 500},
            },
        ),
        (
            "ui.flight.filter",
            "Filter aircraft",
            "Filter the flight layer: callsign, type, altitude band, or clear the filter.",
            {
                "callsign": {"type": "string"},
                "type": {"type": "string"},
                "min_altitude": {"type": "integer"},
                "max_altitude": {"type": "integer"},
                "clear": {"type": "boolean"},
            },
        ),
    ):
        registry.register(
            ToolSpec(
                name=name,
                description=description,
                handler=_ui_flight(name),
                class_="client",
                capability="ui",
                scopes=("read", "control"),
                title=title,
                groups=("flights", "ui"),
                tool_version="1.0.0",
                input_schema={
                    "type": "object",
                    "properties": props,
                    "required": [],
                    "additionalProperties": False,
                },
                output_schema=_OBJECT,
                timeout_s=4.0,
            )
        )

    # ---------------------------------- v8.2: Deskview object detection
    # The model is on the client, so the server half is this adapter: the tool
    # exists, the capability gate holds, and an older client says not_supported.
    registry.register(
        ToolSpec(
            name="vision.objects.detect",
            description=(
                "Objects the desk camera can see right now: labels and boxes from the "
                "local detector. Answers 'what do you see on my desk' without a cloud call."
            ),
            handler=_vision_objects_detect,
            class_="client",
            capability="vision",
            scopes=("read",),
            title="Detect objects",
            groups=("vision",),
            tool_version="1.0.0",
            # The client entry takes no arguments (it reads the newest frame
            # or runs one inference); filters here would be silently ignored.
            input_schema={
                "type": "object",
                "properties": {},
                "required": [],
                "additionalProperties": False,
            },
            output_schema=_OBJECT,
            timeout_s=6.0,
        )
    )

    # ------------------------------------------- v8.1: real server providers (W4)
    from .providers import PROVIDER_SPECS

    for spec in PROVIDER_SPECS:
        registry.register(spec)

    # -------------------------------------- v8.2: server autonomy
    # Read the host and take a proven backup. Restart, secrets, firewall, swap,
    # billing are not exposed at all, so the denylist is structural.
    from . import server_tools

    registry.register(
        ToolSpec(
            name="server.health",
            description=(
                "The server right now: uptime, load, memory, disk and whether "
                "each whitelisted service is active, with restart counts."
            ),
            handler=server_tools.server_health,
            scopes=("read",),
            title="Server health",
            groups=("system", "server"),
            tool_version="1.0.0",
            input_schema=_schema({}),
            output_schema=_OBJECT,
            timeout_s=8.0,
        )
    )
    registry.register(
        ToolSpec(
            name="server.services",
            description=(
                "State of the services Jarvis may see on the server. The set is "
                "fixed; secrets, billing, firewall, swap and reboot are never exposed."
            ),
            handler=server_tools.server_services,
            scopes=("read",),
            title="Server services",
            groups=("system", "server"),
            tool_version="1.0.0",
            input_schema=_schema({}),
            output_schema=_OBJECT,
            timeout_s=8.0,
        )
    )
    registry.register(
        ToolSpec(
            name="server.backup",
            description=(
                "Take a consistent, integrity-checked copy of the Jarvis database into the "
                "server backups folder and report its path and size."
            ),
            handler=server_tools.server_backup,
            scopes=("control",),
            title="Server backup",
            groups=("server", "system"),
            tool_version="1.0.0",
            side_effecting=True,
            idempotent=True,
            input_schema=_schema({}),
            output_schema=_OBJECT,
            timeout_s=30.0,
        )
    )
    return registry


_ROUTES: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (group, re.compile(pattern, re.IGNORECASE))
    for group, pattern in (
        ("weather", r"\b(weather|forecast|rain|wind|temperature|hot|cold)\b"),
        ("news", r"\b(news|headlines|happening|latest)\b"),
        ("flights", r"\b(flights?|planes?|aircraft|overhead)\b"),
        ("calendar", r"\b(calendar|agenda|schedule|next class|lecture|due)\b"),
        ("timer", r"\b(timer|pomodoro|focus|break|study)\b"),
        ("electronics", r"\b(resistor|ohm|band|pinout|arduino|esp32|nano|pin|gpio)\b"),
        ("memory", r"\b(remember|memory|forget|last time|earlier)\b"),
        ("tasks", r"\b(task|todo|to-do|remind)\b"),
        ("system", r"\b(cpu|gpu|ram|memory use|fan|performance)\b"),
        ("nowplaying", r"\b(playing|music|song|track)\b"),
        ("vision", r"\b(look|see|camera|desk|screen|what'?s this|identify)\b"),
        ("map", r"\b(map|route|where|navigate|fly to|zoom)\b"),
        ("web", r"\b(search|google|look up|find|latest|price|how much|review|specs?|documentation)\b"),
        ("drive", r"\b(drive|save (it|this)|write (a )?file|project folder|google doc)\b"),
        ("ui", r"\b(open|close|show me|put it|arrange|theme|dark|rose|track|notify|window|screenshot)\b"),
    )
)

# In every prompt, in this order, whatever the sentence says. Discovery is the
# floor: with it in the prompt a tool that missed the shortlist is still one
# call away. Memory stays because "what did we say last time" has no keywords.
ALWAYS: tuple[str, ...] = (
    "tools.search",
    "tools.describe",
    "tools.availability",
    "memory.search",
)

# An empty or unrecognised sentence still deserves a useful floor rather than a
# prompt that is only discovery tools.
FILL: tuple[str, ...] = ("weather.any", "news.headlines", "web.read", "ui.open_view")

# Schemas, not tool counts: one MCP tool with a large input must not evict three
# small tools. 6 000 tokens of schema is roughly 24 000 characters of JSON.
PROMPT_SCHEMA_CHARS = 18_000

_words = tokenize


# V8.2: the active view is context. A follow-up ("now zoom in", "which one is
# that") is answered by the map while the map is open, not by the alphabet.
_VIEW_GROUPS: dict[str, tuple[str, ...]] = {
    "map": ("map.", "ui.map", "ui.open_view", "ui.track_flight"),
    "map3d": ("ui.map", "ui.track_flight", "ui.open_view"),
    "flights": ("flights.", "ui.track_flight", "ui.map"),
    "weather": ("weather.", "ui.open_view"),
    "news": ("news.", "web.", "ui.open_view"),
    "calendar": ("calendar.", "task."),
    "spotify": ("spotify.", "nowplaying."),
    "files": ("drive.", "ui.open_view"),
    "cloud_desktop": ("drive.", "ui.open_view"),
    "vision": ("vision.", "ui.vision.annotate"),
    "chat": ("ui.open_view", "memory."),
}

# V8.0.1 matched 15 regex groups; three of the misses Rishan hit are pinned
# here so they cannot come back through a table edit: "take me to", "zooming"
# (the group had \bzoom\b) and "planes". An intent is a phrase, and the tools
# it names are *scored*, not forced, so a sentence that merely contains "see"
# does not fill the prompt with vision tools.
_INTENTS: tuple[tuple[re.Pattern[str], tuple[str, ...]], ...] = tuple(
    (re.compile(pattern, re.IGNORECASE), tools)
    for pattern, tools in (
        (
            r"\b(take me (to|out)|drive (me )?to|head (to|for)|route to|navigate|"
            r"street view|zoom(ing|ed)?( in| out)?|fly (me )?to|pan (to|around)|"
            r"tilt|rotate|spin around|look at the map)\b",
            ("ui.map_navigate", "map.view", "ui.open_view", "ui.map_layer"),
        ),
        (
            r"\b(planes?|aircraft|flight(s)?|flightradar|overhead|ads-?b|track)\b",
            ("flights.overhead", "ui.track_flight", "ui.open_view"),
        ),
        (
            r"\b(what do you see|look at|see (through|with)|desk|camera|cam)\b",
            ("vision.look", "vision.desk", "vision.screen", "ui.vision.annotate"),
        ),
        (
            r"\b(play|pause|resume|skip|next|previous|spotify|song|music|track|album|artist|"
            r"playlist|volume|shuffle)\b",
            ("spotify.play", "spotify.control", "spotify.state", "spotify.search"),
        ),
        (
            r"\b(save|write|upload|download|drive|file|folder|doc|read back)\b",
            ("drive.write_file", "drive.list", "drive.read", "drive.identity"),
        ),
        (
            r"\b(calendar|agenda|schedule|meeting|class|lecture|appointment|book)\b",
            ("calendar.events.list", "calendar.events.create", "calendar.events.update"),
        ),
        (
            r"\b(open|show|switch to|bring up|go to|put it|close)\b",
            ("ui.open_view", "ui.close_view", "ui.show_window", "ui.arrange"),
        ),
        (
            r"\b(pc|laptop|desktop|window|type|click|screenshot|screen|brightness)\b",
            ("system.stats", "ui.screenshot_app", "vision.screen"),
        ),
        (
            r"\b(google|search (for|the web)|look (it |that )?up|how (do|to)|find out|train|delay(ed)?|price|latest)\b",
            ("web.search", "web.read", "news.search"),
        ),
        (
            r"\b(what am i looking at|looking at this|in front of (me|the camera)|through the camera)\b",
            ("vision.look", "vision.desk", "ui.vision.annotate"),
        ),
        (
            r"\b(organise|organize|arrange|layout|columns?|maximi[sz]e|make it bigger|tile|fullscreen)\b",
            ("ui.arrange",),
        ),
        (
            r"\b(notify|notification|alert me|tell me when|when that.s done)\b",
            ("ui.notify",),
        ),
        (
            r"\b(queue|up next|devices?|speakers?|transfer|move the music|play on|headphones?)\b",
            ("spotify.queue", "spotify.devices", "spotify.transfer", "spotify.control"),
        ),
        (
            r"\b(3d|globe|satellite|street view|studio|pcb|chat window|dashboard)\b",
            ("ui.open_view", "ui.map_layer"),
        ),
        (
            r"\b(remind me|add (a )?task|to-?do|deadline|due)\b",
            ("task.add", "task.list"),
        ),
        (
            r"\b(focus (block|session)|pomodoro|timer|break|study (block|session))\b",
            ("timer.start", "timer.status", "timer.pause", "timer.reset"),
        ),
        (
            r"\b(remember that|commit to memory|make a note|we worked out|did we (say|work)|again)\b",
            ("memory.remember", "memory.search"),
        ),
        (
            r"\b(weather|rain|forecast|temperature|sunny|cloudy|wind|degrees)\b",
            ("weather.now", "weather.any"),
        ),
        (
            r"\b(what.s playing|now playing|play (something|some)|music|song|nujabes)\b",
            ("nowplaying.status", "spotify.search", "web.search"),
        ),
    )
)

# "Open the news", "bring the news back up", "show me the chat window" are UI
# intents, not a news query. Without this the word "news" scored news.search
# and a view request became a web request.
_VIEW_OPEN = re.compile(
    r"\b(open|bring|show|switch to|put|back up|close)\b.{0,40}\b"
    r"(news|map|chat|calendar|weather|flights|satellites|ships|spotify|files|"
    r"vision|research|document|history|pcb|studio|settings|home|cloud desktop|dashboard)\b",
    re.IGNORECASE,
)
_SEARCHY = re.compile(r"\b(search|headlines|look up|google|latest|about)\b", re.IGNORECASE)


def _stems(word: str) -> tuple[str, ...]:
    """"flights" and "flight" are the same intent; a plural is one character."""
    stems = {word}
    if len(word) > 3 and word.endswith("s"):
        stems.add(word[:-1])
    for suffix in ("ing", "ed"):
        if len(word) > len(suffix) + 3 and word.endswith(suffix):
            stems.add(word[: -len(suffix)])
    # A long word is otherwise unreachable from the short verb that names the
    # tool: "zooming" must find "zoom", and a user types the gerund.
    if len(word) >= 5:
        stems.add(word[:4])
    return tuple(sorted(stems))


def _match_count(words: set[str], haystack: set[str]) -> int:
    hits = 0
    for word in words:
        if any(stem in haystack for stem in _stems(word)):
            hits += 1
    return hits


# A sentence may be a pasted email. Counting every distinct word in it let the
# paste outscore the actual command, so the first 40 words decide the turn and a
# single tool can earn at most 5 description hits.
MAX_ROUTE_WORDS = 40
MAX_BODY_HITS = 5


def _schema_chars(spec: ToolSpec) -> int:
    return len(json.dumps(spec.openai_schema()))


# Tokenising every description on every turn was 8 ms of the path before the
# first model request. The registry changes rarely (an MCP server connecting),
# and `revision()` names exactly that change, so the words are cached by it.
_WORD_INDEX_CACHE: dict[str, dict[str, tuple[set[str], set[str], int]]] = {}


def _word_index(registry: Registry) -> dict[str, tuple[set[str], set[str], int]]:
    revision = registry.revision()
    cached = _WORD_INDEX_CACHE.get(revision)
    if cached is not None:
        return cached
    index = {
        spec.name: (
            _words(spec.name.replace(".", " ")),
            _words(f"{spec.label} {spec.description}"),
            _schema_chars(spec),
        )
        for spec in registry.specs()
    }
    _WORD_INDEX_CACHE[revision] = index
    if len(_WORD_INDEX_CACHE) > 8:
        _WORD_INDEX_CACHE.pop(next(iter(_WORD_INDEX_CACHE)))
    return index


def _view_boost(name: str, view: Optional[str]) -> int:
    prefixes = _VIEW_GROUPS.get(str(view or ""), ())
    return 6 if prefixes and any(name.startswith(prefix) for prefix in prefixes) else 0


def route_tools(
    text: str,
    registry: Registry,
    capabilities: Iterable[str],
    limit: int = 12,
    recent: Iterable[str] = (),
    view: Optional[str] = None,
    budget_chars: int = PROMPT_SCHEMA_CHARS,
    conversation: Iterable[str] = (),
) -> list[ToolSpec]:
    """Every tool the device may use, scored by what was said and what is open.

    V8.0.1 matched 15 regex groups, kept the first 8 names in table order and
    dropped everything else for the whole turn. That is why `ui.track_flight`
    was registered at ~625 and unreachable: no group named it. It is also why a
    follow-up could not reach a tool the first sentence had not routed.

    V8.2 closes the choke instead of tuning it. The whole registry is 21.7 kB of
    schema for 55 tools, under the 24 kB prompt budget, so when everything fits
    the model gets everything. No sentence, and no edit to a keyword table, can
    leave a registered tool unreachable. The ranked path stays for the day the
    registry outgrows the budget, and the discovery tools stay either way.

    Context is an input, not a hope: `recent` (tools the last turn called),
    `view` (the window the client has open) and `conversation` (the last few
    utterances) score the turn, so "now zoom in" is answered by the map that is
    already open.
    """
    available = {spec.name: spec for spec in registry.available(set(capabilities))}
    index = _word_index(registry)
    words = set(sorted(_words(text))[:MAX_ROUTE_WORDS])
    # A follow-up belongs to the same conversation: "and now zoom in" has two
    # words of its own and the intent of the turns before it.
    earlier = {
        word for line in conversation for word in _words(str(line)) if word not in words
    }
    recent_names = set(recent)
    intent_hits: set[str] = set()
    lowered = text or ""
    for pattern, tools in _INTENTS:
        if pattern.search(lowered):
            intent_hits.update(tools)

    topics = [pattern for _, pattern in _ROUTES if pattern.search(lowered)]
    view_request = _VIEW_OPEN.search(lowered)
    open_namespace = ""
    if view_request and not _SEARCHY.search(lowered):
        # The view the sentence names, so "bring the news back up" does not
        # also drag in a news *search*.
        open_namespace = view_request.group(2).lower().replace(" ", "_")
        if open_namespace == "cloud_desktop":
            open_namespace = "files"
    scored: list[tuple[int, str]] = []
    named: set[str] = set()
    for name, spec in available.items():
        score = 0
        name_words, body_words, _cost = index.get(name, (set(), set(), 0))
        if any(pattern.search(f"{spec.label} {spec.description}") for pattern in topics):
            score += 3
        name_hits = _match_count(words, name_words)
        body_hits = _match_count(words, body_words)
        score += 4 * name_hits
        score += min(MAX_BODY_HITS, body_hits)
        score += _match_count(earlier, name_words)
        if name in intent_hits:
            score += 3
        if name in recent_names:
            # A follow-up ("do that again") has few words of its own: the tool
            # that just worked must survive the sixteen-tool cut.
            score += 4
        score += _view_boost(name, view)
        # A route is a tool that the sentence actually names, or that an intent
        # names, or that the open view wants. One incidental description word
        # ("see") is not enough: that is how vision crowded out the map and the
        # train timetable.
        qualifies = bool(name_hits or name in intent_hits or name in recent_names)
        qualifies = qualifies or body_hits >= 2 or (body_hits >= 1 and len(words) <= 3)
        qualifies = qualifies or _view_boost(name, view) > 0
        if open_namespace and name.split(".", 1)[0] == open_namespace and not name.startswith("ui."):
            qualifies = False
        if name_hits:
            named.add(name)
        if qualifies:
            scored.append((score, name))
    # Deterministic: best score, then alphabetical, so the same sentence always
    # produces the same prompt. A prompt that reshuffles is a bug report nobody
    # can reproduce.
    scored.sort(key=lambda item: (-item[0], item[1]))

    chosen: list[str] = [name for name in ALWAYS if name in available]
    if not any(score > 0 for score, _ in scored):
        chosen += [name for name in FILL if name in available]
    # A tool the sentence names, an intent names, or the last turn used is not
    # allowed to lose its slot to a description-only match: the 16-tool cap
    # trims the *companions*, never the requested tool.
    required = [
        name
        for _, name in scored
        if name not in chosen and (name in intent_hits or name in named or name in recent_names)
    ]
    optional = [name for _, name in scored if name not in chosen and name not in required]
    ordered = chosen + required + optional
    spent = sum(index.get(name, (set(), set(), 0))[2] for name in chosen)

    # A generous count, not the old eight: sixteen tools at ~400 characters a
    # schema is the whole routing vocabulary in practice, and the prompt budget
    # still decides. `limit <= 0` offers every routed tool (never the whole
    # registry) for a caller that wants the maximum.
    for name in ordered[len(chosen):]:
        if limit > 0 and len(chosen) >= limit:
            break
        cost = index.get(name, (set(), set(), 0))[2]
        if spent + cost > budget_chars:
            continue
        chosen.append(name)
        spent += cost
    return [available[name] for name in chosen]


__all__ = [
    "Registry",
    "ToolSpec",
    "ToolResult",
    "ToolContext",
    "build_registry",
    "route_tools",
    "PROMPT_SCHEMA_CHARS",
    "validate",
    "idempotency_key",
]
