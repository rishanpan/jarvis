#!/usr/bin/env python3
"""A stand-in for the Windows app: hello, then answer every client tool call.

For QA and for the backend's own testing before the Tauri build exists. It
advertises `ui` and `vision`, answers each `tool.call` with the ack shape from
`backend/UI-TOOLS.md`, and for `vision.frame` returns a real JPEG so the vision
path can be exercised without a camera.

    python scripts/fake_desktop_client.py --base http://127.0.0.1:8790 \
        --token-file /path/to/device.token --frame inputs/ui-source/deskview-reference.jpg

It pairs on its own if you give it `--pair` (needs the service user's database).
Every call it answers is printed with its args, so a QA run can be read back.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))

import httpx  # noqa: E402
import websockets  # noqa: E402


def ack_for(name: str, args: dict, frame_b64: str | None) -> dict:
    """The smallest honest answer per tool — what the real client must return."""
    if name == "ui.open_view":
        return {"view": args.get("view"), "id": args.get("view"), "opened": True}
    if name == "ui.close_view":
        return {"closed": [args["view"]] if args.get("view") else ["*"]}
    if name == "ui.arrange":
        return {"layout": args.get("layout"), "views": args.get("views") or []}
    if name == "ui.show_window":
        return {"id": args.get("id"), "created": True}
    if name == "ui.map_navigate":
        return {"lat": args.get("lat"), "lon": args.get("lon"), "zoom": args.get("zoom") or 12}
    if name == "ui.map_layer":
        return {"layer": args.get("layer"), "on": bool(args.get("on"))}
    if name == "ui.track_flight":
        return {"mode": args.get("mode"), "target": args.get("callsign") or args.get("icao24") or ""}
    if name == "ui.set_theme":
        return {"theme": args.get("theme")}
    if name == "ui.notify":
        return {"shown": True}
    if name == "ui.screenshot_app":
        return {"width": 1280, "height": 720, "bytes": 84000,
                "image": frame_b64 or ""}
    if name == "vision.frame":
        if not frame_b64:
            return {"__error__": {"code": "not_supported", "message": "no sample frame configured"}}
        return {"image": frame_b64, "width": 1024, "height": 768}
    return {"__error__": {"code": "not_supported", "message": f"{name} is not a fake-client tool"}}


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://127.0.0.1:8790")
    parser.add_argument("--token-file", help="a device token file (0600), like device.token")
    parser.add_argument("--token", help="the device token itself")
    parser.add_argument("--pair", action="store_true", help="mint a pairing code from the local database")
    parser.add_argument("--frame", default=str(ROOT.parent / "inputs" / "ui-source" / "deskview-reference.jpg"))
    parser.add_argument("--seconds", type=float, default=600, help="how long to stay connected")
    args = parser.parse_args()

    token = args.token
    if not token and args.token_file:
        token = Path(args.token_file).read_text().strip()
    if not token and args.pair:
        from jarvis_v6.auth import AuthService
        from jarvis_v6.config import load_settings
        from jarvis_v6.db import Database

        settings = load_settings()
        db = Database(settings.db_path)
        code, _ = AuthService(db, settings).start_pairing()
        async with httpx.AsyncClient(base_url=args.base, timeout=20.0) as client:
            paired = await client.post(
                "/v1/pair", json={"code": code, "device_name": "fake desktop", "platform": "script"}
            )
            token = (paired.json() or {}).get("device_token")
        db.close()
    if not token:
        print("no token: pass --token, --token-file or --pair")
        return 2

    frame_path = Path(args.frame)
    frame_b64 = base64.b64encode(frame_path.read_bytes()).decode("ascii") if frame_path.is_file() else None

    async with httpx.AsyncClient(base_url=args.base, timeout=20.0) as client:
        issued = await client.post("/v1/auth/token", json={"device_token": token})
        access = (issued.json() or {}).get("access_token")
        if not access:
            print(f"token exchange failed: HTTP {issued.status_code}")
            return 2
        headers = {"Authorization": f"Bearer {access}"}
        state = (await client.get("/v1/state", headers=headers)).json()
        session_id = (state.get("session") or {}).get("id")

        url = args.base.replace("http://", "ws://") + "/v1/ws"
        async with websockets.connect(url, additional_headers=headers, open_timeout=15) as ws:
            hello = {"type": "sys.hello", "client_type": "desktop", "client_version": "fake-0.1",
                     "capabilities": ["ui", "vision", "system"]}
            if session_id:
                hello["session_id"] = session_id
            await ws.send(json.dumps(hello))
            print(f"connected, capabilities {hello['capabilities']}", flush=True)
            deadline = time.time() + args.seconds
            while time.time() < deadline:
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=max(1.0, deadline - time.time()))
                except asyncio.TimeoutError:
                    break
                frame = json.loads(raw)
                if frame.get("type") != "tool.call":
                    continue
                payload = frame.get("payload") or {}
                name = payload.get("name") or ""
                data = ack_for(name, payload.get("args") or {}, frame_b64)
                error = data.pop("__error__", None)
                result = (
                    {"id": payload.get("id"), "ok": False, "error": error}
                    if error
                    else {"id": payload.get("id"), "ok": True, "data": data}
                )
                await ws.send(json.dumps({"v": 1, "type": "tool.result", "payload": result}))
                print(f"  {name} {json.dumps(payload.get('args') or {})[:100]} -> "
                      f"{'error ' + error['code'] if error else 'ok'}", flush=True)
    print("disconnected")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
