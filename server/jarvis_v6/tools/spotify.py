"""Spotify tools (A18): read the player, move it, search playlists.

The whole file is about one distinction: what Spotify *said* versus what we
wish it had said.

* `spotify.state` returns the observed player document, or an availability
  entry naming why there is none (`no_active_device`, `premium_required`);
* `spotify.control` never answers "done" on its own. Every transport action is
  followed by a fresh `me/player` read, and that document is the postcondition;
* a 403 whose body says `Player command failed: Premium required` is
  `permission_denied` with Spotify's own sentence in it;
* a 404 with `NO_ACTIVE_DEVICE` is an availability state, not a success and not
  a generic outage;
* 429 carries `retry_after_s`; a dead network is `upstream_unavailable`.

`MockSpotify` exists for tests. `client_for()` only selects it when
`JARVIS_SPOTIFY_MOCK` is on, so a deployed instance with no credentials says
`not_configured` rather than pretending to play music.
"""

from __future__ import annotations

import base64
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Optional

import httpx

from ..config import Settings
from ..db import Database
from ..errors import ToolError
from .base import ToolContext, ToolResult

logger = logging.getLogger("jarvis.tools.spotify")

DEFAULT_CREDS = "/opt/jarvis/secrets/spotify.json"
MAX_DEVICES = 20
MAX_PLAYLISTS = 20
DEFAULT_RETRY_AFTER = 30

ACTIONS = ("play", "pause", "next", "previous", "seek", "volume", "volume_up", "volume_down")
VOLUME_STEP = 10
KINDS = ("track", "artist", "playlist", "album")

CLIENT: Optional["SpotifyClient"] = None


class NoActiveDevice(Exception):
    """Spotify's own answer to a transport call when nothing is playing.

    Deliberately not a `ToolError`: this is a state the speaker should describe
    ("Spotify isn't playing anywhere"), not a failure of the request.
    """


# ---------------------------------------------------------------- availability
def availability(status: str, reason: str, message: str) -> dict[str, Any]:
    """One shape for every provider state, and it is the one the UI reads.

    `status` is the same key `GET /v1/capabilities` uses for a provider, so the
    widget's `availability.status` check works against a tool result too. It was
    `state`, which no client read: the Spotify window would have shown a live
    player as unconfigured and never said why.
    """
    return {"status": status, "reason": reason, "message": message}


NO_DEVICE = availability(
    "no_active_device",
    "NO_ACTIVE_DEVICE",
    "Spotify isn't playing on any device. Open Spotify somewhere, then ask again.",
)
PREMIUM = availability(
    "premium_required",
    "PREMIUM_REQUIRED",
    "Spotify needs a Premium account for playback control. The account is on the free tier.",
)


def _observed_applied(
    action: str, value: Optional[int], before: Optional["PlayerState"], after: "PlayerState"
) -> Optional[bool]:
    """Did the player actually do it, as far as the player's own state says?

    Spotify accepts transport commands asynchronously (202/204), so the first
    read after a command can still be the old state. Reporting `applied: True`
    because the call returned 204 is the "confirmed" lie: it is only an
    acceptance. `True` needs the observed state to match; when this cannot be
    proven (a fixed player document, repeat-one, a seek still in flight) this is
    `None`, and the caller adds `applied_reason` rather than guessing.
    """
    if action == "play":
        return True if after.playing else None
    if action == "pause":
        return True if not after.playing else None
    if action in ("next", "previous"):
        before_uri = (before.track or {}).get("uri") if before else None
        after_uri = (after.track or {}).get("uri") if after else None
        if before_uri and after_uri and before_uri != after_uri:
            return True
        return None
    if action == "seek":
        track = after.track or {}
        want = int(value or 0)
        got = int(track.get("progress_ms") or 0)
        # Playback keeps moving between the command and the read, so a small
        # window is evidence of the seek, not a failure of it.
        tolerance = max(3000, int(0.05 * int(track.get("duration_ms") or 0)))
        return True if abs(got - want) <= tolerance else None
    if action == "volume":
        observed = (after.device or {}).get("volume_percent")
        return True if observed is not None and int(observed) == int(value or 0) else None
    return None


APPLIED_REASON = {
    "play": "Spotify has not reported playback yet",
    "pause": "Spotify still reports playback",
    "next": "the player did not report a different track yet",
    "previous": "the player did not report a different track yet",
    "seek": "the reported position is not the requested one yet",
    "volume": "the reported volume is not the requested one yet",
}


# --------------------------------------------------------------------- models
@dataclass
class PlayerState:
    """The bits of `me/player` worth speaking, plus when we saw them."""

    playing: bool = False
    state: str = "paused"
    track: Optional[dict[str, Any]] = None
    device: Optional[dict[str, Any]] = None
    shuffle: Optional[bool] = None
    repeat: Optional[str] = None
    observed_at: float = field(default_factory=time.time)

    def as_dict(self) -> dict[str, Any]:
        return {
            "availability": availability("ready", "PLAYER_ACTIVE", "Spotify is answering."),
            "state": self.state,
            "playing": self.playing,
            "track": self.track,
            "device": self.device,
            "shuffle": self.shuffle,
            "repeat": self.repeat,
            "observed_at": int(self.observed_at),
        }


class SpotifyClient:
    """What both clients implement."""

    name = "spotify"

    async def state(self) -> PlayerState:
        raise NotImplementedError  # pragma: no cover - interface

    async def devices(self) -> list[dict[str, Any]]:
        raise NotImplementedError  # pragma: no cover - interface

    async def control(self, action: str, value: Optional[int]) -> PlayerState:
        raise NotImplementedError  # pragma: no cover - interface

    async def search(self, query: str, limit: int) -> list[dict[str, Any]]:
        raise NotImplementedError  # pragma: no cover - interface

    async def search_items(self, query: str, kind: str, limit: int) -> list[dict[str, Any]]:
        """Tracks, artists or playlists by name (kind is Spotify's own `type`)."""
        raise NotImplementedError  # pragma: no cover - interface

    async def play(self, target: dict[str, Any]) -> PlayerState:
        """Start something: {uris} for tracks, {context_uri} for artist/playlist."""
        raise NotImplementedError  # pragma: no cover - interface

    async def queue(self, action: str, uri: Optional[str], limit: int = 10) -> dict[str, Any]:
        raise NotImplementedError  # pragma: no cover - interface

    async def transfer(self, device_id: str, play: bool) -> PlayerState:
        raise NotImplementedError  # pragma: no cover - interface


# ----------------------------------------------------------------------- mock
class MockSpotify(SpotifyClient):
    """Deterministic player for tests: no device and no Premium can be simulated."""

    name = "mock"

    def __init__(
        self,
        db: Optional[Database] = None,
        *,
        device: Optional[str] = "Mock Speaker",
        premium: bool = True,
    ) -> None:
        self.db = db
        self.device_name = device
        self.premium = premium
        self.playing = False
        self.volume = 50
        self.position_ms = 0
        self.track_index = 0
        self._queue: list[dict[str, Any]] = []
        self.playlists = [
            {"name": "Focus: analogue electronics", "owner": "rishan", "tracks": 42,
             "uri": "spotify:playlist:mock-focus", "url": "https://open.spotify.com/playlist/mock-focus"},
            {"name": "Delft study night", "owner": "rishan", "tracks": 18,
             "uri": "spotify:playlist:mock-night", "url": "https://open.spotify.com/playlist/mock-night"},
        ]
        self.tracks = [
            {"name": "Mock Track One", "artists": ["Test Artist"], "album": "Test Album",
             "uri": "spotify:track:mock1", "duration_ms": 210_000},
            {"name": "Mock Track Two", "artists": ["Test Artist"], "album": "Test Album",
             "uri": "spotify:track:mock2", "duration_ms": 180_000},
        ]

    def _require_device(self) -> None:
        if not self.device_name:
            raise NoActiveDevice()

    async def state(self) -> PlayerState:
        self._require_device()
        track = dict(self.tracks[self.track_index])
        track["progress_ms"] = self.position_ms
        return PlayerState(
            playing=self.playing,
            state="playing" if self.playing else "paused",
            track=track,
            device={
                "id": "mock-device",
                "name": self.device_name,
                "type": "Speaker",
                "volume_percent": self.volume,
                "is_active": True,
            },
            shuffle=False,
            repeat="off",
        )

    async def devices(self) -> list[dict[str, Any]]:
        if not self.device_name:
            return []
        return [{"id": "mock-device", "name": self.device_name, "type": "Speaker",
                 "is_active": True, "volume_percent": self.volume}]

    async def control(self, action: str, value: Optional[int]) -> PlayerState:
        self._require_device()
        if not self.premium:
            raise ToolError(
                "permission_denied",
                "Spotify refused: Player command failed: Premium required. Playback control needs Premium.",
            )
        if action == "play":
            self.playing = True
        elif action == "pause":
            self.playing = False
        elif action == "next":
            self.track_index = min(self.track_index + 1, len(self.tracks) - 1)
            self.position_ms = 0
        elif action == "previous":
            self.track_index = max(self.track_index - 1, 0)
            self.position_ms = 0
        elif action == "seek":
            self.position_ms = int(value or 0)
        elif action == "volume":
            self.volume = int(value or 0)
        return await self.state()

    async def search(self, query: str, limit: int) -> list[dict[str, Any]]:
        needle = (query or "").lower()
        found = [dict(item) for item in self.playlists if needle in item["name"].lower()]
        return found[:limit]

    async def search_items(self, query: str, kind: str, limit: int) -> list[dict[str, Any]]:
        needle = (query or "").lower()
        if kind == "track":
            pool = [
                {**track, "kind": "track", "artists": list(track.get("artists") or [])}
                for track in self.tracks
            ]
        elif kind == "artist":
            names = {artist for track in self.tracks for artist in track.get("artists") or []}
            pool = [
                {"name": name, "kind": "artist", "uri": f"spotify:artist:mock-{name.lower().replace(' ', '-')}"}
                for name in sorted(names)
            ]
        else:
            pool = [{**item, "kind": "playlist"} for item in self.playlists]
        found = [dict(item) for item in pool if needle in str(item.get("name") or "").lower()]
        return found[:limit]

    def _play_uri(self, uri: str) -> None:
        for index, track in enumerate(self.tracks):
            if track.get("uri") == uri:
                self.track_index = index
                self.position_ms = 0
                self.playing = True
                return
        self.playing = True

    async def play(self, target: dict[str, Any]) -> PlayerState:
        self._require_device()
        if not self.premium:
            raise ToolError(
                "permission_denied",
                "Spotify refused: Player command failed: Premium required. Playback control needs Premium.",
            )
        uris = target.get("uris") or []
        if uris:
            self._play_uri(str(uris[0]))
        else:
            self.playing = True
        return await self.state()

    async def queue(self, action: str, uri: Optional[str], limit: int = 10) -> dict[str, Any]:
        if action == "add":
            if not uri:
                raise ToolError("invalid_arguments", "Adding to the queue needs a track.")
            self._queue.insert(0, {"uri": uri, "name": uri.rsplit(":", 1)[-1]})
            return {"queue": list(self._queue[:limit])}
        return {"queue": list(self._queue[:limit])}

    async def transfer(self, device_id: str, play: bool) -> PlayerState:
        if device_id != "mock-device" or not self.device_name:
            raise ToolError("not_found", "Spotify has no device with that id right now.")
        if play:
            self.playing = True
        return await self.state()


# -------------------------------------------------------------------- spotify
class Spotify(SpotifyClient):
    """REST client with a cached refresh-token access token."""

    name = "spotify"
    TOKEN_URL = "https://accounts.spotify.com/api/token"
    API = "https://api.spotify.com/v1"

    def __init__(self, creds: dict[str, str], client: Optional[httpx.AsyncClient] = None) -> None:
        self.creds = creds
        self.client = client
        self._token: Optional[str] = None
        self._token_expiry = 0.0

    async def _http(self) -> httpx.AsyncClient:
        if self.client is None:
            self.client = httpx.AsyncClient(timeout=15.0)
        return self.client

    async def _access_token(self) -> str:
        if self._token and time.time() < self._token_expiry - 60:
            return self._token
        http = await self._http()
        basic = base64.b64encode(
            f"{self.creds.get('client_id', '')}:{self.creds.get('client_secret', '')}".encode("utf-8")
        ).decode("ascii")
        try:
            response = await http.post(
                self.TOKEN_URL,
                data={"grant_type": "refresh_token", "refresh_token": self.creds.get("refresh_token", "")},
                headers={"Authorization": f"Basic {basic}", "Content-Type": "application/x-www-form-urlencoded"},
            )
        except httpx.HTTPError as exc:
            raise ToolError(
                "upstream_unavailable", "Spotify's sign-in server isn't answering right now.", safe_to_retry=True
            ) from exc
        if response.status_code in (400, 401, 403):
            raise ToolError(
                "permission_denied",
                "Spotify refused the saved sign-in, so reconnect Spotify in the app.",
            )
        if response.status_code >= 400:
            raise ToolError(
                "upstream_unavailable", "Spotify's sign-in server refused the refresh just now.", safe_to_retry=True
            )
        payload = response.json()
        token = payload.get("access_token")
        if not token:
            raise ToolError("permission_denied", "Spotify returned no access token; reconnect Spotify in the app.")
        self._token = token
        self._token_expiry = time.time() + float(payload.get("expires_in") or 3600)
        return token

    async def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        token = await self._access_token()
        http = await self._http()
        headers = {"Authorization": f"Bearer {token}", **kwargs.pop("headers", {})}
        try:
            response = await http.request(method, url, headers=headers, **kwargs)
        except httpx.HTTPError as exc:
            raise ToolError("upstream_unavailable", "Spotify isn't answering right now.", safe_to_retry=True) from exc
        if response.status_code == 404:
            if "NO_ACTIVE_DEVICE" in _body(response):
                raise NoActiveDevice()
            # A fixed endpoint answering 404 is not the caller's mistake: the
            # arguments were already validated, so this is Spotify not serving
            # what its own API documents. `invalid_arguments` here told the user
            # to fix a request that was correct.
            raise ToolError(
                "upstream_unavailable",
                "Spotify answered 404 for that, so it is not serving that endpoint right now.",
                safe_to_retry=True,
            )
        if response.status_code == 403:
            body = _body(response)
            if "PREMIUM" in body.upper():
                raise ToolError(
                    "permission_denied",
                    "Spotify refused: Player command failed: Premium required. Playback control needs Premium.",
                )
            if "NO_ACTIVE_DEVICE" in body:
                raise NoActiveDevice()
            raise ToolError(
                "permission_denied",
                "Spotify refused that with a 403, so re-consent is needed: reconnect Spotify in the app.",
            )
        if response.status_code == 401:
            raise ToolError(
                "permission_denied", "Spotify rejected the access token, so reconnect Spotify in the app."
            )
        if response.status_code == 429:
            retry_after = _retry_after(response)
            raise ToolError(
                "upstream_rate_limited",
                f"Spotify is rate limiting right now, so I'll wait {retry_after} seconds.",
                retry_after_s=retry_after,
                safe_to_retry=True,
            )
        if response.status_code >= 400:
            raise ToolError(
                "upstream_unavailable",
                f"Spotify answered {response.status_code}.",
                safe_to_retry=response.status_code >= 500,
            )
        return response

    async def state(self) -> PlayerState:
        response = await self._request("GET", f"{self.API}/me/player")
        # Spotify answers 204 when no device is active: that is a state, not a track.
        if response.status_code == 204:
            raise NoActiveDevice()
        payload = response.json() if response.content else {}
        return _player_from_json(payload)

    async def devices(self) -> list[dict[str, Any]]:
        response = await self._request("GET", f"{self.API}/me/player/devices")
        payload = response.json() if response.content else {}
        return [_device_from_json(item) for item in (payload.get("devices") or [])[:MAX_DEVICES]]

    async def control(self, action: str, value: Optional[int]) -> PlayerState:
        params: dict[str, Any] = {}
        if action == "play":
            method, url = "PUT", f"{self.API}/me/player/play"
        elif action == "pause":
            method, url = "PUT", f"{self.API}/me/player/pause"
        elif action == "next":
            method, url = "POST", f"{self.API}/me/player/next"
        elif action == "previous":
            method, url = "POST", f"{self.API}/me/player/previous"
        elif action == "seek":
            method, url = "PUT", f"{self.API}/me/player/seek"
            params["position_ms"] = int(value or 0)
        elif action == "volume":
            method, url = "PUT", f"{self.API}/me/player/volume"
            params["volume_percent"] = int(value or 0)
        else:
            raise ToolError("invalid_arguments", f"I can't do {action} on Spotify.")
        await self._request(method, url, params=params or None)
        # The postcondition: what the player says now, not what we just asked for.
        return await self.state()

    async def search(self, query: str, limit: int) -> list[dict[str, Any]]:
        response = await self._request(
            "GET",
            f"{self.API}/search",
            params={"q": query, "type": "playlist", "limit": min(int(limit), MAX_PLAYLISTS)},
        )
        payload = response.json() if response.content else {}
        items = ((payload.get("playlists") or {}).get("items") or [])[:MAX_PLAYLISTS]
        return [_playlist_from_json(item) for item in items if item]

    async def search_items(self, query: str, kind: str, limit: int) -> list[dict[str, Any]]:
        kind = kind if kind in ("track", "artist", "playlist") else "track"
        response = await self._request(
            "GET",
            f"{self.API}/search",
            params={"q": query, "type": kind, "limit": min(int(limit), 20)},
        )
        payload = response.json() if response.content else {}
        bucket = payload.get(f"{kind}s") or {}
        items = (bucket.get("items") or [])[:20]
        found: list[dict[str, Any]] = []
        for item in items:
            if not item:
                continue
            entry: dict[str, Any] = {
                "name": item.get("name"),
                "uri": item.get("uri"),
                "kind": kind,
                "url": (item.get("external_urls") or {}).get("spotify"),
            }
            if kind == "track":
                entry["artists"] = [artist.get("name") for artist in item.get("artists") or []]
                entry["album"] = (item.get("album") or {}).get("name")
                entry["duration_ms"] = item.get("duration_ms")
            else:
                entry["owner"] = (item.get("owner") or {}).get("display_name")
            found.append(entry)
        return found

    async def play(self, target: dict[str, Any]) -> PlayerState:
        body: dict[str, Any] = {}
        if target.get("context_uri"):
            body["context_uri"] = target["context_uri"]
        elif target.get("uris"):
            body["uris"] = list(target["uris"])
        if target.get("device_id"):
            body["device_id"] = target["device_id"]
        if target.get("position_ms") is not None:
            body["position_ms"] = int(target["position_ms"])
        await self._request("PUT", f"{self.API}/me/player/play", json=body or None)
        return await self.state()

    async def queue(self, action: str, uri: Optional[str], limit: int = 10) -> dict[str, Any]:
        if action == "add":
            if not uri:
                raise ToolError("invalid_arguments", "Adding to the queue needs a track.")
            await self._request("POST", f"{self.API}/me/player/queue", params={"uri": uri})
        response = await self._request("GET", f"{self.API}/me/player/queue")
        payload = response.json() if response.content else {}
        current = payload.get("currently_playing") or {}
        upcoming = []
        for item in (payload.get("queue") or [])[: max(1, int(limit))]:
            if not item:
                continue
            upcoming.append(
                {
                    "name": item.get("name"),
                    "uri": item.get("uri"),
                    "artists": [artist.get("name") for artist in item.get("artists") or []],
                }
            )
        return {
            "currently_playing": {
                "name": current.get("name"),
                "uri": current.get("uri"),
                "artists": [artist.get("name") for artist in current.get("artists") or []],
            }
            if current
            else None,
            "queue": upcoming,
        }

    async def transfer(self, device_id: str, play: bool) -> PlayerState:
        await self._request(
            "PUT",
            f"{self.API}/me/player",
            json={"device_ids": [device_id], "play": bool(play)},
        )
        return await self.state()


def _body(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except Exception:  # noqa: BLE001 - non-JSON error bodies are normal here
        return response.text[:200]
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            parts = [str(error.get("message") or ""), str(error.get("reason") or "")]
            return " ".join(part for part in parts if part)[:200]
        if isinstance(error, str):
            return error[:200]
    return ""


def _retry_after(response: httpx.Response) -> int:
    raw = response.headers.get("Retry-After") or response.headers.get("retry-after") or ""
    try:
        return max(1, int(float(raw)))
    except (TypeError, ValueError):
        return DEFAULT_RETRY_AFTER


def _device_from_json(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(payload.get("id") or ""),
        "name": str(payload.get("name") or ""),
        "type": str(payload.get("type") or ""),
        "is_active": bool(payload.get("is_active")),
        "volume_percent": payload.get("volume_percent"),
    }


def _playlist_from_json(payload: dict[str, Any]) -> dict[str, Any]:
    owner = payload.get("owner") or {}
    tracks = payload.get("tracks") or {}
    external = payload.get("external_urls") or {}
    return {
        "name": str(payload.get("name") or ""),
        "owner": str(owner.get("display_name") or owner.get("id") or ""),
        "tracks": int(tracks.get("total") or 0),
        "uri": str(payload.get("uri") or ""),
        "url": str(external.get("spotify") or ""),
    }


def _player_from_json(payload: dict[str, Any]) -> PlayerState:
    item = payload.get("item") or {}
    artists = [str(artist.get("name") or "") for artist in item.get("artists") or []]
    playing = bool(payload.get("is_playing"))
    track = None
    if item:
        track = {
            "name": str(item.get("name") or ""),
            "artists": [name for name in artists if name],
            "album": str((item.get("album") or {}).get("name") or ""),
            "uri": str(item.get("uri") or ""),
            "progress_ms": payload.get("progress_ms"),
            "duration_ms": item.get("duration_ms"),
        }
    device = payload.get("device")
    return PlayerState(
        playing=playing,
        state="playing" if playing else ("paused" if track else "stopped"),
        track=track,
        device=_device_from_json(device) if device else None,
        shuffle=payload.get("shuffle_state"),
        repeat=payload.get("repeat_state"),
    )


# ------------------------------------------------------------------ selection
class DisconnectedSpotify(SpotifyClient):
    """No credentials: a sentence naming what is missing, and nothing else."""

    name = "disconnected"

    missing = "a Spotify client ID"

    def _refuse(self) -> ToolError:
        return ToolError(
            "not_configured",
            "Spotify isn't connected yet, Sir. What's missing is a Spotify client ID and one "
            "sign-in: the app's Settings has a Connect Spotify button that takes you through it, "
            "and then I can play, queue and skip music.",
        )

    async def state(self) -> PlayerState:
        raise self._refuse()

    async def devices(self) -> list[dict[str, Any]]:
        raise self._refuse()

    async def control(self, action: str, value: Optional[int]) -> PlayerState:
        raise self._refuse()

    async def search(self, query: str, limit: int) -> list[dict[str, Any]]:
        raise self._refuse()

    async def search_items(self, query: str, kind: str, limit: int) -> list[dict[str, Any]]:
        raise self._refuse()

    async def play(self, target: dict[str, Any]) -> PlayerState:
        raise self._refuse()

    async def queue(self, action: str, uri: Optional[str], limit: int = 10) -> dict[str, Any]:
        raise self._refuse()

    async def transfer(self, device_id: str, play: bool) -> PlayerState:
        raise self._refuse()


def _creds_path(settings: Settings):
    return getattr(settings, "spotify_creds_file", None) or DEFAULT_CREDS


def client_for(settings: Settings, db: Optional[Database] = None) -> SpotifyClient:
    global CLIENT
    if CLIENT is not None:
        return CLIENT
    path = _creds_path(settings)
    creds: dict[str, str] = {}
    try:
        from pathlib import Path

        creds = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        creds = {}
    if creds.get("refresh_token") and creds.get("client_id"):
        CLIENT = Spotify(creds)
        logger.info("spotify: using the real client")
    elif getattr(settings, "spotify_allow_mock", False):
        CLIENT = MockSpotify(db)
        logger.warning("spotify: JARVIS_SPOTIFY_MOCK is on, playback is not real")
    else:
        CLIENT = DisconnectedSpotify()
        logger.info("spotify: no credentials at %s, tool is disconnected", path)
    return CLIENT


def set_client(client: SpotifyClient) -> None:
    global CLIENT
    CLIENT = client


def reset_client() -> None:
    global CLIENT
    CLIENT = None


def _ctx_client(ctx: ToolContext) -> SpotifyClient:
    return client_for(ctx.upstream.settings, ctx.db)


def _unavailable(spot: dict[str, Any], action: str = "") -> ToolResult:
    """An honest "not now" with the reason Spotify gave, never a fake success."""
    data: dict[str, Any] = {
        "applied": False,
        "availability": dict(spot),
        "observed_at": int(time.time()),
    }
    if action:
        data["action"] = action
    return ToolResult(ok=True, data=data)


# ----------------------------------------------------------------------- tools
async def spotify_state(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    client = _ctx_client(ctx)
    try:
        player = await client.state()
    except NoActiveDevice:
        return _unavailable(NO_DEVICE)
    return ToolResult(ok=True, data={**player.as_dict(), "backend": client.name})


async def spotify_devices(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    client = _ctx_client(ctx)
    devices = await client.devices()
    return ToolResult(
        ok=True,
        data={
            "devices": devices,
            "count": len(devices),
            "availability": availability("ready", "DEVICES_LISTED", "This is what Spotify reported.")
            if devices else dict(NO_DEVICE),
            "observed_at": int(time.time()),
            "backend": client.name,
        },
    )


async def spotify_control(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    client = _ctx_client(ctx)
    action = str(args.get("action") or "")
    if action not in ACTIONS:
        raise ToolError(
            "invalid_arguments",
            f"I can only play, pause, skip, seek, queue or change the volume, not {action}.",
        )
    value: Optional[int] = None
    if action in ("volume_up", "volume_down"):
        # A relative volume has to be read before it can be written: Spotify has
        # no "louder" call, only volume_percent.
        try:
            observed = (await client.state()).device or {}
        except NoActiveDevice:
            return _unavailable(NO_DEVICE, action)
        current = observed.get("volume_percent")
        if current is None:
            return _unavailable(NO_DEVICE, action)
        step = VOLUME_STEP if action == "volume_up" else -VOLUME_STEP
        value = max(0, min(100, int(current) + step))
        action = "volume"
    if action in ("seek", "volume") and value is None:
        raw = args.get("value")
        if raw is None:
            raise ToolError("invalid_arguments", f"Changing {action} needs a value.")
        value = int(raw)
        if action == "volume" and not 0 <= value <= 100:
            raise ToolError("invalid_arguments", "The volume must be between 0 and 100.")
        if action == "seek" and value < 0:
            raise ToolError("invalid_arguments", "The position can't be negative.")
    before: Optional[PlayerState] = None
    try:
        before = await client.state()
    except NoActiveDevice:
        # A command may still start playback on the last device, so the command is
        # attempted; the state after it is what decides `applied`.
        before = None
    try:
        player = await client.control(action, value)
    except NoActiveDevice:
        return _unavailable(NO_DEVICE, action)
    applied = _observed_applied(action, value, before, player)
    data: dict[str, Any] = {
        "action": action,
        "accepted": True,
        "applied": applied,
        **player.as_dict(),
        "backend": client.name,
    }
    if applied is not True:
        data["applied_reason"] = APPLIED_REASON.get(action, "the player did not confirm the change")
    return ToolResult(ok=True, data=data)


async def spotify_search(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    client = _ctx_client(ctx)
    query = str(args.get("query") or "").strip()
    if not query:
        raise ToolError("invalid_arguments", "I need something to search for.")
    limit = max(1, min(int(args.get("limit") or 5), MAX_PLAYLISTS))
    kind = str(args.get("kind") or "playlist")
    if kind not in ("playlist", "track", "artist"):
        kind = "playlist"
    if kind == "playlist":
        items = await client.search(query, limit)
        key = "playlists"
    else:
        items = await client.search_items(query, kind, limit)
        key = f"{kind}s"
    return ToolResult(
        ok=True,
        data={
            "query": query,
            "kind": kind,
            key: items,
            "count": len(items),
            "observed_at": int(time.time()),
            "backend": client.name,
        },
    )


# ------------------------------------------------------- play / queue / devices
async def spotify_play(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """Search and play: a track, an artist, a playlist or an album by name.

    Search-then-play in one tool, because "play some Daft Punk" is one wish and
    two model rounds would only make it slower and less certain. The postcondition
    is the same as every other transport action: what the player reports after.
    """
    client = _ctx_client(ctx)
    query = str(args.get("query") or "").strip()
    kind = str(args.get("kind") or "track")
    if kind not in KINDS:
        kind = "track"
    target: dict[str, Any] = {}
    picked: Optional[dict[str, Any]] = None
    if query:
        matches = await client.search_items(query, kind, 5)
        if not matches:
            return ToolResult(
                ok=True,
                data={
                    "action": "play",
                    "applied": False,
                    "warning": {"code": "not_found", "message": f"I found no {kind} called {query} on Spotify."},
                    "observed_at": int(time.time()),
                    "backend": client.name,
                },
            )
        picked = matches[0]
        uri = str(picked.get("uri") or "")
        if kind == "track":
            target["uris"] = [uri]
        else:
            target["context_uri"] = uri
    elif args.get("uri"):
        uri = str(args["uri"])
        target["uris" if ":track:" in uri else "context_uri"] = [uri] if ":track:" in uri else uri
    else:
        raise ToolError("invalid_arguments", "Tell me what to play: a track, an artist or a playlist.")
    try:
        player = await client.play(target)
    except NoActiveDevice:
        return _unavailable(NO_DEVICE, "play")
    applied = _observed_applied("play", None, None, player)
    data: dict[str, Any] = {
        "action": "play",
        "accepted": True,
        "applied": applied,
        **player.as_dict(),
        "backend": client.name,
    }
    if picked is not None:
        data["picked"] = picked
        data["query"] = query
        data["kind"] = kind
    if applied is not True:
        data["applied_reason"] = APPLIED_REASON["play"]
    return ToolResult(ok=True, data=data)


async def spotify_queue(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """Add to the queue (searching by name if needed) or read what is coming."""
    client = _ctx_client(ctx)
    action = str(args.get("action") or "list")
    if action not in ("add", "list"):
        raise ToolError("invalid_arguments", "The queue can be added to or read, not " + action + ".")
    uri = str(args.get("uri") or "").strip() or None
    query = str(args.get("query") or "").strip()
    if action == "add" and not uri:
        if not query:
            raise ToolError("invalid_arguments", "Which track should I queue?")
        matches = await client.search_items(query, "track", 5)
        if not matches:
            return ToolResult(
                ok=True,
                data={
                    "action": "queue",
                    "applied": False,
                    "warning": {"code": "not_found", "message": f"I found no track called {query}."},
                    "backend": client.name,
                },
            )
        uri = str(matches[0].get("uri") or "")
        query = str(matches[0].get("name") or query)
    try:
        result = await client.queue(action, uri)
    except NoActiveDevice:
        return _unavailable(NO_DEVICE, "queue")
    return ToolResult(
        ok=True,
        data={
            "action": action,
            "applied": True if action == "add" else None,
            "uri": uri,
            "query": query or None,
            **result,
            "observed_at": int(time.time()),
            "backend": client.name,
        },
    )


async def spotify_transfer(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """Move playback to another device, by name or id."""
    client = _ctx_client(ctx)
    wanted = str(args.get("device") or "").strip().lower()
    device_id = str(args.get("device_id") or "").strip()
    devices = await client.devices()
    if not device_id:
        if not wanted:
            return ToolResult(
                ok=True,
                data={
                    "action": "transfer",
                    "applied": False,
                    "devices": devices,
                    "warning": {"code": "invalid_arguments", "message": "Which device should I move Spotify to?"},
                    "backend": client.name,
                },
            )
        for device in devices:
            if wanted in str(device.get("name") or "").lower():
                device_id = str(device.get("id") or "")
                break
        if not device_id:
            return ToolResult(
                ok=True,
                data={
                    "action": "transfer",
                    "applied": False,
                    "devices": devices,
                    "warning": {
                        "code": "not_found",
                        "message": f"Spotify has no device called {wanted}. Open Spotify there first.",
                    },
                    "backend": client.name,
                },
            )
    try:
        player = await client.transfer(device_id, bool(args.get("play", True)))
    except NoActiveDevice:
        return _unavailable(NO_DEVICE, "transfer")
    return ToolResult(
        ok=True,
        data={
            "action": "transfer",
            "applied": True,
            "device_id": device_id,
            **player.as_dict(),
            "backend": client.name,
        },
    )
