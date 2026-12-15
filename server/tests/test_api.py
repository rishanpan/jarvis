"""REST and WebSocket contract tests, run against the real app."""

from __future__ import annotations

import json

import pytest


def pair_and_token(client) -> tuple[str, str]:
    from jarvis_v6.auth import AuthService

    state = client.app.state.jarvis
    code, _ = AuthService(state.db, state.settings).start_pairing()
    paired = client.post(
        "/v1/pair", json={"code": code, "device_name": "pytest desktop", "platform": "desktop"}
    )
    assert paired.status_code == 200, paired.text
    body = paired.json()
    issued = client.post("/v1/auth/token", json={"device_token": body["device_token"]})
    assert issued.status_code == 200, issued.text
    return body["device_id"], issued.json()["access_token"]


def auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_health_is_open_and_leaks_nothing_internal(client) -> None:
    response = client.get("/v1/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok" and body["schema_v"] == 1
    assert "key_present" in body and "data_dir" not in body


def test_protected_endpoints_require_a_token(client) -> None:
    assert client.get("/v1/state").status_code == 401
    assert client.get("/v1/tools").status_code == 401
    assert client.get("/v1/devices").status_code == 401


def test_schema_lists_all_23_commands(client) -> None:
    body = client.get("/v1/schema").json()
    no_arg = body["commands"]["no_arg"]
    with_args = body["commands"]["with_args"]
    # 16 v5.2.6 commands plus v8's "interrupt" (WIDER-CHANGES.md).
    assert len(no_arg) == 17
    assert len(with_args) == 7
    assert len(no_arg) + len(with_args) == 24
    assert "state.setPanel" in body["events"]


def test_tools_registry_is_served_for_codegen(client) -> None:
    _, token = pair_and_token(client)
    body = client.get("/v1/tools", headers=auth_headers(token)).json()
    names = {tool["name"] for tool in body["tools"]}
    assert {"weather.now", "resistor.read", "system.stats", "timer.start"} <= names
    for tool in body["tools"]:
        assert tool["input"]["type"] == "object"


def test_pair_then_devices_then_revoke(client) -> None:
    device_id, token = pair_and_token(client)
    listed = client.get("/v1/devices", headers=auth_headers(token)).json()["devices"]
    assert any(device["id"] == device_id and device["current"] for device in listed)
    revoked = client.delete(f"/v1/devices/{device_id}", headers=auth_headers(token))
    assert revoked.status_code == 200 and revoked.json()["revoked"] == device_id
    again = client.get("/v1/devices", headers=auth_headers(token))
    assert again.status_code == 401


def test_state_snapshot_shape(client) -> None:
    _, token = pair_and_token(client)
    body = client.get("/v1/state", headers=auth_headers(token)).json()
    for key in ("mode", "state", "theme", "accent", "level", "panels", "transcript", "vision", "seq", "session_id"):
        assert key in body


def test_turn_endpoint_answers_text(client) -> None:
    _, token = pair_and_token(client)
    response = client.post("/v1/turns", json={"text": "what's the weather"}, headers=auth_headers(token))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["text"] and "turn_id" in body
    assert body["addressee"]["label"] in {"to_jarvis", "ambiguous"}


def test_commands_endpoint_is_idempotent(client) -> None:
    _, token = pair_and_token(client)
    payload = {"id": "cmd-1", "name": "media", "args": {"kind": "weather"}}
    first = client.post("/v1/commands", json=payload, headers=auth_headers(token)).json()
    second = client.post("/v1/commands", json=payload, headers=auth_headers(token)).json()
    assert first == second and first["status"] == "ok"


def test_commands_endpoint_rejects_unknown_names_in_words(client) -> None:
    _, token = pair_and_token(client)
    body = client.post(
        "/v1/commands", json={"id": "cmd-2", "name": "fly", "args": {}}, headers=auth_headers(token)
    ).json()
    assert body["status"] == "rejected" and body["reason"] == "unknown_command"


def test_media_404_for_unknown_asset_and_path_traversal(client) -> None:
    _, token = pair_and_token(client)
    assert client.get("/v1/media/nope.png", headers=auth_headers(token)).status_code == 404
    assert client.get("/v1/media/../../etc/passwd", headers=auth_headers(token)).status_code in {404, 400}


def test_speech_endpoint_returns_audio_from_the_cache(client) -> None:
    _, token = pair_and_token(client)
    first = client.post("/v1/audio/speech", json={"text": "good morning"}, headers=auth_headers(token))
    second = client.post("/v1/audio/speech", json={"text": "good morning"}, headers=auth_headers(token))
    assert first.status_code == 200
    assert first.headers["content-type"].startswith("audio/")
    assert first.headers["x-cache"] == "miss"
    assert second.headers["x-cache"] == "hit"
    assert len(first.content) > 1000


def test_ws_ticket_endpoint(client) -> None:
    _, token = pair_and_token(client)
    body = client.post("/v1/auth/ws-ticket", headers=auth_headers(token)).json()
    assert body["ticket"] and body["expires_in"] == 30


def test_websocket_handshake_and_command_ack(client) -> None:
    _, token = pair_and_token(client)
    with client.websocket_connect("/v1/ws", headers=auth_headers(token)) as ws:
        ws.send_json(
            {
                "type": "sys.hello",
                "session_id": "sess_ws",
                "client_type": "desktop",
                "client_version": "0.1",
                "capabilities": ["system", "vision"],
            }
        )
        hello = ws.receive_json()
        assert hello["type"] == "sys.hello"
        assert hello["payload"]["session_id"] == "sess_ws"

        ws.send_json({"v": 1, "type": "cmd", "id": "ws-1", "name": "media", "args": {"kind": "news"}})
        frames = [ws.receive_json() for _ in range(2)]
        kinds = {frame["type"] for frame in frames}
        assert "state.setMediaTab" in kinds and "sys.cmdAck" in kinds


def test_websocket_rejects_desktop_only_command_from_a_phone(client) -> None:
    _, token = pair_and_token(client)
    with client.websocket_connect("/v1/ws", headers=auth_headers(token)) as ws:
        ws.send_json({"type": "sys.hello", "session_id": "sess_phone", "client_type": "android"})
        ws.receive_json()
        ws.send_json({"v": 1, "type": "cmd", "id": "ws-2", "name": "compact", "args": {}})
        frame = ws.receive_json()
        assert frame["type"] == "sys.cmdAck"
        assert frame["payload"]["status"] == "rejected"
        assert frame["payload"]["reason"] == "desktop_only"


def test_websocket_replays_after_a_dropped_socket(client) -> None:
    _, token = pair_and_token(client)
    with client.websocket_connect("/v1/ws", headers=auth_headers(token)) as ws:
        ws.send_json({"type": "sys.hello", "session_id": "sess_replay", "client_type": "desktop"})
        ws.receive_json()
        ws.send_json({"v": 1, "type": "cmd", "id": "r1", "name": "media", "args": {"kind": "news"}})
        seen = []
        for _ in range(2):
            frame = ws.receive_json()
            seen.append(frame)
        last_seq = max((f["seq"] or 0) for f in seen)

    with client.websocket_connect("/v1/ws", headers=auth_headers(token)) as ws:
        ws.send_json(
            {"type": "sys.hello", "session_id": "sess_replay", "client_type": "desktop", "last_seq": 0}
        )
        hello = ws.receive_json()
        assert hello["payload"]["resumed"]["replayed"] >= 1
        replayed = [ws.receive_json()["type"] for _ in range(hello["payload"]["resumed"]["replayed"])]
        assert "state.setMediaTab" in replayed
        assert last_seq >= 1


def test_bad_token_closes_the_socket(client) -> None:
    with client.websocket_connect("/v1/ws", headers={"Authorization": "Bearer nonsense"}) as ws:
        frame = ws.receive_json()
        assert frame["type"] == "turn.error"
        assert frame["payload"]["code"] == "permission_denied"


def test_a_second_device_cannot_join_another_devices_session(client) -> None:
    """The finding, tested: a session belongs to exactly one device.

    Without this, a paired phone could name the laptop's session_id, attach to
    that replay ring and receive every state event, transcript included.
    """
    first_id, first_token = pair_and_token(client)
    with client.websocket_connect("/v1/ws", headers=auth_headers(first_token)) as ws:
        ws.send_json({"type": "sys.hello", "session_id": "sess_owned_by_first", "client_type": "desktop"})
        assert ws.receive_json()["type"] == "sys.hello"

    second_id, second_token = pair_and_token(client)
    assert second_id != first_id
    with client.websocket_connect("/v1/ws", headers=auth_headers(second_token)) as ws:
        ws.send_json({"type": "sys.hello", "session_id": "sess_owned_by_first", "client_type": "android"})
        frame = ws.receive_json()
        assert frame["type"] == "turn.error"
        assert frame["payload"]["code"] == "permission_denied"


def test_each_device_gets_its_own_state(client) -> None:
    first_id, first_token = pair_and_token(client)
    second_id, second_token = pair_and_token(client)
    client.post("/v1/turns", json={"text": "remember this for me"}, headers=auth_headers(first_token))
    mine = client.get("/v1/state", headers=auth_headers(first_token)).json()
    theirs = client.get("/v1/state", headers=auth_headers(second_token)).json()
    assert mine["session_id"] != theirs["session_id"]
    assert theirs["transcript"] == []


def test_a_device_can_reclaim_its_own_session(client) -> None:
    """The ownership check must not lock a client out of its own session."""
    _, token = pair_and_token(client)
    state = client.app.state.jarvis
    with client.websocket_connect("/v1/ws", headers=auth_headers(token)) as ws:
        ws.send_json({"type": "sys.hello", "session_id": "sess_mine", "client_type": "desktop"})
        assert ws.receive_json()["type"] == "sys.hello"
    # reconnect with the same id: accepted, and it is the stored session
    with client.websocket_connect("/v1/ws", headers=auth_headers(token)) as ws:
        ws.send_json({"type": "sys.hello", "session_id": "sess_mine", "client_type": "desktop"})
        frame = ws.receive_json()
        assert frame["type"] == "sys.hello"
        assert frame["payload"]["session_id"] == "sess_mine"


def test_direct_tool_invoke_read_tool(client) -> None:
    """POST /v1/tools/{name}: the route the plan promised and this build missed."""
    _, token = pair_and_token(client)
    body = client.post(
        "/v1/tools/resistor.read", json={"args": {"value": "4k7"}}, headers=auth_headers(token)
    )
    assert body.status_code == 200, body.text
    payload = body.json()
    assert payload["ok"] and payload["data"]["display"] == "4.7 kΩ"


def test_direct_tool_invoke_unknown_tool_lists_the_valid_ones(client) -> None:
    _, token = pair_and_token(client)
    response = client.post("/v1/tools/nope.nothing", json={"args": {}}, headers=auth_headers(token))
    assert response.status_code == 404
    assert "resistor.read" in response.json()["detail"]["message"]


def test_direct_tool_invoke_validates_arguments(client) -> None:
    _, token = pair_and_token(client)
    payload = client.post(
        "/v1/tools/timer.start", json={"args": {"minutes": "fifty"}}, headers=auth_headers(token)
    ).json()
    assert payload["ok"] is False
    assert payload["error"]["code"] == "invalid_arguments"
    assert "minutes" in payload["error"]["message"]


def test_direct_tool_invoke_needs_a_token(client) -> None:
    assert client.post("/v1/tools/resistor.read", json={"args": {}}).status_code == 401


def test_direct_tool_invoke_round_trips_memory_without_a_model_call(client) -> None:
    """The point of the route: write and read a fact for free."""
    _, token = pair_and_token(client)
    client.app.state.jarvis.settings.__dict__  # settings are frozen; just use the API
    remembered = client.post(
        "/v1/tools/memory.remember",
        json={"args": {"key": "exam.linear_circuits_b", "value": "2026-12-19"}},
        headers=auth_headers(token),
    ).json()
    assert remembered["ok"], remembered
    found = client.post(
        "/v1/tools/memory.search",
        json={"args": {"query": "exam"}},
        headers=auth_headers(token),
    ).json()
    assert any(fact["key"] == "exam.linear_circuits_b" for fact in found["data"]["facts"])


def test_direct_tool_invoke_is_idempotent_for_side_effecting_tools(client) -> None:
    _, token = pair_and_token(client)
    first = client.post(
        "/v1/tools/memory.remember",
        json={"args": {"key": "k", "value": "v1"}},
        headers={**auth_headers(token), "Idempotency-Key": "abc123"},
    ).json()
    second = client.post(
        "/v1/tools/memory.remember",
        json={"args": {"key": "k", "value": "v1"}},
        headers={**auth_headers(token), "Idempotency-Key": "abc123"},
    ).json()
    assert first["ok"]
    assert second.get("cached") is True, "a retried side-effecting call must not run twice"


def test_client_delegated_tool_with_no_socket_is_client_unavailable(client) -> None:
    _, token = pair_and_token(client)
    payload = client.post(
        "/v1/tools/system.stats", json={"args": {}}, headers=auth_headers(token)
    ).json()
    assert payload["ok"] is False
    assert payload["error"]["code"] == "client_unavailable"


def test_usage_endpoint_needs_a_token(client) -> None:
    assert client.get("/v1/usage").status_code == 401


def test_usage_endpoint_reports_the_budget_before_any_spend(client) -> None:
    _, token = pair_and_token(client)
    body = client.get("/v1/usage", headers=auth_headers(token)).json()
    settings = client.app.state.jarvis.settings
    assert body["budget_usd"] == settings.monthly_budget_usd
    assert body["remaining_usd"] == settings.monthly_budget_usd
    assert body["budget_exhausted"] is False
    assert body["month"]["usd"] == 0 and body["month"]["calls"] == 0
    assert body["by_kind"] == [] and body["by_device"] == []
    assert body["month"]["last_call"] is None


def test_usage_endpoint_agrees_with_the_budget_gate(client) -> None:
    """The endpoint and the refusal check must count the same window."""
    _, token = pair_and_token(client)
    db = client.app.state.jarvis.db
    db.add_usage("dev_a", "turn", input_tokens=100, output_tokens=10, usd=0.00025)
    body = client.get("/v1/usage", headers=auth_headers(token)).json()
    assert body["month"]["usd"] == pytest.approx(db.usage_month())
    assert body["month"]["usd"] == pytest.approx(0.00025)


def test_usage_endpoint_groups_by_kind_and_device(client) -> None:
    device_id, token = pair_and_token(client)
    db = client.app.state.jarvis.db
    db.add_usage(device_id, "turn", input_tokens=1000, output_tokens=20, usd=0.0004)
    db.add_usage(device_id, "turn", input_tokens=500, output_tokens=5, usd=0.0002)
    db.add_usage(device_id, "speech", characters=25, usd=0.00001)
    db.add_usage("dev_other", "turn", input_tokens=7, output_tokens=1, usd=0.0009)

    body = client.get("/v1/usage", headers=auth_headers(token)).json()
    assert body["month"]["calls"] == 4
    assert body["month"]["usd"] == pytest.approx(0.00151)
    assert body["month"]["input_tokens"] == 1507

    kinds = {row["kind"]: row for row in body["by_kind"]}
    assert set(kinds) == {"turn", "speech"}
    assert kinds["turn"]["calls"] == 3
    assert kinds["turn"]["usd"] == pytest.approx(0.0015)
    assert kinds["speech"]["characters"] == 25
    assert [row["usd"] for row in body["by_kind"]] == sorted(
        [row["usd"] for row in body["by_kind"]], reverse=True
    ), "biggest spend first"

    devices = {row["device_id"]: row for row in body["by_device"]}
    assert devices[device_id]["name"] == "pytest desktop"
    assert devices[device_id]["calls"] == 3
    assert devices["dev_other"]["calls"] == 1


def test_usage_month_ignores_calls_older_than_the_window_but_all_time_keeps_them(client) -> None:
    import time

    _, token = pair_and_token(client)
    db = client.app.state.jarvis.db
    now = time.time()
    db.add_usage("dev_a", "turn", usd=0.001)
    db.execute(
        "INSERT INTO usage(ts,device_id,kind,usd) VALUES(?,?,?,?)",
        (now - 40 * 86400, "dev_a", "turn", 9.0),
    )
    body = client.get("/v1/usage", headers=auth_headers(token)).json()
    assert body["month"]["usd"] == pytest.approx(0.001)
    assert body["all_time"]["usd"] == pytest.approx(9.001)
    assert body["all_time"]["calls"] == 2


def test_socket_turn_done_carries_the_stage_timings(client) -> None:
    """A client on the socket must be able to measure first audio.

    Before this, `turn.done` over the socket carried cost and ms only, while
    the HTTP body carried all four stage timings — so the one transport a
    voice client uses was the one that could not attribute latency.
    """
    _, token = pair_and_token(client)
    with client.websocket_connect("/v1/ws", headers=auth_headers(token)) as ws:
        ws.send_json({"type": "sys.hello", "session_id": "sess_timings", "client_type": "desktop"})
        assert ws.receive_json()["type"] == "sys.hello"
        ws.send_json(
            {"v": 1, "type": "cmd", "id": "timings-1", "name": "typeText",
             "args": {"text": "what's the time"}}
        )
        done = None
        audio_frames = 0
        for _ in range(300):
            message = ws.receive()
            if message.get("bytes") is not None:
                audio_frames += 1
                continue
            frame = json.loads(message["text"])
            if frame.get("type") == "turn.done":
                done = frame["payload"]
                break
    assert done is not None, "no turn.done reached the socket"
    assert done["status"] == "ok"
    for key in ("first_token_ms", "first_audio_ms", "speak_ms", "audio_chunks"):
        assert key in done, f"turn.done lost {key} on the socket path"
    assert isinstance(done["first_token_ms"], int)
    assert isinstance(done["spoken"], str) and done["spoken"], (
        "a spoken turn must say what it spoke: a client records memory from this"
    )
    if audio_frames:
        assert done["audio_chunks"] >= 1


# ------------------------------------------------------------ v8 voice surface
def _wav(seconds: float = 0.2) -> bytes:
    import io
    import struct
    import wave

    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16_000)
        handle.writeframes(b"".join(struct.pack("<h", 1200 * (1 if i % 2 else -1)) for i in range(int(16_000 * seconds))))
    return buffer.getvalue()


def test_speech_response_declares_its_audio_format(client) -> None:
    """A client must never have to guess 24 kHz.

    7.2.0 returned `audio/pcm` with no rate; a client that assumed 48 kHz would
    play every reply at double speed and blame the voice.
    """
    _, token = pair_and_token(client)
    response = client.post("/v1/audio/speech", json={"text": "format check"}, headers=auth_headers(token))
    assert response.status_code == 200
    assert response.headers["x-audio-rate"] == "24000"
    assert response.headers["x-audio-format"] == "pcm_s16le"
    assert response.headers.get("x-backend")


def test_audio_engines_reports_the_real_state(client) -> None:
    _, token = pair_and_token(client)
    response = client.get("/v1/audio/engines", headers=auth_headers(token))
    assert response.status_code == 200
    body = response.json()
    assert body["stt"]["preferred"] in {"auto", "local", "cloud", "mock"}
    assert body["tts"]["local"]["url"].startswith("http://127.0.0.1")
    # Whether a model is on disk depends on the machine (CI has none, the server
    # has whisper base.en), so the contract is the report itself: a boolean and
    # a sentence, never a crash and never a spinner that lies. This test used to
    # assume CI everywhere and failed on the deployed box, which is how the rule
    # "verify locally" turned into "verify nowhere".
    local = body["stt"]["local"]
    assert isinstance(local["available"], bool)
    assert str(local.get("reason") or local.get("detail") or "").strip(), local
    assert body["wake"]["custom"] is True


def test_wake_endpoint_says_what_is_missing_without_a_local_engine(client) -> None:
    """The absent engine is stated, not discovered by luck of the machine.

    Pinned with a fake so it means the same thing in CI, on the deployed server
    (which has the whisper models) and on my laptop.
    """
    _, token = pair_and_token(client)
    state = client.app.state.jarvis

    class Missing:
        def availability(self):
            return False, "no model at /nowhere/whisper"

        def health(self):
            return {"available": False}

    object.__setattr__(state.stt, "local", Missing())
    response = client.post("/v1/audio/wake", content=_wav(), headers=auth_headers(token))
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "not_configured"


def test_wake_endpoint_answers_with_a_ready_engine(client) -> None:
    _, token = pair_and_token(client)
    state = client.app.state.jarvis
    from jarvis_v6.local_stt import LocalTranscript

    class Ready:
        def availability(self):
            return True, "ok"

        def transcribe_wav(self, audio: bytes) -> LocalTranscript:
            return LocalTranscript("Okay, Jarvis, are you up?", "en", 2.0, 10, "fake")

        def health(self):
            return {"available": True}

    object.__setattr__(state.stt, "local", Ready())

    response = client.post("/v1/audio/wake", content=_wav(), headers=auth_headers(token))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["wake"] is True
    assert body["addressed"] is True
    assert body["transcript"].startswith("Okay, Jarvis")


# --------------------------------------------------------------------- v8 wire
# jarvis-v8/incoming/WIDER-CHANGES.md, Risks 1: the new UI routes on
# hello.features, uploads a clip for transcription only, and barges in with a
# cmd called `interrupt`. None of that existed before, so each one is pinned
# here rather than left to be discovered by a Windows run.

def test_hello_declares_the_features_the_v8_client_routes_on(client) -> None:
    _, token = pair_and_token(client)
    with client.websocket_connect("/v1/ws", headers=auth_headers(token)) as ws:
        ws.send_json({"type": "sys.hello", "session_id": "sess_features", "client_type": "desktop"})
        hello = ws.receive_json()
        assert hello["type"] == "sys.hello"
        features = hello["payload"]["features"]
        assert features == {"transcribe_only": True, "interrupt": True}


def test_utterance_transcribe_only_returns_a_transcript_and_no_turn(client) -> None:
    _, token = pair_and_token(client)
    response = client.post(
        "/v1/utterance?transcribe_only=1",
        content=b"RIFF....WAVEfmt ",
        headers={**auth_headers(token), "content-type": "audio/wav"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["transcribe_only"] is True
    assert body["transcript"].startswith("mock transcript of")
    # The whole point: no second answer, no second bill.
    assert "turn" not in body


def test_utterance_transcribe_only_is_false_for_anything_but_yes(client) -> None:
    _, token = pair_and_token(client)
    for flag in ("0", "false", "off", "no"):
        response = client.post(
            f"/v1/utterance?transcribe_only={flag}",
            content=b"RIFF....WAVEfmt ",
            headers={**auth_headers(token), "content-type": "audio/wav"},
        )
        # A falsy flag falls through to the ordinary path, which answers with a turn.
        assert "turn" in response.json(), flag


def test_interrupt_command_is_accepted(client) -> None:
    _, token = pair_and_token(client)
    with client.websocket_connect("/v1/ws", headers=auth_headers(token)) as ws:
        ws.send_json({"type": "sys.hello", "session_id": "sess_barge", "client_type": "desktop"})
        ws.receive_json()
        ws.send_json({"v": 1, "type": "cmd", "id": "ws-barge-1", "name": "interrupt", "args": {}})
        frame = ws.receive_json()
        assert frame["type"] == "sys.cmdAck"
        assert frame["payload"]["status"] == "ok", frame
        assert frame["payload"]["interrupted"] is True


def test_a_second_turn_waits_instead_of_vanishing(client) -> None:
    """B1-008: a command sent while a turn ran was rejected and lost.

    The runner saw no frames and the user saw nothing. Two typed commands must
    both get answered, in arrival order, with no 409 and no dropped turn.
    """
    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    _, token = pair_and_token(client)
    state = client.app.state.jarvis
    original = state.orchestrator.run_turn

    async def slow(**kwargs):
        await asyncio.sleep(0.4)
        return await original(**kwargs)

    state.orchestrator.run_turn = slow  # type: ignore[assignment]
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(
                    client.post,
                    "/v1/turns",
                    json={"text": text},
                    headers=auth_headers(token),
                )
                for text in ("what's the weather", "how are you")
            ]
            responses = [future.result() for future in futures]
    finally:
        state.orchestrator.run_turn = original  # type: ignore[assignment]

    assert [response.status_code for response in responses] == [200, 200]
    assert all(response.json().get("turn_id") for response in responses)
    assert state.turns_in_flight == set()
