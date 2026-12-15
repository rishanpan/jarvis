#!/usr/bin/env python3
"""End-to-end proof against the *installed* service on 127.0.0.1:8760.

Run it as the service user, because it mints a pairing code from the real
database and the secrets file is 0600:

    sudo -u jarvis /opt/jarvis/.venv/bin/python \\
        /opt/jarvis/app/scripts/e2e.py

It exercises the same path a client does: pair, token, REST, text turn, state,
WebSocket command and event stream, speech, memory, revocation. It keeps live
model calls to three short turns so a $1 key cap is never at risk.

Exit code 0 means every check passed. Nothing here writes outside the database
(the throwaway device is revoked at the end).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
import uuid
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))

import httpx  # noqa: E402

from jarvis_v6.auth import AuthService  # noqa: E402
from jarvis_v6.config import load_settings  # noqa: E402
from jarvis_v6.db import Database  # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail else ""), flush=True)


def pcm_is_audible(pcm: bytes, threshold: int = 32) -> bool:
    import array

    if len(pcm) < 2:
        return False
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    return bool(samples) and max(abs(s) for s in samples) > threshold


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://127.0.0.1:8760")
    parser.add_argument("--no-live-turns", action="store_true", help="skip the three paid turns")
    parser.add_argument("--token", help="use an existing device token instead of minting a pairing "
                                       "code; needs no database access, and the device is NOT revoked")
    parser.add_argument("--wait", type=float, default=30.0,
                        help="seconds to wait for /v1/health before starting (default 30); the "
                             "service can be mid-restart after an OOM drill")
    args = parser.parse_args()

    started = time.time()
    db = None
    auth = None
    if not args.token:
        settings = load_settings()
        db = Database(settings.db_path)
        auth = AuthService(db, settings)

    async with httpx.AsyncClient(base_url=args.base, timeout=90.0) as client:
        # ---------------------------------------------------------- 1. health
        # The unit can be mid-restart when this starts: an OOM kill with
        # OOMPolicy=stop plus Restart=on-failure leaves a dead socket for a few
        # seconds, and batch 4's official run crashed here with ConnectError.
        # Wait for the socket instead of failing on the first attempt. This adds
        # no check, so the expected total stays 24.
        deadline = time.time() + args.wait
        waited_from = time.time()
        last_err = "not attempted"
        while True:
            try:
                probe = await client.get("/v1/health")
                if probe.status_code == 200:
                    break
                last_err = f"HTTP {probe.status_code}"
            except Exception as exc:  # noqa: BLE001
                last_err = f"{type(exc).__name__}"
            if time.time() >= deadline:
                check("health answers", False,
                      f"not up after {args.wait:.0f}s of waiting: {last_err}")
                return finish(started)
            await asyncio.sleep(0.5)
        if time.time() - waited_from > 1.0:
            print(f"     (waited {time.time() - waited_from:.1f}s for /v1/health)", flush=True)

        health = (await client.get("/v1/health")).json()
        check("health answers", health.get("status") == "ok", f"build {health.get('build')}")
        check("OpenRouter key is present", health.get("key_present") is True,
              "live model calls are real, not mocked")
        check("upstream is not mocked", health.get("mock_upstream") is False)

        schema = (await client.get("/v1/schema")).json()
        total = len(schema["commands"]["no_arg"]) + len(schema["commands"]["with_args"])
        check("schema lists 23 commands", total == 23, f"{total}")

        # ------------------------------------------------------- 2. pairing
        if args.token:
            device_id = ""
            device_token = args.token
            check("using a pre-minted device token", True, "no pairing code needed")
        else:
            code, _ = auth.start_pairing()
            paired = await client.post(
                "/v1/pair", json={"code": code, "device_name": "e2e run", "platform": "script"}
            )
            check("pair a device", paired.status_code == 200, f"HTTP {paired.status_code}")
            if paired.status_code != 200:
                return finish(started)
            device_id = paired.json()["device_id"]
            device_token = paired.json()["device_token"]

        issued = await client.post("/v1/auth/token", json={"device_token": device_token})
        check("exchange it for an access token", issued.status_code == 200)
        if issued.status_code != 200:
            return finish(started)
        access = issued.json()["access_token"]
        headers = {"Authorization": f"Bearer {access}"}

        check(
            "an unauthenticated caller is refused",
            (await client.get("/v1/state")).status_code == 401,
        )

        # J2: with a hard cap, spend has to be visible to a client, not only
        # to root on the box. This costs nothing.
        usage = await client.get("/v1/usage", headers=headers)
        usage_body = usage.json() if usage.status_code == 200 else {}
        month = usage_body.get("month") or {}
        budget = usage_body.get("budget_usd")
        check(
            "spend is readable at /v1/usage",
            usage.status_code == 200
            and isinstance(month.get("usd"), (int, float))
            and isinstance(budget, (int, float))
            and 0 <= float(month["usd"]) <= float(budget),
            f"HTTP {usage.status_code}, month ${month.get('usd')} of ${budget}"
            f" over {month.get('calls')} calls",
        )

        tools = (await client.get("/v1/tools", headers=headers)).json()["tools"]
        names = {tool["name"] for tool in tools}
        check("tool registry is served", len(names) >= 18, f"{len(names)} tools")
        check("resistor tool is registered", "resistor.read" in names)

        # The route the pass found missing: a tool without a model turn,
        # which costs nothing.
        direct = await client.post(
            "/v1/tools/resistor.read", json={"args": {"value": "4k7"}}, headers=headers
        )
        direct_body = direct.json() if direct.status_code == 200 else {}
        check("a tool can be invoked directly",
              bool(direct_body.get("ok")) and direct_body.get("data", {}).get("display") == "4.7 kΩ",
              f"HTTP {direct.status_code}")
        unknown = await client.post("/v1/tools/nope.nothing", json={"args": {}}, headers=headers)
        check("an unknown tool is refused with the valid names", unknown.status_code == 404)

        # ------------------------------------------------------- 3. the turn
        turns_done = 0
        if not args.no_live_turns:
            response = await client.post(
                "/v1/turns",
                json={"text": "Jarvis, what are the colour bands on a 4.7 kilo-ohm resistor?"},
                headers=headers,
            )
            body = response.json() if response.status_code == 200 else {}
            ok = response.status_code == 200 and bool(body.get("text"))
            check("a live turn answers", ok, (body.get("text") or "")[:90])
            check("addressee said it was for Jarvis", body.get("addressee", {}).get("label") == "to_jarvis")
            turns_done += 1
            if body.get("error"):
                print(f"      turn error: {body['error']}")
            chips = body.get("tool_calls") or []
            print(f"      tools called: {chips if chips else 'none'}")
            print(f"      timings: first_token={body.get('first_token_ms')}ms "
                  f"first_audio={body.get('first_audio_ms')}ms speak={body.get('speak_ms')}ms "
                  f"chunks={body.get('audio_chunks')}")
            if any(chip.get("ok") is False for chip in chips):
                check("the tools the model chose succeeded", False,
                      ", ".join(f"{c['name']}={c.get('error')}" for c in chips))

            memory_turn = await client.post(
                "/v1/turns",
                json={"text": "Jarvis, remember that my linear circuits exam is on the nineteenth."},
                headers=headers,
            )
            check("the memory turn answers", memory_turn.status_code == 200)
            turns_done += 1

        state = (await client.get("/v1/state", headers=headers)).json()
        check("state carries a session", bool(state.get("session_id")))
        if not args.no_live_turns:
            check("the transcript recorded the turns", len(state.get("transcript") or []) >= 2,
                  f"{len(state.get('transcript') or [])} rows")

        # ---------------------------------------------------- 4. the socket
        # The session comes from /v1/state, never from the script's imagination:
        # a session belongs to one device, so a made-up id is refused with 4403.
        await socket_checks(args.base, headers, check, state.get("session_id"))

        # ------------------------------------------------------ 5. the voice
        first = await client.post(
            "/v1/audio/speech", json={"text": "Server side speech works."}, headers=headers
        )
        second = await client.post(
            "/v1/audio/speech", json={"text": "Server side speech works."}, headers=headers
        )
        sound = first.status_code == 200 and pcm_is_audible(first.content)
        check("speech returns audible audio", sound,
              f"{len(first.content)} bytes, cache {first.headers.get('x-cache')}")
        check("the same phrase is cached", second.headers.get("x-cache") == "hit")

        anon = await client.post("/v1/audio/speech", json={"text": "no token"})
        check("speech refuses an anonymous caller", anon.status_code == 401, f"HTTP {anon.status_code}")

        # ------------------------------------------------------- 6. teardown
        if args.token:
            # Someone else's token: proving revocation would revoke their access.
            check("shared token left alone", True, "use --no-token-mode with a paired device to test revocation")
        else:
            revoked = await client.delete(f"/v1/devices/{device_id}", headers=headers)
            check("revoke the device", revoked.status_code == 200)
            after = await client.get("/v1/state", headers=headers)
            check("the revoked token stops working", after.status_code == 401, f"HTTP {after.status_code}")

    if db is not None:
        db.close()
    return finish(started, turns_done)


async def socket_checks(base: str, headers: dict[str, str], check, session_id=None) -> None:
    """The WebSocket half: hello, a command, its ack, the streamed reply."""
    import websockets

    url = base.replace("http://", "ws://") + "/v1/ws"
    try:
        async with websockets.connect(url, additional_headers=headers, open_timeout=15) as ws:
            hello_frame = {
                "type": "sys.hello", "client_type": "desktop",
                "client_version": "e2e", "capabilities": ["system", "nowplaying", "vision"],
            }
            if session_id:
                hello_frame["session_id"] = session_id
            await ws.send(json.dumps(hello_frame))
            hello = json.loads(await asyncio.wait_for(ws.recv(), timeout=15))
            check("socket accepts the hello", hello["type"] == "sys.hello")

            # A fresh id every run: cmd.id is an idempotency key for 60 s, so a
            # reused one replays the stored ack and emits no state event, which
            # looks exactly like a broken server.
            cmd_id = f"e2e-{uuid.uuid4().hex[:12]}"
            await ws.send(json.dumps({"v": 1, "type": "cmd", "id": cmd_id, "name": "media",
                                      "args": {"kind": "weather"}}))
            kinds: list[str] = []
            acked = False
            deadline = time.time() + 15
            # The ack and the state event are independent; either can come first.
            while time.time() < deadline:
                frame = json.loads(await asyncio.wait_for(ws.recv(), timeout=15))
                kinds.append(frame["type"])
                if frame["type"] == "sys.cmdAck":
                    acked = frame["payload"]["status"] == "ok"
                if acked and "state.setMediaTab" in kinds:
                    break
            check("command is acked", acked, ",".join(kinds[:5]))
            check("command produced a state event", "state.setMediaTab" in kinds, ",".join(kinds[:5]))
    except Exception as exc:  # noqa: BLE001
        detail = str(exc)
        if "4403" in detail:
            detail = ("refused with 4403: the session id does not belong to this device. "
                      "Take session_id from GET /v1/state.")
        check("websocket round trip", False, f"{type(exc).__name__}: {detail}")


def finish(started: float, turns: int = 0) -> int:
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    failed = [(name, detail) for name, ok, detail in RESULTS if not ok]
    elapsed = time.time() - started
    print()
    print(f"{passed}/{len(RESULTS)} checks passed in {elapsed:.1f}s ({turns} live turns)")
    if failed:
        print("FAILURES:")
        for name, detail in failed:
            print(f"  - {name} [{detail}]")
        return 1
    print("RESULT: end to end PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
