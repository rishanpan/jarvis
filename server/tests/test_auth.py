"""Three-token auth, rotation, reuse detection and single-use tickets."""

from __future__ import annotations

import time

from jarvis_v6.auth import (
    AccessTokenError,
    AuthService,
    hash_token,
    mint_access_token,
    verify_access_token,
)


def make_auth(db, settings) -> AuthService:
    return AuthService(db, settings)


def pair(auth, name="test device"):
    code, _ = auth.start_pairing()
    result = auth.complete_pairing(code, name, "desktop")
    assert result is not None
    return result


def test_pairing_code_is_single_use(db, settings) -> None:
    auth = make_auth(db, settings)
    code, _ = auth.start_pairing()
    assert auth.complete_pairing(code, "laptop", "desktop") is not None
    assert auth.complete_pairing(code, "again", "desktop") is None


def test_pairing_code_expires(db, settings) -> None:
    auth = make_auth(db, settings)
    code = "ABCD2345"
    db.add_pairing(code, time.time() - 1)
    assert auth.complete_pairing(code, "late", "desktop") is None


def test_device_token_mints_a_short_access_token(db, settings) -> None:
    auth = make_auth(db, settings)
    pairing = pair(auth)
    issued = auth.issue_access(pairing["device_token"])
    assert issued is not None
    assert issued["expires_in"] == settings.access_ttl_s
    principal = auth.check_access(issued["access_token"])
    assert principal is not None and principal.device_id == pairing["device_id"]


def test_refresh_rotates_tokens(db, settings) -> None:
    auth = make_auth(db, settings)
    pairing = pair(auth)
    first = auth.refresh(pairing["refresh_token"])
    assert first is not None and first["refresh_token"] != pairing["refresh_token"]
    assert auth.check_access(first["access_token"]) is not None


def test_refresh_rotates_and_reuse_kills_the_family(db, settings) -> None:
    auth = make_auth(db, settings)
    pairing = pair(auth)
    first = auth.refresh(pairing["refresh_token"])
    assert first is not None and first["refresh_token"] != pairing["refresh_token"]

    # Reusing the old refresh token is the classic theft signal.
    assert auth.refresh(pairing["refresh_token"]) is None
    # ... and it takes the whole family with it, device token included: the
    # contract is "re-pair", not "carry on with the sibling".
    assert auth.refresh(first["refresh_token"]) is None
    assert auth.issue_access(pairing["device_token"]) is None


def test_revoked_device_is_locked_out(db, settings) -> None:
    auth = make_auth(db, settings)
    pairing = pair(auth)
    issued = auth.issue_access(pairing["device_token"])
    db.revoke_device(pairing["device_id"])
    assert auth.check_access(issued["access_token"]) is None
    assert auth.issue_access(pairing["device_token"]) is None


def test_ws_ticket_is_single_use(db, settings) -> None:
    auth = make_auth(db, settings)
    pairing = pair(auth)
    ticket = auth.issue_ws_ticket(pairing["device_id"])
    first = auth.redeem_ws_ticket(ticket)
    assert first is not None and first.device_id == pairing["device_id"]
    assert auth.redeem_ws_ticket(ticket) is None


def test_ws_ticket_expires(db, settings) -> None:
    auth = make_auth(db, settings)
    pairing = pair(auth)
    ticket = "expired-ticket"
    db.add_ws_ticket("t1", pairing["device_id"], hash_token(ticket), time.time() - 1)
    assert auth.redeem_ws_ticket(ticket) is None


def test_access_token_rejects_tampering_and_expiry(db, settings) -> None:
    auth = make_auth(db, settings)
    pairing = pair(auth)
    token = auth.issue_access(pairing["device_token"])["access_token"]
    head, payload, signature = token.split(".")
    assert auth.check_access(f"{head}.{payload}.{signature[:-2]}xy") is None
    assert auth.check_access(f"{head}.{payload}") is None

    secret = auth._secret
    expired, _ = mint_access_token(secret, pairing["device_id"], "read", ttl_s=-5)
    try:
        verify_access_token(secret, expired)
        raise AssertionError("an expired token must not verify")
    except AccessTokenError:
        pass


def test_tokens_are_stored_hashed(db, settings) -> None:
    auth = make_auth(db, settings)
    pairing = pair(auth)
    rows = db.query("SELECT hash FROM tokens")
    stored = {row["hash"] for row in rows}
    assert pairing["device_token"] not in stored
    assert hash_token(pairing["device_token"]) in stored
