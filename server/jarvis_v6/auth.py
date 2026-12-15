"""Three-token auth: pairing code -> device token -> 15-minute access token.

No third-party JWT library: a compact HS256 token is forty lines and one fewer
dependency to audit. Every stored token is a SHA-256 digest, so a copy of the
database is not a copy of the keys.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
import uuid
from dataclasses import dataclass
from typing import Optional

from .config import ADMIN_SCOPE, Settings
from .db import Database

logger = logging.getLogger("jarvis.auth")

PAIRING_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no I/O/0/1: read aloud without error
DEFAULT_SCOPES = "voice read control"


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_token() -> str:
    return secrets.token_urlsafe(32)


def new_pairing_code(length: int = 8) -> str:
    return "".join(secrets.choice(PAIRING_ALPHABET) for _ in range(length))


def new_id() -> str:
    return uuid.uuid4().hex


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64d(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


class AccessTokenError(Exception):
    pass


def mint_access_token(secret: bytes, device_id: str, scopes: str, ttl_s: int) -> tuple[str, int]:
    now = int(time.time())
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "sub": device_id,
        "scope": scopes,
        "iat": now,
        "exp": now + ttl_s,
        "jti": new_id(),
    }
    signing_input = (
        _b64e(json.dumps(header, separators=(",", ":")).encode())
        + "."
        + _b64e(json.dumps(payload, separators=(",", ":")).encode())
    )
    signature = hmac.new(secret, signing_input.encode("ascii"), hashlib.sha256).digest()
    return f"{signing_input}.{_b64e(signature)}", ttl_s


def verify_access_token(secret: bytes, token: str) -> dict:
    parts = token.split(".")
    if len(parts) != 3:
        raise AccessTokenError("malformed")
    signing_input = f"{parts[0]}.{parts[1]}"
    expected = hmac.new(secret, signing_input.encode("ascii"), hashlib.sha256).digest()
    try:
        given = _b64d(parts[2])
    except Exception as exc:  # noqa: BLE001 - any decode failure is a bad token
        raise AccessTokenError("bad signature encoding") from exc
    if not hmac.compare_digest(expected, given):
        raise AccessTokenError("bad signature")
    try:
        payload = json.loads(_b64d(parts[1]))
    except Exception as exc:  # noqa: BLE001
        raise AccessTokenError("bad payload") from exc
    if int(payload.get("exp", 0)) < int(time.time()):
        raise AccessTokenError("expired")
    if not payload.get("sub"):
        raise AccessTokenError("no subject")
    return payload


@dataclass(frozen=True)
class Principal:
    device_id: str
    scopes: str
    kind: str  # "access" | "device" | "dummy"

    def has(self, scope: str) -> bool:
        granted = set(self.scopes.split())
        return scope in granted or "admin" in granted


class AuthService:
    """Issuing and checking, against the SQLite store."""

    def __init__(self, db: Database, settings: Settings) -> None:
        self.db = db
        self.settings = settings
        secret = db.get_meta("signing_key")
        if not secret:
            secret = secrets.token_hex(32)
            db.set_meta("signing_key", secret)
        self._secret = secret.encode("ascii")

    # ---------- pairing ----------
    def start_pairing(self) -> tuple[str, float]:
        code = new_pairing_code()
        expires = time.time() + self.settings.pairing_ttl_s
        self.db.add_pairing(code, expires)
        return code, expires

    def complete_pairing(
        self, code: str, device_name: str, platform: str = "unknown"
    ) -> Optional[dict]:
        if not self.db.consume_pairing(code.strip().upper()):
            return None
        device_id = f"dev_{new_id()[:16]}"
        self.db.add_device(device_id, device_name or "unnamed device", platform)
        device_token = new_token()
        family = new_id()
        refresh = new_token()
        expires = time.time() + self.settings.token_ttl_days * 86400
        self.db.add_token(
            new_id(), device_id, "device", hash_token(device_token), DEFAULT_SCOPES, expires, family
        )
        self.db.add_token(
            new_id(), device_id, "refresh", hash_token(refresh), DEFAULT_SCOPES, expires, family
        )
        return {
            "device_id": device_id,
            "device_token": device_token,
            "refresh_token": refresh,
            "scopes": DEFAULT_SCOPES,
            "expires_in": int(expires - time.time()),
        }

    # ---------- access tokens ----------
    def scopes_for(self, device_id: str, base: str) -> str:
        """The admin scope is granted by device id, at mint time.

        It lives in settings rather than in the tokens table so revoking it is a
        config change and a restart, not a database edit on a live box, and so a
        token minted before the grant cannot carry it.
        """
        granted = set((base or "").split())
        if device_id in self.settings.admin_devices:
            granted.add(ADMIN_SCOPE)
        return " ".join(sorted(granted))

    def issue_access(self, device_token: str) -> Optional[dict]:
        row = self.db.find_token(hash_token(device_token))
        if not row or row["kind"] != "device" or row["revoked"] or row["device_revoked"]:
            return None
        if row["expires"] and row["expires"] < time.time():
            return None
        self.db.touch_device(row["device_id"])
        scopes = self.scopes_for(row["device_id"], row["scopes"])
        access, ttl = mint_access_token(
            self._secret, row["device_id"], scopes, self.settings.access_ttl_s
        )
        return {
            "access_token": access,
            "token_type": "Bearer",
            "expires_in": ttl,
            "scopes": scopes,
            "ws_url": "/v1/ws",
        }

    def refresh(self, refresh_token: str) -> Optional[dict]:
        """Rotating, single-use. A reused token revokes the whole family."""
        row = self.db.find_token(hash_token(refresh_token))
        if not row or row["kind"] != "refresh":
            return None
        if row["revoked"] or row["device_revoked"]:
            # Reuse of a rotated token: kill the family, force re-pairing.
            # Log the device, never the token: this is the one 401 that looks
            # like "the redeploy broke auth" when it is really a client bug.
            logger.warning(
                "refresh token reuse for device %s; token family revoked, re-pair needed",
                row["device_id"],
            )
            if row["family"]:
                self.db.revoke_family(row["family"])
            return None
        if row["expires"] and row["expires"] < time.time():
            return None
        self.db.revoke_token(row["id"])
        new_refresh = new_token()
        expires = time.time() + self.settings.token_ttl_days * 86400
        self.db.add_token(
            new_id(), row["device_id"], "refresh", hash_token(new_refresh),
            row["scopes"], expires, row["family"],
        )
        scopes = self.scopes_for(row["device_id"], row["scopes"])
        access, ttl = mint_access_token(
            self._secret, row["device_id"], scopes, self.settings.access_ttl_s
        )
        self.db.touch_device(row["device_id"])
        return {
            "access_token": access,
            "refresh_token": new_refresh,
            "token_type": "Bearer",
            "expires_in": ttl,
            "scopes": scopes,
            "ws_url": "/v1/ws",
        }

    def check_access(self, token: str) -> Optional[Principal]:
        try:
            payload = verify_access_token(self._secret, token)
        except AccessTokenError:
            return None
        device = self.db.get_device(payload["sub"])
        if not device or device["revoked"]:
            return None
        return Principal(device_id=payload["sub"], scopes=payload.get("scope", ""), kind="access")

    # ---------- websocket tickets ----------
    def issue_ws_ticket(self, device_id: str) -> str:
        ticket = new_token()
        expires = time.time() + self.settings.ws_ticket_ttl_s
        self.db.add_ws_ticket(new_id(), device_id, hash_token(ticket), expires)
        return ticket

    def redeem_ws_ticket(self, ticket: str) -> Optional[Principal]:
        device_id = self.db.consume_ws_ticket(hash_token(ticket))
        if not device_id:
            return None
        device = self.db.get_device(device_id)
        if not device or device["revoked"]:
            return None
        return Principal(device_id=device_id, scopes=DEFAULT_SCOPES, kind="access")
