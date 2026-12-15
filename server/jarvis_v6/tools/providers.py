"""The v8.1 server-provider tools, in one list for an additive registration.

W4 (F03/F10) adds ten tools that talk to real services: Drive identity, Google
Calendar reads/writes, Spotify state/devices/control/search, and a news
briefing. `build_registry()` registers this list in one loop at the end, so the
diff against a rebased `tools/__init__.py` stays one small block.

Nothing here reports a status it has not observed. Each handler answers
`not_configured` when its credentials file is absent, and `provider_states()`
gives the capability endpoint the same truth in provider form.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

from ..config import Settings
from ..errors import ToolError
from . import drive, feeds as feeds_module, google_calendar, spotify
from .base import ToolContext, ToolResult, ToolSpec

_OBJECT = {"type": "object", "properties": {}, "additionalProperties": False}


def _schema(properties: dict[str, Any], required: Optional[list[str]] = None) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required or [],
        "additionalProperties": False,
    }


_WHEN = {"type": "string", "maxLength": 40}
_TIMEZONE = {"type": "string", "maxLength": 64}

async def integrations_status(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """Which services Jarvis can actually reach, and which need a credential.

    The same `provider_states` the client's capability panel reads, so the
    spoken answer and the panel cannot disagree. It reports file presence and
    the keys a real call needs, never a probe it did not run.
    """
    settings = ctx.settings
    if settings is None:
        raise ToolError(
            "not_configured", "The provider settings are not available on this instance."
        )
    states = provider_states(settings)
    ready = [item["id"] for item in states if item["status"] == "ready"]
    missing = [
        {"id": item["id"], "reason": item.get("reason")}
        for item in states
        if item["status"] in {"unconfigured", "degraded", "unavailable", "blocked_by_policy"}
    ]
    return ToolResult(ok=True, data={"providers": states, "ready": ready, "missing": missing})


PROVIDER_SPECS: list[ToolSpec] = [
    ToolSpec(
        name="integrations.status",
        description=(
            "Which out-of-the-box integrations are connected (Drive, Google Calendar, "
            "Spotify, news), and the exact reason for each one that is not."
        ),
        handler=integrations_status,
        scopes=("read",),
        title="Integrations status",
        groups=("system", "drive", "calendar", "spotify"),
        tool_version="1.0.0",
        input_schema=_schema({}),
        output_schema=_OBJECT,
        timeout_s=4.0,
    ),
    # ------------------------------------------------------------------ drive
    ToolSpec(
        name="drive.identity",
        description=(
            "Which Google account Drive is connected as, the drive.file visibility scope, "
            "and the Jarvis root folder. Says not connected instead of guessing."
        ),
        handler=drive.drive_identity,
        scopes=("read",),
        title="Drive identity",
        groups=("drive",),
        tool_version="1.0.0",
        input_schema=_schema({}),
        output_schema=_OBJECT,
        timeout_s=12.0,
    ),
    # --------------------------------------------------------------- calendar
    ToolSpec(
        name="calendar.events.list",
        description=(
            "Events from the connected Google Calendar between now and a number of days ahead, "
            "with start and end in local time with an offset."
        ),
        handler=google_calendar.calendar_events_list,
        scopes=("read",),
        title="Calendar events",
        groups=("calendar",),
        tool_version="1.0.0",
        input_schema=_schema(
            {
                "days": {"type": "integer", "minimum": 1, "maximum": 31},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                "start": _WHEN,
                "timezone": _TIMEZONE,
            }
        ),
        output_schema=_OBJECT,
        timeout_s=12.0,
    ),
    ToolSpec(
        name="calendar.events.create",
        description=(
            "Add an event to the connected Google Calendar and return the event Google "
            "created, including its id and exact times."
        ),
        handler=google_calendar.calendar_events_create,
        scopes=("control",),
        title="Create calendar event",
        groups=("calendar",),
        tool_version="1.0.0",
        side_effecting=True,
        idempotent=True,
        input_schema=_schema(
            {
                "summary": {"type": "string", "maxLength": 200},
                "start": _WHEN,
                "end": _WHEN,
                "timezone": _TIMEZONE,
                "location": {"type": "string", "maxLength": 200},
                "description": {"type": "string", "maxLength": 200},
            },
            required=["summary", "start", "end"],
        ),
        output_schema=_OBJECT,
        timeout_s=14.0,
    ),
    ToolSpec(
        name="calendar.events.update",
        description=(
            "Change an existing Google Calendar event by id and return the updated event. "
            "Only the fields given are changed."
        ),
        handler=google_calendar.calendar_events_update,
        scopes=("control",),
        title="Update calendar event",
        groups=("calendar",),
        tool_version="1.0.0",
        side_effecting=True,
        idempotent=True,
        input_schema=_schema(
            {
                "id": {"type": "string", "maxLength": 200},
                "summary": {"type": "string", "maxLength": 200},
                "start": _WHEN,
                "end": _WHEN,
                "timezone": _TIMEZONE,
                "location": {"type": "string", "maxLength": 200},
                "description": {"type": "string", "maxLength": 200},
            },
            required=["id"],
        ),
        output_schema=_OBJECT,
        timeout_s=14.0,
    ),
    ToolSpec(
        name="calendar.events.delete",
        description="Delete a Google Calendar event by id and report the id that was removed.",
        handler=google_calendar.calendar_events_delete,
        scopes=("control",),
        title="Delete calendar event",
        groups=("calendar",),
        tool_version="1.0.0",
        side_effecting=True,
        idempotent=True,
        input_schema=_schema({"id": {"type": "string", "maxLength": 200}}, required=["id"]),
        output_schema=_OBJECT,
        timeout_s=14.0,
    ),
    # ---------------------------------------------------------------- spotify
    ToolSpec(
        name="spotify.state",
        description=(
            "What Spotify is playing right now: track, artists, device, volume and progress. "
            "Says no active device rather than pretending."
        ),
        handler=spotify.spotify_state,
        scopes=("read",),
        title="Spotify now playing",
        groups=("spotify", "nowplaying"),
        tool_version="1.0.0",
        input_schema=_schema({}),
        output_schema=_OBJECT,
        timeout_s=10.0,
    ),
    ToolSpec(
        name="spotify.devices",
        description="The Spotify Connect devices on this account, and which one is active.",
        handler=spotify.spotify_devices,
        scopes=("read",),
        title="Spotify devices",
        groups=("spotify",),
        tool_version="1.0.0",
        input_schema=_schema({}),
        output_schema=_OBJECT,
        timeout_s=10.0,
    ),
    ToolSpec(
        name="spotify.control",
        description=(
            "Play, pause, skip, seek or set the volume on Spotify, then report the player "
            "state read back after the change."
        ),
        handler=spotify.spotify_control,
        scopes=("control",),
        title="Control Spotify",
        groups=("spotify", "nowplaying"),
        tool_version="1.0.0",
        side_effecting=True,
        idempotent=True,
        input_schema=_schema(
            {
                "action": {"type": "string", "enum": list(spotify.ACTIONS)},
                "value": {"type": "integer", "minimum": 0, "maximum": 600000},
            },
            required=["action"],
        ),
        output_schema=_OBJECT,
        timeout_s=12.0,
    ),
    ToolSpec(
        name="spotify.search",
        description="Search Spotify by name: playlists (default), tracks or artists.",
        handler=spotify.spotify_search,
        scopes=("read",),
        title="Search Spotify playlists",
        groups=("spotify", "nowplaying"),
        tool_version="1.0.0",
        input_schema=_schema(
            {
                "query": {"type": "string", "maxLength": 200},
                "kind": {"type": "string", "enum": ["playlist", "track", "artist"]},
                "limit": {"type": "integer", "minimum": 1, "maximum": 20},
            },
            required=["query"],
        ),
        output_schema=_OBJECT,
        cache_ttl_s=30.0,
        timeout_s=10.0,
    ),
    ToolSpec(
        name="spotify.play",
        description=(
            "Search Spotify for a track, artist, album or playlist by name and play it. "
            "One call, so \"play some Daft Punk\" does not cost two model rounds."
        ),
        handler=spotify.spotify_play,
        scopes=("control",),
        title="Play from Spotify",
        groups=("spotify", "nowplaying"),
        tool_version="1.0.0",
        side_effecting=True,
        idempotent=True,
        input_schema=_schema(
            {
                "query": {"type": "string", "maxLength": 200},
                "kind": {"type": "string", "enum": list(spotify.KINDS)},
                "uri": {"type": "string", "maxLength": 200},
            }
        ),
        output_schema=_OBJECT,
        timeout_s=14.0,
    ),
    ToolSpec(
        name="spotify.queue",
        description="Add a track to the Spotify queue by name or uri, or read what is queued next.",
        handler=spotify.spotify_queue,
        scopes=("control",),
        title="Spotify queue",
        groups=("spotify",),
        tool_version="1.0.0",
        side_effecting=True,
        idempotent=True,
        input_schema=_schema(
            {
                "action": {"type": "string", "enum": ["add", "list"]},
                "query": {"type": "string", "maxLength": 200},
                "uri": {"type": "string", "maxLength": 200},
            },
            required=["action"],
        ),
        output_schema=_OBJECT,
        timeout_s=14.0,
    ),
    ToolSpec(
        name="spotify.transfer",
        description="Move playback to another Spotify Connect device, by name or device id.",
        handler=spotify.spotify_transfer,
        scopes=("control",),
        title="Move playback",
        groups=("spotify",),
        tool_version="1.0.0",
        side_effecting=True,
        idempotent=True,
        input_schema=_schema(
            {
                "device": {"type": "string", "maxLength": 80},
                "device_id": {"type": "string", "maxLength": 120},
                "play": {"type": "boolean"},
            }
        ),
        output_schema=_OBJECT,
        timeout_s=14.0,
    ),
    # ------------------------------------------------------------------- news
    ToolSpec(
        name="news.briefing",
        description=(
            "A briefing merged from the configured news feeds: deduped stories with source, "
            "link and how old each one is. Old stories are labelled, never invented."
        ),
        handler=feeds_module.news_briefing,
        scopes=("read",),
        title="News briefing",
        groups=("news",),
        tool_version="1.0.0",
        input_schema=_schema(
            {
                "limit": {"type": "integer", "minimum": 1, "maximum": 20},
                "freshness_hours": {"type": "integer", "minimum": 1, "maximum": 48},
            }
        ),
        output_schema=_OBJECT,
        timeout_s=12.0,
    ),
]


PROVIDER_REASON = {
    "drive": "Google Drive isn't connected yet",
    "calendar": "Google Calendar isn't connected yet",
    "spotify": "Spotify isn't connected yet",
}


def _state(path: Any, allow_mock: bool, provider: str) -> tuple[str, Optional[str]]:
    """What a call to this provider would actually do, derived the same way.

    A non-empty credentials file is not enough: all three clients require
    `refresh_token` and `client_id` in that JSON and fall back to disconnected
    without them. Claiming `ready` for a file that is `{}` (or a half-written
    download) is the manifest telling a client to expect data the handler will
    refuse to give. So this reads the file exactly as `client_for()` does.

    A mock this server was explicitly told to use is `degraded`, not `ready`:
    the provider answers, but what it returns is not the user's real data.
    """
    try:
        creds = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError):
        creds = {}
    if isinstance(creds, dict) and creds.get("refresh_token") and creds.get("client_id"):
        return "ready", None
    if allow_mock:
        return "degraded", f"{PROVIDER_REASON[provider]}, and this server is using mock data"
    return "unconfigured", PROVIDER_REASON[provider]


def provider_states(settings: Settings) -> list[dict[str, Any]]:
    """The `providers` array for `GET /v1/capabilities` (capability.v1 schema).

    Five entries, each either `ready` (the credentials file is there) or
    `unconfigured` with a speakable reason. No probing: presence of the file is
    what `client_for()` itself checks, so this never claims more than a call
    would honour.
    """
    import time

    now = int(time.time())
    drive_status, drive_reason = _state(
        settings.drive_creds_file, bool(settings.drive_allow_mock), "drive")
    calendar_status, calendar_reason = _state(
        getattr(settings, "calendar_creds_file", ""), bool(getattr(settings, "calendar_allow_mock", False)), "calendar")
    spotify_status, spotify_reason = _state(
        getattr(settings, "spotify_creds_file", ""), bool(getattr(settings, "spotify_allow_mock", False)), "spotify")
    # News needs no credentials: it reads public RSS. It is only not-ready when the
    # configured feed list is empty, which `configured_feeds` reports honestly.
    feeds = feeds_module.configured_feeds(settings)
    news_status, news_reason = (
        ("ready", None) if feeds else ("unconfigured", "No news feeds are configured")
    )
    # Spotify names the pieces the user has to supply, so the Settings panel and
    # the spoken answer say the same thing (owner priority 21:20).
    try:
        from .. import spotify_oauth

        spotify_missing = spotify_oauth.missing(settings)
    except Exception:  # noqa: BLE001 - a provider list must never fail to build
        spotify_missing = []
    states = [
        {"id": "drive", "status": drive_status, "reason": drive_reason},
        {"id": "calendar", "status": calendar_status, "reason": calendar_reason},
        {
            "id": "spotify",
            "status": spotify_status,
            "reason": spotify_reason,
            "missing": spotify_missing,
        },
        {"id": "news", "status": news_status, "reason": news_reason},
    ]
    for state in states:
        state["observed_at"] = now
    return states
