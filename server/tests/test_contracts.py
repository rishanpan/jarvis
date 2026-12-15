"""The shared V8.1 contract, enforced rather than described.

Every rule in `docs/CONTRACTS-v81.md` that costs someone an afternoon when it
breaks gets a test here. The schemas come from `docs/contracts/`, which is the
same file the desktop repository and the shared folder carry — so a drift in
either copy is a red test, not a surprise in a release.

`jsonschema` is not a dependency of this service, so this module carries a small
subset checker: type, required, properties, additionalProperties, enum, items.
That is deliberate — the schemas are the contract, not a general-purpose
validation engine, and a 40-line checker cannot quietly disagree with the
schema's meaning.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

CONTRACTS = Path(__file__).resolve().parents[2] / "docs" / "contracts"

ERROR_CODES = {
    "invalid_arguments",
    "not_configured",
    "upstream_unavailable",
    "upstream_rate_limited",
    "timeout",
    "client_unavailable",
    "not_supported",
    "permission_denied",
    "tool_limit_reached",
    "conflict",
    "internal",
    "cancelled",
    "budget_exhausted",
    "approval_required",
    "untrusted_content",
}


def schema(name: str) -> dict:
    return json.loads((CONTRACTS / name).read_text())


def check(node: dict, value: object, path: str = "$") -> list[str]:
    """Return the ways `value` breaks `node`. Empty means it conforms."""
    problems: list[str] = []
    expected = node.get("type")
    if expected is not None:
        kinds = expected if isinstance(expected, list) else [expected]
        ok = False
        for kind in kinds:
            if kind == "object" and isinstance(value, dict):
                ok = True
            elif kind == "array" and isinstance(value, list):
                ok = True
            elif kind == "string" and isinstance(value, str):
                ok = True
            elif kind == "integer" and isinstance(value, int) and not isinstance(value, bool):
                ok = True
            elif kind == "number" and isinstance(value, (int, float)) and not isinstance(value, bool):
                ok = True
            elif kind == "boolean" and isinstance(value, bool):
                ok = True
            elif kind == "null" and value is None:
                ok = True
        if not ok:
            return [f"{path} must be {expected}, got {type(value).__name__}"]

    if "enum" in node and value not in node["enum"]:
        problems.append(f"{path} must be one of {node['enum']}, got {value!r}")

    if isinstance(value, dict):
        for name in node.get("required") or []:
            if name not in value:
                problems.append(f"{path}.{name} is required")
        props = node.get("properties") or {}
        extra = node.get("additionalProperties")
        for name in value:
            if name in props:
                problems.extend(check(props[name], value[name], f"{path}.{name}"))
            elif extra is False:
                problems.append(f"{path}.{name} is not in the contract")
            elif isinstance(extra, dict):
                # e.g. `layers`: any key is allowed, but every value conforms.
                problems.extend(check(extra, value[name], f"{path}.{name}"))

    if isinstance(value, list) and isinstance(node.get("items"), dict):
        for index, item in enumerate(value):
            problems.extend(check(node["items"], item, f"{path}[{index}]"))
    return problems


@pytest.fixture()
def paired(client):
    from jarvis_v6.auth import AuthService

    state = client.app.state.jarvis
    code, _ = AuthService(state.db, state.settings).start_pairing()
    body = client.post(
        "/v1/pair", json={"code": code, "device_name": "contracts", "platform": "desktop"}
    ).json()
    token = client.post("/v1/auth/token", json={"device_token": body["device_token"]}).json()[
        "access_token"
    ]
    return client, {"Authorization": f"Bearer {token}"}


# --------------------------------------------------------------- the manifest
def test_manifest_matches_the_published_schema(paired) -> None:
    client, headers = paired
    body = client.get("/v1/tools", headers=headers).json()
    assert check(schema("tool-manifest.v2.schema.json"), body) == []


def test_manifest_revision_is_stable_and_descriptive(paired) -> None:
    client, headers = paired
    first = client.get("/v1/tools", headers=headers).json()
    second = client.get("/v1/tools", headers=headers).json()
    assert first["revision"] == second["revision"]
    assert first["revision"].startswith("sha256:") and len(first["revision"]) == 7 + 12
    # The revision must change when a tool's contract changes, not when order does.
    registry = client.app.state.jarvis.registry
    before = registry.revision()
    spec = registry.get(sorted(registry.names())[0])
    original = spec.tool_version
    try:
        spec.tool_version = "9.9.9"
        assert registry.revision() != before
    finally:
        spec.tool_version = original
    assert registry.revision() == before


def test_every_tool_declares_a_namespace_and_derived_risk(paired) -> None:
    client, headers = paired
    tools = client.get("/v1/tools", headers=headers).json()["tools"]
    for tool in tools:
        assert tool["namespace"] == tool["name"].split(".")[0]
        assert tool["wire_name"] == tool["name"].replace(".", "_")
        assert tool["risk"] == ("control" if tool["side_effecting"] else "read")
        assert tool["title"]
        assert tool["availability"] == "ready"


# ------------------------------------------------------------------ the names
def test_wire_name_is_accepted_wherever_a_canonical_name_is(paired) -> None:
    """F03: the client called `drive_list`, the registry registers `drive.list`.

    `Registry.call` already accepted both. The direct route did not, so the
    desktop app was told "no tool drive_list" while the tool existed. Both forms
    now answer at every door, and the answer is identical.
    """
    client, headers = paired
    canonical = client.post("/v1/tools/resistor.read", json={"args": {"value": "4k7"}}, headers=headers)
    wire = client.post("/v1/tools/resistor_read", json={"args": {"value": "4k7"}}, headers=headers)
    assert canonical.status_code == 200, canonical.text
    assert wire.status_code == 200, wire.text
    assert wire.json()["data"] == canonical.json()["data"]


def test_an_unknown_tool_still_names_the_real_options(paired) -> None:
    client, headers = paired
    response = client.post("/v1/tools/no_such_tool_here", json={"args": {}}, headers=headers)
    assert response.status_code == 404
    detail = response.json()["detail"]
    assert detail["code"] == "not_supported"
    assert "resistor.read" in detail["message"]


# ----------------------------------------------------------------- the result
def test_a_tool_result_matches_the_published_schema(paired) -> None:
    client, headers = paired
    body = client.post("/v1/tools/resistor.read", json={"args": {"value": "4k7"}}, headers=headers).json()
    assert check(schema("tool-result.v2.schema.json"), body) == []
    error = client.post("/v1/tools/resistor.read", json={"args": {"value": 4}}, headers=headers).json()
    assert check(schema("tool-result.v2.schema.json"), error) == []
    assert error["error"]["code"] in ERROR_CODES


def test_the_error_code_set_is_closed(paired) -> None:
    """A new code has to be added to the contract and this set together."""
    result_schema = schema("tool-result.v2.schema.json")
    declared = set(result_schema["properties"]["error"]["properties"]["code"]["enum"])
    assert declared == ERROR_CODES


# ------------------------------------------------------------ availability
def test_an_unavailable_tool_is_never_offered_to_the_model(paired) -> None:
    """A disconnected MCP server must not be a promise the runtime cannot keep.

    `unconfigured` stays visible on purpose: the honest answer to "can you play
    music?" is a sentence naming what is missing, not silence.
    """
    client, _ = paired
    registry = client.app.state.jarvis.registry
    spec = registry.get("news.headlines")
    original = spec.availability
    try:
        spec.availability = "unavailable"
        offered = {item.name for item in registry.available({"ui", "vision"})}
        assert "news.headlines" not in offered
        spec.availability = "unconfigured"
        offered = {item.name for item in registry.available({"ui", "vision"})}
        assert "news.headlines" in offered
    finally:
        spec.availability = original


def test_mcp_namespacing_is_derived_from_the_tool_name() -> None:
    from jarvis_v6.tools.base import Registry, ToolSpec

    async def handler(args, ctx):  # pragma: no cover - never called here
        raise AssertionError

    spec = ToolSpec(name="mcp.serena.search_files", description="x", handler=handler, class_="server")
    assert spec.namespace == "mcp.serena"
    assert spec.wire_name == "mcp_serena_search_files"
    registry = Registry()
    registry.register(spec)
    assert registry.resolve("mcp_serena_search_files").name == "mcp.serena.search_files"


# ---------------------------------------------------------------- the events
def test_a_progress_event_matches_the_published_schema() -> None:
    event = {
        "type": "job.progress",
        "v": 1,
        "seq": None,
        "ts": 1796600000.5,
        "session_id": "sess_x",
        "payload": {
            "job_id": "job_1",
            "tool": "web.search",
            "label": "searching NOS for the top story",
            "status": "running",
            "elapsed_ms": 4200,
            "detail": None,
            "ts": 1796600000.5,
        },
    }
    assert check(schema("progress-event.v1.schema.json"), event) == []
    broken = json.loads(json.dumps(event))
    broken["payload"]["status"] = "chewing"
    assert check(schema("progress-event.v1.schema.json"), broken)


def test_a_workspace_snapshot_matches_the_published_schema() -> None:
    snapshot = {
        "active_surface": "map",
        "surfaces": [{"id": "s:map", "type": "map", "status": "ready", "full_bleed": True}],
        "windows": [
            {
                "id": "w:research:pi5",
                "type": "research",
                "title": "Raspberry Pi 5",
                "status": "ready",
                "minimized": False,
                "focused": True,
                "source": "WEB / searxng",
            }
        ],
        "layers": {
            "aircraft": {
                "requested": True,
                "effective": True,
                "readiness": "ready",
                "count": 14,
                "source": "LIVE / opensky",
                "observed_at": 1796600000.0,
            }
        },
        "camera": {
            "lat": 5.85,
            "lon": -55.20,
            "zoom": 11,
            "pitch": 0,
            "bearing": 0,
            "mode": "2d",
            "effective_mode": "2d",
        },
        "profile": {"theme": "jarvis", "persona": "jarvis", "voice_id": "am_onyx"},
        "jobs": [],
        "capabilities": ["ui", "vision"],
        "observed_at": 1796600000.9,
    }
    assert check(schema("ui-state.v1.schema.json"), snapshot) == []
    # F09: a zero count is only truthful with a readiness that says so.
    broken = json.loads(json.dumps(snapshot))
    del broken["layers"]["aircraft"]["readiness"]
    assert check(schema("ui-state.v1.schema.json"), broken)
