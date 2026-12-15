"""The Server tab (I-02) and the primary user (I-03).

The rules that matter here: only the owner's device gets in, every write is
audited, the persona is versioned and revertible, flight/visibility of memories
is real, and no key or token ever appears in a response body.
"""

from __future__ import annotations

import json

import pytest

ADMIN_DEVICE = "dev_0123456789abcdef"


@pytest.fixture()
def owner(settings, tmp_path):
    """The shipped device id, with the admin grant, as a real token."""
    from jarvis_v6.auth import AuthService

    settings = settings.__class__(**{**settings.__dict__, "admin_devices": (ADMIN_DEVICE,)})
    from jarvis_v6.db import Database

    db = Database(settings.db_path)
    auth = AuthService(db, settings)
    db.add_device(ADMIN_DEVICE, "Rishan PC", "windows")
    from jarvis_v6.auth import hash_token, new_id, new_token

    token = new_token()
    db.add_token(new_id(), ADMIN_DEVICE, "device", hash_token(token), "voice read control", 0, new_id())
    issued = auth.issue_access(token)
    assert issued and "admin" in issued["scopes"].split()
    db.close()
    return settings, {"Authorization": f"Bearer {issued['access_token']}"}


@pytest.fixture()
def admin_client(owner):
    from fastapi.testclient import TestClient

    from jarvis_v6.api import create_app

    settings, headers = owner
    with TestClient(create_app(settings)) as client:
        yield client, headers


@pytest.fixture()
def stranger_client(admin_client):
    """A normally paired device on the same app: no admin scope, no Server tab."""
    from jarvis_v6.auth import AuthService

    client, _ = admin_client
    state = client.app.state.jarvis
    code, _ = AuthService(state.db, state.settings).start_pairing()
    paired = client.post("/v1/pair", json={"code": code, "device_name": "not the owner", "platform": "linux"})
    token = client.post("/v1/auth/token", json={"device_token": paired.json()["device_token"]}).json()
    return client, {"Authorization": f"Bearer {token['access_token']}"}


# ------------------------------------------------------------------ the gate
def test_admin_requires_the_owner(admin_client, stranger_client) -> None:
    client, headers = stranger_client
    assert client.get("/v1/admin/usage", headers=headers).status_code == 403
    assert client.get("/v1/admin/health", headers=headers).status_code == 403
    response = client.put("/v1/admin/persona", headers=headers, json={"text": "hacked"})
    assert response.status_code == 403
    # and the owner still works in the same app
    owner_client, owner_headers = admin_client
    assert owner_client.get("/v1/admin/usage", headers=owner_headers).status_code == 200


def test_admin_requires_a_token_at_all(client) -> None:
    assert client.get("/v1/admin/usage").status_code == 401
    assert client.put("/v1/admin/persona", json={"text": "x"}).status_code == 401
    assert client.get("/v1/admin/persona").status_code == 401


def test_owner_is_told_who_they_are(admin_client) -> None:
    client, headers = admin_client
    body = client.get("/v1/admin/me", headers=headers).json()
    assert body["owner"] is True
    assert ADMIN_DEVICE in body["device_id"]
    assert "admin" in body["scopes"]


# --------------------------------------------------------------------- usage
def test_admin_usage_has_today_month_and_a_chart(admin_client) -> None:
    client, headers = admin_client
    body = client.get("/v1/admin/usage", headers=headers).json()
    for key in ("budget_usd", "remaining_usd", "today", "month", "by_kind", "by_day", "top_tools"):
        assert key in body, key
    assert body["budget_usd"] > 0
    assert len(body["by_day"]) == 14
    assert body["by_day"][-1]["date"] >= body["by_day"][0]["date"]


def test_openrouter_credit_is_projected_never_echoed(admin_client, monkeypatch) -> None:
    """The key goes out in a header; the answer is nine known fields, no key."""
    client, headers = admin_client
    state = client.app.state.jarvis
    settings = state.settings.__class__(
        **{**state.settings.__dict__, "secrets": {"OPENROUTER_API_KEY": "sk-or-v1-TESTKEY-THAT-MUST-NOT-LEAK"}}
    )
    state.settings = settings
    from jarvis_v6 import admin as admin_mod

    seen: dict[str, str] = {}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, headers=None):
            seen.update(headers or {})
            return admin_mod.httpx.Response(
                200,
                json={
                    "data": {
                        "label": "jarvis key",
                        "limit": 5.0,
                        "limit_remaining": 4.5,
                        "usage": 0.5,
                        "usage_daily": 0.1,
                        "is_free_tier": False,
                        "api_key": "sk-or-v1-TESTKEY-THAT-MUST-NOT-LEAK",
                    }
                },
            )

    monkeypatch.setattr(admin_mod.httpx, "AsyncClient", FakeClient)
    response = client.get("/v1/admin/usage/openrouter", headers=headers)
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True and body["limit_remaining"] == 4.5
    assert seen["Authorization"].startswith("Bearer sk-or-")
    assert "TESTKEY" not in response.text
    assert "api_key" not in body


def test_openrouter_without_a_key_says_so(admin_client) -> None:
    client, headers = admin_client
    body = client.get("/v1/admin/usage/openrouter", headers=headers).json()
    assert body["ok"] is False and body["configured"] is False


# -------------------------------------------------------------------- health
def test_health_reports_the_machine(admin_client, monkeypatch) -> None:
    client, headers = admin_client
    from jarvis_v6 import admin as admin_mod

    async def fake_service(name):
        return {"unit": name, "active": True, "state": "active", "n_restarts": 0}

    monkeypatch.setattr(admin_mod, "_service", fake_service)
    monkeypatch.setattr(admin_mod, "_cert", lambda host: {"ok": True, "host": host, "days_left": 90})
    monkeypatch.setattr(admin_mod, "_searxng", lambda settings: {"ok": True, "http": 200, "ms": 12})
    monkeypatch.setattr(admin_mod, "_tavily_reachable", lambda: {"ok": True, "http": 401, "ms": 40})
    body = client.get("/v1/admin/health", headers=headers).json()
    assert body["memory"]["total_mb"] > 0
    assert body["cpu"]["count"] >= 1
    assert body["disk"]["root"]["total_gb"] > 0
    assert len(body["services"]) == 3 and all(s["active"] for s in body["services"])
    assert len(body["certs"]) == 2
    assert body["searxng"]["ok"] is True


# ---------------------------------------------------------------------- logs
def test_logs_are_redacted(admin_client, monkeypatch) -> None:
    client, headers = admin_client
    from jarvis_v6 import admin as admin_mod

    noisy = (
        "INFO auth ok\n"
        "DEBUG key sk-or-v1-abcdefghijklmnopqrstuvwxyz sent\n"
        "DEBUG tvly-abcdef123456 used\n"
        "ERROR connect failed with Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig\n"
        "GET /v1/ws?ticket=ABC123SECRET&x=1\n"
    )
    monkeypatch.setattr(admin_mod, "_run", lambda cmd, timeout=2.0: (0, noisy))
    body = client.get("/v1/admin/logs?unit=jarvis-v6&lines=50", headers=headers).json()
    text = body["text"]
    assert "sk-or-v1-abcdefghijklmnopqrstuvwxyz" not in text
    assert "tvly-abcdef123456" not in text
    assert "eyJhbGciOiJIUzI1NiJ9.payload.sig" not in text
    assert "ABC123SECRET" not in text
    assert "auth ok" in text  # the useful part survives


def test_logs_reject_an_unknown_unit(admin_client) -> None:
    client, headers = admin_client
    assert client.get("/v1/admin/logs?unit=sshd", headers=headers).status_code == 400


def test_logs_without_journal_access_explain_themselves(admin_client, monkeypatch) -> None:
    client, headers = admin_client
    from jarvis_v6 import admin as admin_mod

    monkeypatch.setattr(
        admin_mod, "_run",
        lambda cmd, timeout=2.0: (1, "No journal files were opened due to insufficient permissions."),
    )
    response = client.get("/v1/admin/logs?unit=jarvis-v6", headers=headers)
    assert response.status_code == 503


# ------------------------------------------------------------------- persona
def test_persona_round_trip_versions_and_revert(admin_client) -> None:
    client, headers = admin_client
    original = client.get("/v1/admin/persona", headers=headers).json()
    assert original["custom"] is False and original["text"] == ""

    first = client.put("/v1/admin/persona", headers=headers, json={"text": "You are Jarvis, and you are mine."})
    assert first.status_code == 200 and first.json()["version_id"] == 1
    second = client.put("/v1/admin/persona", headers=headers, json={"text": "Second prompt."})
    assert second.json()["version_id"] == 2

    current = client.get("/v1/admin/persona", headers=headers).json()
    assert current["text"] == "Second prompt." and current["custom"] is True
    assert [v["id"] for v in current["versions"]] == [2, 1]

    reverted = client.post("/v1/admin/persona/revert", headers=headers, json={"version_id": 1})
    assert reverted.status_code == 200
    assert client.get("/v1/admin/persona", headers=headers).json()["text"] == "You are Jarvis, and you are mine."

    audit = client.get("/v1/admin/audit", headers=headers).json()["entries"]
    actions = [entry["action"] for entry in audit]
    assert "persona.put" in actions and "persona.revert" in actions


def test_persona_rejects_empty_and_oversized(admin_client) -> None:
    client, headers = admin_client
    assert client.put("/v1/admin/persona", headers=headers, json={"text": "  "}).status_code == 400
    assert client.put("/v1/admin/persona", headers=headers, json={"text": "x" * 20_001}).status_code == 400
    assert client.post("/v1/admin/persona/revert", headers=headers, json={"version_id": 999}).status_code == 404


def test_persona_keeps_only_twenty_versions(admin_client) -> None:
    client, headers = admin_client
    for index in range(25):
        client.put("/v1/admin/persona", headers=headers, json={"text": f"prompt {index}"})
    versions = client.get("/v1/admin/persona/versions", headers=headers).json()["versions"]
    assert len(versions) == 20
    assert versions[0]["id"] > versions[-1]["id"]


def test_the_edited_prompt_reaches_the_model(admin_client) -> None:
    """PUT then a turn: the orchestrator must send the new system prompt."""
    client, headers = admin_client
    client.put("/v1/admin/persona", headers=headers, json={"text": "You are a terse test assistant."})
    state = client.app.state.jarvis
    from jarvis_v6.context import build_context

    bundle = build_context(state.db, state.settings.budgets, "sess_x", "hello", [])
    assert bundle.messages[0]["content"].startswith("You are a terse test assistant.")


# ------------------------------------------------------------------ memories
def test_memories_crud_and_pin(admin_client) -> None:
    client, headers = admin_client
    created = client.post(
        "/v1/admin/memories",
        headers=headers,
        json={"key": "project.blinky", "value": "LED cube, 8x8x8", "pinned": True},
    )
    assert created.status_code == 200
    fact = created.json()["memory"]
    assert fact["pinned"] is True

    listed = client.get("/v1/admin/memories?query=blinky", headers=headers).json()
    assert listed["count"] == 1 and listed["memories"][0]["key"] == "project.blinky"

    edited = client.patch(
        f"/v1/admin/memories/{fact['id']}", headers=headers, json={"value": "LED cube, 8x8x8, working"}
    )
    assert edited.json()["memory"]["value"].endswith("working")

    unpinned = client.post(f"/v1/admin/memories/{fact['id']}/pin", headers=headers, json={"pinned": False})
    assert unpinned.json()["memory"]["pinned"] is False
    toggled = client.post(f"/v1/admin/memories/{fact['id']}/pin", headers=headers, json={})
    assert toggled.json()["memory"]["pinned"] is True

    deleted = client.delete(f"/v1/admin/memories/{fact['id']}", headers=headers)
    assert deleted.status_code == 200
    assert client.get("/v1/admin/memories?query=blinky", headers=headers).json()["count"] == 0


def test_memories_validation_and_conflict(admin_client) -> None:
    client, headers = admin_client
    assert client.post("/v1/admin/memories", headers=headers, json={"key": "bad key!", "value": "x"}).status_code == 400
    assert client.post("/v1/admin/memories", headers=headers, json={"key": "ok", "value": ""}).status_code == 400
    first = client.post("/v1/admin/memories", headers=headers, json={"key": "dup", "value": "one"})
    assert first.status_code == 200
    again = client.post("/v1/admin/memories", headers=headers, json={"key": "dup", "value": "two"})
    assert again.status_code == 409


def test_every_write_is_audited(admin_client) -> None:
    client, headers = admin_client
    fact = client.post("/v1/admin/memories", headers=headers, json={"key": "audit.me", "value": "yes"}).json()["memory"]
    client.patch(f"/v1/admin/memories/{fact['id']}", headers=headers, json={"value": "still yes"})
    client.delete(f"/v1/admin/memories/{fact['id']}", headers=headers)
    actions = [entry["action"] for entry in client.get("/v1/admin/audit", headers=headers).json()["entries"]]
    for expected in ("memory.create", "memory.update", "memory.delete"):
        assert expected in actions


# ------------------------------------------------------------- I-03 seeding
def test_primary_user_is_seeded_and_pinned(admin_client) -> None:
    client, headers = admin_client
    facts = client.get("/v1/admin/memories?query=user.", headers=headers).json()["memories"]
    keys = {fact["key"]: fact for fact in facts}
    assert keys["user.name"]["value"] == "Rishan Pancham"
    assert keys["user.name"]["pinned"] is True
    assert "TU Delft" in keys["user.study"]["value"]
    assert "TU Delft campus" in keys["user.places"]["value"]


def test_primary_user_answers_who_am_i(admin_client) -> None:
    client, _ = admin_client
    state = client.app.state.jarvis
    from jarvis_v6.context import build_context

    bundle = build_context(state.db, state.settings.budgets, "sess_who", "who am I?", [])
    text = "\n".join(str(message.get("content")) for message in bundle.messages)
    assert "Rishan Pancham" in text
    assert "user.name" in text  # a pinned memory, not just the persona
    assert "Europe/Amsterdam" in text


def test_seeding_does_not_overwrite_an_edit(admin_client) -> None:
    client, headers = admin_client
    state = client.app.state.jarvis
    fact = client.get("/v1/admin/memories?query=user.name", headers=headers).json()["memories"][0]
    client.patch(f"/v1/admin/memories/{fact['id']}", headers=headers, json={"value": "Rishan P."})
    from jarvis_v6.persona import seed_primary_user

    seed_primary_user(state.db)
    row = state.db.get_fact("user.name")
    assert row["value"] == "Rishan P."


# ---------------------------------------------------------------- no secrets
def test_no_key_or_token_ever_appears_in_an_admin_response(admin_client) -> None:
    client, headers = admin_client
    bodies = []
    for path in ("/v1/admin/me", "/v1/admin/usage", "/v1/admin/health", "/v1/admin/memories",
                 "/v1/admin/persona", "/v1/admin/persona/versions", "/v1/admin/audit"):
        bodies.append(client.get(path, headers=headers).text)
    blob = "\n".join(bodies)
    for forbidden in ("sk-or-", "tvly-", "Bearer ", "device_token", "access_token", headers["Authorization"].split()[1]):
        assert forbidden not in blob, forbidden


def test_test_reset_removes_only_what_the_run_created(admin_client) -> None:
    """B2-018: the 100-row battery needs its own task store, not a wipe button.

    A reset is scoped to the run's start time, so tasks that existed before it
    survive, and the removal is audited with the titles it took.
    """
    import time

    client, headers = admin_client
    db = client.app.state.jarvis.db
    old_id = db.add_task("Check the old antenna")
    db.execute("UPDATE tasks SET created = ? WHERE id = ?", (time.time() - 3600, old_id))
    run_start = time.time()
    db.add_task("Check antenna cable")
    db.add_task("Check power supply")

    forbidden = client.post(
        "/v1/admin/test/reset",
        headers=headers,
        json={"scope": "memories", "confirm": "reset-test-tasks", "since": run_start},
    )
    assert forbidden.status_code == 400
    missing_confirm = client.post(
        "/v1/admin/test/reset", headers=headers, json={"scope": "tasks", "since": run_start}
    )
    assert missing_confirm.status_code == 400
    unbounded = client.post(
        "/v1/admin/test/reset",
        headers=headers,
        json={"scope": "tasks", "confirm": "reset-test-tasks", "since": 0},
    )
    assert unbounded.status_code == 400

    response = client.post(
        "/v1/admin/test/reset",
        headers=headers,
        json={"scope": "tasks", "confirm": "reset-test-tasks", "since": run_start},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["deleted"] == 2
    assert sorted(body["titles"]) == ["Check antenna cable", "Check power supply"]
    remaining = [row["title"] for row in db.open_tasks(limit=10)]
    assert remaining == ["Check the old antenna"]
    actions = [row["action"] for row in db.audit_tail(20)]
    assert "test.reset" in actions


def test_test_reset_is_owner_only(admin_client, stranger_client) -> None:
    import time

    client, headers = stranger_client
    response = client.post(
        "/v1/admin/test/reset",
        headers=headers,
        json={"scope": "tasks", "confirm": "reset-test-tasks", "since": time.time()},
    )
    assert response.status_code == 403
