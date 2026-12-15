"""Spotify 8.2: search-and-play, queue, devices, volume steps, and the OAuth connect.

The owner's ask (21:20) is full playback control, not a read-only widget. These
tests hold the two promises that make it honest: every transport action reports
what the player said *after* it, and a server with no credentials says exactly
what is missing instead of pretending to play.
"""

from __future__ import annotations

import json

import httpx
import pytest

from jarvis_v6 import spotify_oauth
from jarvis_v6.errors import ToolError
from jarvis_v6.tools import spotify
from jarvis_v6.tools.base import ToolContext
from jarvis_v6.upstream import Upstream


@pytest.fixture(autouse=True)
def _reset() -> None:
    spotify.reset_client()
    yield
    spotify.reset_client()


def ctx_for(db, settings, capabilities=("control", "read")) -> ToolContext:
    return ToolContext(
        db=db,
        upstream=Upstream(settings=settings),
        device_id="dev_spotify",
        session_id="sess_spotify",
        turn_id="turn_spotify",
        capabilities=set(capabilities),
    )


def mock(device: str | None = "Mock Speaker", premium: bool = True) -> spotify.MockSpotify:
    client = spotify.MockSpotify(device=device, premium=premium)
    spotify.set_client(client)
    return client


# ------------------------------------------------------------------ playback
@pytest.mark.asyncio
async def test_play_a_track_by_name_starts_it_and_reports_the_player(settings, db) -> None:
    client = mock()
    result = await spotify.spotify_play({"query": "Mock Track Two", "kind": "track"}, ctx_for(db, settings))
    assert result.ok
    assert result.data["picked"]["name"] == "Mock Track Two"
    assert result.data["kind"] == "track"
    assert result.data["playing"] is True and result.data["applied"] is True
    assert client.track_index == 1


@pytest.mark.asyncio
async def test_play_an_artist_or_playlist_uses_a_context_not_a_track_list(settings, db) -> None:
    client = mock()
    seen: list[dict] = []
    original = client.play

    async def spy(target):
        seen.append(dict(target))
        return await original(target)

    client.play = spy  # type: ignore[assignment]
    await spotify.spotify_play({"query": "Test Artist", "kind": "artist"}, ctx_for(db, settings))
    assert seen and "context_uri" in seen[-1] and seen[-1]["context_uri"].startswith("spotify:artist:")


@pytest.mark.asyncio
async def test_a_track_that_does_not_exist_is_an_honest_miss(settings, db) -> None:
    mock()
    result = await spotify.spotify_play({"query": "Nothing Like This Exists"}, ctx_for(db, settings))
    assert result.ok and result.data["applied"] is False
    assert result.data["warning"]["code"] == "not_found"


@pytest.mark.asyncio
async def test_volume_up_and_down_read_the_volume_before_writing_it(settings, db) -> None:
    client = mock()
    client.volume = 55
    up = await spotify.spotify_control({"action": "volume_up"}, ctx_for(db, settings))
    assert up.ok and up.data["applied"] is True
    assert client.volume == 65
    down = await spotify.spotify_control({"action": "volume_down"}, ctx_for(db, settings))
    assert down.ok and client.volume == 55
    # Clamped, not wrapped.
    client.volume = 100
    await spotify.spotify_control({"action": "volume_up"}, ctx_for(db, settings))
    assert client.volume == 100


@pytest.mark.asyncio
async def test_queue_add_and_list(settings, db) -> None:
    mock()
    added = await spotify.spotify_queue(
        {"action": "add", "query": "Mock Track One"}, ctx_for(db, settings)
    )
    assert added.ok and added.data["applied"] is True
    assert added.data["uri"] == "spotify:track:mock1"
    listed = await spotify.spotify_queue({"action": "list"}, ctx_for(db, settings))
    assert listed.ok and listed.data["queue"][0]["uri"] == "spotify:track:mock1"
    with pytest.raises(ToolError) as excinfo:
        await spotify.spotify_queue({"action": "add"}, ctx_for(db, settings))
    assert excinfo.value.code == "invalid_arguments"


@pytest.mark.asyncio
async def test_transfer_to_a_named_device(settings, db) -> None:
    mock()
    moved = await spotify.spotify_transfer({"device": "mock speaker"}, ctx_for(db, settings))
    assert moved.ok and moved.data["applied"] is True
    unknown = await spotify.spotify_transfer({"device": "kitchen"}, ctx_for(db, settings))
    assert unknown.ok and unknown.data["applied"] is False
    assert unknown.data["warning"]["code"] == "not_found"
    assert unknown.data["devices"][0]["name"] == "Mock Speaker"


@pytest.mark.asyncio
async def test_search_can_find_tracks_and_artists_not_only_playlists(settings, db) -> None:
    mock()
    tracks = await spotify.spotify_search({"query": "Mock Track", "kind": "track"}, ctx_for(db, settings))
    assert tracks.ok and tracks.data["kind"] == "track" and tracks.data["count"] == 2
    artists = await spotify.spotify_search({"query": "Test Artist", "kind": "artist"}, ctx_for(db, settings))
    assert artists.ok and artists.data["artists"][0]["name"] == "Test Artist"
    playlists = await spotify.spotify_search({"query": "Delft"}, ctx_for(db, settings))
    assert playlists.ok and playlists.data["kind"] == "playlist" and playlists.data["count"] == 1


@pytest.mark.asyncio
async def test_no_credentials_names_what_is_missing_and_never_fakes_a_track(settings, db) -> None:
    spotify.set_client(spotify.DisconnectedSpotify())
    for tool, args in (
        ("spotify.play", {"query": "Daft Punk"}),
        ("spotify.queue", {"action": "list"}),
        ("spotify.transfer", {"device": "speaker"}),
        ("spotify.state", {}),
    ):
        handler = {
            "spotify.play": spotify.spotify_play,
            "spotify.queue": spotify.spotify_queue,
            "spotify.transfer": spotify.spotify_transfer,
            "spotify.state": spotify.spotify_state,
        }[tool]
        with pytest.raises(ToolError) as excinfo:
            await handler(args, ctx_for(db, settings))
        assert excinfo.value.code == "not_configured"
        assert "isn't connected yet" in excinfo.value.message
        assert "client ID" in excinfo.value.message


@pytest.mark.asyncio
async def test_premium_refusal_keeps_spotify_s_own_sentence(settings, db) -> None:
    mock(premium=False)
    with pytest.raises(ToolError) as excinfo:
        await spotify.spotify_play({"query": "Mock Track One"}, ctx_for(db, settings))
    assert excinfo.value.code == "permission_denied"
    assert "Premium required" in excinfo.value.message


@pytest.mark.asyncio
async def test_the_real_client_sends_the_context_uri_to_me_player(settings, db) -> None:
    """What goes on the wire matters: Spotify reads `context_uri`, not `uris`, for a playlist."""
    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "accounts.spotify.com":
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        if request.url.path.endswith("/search"):
            return httpx.Response(
                200,
                json={"playlists": {"items": [{"name": "Discover Weekly", "uri": "spotify:playlist:p1"}]}},
            )
        if request.url.path.endswith("/me/player/play"):
            sent.append(json.loads(request.content or b"{}"))
            return httpx.Response(204)
        if request.url.path.endswith("/me/player"):
            return httpx.Response(
                200,
                json={
                    "is_playing": True,
                    "device": {"id": "d1", "name": "Laptop", "volume_percent": 40},
                    "item": {"name": "Mock", "uri": "spotify:track:x", "artists": [{"name": "A"}]},
                },
            )
        return httpx.Response(200, json={})

    client = spotify.Spotify(
        {"client_id": "id", "client_secret": "s", "refresh_token": "r"},
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    spotify.set_client(client)
    result = await spotify.spotify_play(
        {"query": "Discover Weekly", "kind": "playlist"}, ctx_for(db, settings)
    )
    assert result.ok and result.data["playing"] is True
    assert sent and sent[0] == {"context_uri": "spotify:playlist:p1"}


# --------------------------------------------------------------------- oauth
def test_pkce_pair_is_s256_of_the_verifier() -> None:
    import hashlib
    from base64 import urlsafe_b64encode

    verifier, challenge = spotify_oauth.pkce_pair()
    expected = urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    assert challenge == expected
    assert 43 <= len(verifier) <= 128
    assert spotify_oauth.pkce_pair()[1] != challenge


def test_begin_without_a_client_id_says_what_is_missing(settings, db) -> None:
    settings = settings.__class__(**{**settings.__dict__, "spotify_creds_file": "/nonexistent/spotify.json"})
    started = spotify_oauth.begin(settings, db, "active")
    assert started["configured"] is False and started["url"] is None
    assert "a Spotify client ID" in started["missing"]
    assert "developer.spotify.com" in started["instructions"]


def test_begin_with_a_client_id_builds_a_pkce_url_and_keeps_the_verifier_off_url(
    settings, tmp_path, db
) -> None:
    creds = tmp_path / "spotify.json"
    creds.write_text(json.dumps({"client_id": "abc123"}), encoding="utf-8")
    settings = settings.__class__(**{**settings.__dict__, "spotify_creds_file": str(creds)})
    started = spotify_oauth.begin(settings, db, "active")
    assert started["configured"] is True
    assert "code_challenge_method=S256" in started["url"]
    assert "client_id=abc123" in started["url"]
    assert "code_verifier" not in started["url"]
    record = json.loads(db.get_meta("spotify_oauth:active"))
    assert record["verifier"] and record["state"] in started["url"]


@pytest.mark.asyncio
async def test_callback_validates_state_then_writes_a_0600_credential_file(
    settings, tmp_path, db
) -> None:
    creds = tmp_path / "spotify.json"
    creds.write_text(json.dumps({"client_id": "abc123"}), encoding="utf-8")
    settings = settings.__class__(**{**settings.__dict__, "spotify_creds_file": str(creds)})
    started = spotify_oauth.begin(settings, db, "active")
    state = json.loads(db.get_meta("spotify_oauth:active"))["state"]

    # A replayed or invented state is refused before any token exchange.
    with pytest.raises(ToolError) as excinfo:
        await spotify_oauth.complete(settings, db, "active", "code", "not-the-state")
    assert excinfo.value.code == "permission_denied"

    started = spotify_oauth.begin(settings, db, "active")
    state = json.loads(db.get_meta("spotify_oauth:active"))["state"]

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.content.decode()
        assert "code_verifier=" in body and "grant_type=authorization_code" in body
        return httpx.Response(200, json={"refresh_token": "rt-1", "scope": "user-read-playback-state"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        done = await spotify_oauth.complete(settings, db, "active", "the-code", state, client=http)
    assert done["connected"] is True
    saved = json.loads(creds.read_text(encoding="utf-8"))
    assert saved["refresh_token"] == "rt-1" and saved["client_id"] == "abc123"
    assert oct(creds.stat().st_mode & 0o777) == "0o600"
    # Single use: the same state cannot connect a second time.
    with pytest.raises(ToolError):
        await spotify_oauth.complete(settings, db, "active", "the-code", state, client=http)


def test_the_connect_endpoint_reports_what_is_missing(settings, db) -> None:
    """The route the Settings button calls, through the real app."""
    from fastapi.testclient import TestClient

    from jarvis_v6.api import create_app

    settings = settings.__class__(
        **{**settings.__dict__, "spotify_creds_file": "/nonexistent/spotify.json"}
    )
    app = create_app(settings)
    with TestClient(app) as client:
        code, _ = client.app.state.jarvis.auth.start_pairing()
        paired = client.post("/v1/pair", json={"code": code, "device_name": "t", "platform": "script"})
        token = paired.json()["device_token"]
        access = client.post("/v1/auth/token", json={"device_token": token}).json()["access_token"]
        answer = client.get("/v1/spotify/connect", headers={"Authorization": f"Bearer {access}"})
        assert answer.status_code == 200
        body = answer.json()
        assert body["configured"] is False
        assert "a Spotify client ID" in body["missing"]

def test_the_callback_refuses_an_unknown_state_with_a_page_not_a_crash(settings, db) -> None:
    from fastapi.testclient import TestClient

    from jarvis_v6.api import create_app

    app = create_app(settings)
    with TestClient(app) as client:
        answer = client.get("/v1/spotify/callback", params={"code": "abc", "state": "not-a-state"})
        assert answer.status_code == 400
        assert "Not connected" in answer.text
        refused = client.get("/v1/spotify/callback", params={"error": "access_denied"})
        assert refused.status_code == 400
        assert "access_denied" in refused.text
