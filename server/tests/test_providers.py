"""W4 server providers: Drive identity, Google Calendar, Spotify, news briefing.

Every upstream here is a `httpx.MockTransport` or a mock client: nothing in this
file touches the network. The rules under test are the honesty ones:

* missing credentials -> `not_configured` and no HTTP at all;
* 401/403 -> `permission_denied` naming re-consent, never a retry loop;
* 429 -> `upstream_rate_limited` with `retry_after_s`;
* a write returns the created/updated object, so "done" is observed;
* Spotify with no active device or no Premium says so with Spotify's own words;
* an upstream failure never comes back as `ok: true` with empty data;
* news dedupes across feeds and labels old items instead of inventing fresh ones.
"""

from __future__ import annotations

import json

import httpx
import pytest

from jarvis_v6.errors import ToolError
from jarvis_v6.tools import ToolContext, build_registry
from jarvis_v6.tools import drive, feeds, google_calendar, spotify
from jarvis_v6.upstream import Upstream


def make_ctx(db, upstream) -> ToolContext:
    return ToolContext(
        db=db,
        upstream=upstream,
        device_id="dev_test",
        session_id="sess_test",
        turn_id="turn_test",
    )


def with_settings(settings, **kwargs):
    return settings.__class__(**{**settings.__dict__, **kwargs})


def http_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.fixture(autouse=True)
def clean_provider_clients():
    drive.reset_client()
    google_calendar.reset_client()
    spotify.reset_client()
    feeds.reset_cache()
    yield
    drive.reset_client()
    google_calendar.reset_client()
    spotify.reset_client()


CAL_CREDS = {"client_id": "id", "client_secret": "secret", "refresh_token": "refresh"}


# ------------------------------------------------------------------ unconfigured
@pytest.mark.parametrize(
    "module,handler_name,args",
    [
        (google_calendar, "calendar_events_list", {}),
        (google_calendar, "calendar_events_create", {"summary": "x", "start": "2026-12-07T09:00:00", "end": "2026-12-07T10:00:00"}),
        (spotify, "spotify_state", {}),
        (spotify, "spotify_devices", {}),
        (spotify, "spotify_control", {"action": "pause"}),
        (spotify, "spotify_search", {"query": "focus"}),
    ],
)
async def test_unconfigured_provider_is_not_configured_and_touches_no_network(
    settings, db, upstream, monkeypatch, module, handler_name, args
) -> None:
    def forbidden(*_args, **_kwargs):  # pragma: no cover - a call here is the bug
        raise AssertionError("an unconfigured provider must not build an HTTP client")

    monkeypatch.setattr(module.httpx, "AsyncClient", forbidden)
    ctx = make_ctx(db, Upstream(settings=settings))
    with pytest.raises(ToolError) as excinfo:
        await getattr(module, handler_name)(args, ctx)
    assert excinfo.value.code == "not_configured"
    assert "isn't connected yet" in excinfo.value.message


async def test_drive_identity_unconfigured_is_a_sentence_not_an_empty_identity(settings, db, upstream) -> None:
    result = await build_registry().call(
        "drive.identity", {}, make_ctx(db, Upstream(settings=settings))
    )
    assert result.ok is False
    assert result.error.code == "not_configured"
    assert "Drive isn't connected" in result.error.message


# ---------------------------------------------------------------- drive identity
async def test_drive_identity_reports_the_real_account_and_scope(settings, db, upstream) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/token"):
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        if request.url.path.endswith("/files"):
            return httpx.Response(200, json={"files": [{"id": "root-1", "name": "Jarvis"}]})
        if request.url.path.endswith("/about"):
            assert "emailAddress" in request.url.params.get("fields", "")
            return httpx.Response(
                200, json={"user": {"emailAddress": "rishan@example.com", "displayName": "Rishan"}}
            )
        return httpx.Response(404, json={})

    client = drive.GoogleDrive(CAL_CREDS, client=http_client(handler))
    data = await client.identity()
    assert data["account"] == "rishan@example.com"
    assert data["visibility_scope"] == "drive.file"
    assert data["root_folder_id"] == "root-1"
    assert data["mock"] is False
    assert isinstance(data["observed_at"], int) and data["observed_at"] > 0


async def test_drive_identity_without_an_email_is_permission_denied(settings, db) -> None:
    """An account we cannot name is not an account we claim: re-consent, not guesswork."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/token"):
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        if request.url.path.endswith("/about"):
            return httpx.Response(200, json={"user": {}})
        if request.method == "POST":
            return httpx.Response(200, json={"id": "made-root", "name": "Jarvis", "mimeType": drive.FOLDER_MIME})
        return httpx.Response(200, json={"files": []})

    client = drive.GoogleDrive(CAL_CREDS, client=http_client(handler))
    with pytest.raises(ToolError) as excinfo:
        await client.identity()
    assert excinfo.value.code == "permission_denied"
    assert "re-consent" in excinfo.value.message


async def test_mock_drive_identity_is_labelled_as_a_mock(settings, db) -> None:
    mock = drive.MockDrive(db)
    data = await mock.identity()
    assert data["mock"] is True
    assert data["visibility_scope"] == "drive.file"
    assert "not a real" in data["note"].lower() or "No real" in data["note"]


# ------------------------------------------------------------ calendar success
def calendar_handler(record: list[httpx.Request], *, status: int = 200):
    events = [
        {
            "id": "evt-1",
            "summary": "Linear Circuits B lecture",
            "start": {"dateTime": "2026-12-08T09:00:00+01:00", "timeZone": "Europe/Amsterdam"},
            "end": {"dateTime": "2026-12-08T11:00:00+01:00", "timeZone": "Europe/Amsterdam"},
            "location": "Delft, Hall C",
            "htmlLink": "https://calendar.google.com/event?eid=1",
        }
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        record.append(request)
        if request.url.path.endswith("/token"):
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        if status >= 400:
            return httpx.Response(status, json={"error": {"message": "nope"}})
        if request.method == "GET":
            return httpx.Response(200, json={"items": events})
        if request.method == "DELETE":
            return httpx.Response(204)
        if request.method == "POST":
            body = json.loads(request.content)
            created = dict(events[0])
            created.update({"summary": body.get("summary")})
            created["start"] = body["start"]
            created["end"] = body["end"]
            return httpx.Response(200, json=created)
        if request.method == "PATCH":
            body = json.loads(request.content)
            patched = dict(events[0])
            patched.update({"summary": body.get("summary") or patched["summary"]})
            for key in ("start", "end"):
                if key in body:
                    patched[key] = body[key]
            return httpx.Response(200, json=patched)
        return httpx.Response(404, json={})

    return handler


async def test_calendar_list_asks_for_the_right_window_and_parses_offsets(settings, db, upstream) -> None:
    calls: list[httpx.Request] = []
    client = google_calendar.GoogleCalendar(CAL_CREDS, client=http_client(calendar_handler(calls)))
    google_calendar.set_client(client)
    result = await build_registry().call(
        "calendar.events.list",
        {"days": 7, "start": "2026-12-07T00:00:00", "timezone": "Europe/Amsterdam"},
        make_ctx(db, Upstream(settings=settings)),
    )
    assert result.ok, result.as_payload()
    event = result.data["events"][0]
    assert event["start"] == "2026-12-08T09:00:00+01:00"
    assert event["end"] == "2026-12-08T11:00:00+01:00"
    assert event["timezone"] == "Europe/Amsterdam"
    assert event["id"] == "evt-1" and event["htmlLink"].startswith("https://")
    listing = next(request for request in calls if request.method == "GET" and "/events" in request.url.path)
    assert listing.url.params["singleEvents"] == "true"
    assert listing.url.params["orderBy"] == "startTime"
    assert listing.url.params["timeMin"].startswith("2026-12-07T00:00:00+01:00")
    assert listing.url.params["timeMax"].startswith("2026-12-14T00:00:00+01:00")


async def test_calendar_timezone_round_trips_through_a_create(settings, db, upstream) -> None:
    calls: list[httpx.Request] = []
    client = google_calendar.GoogleCalendar(CAL_CREDS, client=http_client(calendar_handler(calls)))
    google_calendar.set_client(client)
    result = await build_registry().call(
        "calendar.events.create",
        {
            "summary": "Study block",
            "start": "2026-12-07T09:00:00",
            "end": "2026-12-07T11:30:00",
            "timezone": "Europe/Amsterdam",
            "location": "Library",
        },
        make_ctx(db, Upstream(settings=settings)),
    )
    assert result.ok, result.as_payload()
    created = result.data["event"]
    assert created["start"] == "2026-12-07T09:00:00+01:00"
    assert created["end"] == "2026-12-07T11:30:00+01:00"
    assert created["timezone"] == "Europe/Amsterdam"
    assert created["summary"] == "Study block"
    sent = json.loads(next(request for request in calls if request.method == "POST" and request.url.path.endswith("/events")).content)
    assert sent["start"] == {"dateTime": "2026-12-07T09:00:00+01:00", "timeZone": "Europe/Amsterdam"}
    assert sent["end"] == {"dateTime": "2026-12-07T11:30:00+01:00", "timeZone": "Europe/Amsterdam"}
    assert sent["location"] == "Library"


async def test_calendar_update_returns_the_updated_event(settings, db, upstream) -> None:
    calls: list[httpx.Request] = []
    client = google_calendar.GoogleCalendar(CAL_CREDS, client=http_client(calendar_handler(calls)))
    google_calendar.set_client(client)
    result = await build_registry().call(
        "calendar.events.update",
        {"id": "evt-1", "summary": "Moved lecture"},
        make_ctx(db, Upstream(settings=settings)),
    )
    assert result.ok, result.as_payload()
    assert result.data["event"]["summary"] == "Moved lecture"
    patch = next(request for request in calls if request.method == "PATCH")
    assert patch.url.path.endswith("/events/evt-1")


async def test_calendar_delete_reports_the_id_it_removed(settings, db, upstream) -> None:
    calls: list[httpx.Request] = []
    client = google_calendar.GoogleCalendar(CAL_CREDS, client=http_client(calendar_handler(calls)))
    google_calendar.set_client(client)
    result = await build_registry().call(
        "calendar.events.delete", {"id": "evt-1"}, make_ctx(db, Upstream(settings=settings))
    )
    assert result.ok, result.as_payload()
    assert result.data["deleted"] == "evt-1"
    assert any(request.method == "DELETE" for request in calls)


async def test_calendar_rejects_an_event_that_ends_before_it_starts(settings, db, upstream) -> None:
    calls: list[httpx.Request] = []
    client = google_calendar.GoogleCalendar(CAL_CREDS, client=http_client(calendar_handler(calls)))
    google_calendar.set_client(client)
    result = await build_registry().call(
        "calendar.events.create",
        {"summary": "Backwards", "start": "2026-12-07T11:00:00", "end": "2026-12-07T10:00:00"},
        make_ctx(db, Upstream(settings=settings)),
    )
    assert result.ok is False
    assert result.error.code == "invalid_arguments"
    assert not [request for request in calls if request.method == "POST"]


# ------------------------------------------------------- calendar failure codes
async def test_calendar_forbidden_says_re_consent_is_needed(settings, db, upstream) -> None:
    calls: list[httpx.Request] = []
    client = google_calendar.GoogleCalendar(CAL_CREDS, client=http_client(calendar_handler(calls, status=403)))
    google_calendar.set_client(client)
    result = await build_registry().call(
        "calendar.events.list", {}, make_ctx(db, Upstream(settings=settings))
    )
    assert result.ok is False
    assert result.error.code == "permission_denied"
    assert "re-consent" in result.error.message
    assert result.error.safe_to_retry is False


async def test_calendar_rate_limit_carries_retry_after(settings, db, upstream) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/token"):
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        return httpx.Response(429, headers={"Retry-After": "42"}, json={"error": {"message": "slow down"}})

    client = google_calendar.GoogleCalendar(CAL_CREDS, client=http_client(handler))
    google_calendar.set_client(client)
    result = await build_registry().call(
        "calendar.events.list", {}, make_ctx(db, Upstream(settings=settings))
    )
    assert result.ok is False
    assert result.error.code == "upstream_rate_limited"
    assert result.error.retry_after_s == 42
    assert "42" in result.error.message


async def test_calendar_upstream_failure_is_never_an_empty_success(settings, db, upstream) -> None:
    calls: list[httpx.Request] = []
    client = google_calendar.GoogleCalendar(CAL_CREDS, client=http_client(calendar_handler(calls, status=500)))
    google_calendar.set_client(client)
    result = await build_registry().call(
        "calendar.events.list", {}, make_ctx(db, Upstream(settings=settings))
    )
    assert result.ok is False
    assert result.error.code == "upstream_unavailable"
    payload = result.as_payload()
    assert payload["ok"] is False and "data" not in payload


async def test_calendar_revoked_refresh_token_is_permission_denied(settings, db) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "invalid_grant"})

    client = google_calendar.GoogleCalendar(CAL_CREDS, client=http_client(handler))
    with pytest.raises(ToolError) as excinfo:
        await client.list_events("2026-12-01T00:00:00+01:00", "2026-12-08T00:00:00+01:00", 5)
    assert excinfo.value.code == "permission_denied"
    assert "re-consent" in excinfo.value.message


async def test_calendar_mock_client_is_deterministic(settings, db, upstream) -> None:
    mock = google_calendar.MockCalendar()
    google_calendar.set_client(mock)
    ctx = make_ctx(db, Upstream(settings=settings))
    created = await google_calendar.calendar_events_create(
        {
            "summary": "Lab prep",
            "start": "2026-12-08T14:00:00",
            "end": "2026-12-08T15:00:00",
            "timezone": "Europe/Amsterdam",
        },
        ctx,
    )
    assert created.ok
    event = created.data["event"]
    assert event["id"].startswith("mkev-")
    assert event["start"] == "2026-12-08T14:00:00+01:00"
    listed = await google_calendar.calendar_events_list(
        {"start": "2026-12-08T00:00:00", "days": 1, "timezone": "Europe/Amsterdam"}, ctx
    )
    ids = [item["id"] for item in listed.data["events"]]
    assert event["id"] in ids
    deleted = await google_calendar.calendar_events_delete({"id": event["id"]}, ctx)
    assert deleted.data["deleted"] == event["id"]


# ---------------------------------------------------------------- spotify
def spotify_handler(
    record: list[httpx.Request],
    *,
    player: dict | None = None,
    player_sequence: list[dict] | None = None,
    player_status: int = 200,
    command_status: int = 204,
    command_body: dict | None = None,
    command_headers: dict | None = None,
):
    def handler(request: httpx.Request) -> httpx.Response:
        record.append(request)
        if request.url.host == "accounts.spotify.com":
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        if request.url.path.endswith("/me/player") and request.method == "GET":
            if player_sequence:
                return httpx.Response(200, json=player_sequence.pop(0))
            if player is None:
                if player_status < 400:
                    return httpx.Response(204)
                return httpx.Response(
                    player_status,
                    json={"error": {"status": 404, "reason": "NO_ACTIVE_DEVICE", "message": "No active device"}},
                )
            return httpx.Response(player_status, json=player)
        if request.url.path.endswith("/me/player/devices"):
            return httpx.Response(
                200,
                json={
                    "devices": [
                        {"id": "dev-1", "name": "Kitchen speaker", "type": "Speaker", "is_active": True,
                         "volume_percent": 40}
                    ]
                },
            )
        if "/me/player/" in request.url.path:
            return httpx.Response(command_status, json=command_body or {}, headers=command_headers or {})
        if request.url.path.endswith("/search"):
            return httpx.Response(
                200,
                json={
                    "playlists": {
                        "items": [
                            {
                                "name": "Focus: analogue electronics",
                                "owner": {"display_name": "Rishan"},
                                "tracks": {"total": 42},
                                "uri": "spotify:playlist:real",
                                "external_urls": {"spotify": "https://open.spotify.com/playlist/real"},
                            }
                        ]
                    }
                },
            )
        return httpx.Response(404, json={"error": {"message": "not found"}})

    return handler


PLAYER = {
    "is_playing": True,
    "progress_ms": 42_000,
    "device": {"id": "dev-1", "name": "Kitchen speaker", "type": "Speaker", "is_active": True,
               "volume_percent": 40},
    "item": {
        "name": "Mock Track One",
        "artists": [{"name": "Test Artist"}],
        "album": {"name": "Test Album"},
        "uri": "spotify:track:mock1",
        "duration_ms": 210_000,
    },
    "shuffle_state": False,
    "repeat_state": "off",
}


async def test_spotify_state_reports_the_player_document(settings, db, upstream) -> None:
    calls: list[httpx.Request] = []
    client = spotify.Spotify(CAL_CREDS, client=http_client(spotify_handler(calls, player=PLAYER)))
    spotify.set_client(client)
    result = await build_registry().call("spotify.state", {}, make_ctx(db, Upstream(settings=settings)))
    assert result.ok, result.as_payload()
    assert result.data["playing"] is True
    assert result.data["state"] == "playing"
    assert result.data["track"]["name"] == "Mock Track One"
    assert result.data["track"]["artists"] == ["Test Artist"]
    assert result.data["device"]["name"] == "Kitchen speaker"
    assert result.data["availability"]["status"] == "ready"
    assert isinstance(result.data["observed_at"], int)
    token_call = next(request for request in calls if request.url.host == "accounts.spotify.com")
    assert token_call.headers["Authorization"].startswith("Basic ")


async def test_spotify_no_active_device_is_an_honest_state_not_a_success_claim(
    settings, db, upstream
) -> None:
    calls: list[httpx.Request] = []
    client = spotify.Spotify(CAL_CREDS, client=http_client(spotify_handler(calls, player=None)))
    spotify.set_client(client)
    result = await build_registry().call("spotify.state", {}, make_ctx(db, Upstream(settings=settings)))
    assert result.ok
    assert result.data["availability"]["status"] == "no_active_device"
    assert result.data["availability"]["reason"] == "NO_ACTIVE_DEVICE"
    assert "track" not in result.data
    assert result.data["observed_at"]


async def test_spotify_control_without_a_device_reports_applied_false(settings, db, upstream) -> None:
    calls: list[httpx.Request] = []
    client = spotify.Spotify(
        CAL_CREDS,
        client=http_client(
            spotify_handler(calls, player_status=404, command_status=404,
                            command_body={"error": {"reason": "NO_ACTIVE_DEVICE", "message": "No active device"}})
        ),
    )
    spotify.set_client(client)
    result = await build_registry().call(
        "spotify.control", {"action": "play"}, make_ctx(db, Upstream(settings=settings))
    )
    assert result.ok
    assert result.data["action"] == "play"
    assert result.data["applied"] is False
    assert result.data["availability"]["status"] == "no_active_device"


async def test_spotify_premium_required_is_permission_denied_with_spotifys_words(
    settings, db, upstream
) -> None:
    calls: list[httpx.Request] = []
    client = spotify.Spotify(
        CAL_CREDS,
        client=http_client(
            spotify_handler(
                calls,
                player=PLAYER,
                command_status=403,
                command_body={"error": {"status": 403, "message": "Player command failed: Premium required",
                                        "reason": "PREMIUM_REQUIRED"}},
            )
        ),
    )
    spotify.set_client(client)
    result = await build_registry().call(
        "spotify.control", {"action": "pause"}, make_ctx(db, Upstream(settings=settings))
    )
    assert result.ok is False
    assert result.error.code == "permission_denied"
    assert "Premium required" in result.error.message


async def test_spotify_control_returns_the_state_read_back_after_the_action(
    settings, db, upstream
) -> None:
    calls: list[httpx.Request] = []
    client = spotify.Spotify(CAL_CREDS, client=http_client(spotify_handler(calls, player=PLAYER)))
    spotify.set_client(client)
    result = await build_registry().call(
        "spotify.control", {"action": "next"}, make_ctx(db, Upstream(settings=settings))
    )
    assert result.ok, result.as_payload()
    # The player document did not change between the two reads, so "next" cannot
    # be called applied: Spotify accepted it (204) but has not reported a new
    # track. This used to assert `applied is True`, which was the handler's own
    # assumption rather than the player's state.
    assert result.data["action"] == "next"
    assert result.data["accepted"] is True
    assert result.data["applied"] is None
    assert "did not report a different track" in result.data["applied_reason"]
    assert result.data["state"] == "playing"
    assert result.data["track"]["name"] == "Mock Track One"
    verbs = [request.method for request in calls if "/me/player" in request.url.path]
    assert verbs[:3] == ["GET", "POST", "GET"]  # before, the action, the re-read


async def test_spotify_control_reports_applied_only_when_the_player_moved(
    settings, db, upstream
) -> None:
    calls: list[httpx.Request] = []
    moved = {
        **PLAYER,
        "item": {**PLAYER["item"], "name": "Mock Track Two", "uri": "spotify:track:mock2"},
    }
    client = spotify.Spotify(
        CAL_CREDS, client=http_client(spotify_handler(calls, player_sequence=[PLAYER, moved]))
    )
    spotify.set_client(client)
    result = await build_registry().call(
        "spotify.control", {"action": "next"}, make_ctx(db, Upstream(settings=settings))
    )
    assert result.ok, result.as_payload()
    assert result.data["applied"] is True
    assert result.data["track"]["name"] == "Mock Track Two"
    assert "applied_reason" not in result.data


async def test_spotify_devices_and_search_shapes(settings, db, upstream) -> None:
    calls: list[httpx.Request] = []
    client = spotify.Spotify(CAL_CREDS, client=http_client(spotify_handler(calls, player=PLAYER)))
    spotify.set_client(client)
    ctx = make_ctx(db, Upstream(settings=settings))
    devices = await build_registry().call("spotify.devices", {}, ctx)
    assert devices.ok and devices.data["count"] == 1
    assert devices.data["devices"][0]["name"] == "Kitchen speaker"
    found = await build_registry().call("spotify.search", {"query": "focus"}, ctx)
    assert found.ok and found.data["count"] == 1
    playlist = found.data["playlists"][0]
    assert playlist["name"] == "Focus: analogue electronics"
    assert playlist["owner"] == "Rishan" and playlist["tracks"] == 42
    assert playlist["url"].startswith("https://open.spotify.com/")


async def test_spotify_rate_limit_carries_retry_after(settings, db, upstream) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "accounts.spotify.com":
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        return httpx.Response(429, headers={"Retry-After": "17"}, json={"error": "slow down"})

    client = spotify.Spotify(CAL_CREDS, client=http_client(handler))
    spotify.set_client(client)
    result = await build_registry().call("spotify.state", {}, make_ctx(db, Upstream(settings=settings)))
    assert result.ok is False
    assert result.error.code == "upstream_rate_limited"
    assert result.error.retry_after_s == 17


async def test_spotify_upstream_failure_is_never_an_empty_success(settings, db, upstream) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "accounts.spotify.com":
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        return httpx.Response(500, json={"error": {"message": "boom"}})

    client = spotify.Spotify(CAL_CREDS, client=http_client(handler))
    spotify.set_client(client)
    result = await build_registry().call("spotify.state", {}, make_ctx(db, Upstream(settings=settings)))
    assert result.ok is False
    assert result.error.code == "upstream_unavailable"


async def test_spotify_revoked_refresh_token_is_permission_denied(settings, db) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "invalid_grant"})

    client = spotify.Spotify(CAL_CREDS, client=http_client(handler))
    with pytest.raises(ToolError) as excinfo:
        await client.state()
    assert excinfo.value.code == "permission_denied"


async def test_spotify_network_failure_is_upstream_unavailable(settings, db) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    client = spotify.Spotify(CAL_CREDS, client=http_client(handler))
    with pytest.raises(ToolError) as excinfo:
        await client.state()
    assert excinfo.value.code == "upstream_unavailable"
    assert excinfo.value.safe_to_retry is True


async def test_mock_spotify_premium_and_no_device_are_simulable(settings, db, upstream) -> None:
    ctx = make_ctx(db, Upstream(settings=settings))
    spotify.set_client(spotify.MockSpotify(premium=False))
    result = await build_registry().call("spotify.control", {"action": "play"}, ctx)
    assert result.ok is False and result.error.code == "permission_denied"
    assert "Premium required" in result.error.message

    spotify.set_client(spotify.MockSpotify(device=None))
    state = await build_registry().call("spotify.state", {}, ctx)
    assert state.ok and state.data["availability"]["status"] == "no_active_device"
    control = await build_registry().call("spotify.control", {"action": "play"}, ctx)
    assert control.ok and control.data["applied"] is False

    spotify.set_client(spotify.MockSpotify())
    played = await build_registry().call("spotify.control", {"action": "play"}, ctx)
    assert played.ok and played.data["applied"] is True and played.data["playing"] is True


# ------------------------------------------------------------------- news
RSS_A_TEMPLATE = """<?xml version="1.0"?><rss version="2.0"><channel>
<item><title>Storm hits Delft</title><link>https://a.example/1</link><pubDate>{recent}</pubDate></item>
<item><title>Budget talks continue</title><link>https://a.example/2</link><pubDate>{older}</pubDate></item>
<item><title>Old story from last week</title><link>https://a.example/3</link><pubDate>{old}</pubDate></item>
</channel></rss>"""

RSS_B_TEMPLATE = """<?xml version="1.0"?><rss version="2.0"><channel>
<item><title>Storm hits Delft: schools shut</title><link>https://b.example/1</link><pubDate>{newest}</pubDate></item>
<item><title>New tram line opens</title><link>https://b.example/2</link><pubDate>{older}</pubDate></item>
</channel></rss>"""


def _rss() -> dict[str, bytes]:
    """Dated relative to now, so the freshness test does not rot."""
    from datetime import datetime, timedelta, timezone
    from email.utils import format_datetime

    now = datetime.now(timezone.utc)

    def stamp(hours: float) -> str:
        return format_datetime(now - timedelta(hours=hours))

    return {
        "https://a.example/rss": RSS_A_TEMPLATE.format(
            recent=stamp(0.5), older=stamp(2), old=stamp(24 * 10)
        ).encode("utf-8"),
        "https://b.example/rss": RSS_B_TEMPLATE.format(
            newest=stamp(0.25), older=stamp(1)
        ).encode("utf-8"),
    }


def fake_upstream(settings, responses: dict[str, bytes], seen: list[str] | None = None) -> Upstream:
    upstream = Upstream(settings=settings)

    async def request(method, url, *, name, json_body=None, content=None, headers=None,
                      timeout=30.0, retry=True):
        if seen is not None:
            seen.append(url)
        payload = responses.get(url)
        if payload is None:
            return httpx.Response(503, content=b"")
        return httpx.Response(200, content=payload)

    upstream.request = request  # type: ignore[assignment]
    return upstream


NEWS_SETTINGS = "A=https://a.example/rss,B=https://b.example/rss"


async def test_news_briefing_dedupes_and_labels_old_items(settings, db) -> None:
    local = with_settings(settings, news_feeds=NEWS_SETTINGS, mock_upstream=False)
    upstream = fake_upstream(local, _rss())
    result = await build_registry().call(
        "news.briefing",
        {"limit": 10, "freshness_hours": 6},
        make_ctx(db, upstream),
    )
    assert result.ok, result.as_payload()
    titles = [item["title"] for item in result.data["items"]]
    assert "Storm hits Delft" in titles
    assert "Storm hits Delft: schools shut" not in titles  # the duplicate collapsed
    assert len(titles) == 4
    assert set(result.data["sources"]) == {"A", "B"}
    for item in result.data["items"]:
        assert item["source"] in ("A", "B")
        assert item["link"].startswith("https://")
        assert item["published_at"].endswith("Z")
        assert item["age_s"] is not None
    old = next(item for item in result.data["items"] if item["title"].startswith("Old story"))
    assert old["fresh"] is False and old["age_s"] > 6 * 3600
    fresh = next(item for item in result.data["items"] if item["title"] == "New tram line opens")
    assert fresh["fresh"] is True
    duplicate = next(item for item in result.data["items"] if item["title"] == "Storm hits Delft")
    assert duplicate["also_in"] == ["B"]


async def test_news_briefing_offline_serves_the_last_good_set_as_stale(settings, db) -> None:
    good = with_settings(settings, news_feeds=NEWS_SETTINGS, mock_upstream=False)
    upstream = fake_upstream(good, _rss())
    first = await build_registry().call("news.briefing", {"limit": 5}, make_ctx(db, upstream))
    assert first.ok and not first.stale

    offline = with_settings(settings, news_feeds=NEWS_SETTINGS, mock_upstream=True)
    second = await build_registry().call(
        "news.briefing", {"limit": 5, "freshness_hours": 1}, make_ctx(db, Upstream(settings=offline))
    )
    assert second.ok and second.stale is True
    assert second.age_s is not None and second.age_s >= 0
    assert [item["title"] for item in second.data["items"]] == [item["title"] for item in first.data["items"]]
    payload = second.as_payload()
    assert payload["stale"] is True and "age_s" in payload


async def test_news_briefing_offline_with_no_cache_is_not_configured(settings, db) -> None:
    offline = with_settings(settings, news_feeds=NEWS_SETTINGS, mock_upstream=True)
    with pytest.raises(ToolError) as excinfo:
        await feeds.news_briefing({"limit": 5}, make_ctx(db, Upstream(settings=offline)))
    assert excinfo.value.code == "not_configured"


async def test_news_briefing_with_every_feed_down_invents_nothing(settings, db) -> None:
    local = with_settings(settings, news_feeds=NEWS_SETTINGS, mock_upstream=False)
    upstream = fake_upstream(local, {})
    with pytest.raises(ToolError) as excinfo:
        await feeds.news_briefing({"limit": 5}, make_ctx(db, upstream))
    assert excinfo.value.code == "upstream_unavailable"
    assert excinfo.value.safe_to_retry is True


async def test_news_headlines_still_works_alongside_the_briefing(settings, db) -> None:
    local = with_settings(settings, mock_upstream=False)
    upstream = fake_upstream(local, {url: _rss()["https://a.example/rss"] for _, url in feeds.NEWS_FEEDS})
    result = await feeds.news_headlines({"limit": 3}, make_ctx(db, upstream))
    assert result.ok
    assert result.data["headlines"][0]["title"] == "Storm hits Delft"
    assert {"title", "link", "published"} <= set(result.data["headlines"][0])


def test_news_feed_configuration_is_read_or_falls_back(settings) -> None:
    assert feeds.configured_feeds(with_settings(settings, news_feeds=NEWS_SETTINGS))[0][0] == "A"
    assert feeds.configured_feeds(settings) == feeds.NEWS_FEEDS
    assert feeds.configured_feeds(with_settings(settings, news_feeds="junk")) == feeds.NEWS_FEEDS


def test_title_similarity_matches_stories_not_words() -> None:
    assert feeds.titles_match("Storm hits Delft", "Storm hits Delft: schools shut")
    assert not feeds.titles_match("Storm hits Delft", "New tram line opens")
    assert not feeds.titles_match("", "Anything")


# ---------------------------------------------------------------- the manifest
def test_provider_tools_are_registered_with_sane_contracts() -> None:
    registry = build_registry()
    for name in (
        "drive.identity",
        "calendar.events.list",
        "calendar.events.create",
        "calendar.events.update",
        "calendar.events.delete",
        "spotify.state",
        "spotify.devices",
        "spotify.control",
        "spotify.search",
        "news.briefing",
    ):
        spec = registry.get(name)
        assert spec is not None, name
        assert spec.input_schema["type"] == "object"
        assert spec.input_schema.get("additionalProperties") is False
        if spec.side_effecting:
            assert spec.idempotent, name
    assert registry.get("news.headlines") is not None


def test_provider_states_are_honest_about_missing_credentials(settings) -> None:
    from jarvis_v6.tools.providers import provider_states

    states = {item["id"]: item for item in provider_states(settings)}
    assert states["drive"]["status"] == "unconfigured"
    assert states["calendar"]["status"] == "unconfigured"
    assert states["spotify"]["status"] == "unconfigured"
    assert states["news"]["status"] == "ready"
    for item in states.values():
        assert isinstance(item["observed_at"], int)
        if item["status"] == "unconfigured":
            assert item["reason"] and "yet" in item["reason"]


def test_provider_states_flip_to_ready_when_the_file_exists(settings, tmp_path) -> None:
    from jarvis_v6.tools.providers import provider_states

    creds = tmp_path / "google-calendar.json"
    creds.write_text(json.dumps(CAL_CREDS), encoding="utf-8")
    local = with_settings(settings, calendar_creds_file=creds)
    states = {item["id"]: item for item in provider_states(local)}
    assert states["calendar"]["status"] == "ready"
    assert states["calendar"]["reason"] is None
    assert states["spotify"]["status"] == "unconfigured"


def test_provider_states_refuse_a_file_that_a_call_would_refuse(settings, tmp_path) -> None:
    """A non-empty file is not a working provider: `client_for()` needs the keys.

    `{}` and a half-written download both used to be announced as `ready`, so a
    client showed "connected" and the first real call said not_configured.
    """
    from jarvis_v6.tools.providers import provider_states

    for body in ("{}", '{"refresh_token": "only-half"}', "not json at all"):
        creds = tmp_path / "spotify.json"
        creds.write_text(body, encoding="utf-8")
        local = with_settings(settings, spotify_creds_file=creds)
        states = {item["id"]: item for item in provider_states(local)}
        assert states["spotify"]["status"] == "unconfigured", body
        assert states["spotify"]["reason"]


def test_provider_states_call_an_explicit_mock_degraded_not_ready(settings, tmp_path) -> None:
    from jarvis_v6.tools.providers import provider_states

    local = with_settings(settings, spotify_creds_file=tmp_path / "absent.json", spotify_allow_mock=True)
    states = {item["id"]: item for item in provider_states(local)}
    assert states["spotify"]["status"] == "degraded"
    assert "mock" in states["spotify"]["reason"].lower()
