"""V8.2 integrations: one honest source for "connected" and "needs a credential"."""

from __future__ import annotations

import pytest

from jarvis_v6.tools import ToolContext, build_registry
from jarvis_v6.tools.providers import integrations_status, provider_states


def ctx(db, upstream, settings):
    return ToolContext(
        db=db,
        upstream=upstream,
        device_id="dev_test",
        session_id="sess_test",
        turn_id="turn_test",
        settings=settings,
    )


@pytest.mark.asyncio
async def test_the_tool_reports_the_same_states_as_the_capability_endpoint(db, upstream, settings):
    result = await integrations_status({}, ctx(db, upstream, settings))
    assert result.ok
    assert result.data["providers"] == provider_states(settings)
    missing = {item["id"] for item in result.data["missing"]}
    assert {"drive", "calendar", "spotify"} <= missing
    assert "news" in result.data["ready"]


def test_the_tool_is_registered(registry) -> None:
    assert registry.resolve("integrations.status") is not None


def test_the_capability_endpoint_honours_the_contract(client) -> None:
    from test_api import auth_headers, pair_and_token

    _, token = pair_and_token(client)
    response = client.get("/v1/capabilities", headers=auth_headers(token))
    assert response.status_code == 200
    body = response.json()
    assert set(body) >= {"revision", "server", "devices", "providers"}
    assert isinstance(body["revision"], int)
    assert {item["id"] for item in body["providers"]} == {"drive", "calendar", "spotify", "news"}
    assert all(item["status"] in {"ready", "unconfigured", "degraded", "unavailable"} for item in body["providers"])
