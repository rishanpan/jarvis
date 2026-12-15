"""Spotify Authorization Code + PKCE: the one-time connect (owner priority 21:20).

The app's Settings has a "Connect Spotify" button. It asks this module for a URL,
the user consents in their own browser, Spotify redirects back to our callback,
and the refresh token is written to the credential slot. After that the tools use
the ordinary refresh flow and nothing here runs again.

Why PKCE and not just a client secret: Rishan's app is a desktop install, not a
web server, and a secret shipped inside it is not a secret. PKCE needs only the
Client ID, and Spotify still accepts a secret when one is configured.

Rules this file keeps:

* the verifier and the CSRF `state` are held server-side (SQLite meta) with a
  short expiry, never in the URL fragment the user could replay;
* neither the client secret, the verifier nor the refresh token is ever logged;
* a missing Client ID is a sentence naming exactly what is missing, not a crash;
* the callback is unauthenticated by necessity, so the `state` is the only thing
  that authorises a token write, and it is single-use.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import secrets
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlencode

import httpx

from .config import Settings
from .errors import ToolError

logger = logging.getLogger("jarvis.spotify_oauth")

AUTHORIZE_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
DEFAULT_REDIRECT = "http://127.0.0.1:8760/v1/spotify/callback"
STATE_TTL_S = 600

# One consent covers playback, the player state and the user's own playlists.
SCOPES = (
    "user-read-playback-state",
    "user-modify-playback-state",
    "user-read-currently-playing",
    "playlist-read-private",
    "playlist-read-collaborative",
    "user-read-private",
)


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def pkce_pair() -> tuple[str, str]:
    """The verifier and its S256 challenge: RFC 7636, the only method Spotify accepts."""
    verifier = _b64url(secrets.token_bytes(48))
    challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


def creds_path(settings: Settings) -> Path:
    return Path(getattr(settings, "spotify_creds_file", "") or "/opt/jarvis/secrets/spotify.json")


def read_creds(settings: Settings) -> dict[str, Any]:
    try:
        loaded = json.loads(creds_path(settings).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def missing(settings: Settings) -> list[str]:
    """What the user still has to supply, in plain words."""
    creds = read_creds(settings)
    gaps: list[str] = []
    if not str(creds.get("client_id") or "").strip():
        gaps.append("a Spotify client ID")
    if not str(creds.get("refresh_token") or "").strip():
        gaps.append("one Spotify sign-in (the Connect button)")
    return gaps


def redirect_uri(settings: Settings) -> str:
    creds = read_creds(settings)
    return str(creds.get("redirect_uri") or DEFAULT_REDIRECT)


def _state_key(device_id: str) -> str:
    return f"spotify_oauth:{device_id}"


def begin(settings: Settings, db: Any, device_id: str) -> dict[str, Any]:
    """Build the consent URL and remember its verifier server-side.

    Returns the URL, or `configured: False` with the missing pieces, so the
    Settings panel can show instructions instead of a dead button.
    """
    gaps = missing(settings)
    if "a Spotify client ID" in gaps:
        return {
            "configured": False,
            "missing": gaps,
            "url": None,
            "redirect_uri": redirect_uri(settings),
            "instructions": (
                "Create a Spotify app at developer.spotify.com, put its Client ID in "
                f"{creds_path(settings)} as client_id, then press Connect again."
            ),
        }
    creds = read_creds(settings)
    verifier, challenge = pkce_pair()
    state = _b64url(secrets.token_bytes(24))
    uri = redirect_uri(settings)
    record = {"state": state, "verifier": verifier, "redirect_uri": uri, "at": int(time.time())}
    try:
        db.set_meta(_state_key(device_id), json.dumps(record))
    except Exception:  # noqa: BLE001 - the panel can still show the URL
        logger.warning("spotify oauth: could not store the verifier; the callback will refuse")
    query = urlencode(
        {
            "response_type": "code",
            "client_id": creds.get("client_id"),
            "redirect_uri": uri,
            "scope": " ".join(SCOPES),
            "state": state,
            "code_challenge_method": "S256",
            "code_challenge": challenge,
            "show_dialog": "false",
        }
    )
    return {
        "configured": True,
        "missing": [],
        "url": f"{AUTHORIZE_URL}?{query}",
        "redirect_uri": uri,
        "scopes": list(SCOPES),
    }


def _take_state(db: Any, device_id: str) -> Optional[dict[str, Any]]:
    key = _state_key(device_id)
    try:
        raw = db.get_meta(key) or ""
    except Exception:  # noqa: BLE001
        return None
    try:
        record = json.loads(raw)
    except (TypeError, ValueError):
        return None
    try:
        db.set_meta(key, "")
    except Exception:  # noqa: BLE001
        pass
    if not isinstance(record, dict) or not record.get("state"):
        return None
    if int(time.time()) - int(record.get("at") or 0) > STATE_TTL_S:
        return None
    return record


def save_tokens(settings: Settings, tokens: dict[str, Any], client_id: str, uri: str) -> None:
    """Write the refresh token into the credential slot, 0600, merging what is there.

    The file is the contract with everyone else: client_id, optional
    client_secret, refresh_token, redirect_uri. Nothing else is invented, and a
    failure to write is a `not_configured` error rather than a silent no-op.
    """
    path = creds_path(settings)
    existing = read_creds(settings)
    merged = {
        "client_id": client_id or existing.get("client_id", ""),
        "refresh_token": tokens.get("refresh_token") or existing.get("refresh_token", ""),
        "redirect_uri": uri,
    }
    secret = str(existing.get("client_secret") or "").strip()
    if secret:
        merged["client_secret"] = secret
    if tokens.get("scope"):
        merged["scope"] = tokens["scope"]
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
        os.chmod(path, 0o600)
    except OSError as exc:
        raise ToolError(
            "not_configured",
            f"Spotify signed in, but I couldn't write {path}: {exc.strerror or exc}.",
        ) from exc
    logger.info("spotify oauth: refresh token saved to %s", path)


async def exchange(
    settings: Settings, code: str, verifier: str, uri: str, client: Optional[httpx.AsyncClient] = None
) -> dict[str, Any]:
    """Trade the authorization code for tokens. Never logs the code or the tokens."""
    creds = read_creds(settings)
    client_id = str(creds.get("client_id") or "")
    secret = str(creds.get("client_secret") or "")
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": uri,
        "client_id": client_id,
        "code_verifier": verifier,
    }
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    if secret:
        basic = base64.b64encode(f"{client_id}:{secret}".encode("utf-8")).decode("ascii")
        headers["Authorization"] = f"Basic {basic}"
        data.pop("client_id", None)
    http = client or httpx.AsyncClient(timeout=15.0)
    try:
        response = await http.post(TOKEN_URL, data=data, headers=headers)
    except httpx.HTTPError as exc:
        raise ToolError(
            "upstream_unavailable", "Spotify's sign-in server isn't answering right now.", safe_to_retry=True
        ) from exc
    finally:
        if client is None:
            await http.aclose()
    if response.status_code >= 400:
        body = ""
        try:
            body = str((response.json() or {}).get("error_description") or "")
        except Exception:  # noqa: BLE001
            body = ""
        raise ToolError(
            "permission_denied",
            "Spotify refused that sign-in"
            + (f": {body}" if body else " (the code may have expired; press Connect again)."),
        )
    payload = response.json()
    if not payload.get("refresh_token"):
        raise ToolError(
            "permission_denied",
            "Spotify signed in but returned no refresh token, so I can't stay signed in.",
        )
    return payload


async def complete(
    settings: Settings,
    db: Any,
    device_id: str,
    code: str,
    state: str,
    client: Optional[httpx.AsyncClient] = None,
) -> dict[str, Any]:
    """The callback: validate the state, exchange the code, store the token."""
    record = _take_state(db, device_id)
    if not record or not secrets.compare_digest(str(record.get("state")), state or ""):
        raise ToolError(
            "permission_denied",
            "That Spotify callback didn't match a connect I started, so I ignored it. Press Connect again.",
        )
    tokens = await exchange(settings, code, str(record.get("verifier")), str(record.get("redirect_uri")), client)
    save_tokens(settings, tokens, str(read_creds(settings).get("client_id") or ""), str(record.get("redirect_uri")))
    try:
        from .tools import spotify as spotify_tools

        spotify_tools.reset_client()
    except Exception:  # noqa: BLE001 - a fresh client is a convenience, not a requirement
        logger.debug("spotify oauth: could not reset the cached client")
    return {"connected": True, "scopes": tokens.get("scope", ""), "redirect_uri": record.get("redirect_uri")}