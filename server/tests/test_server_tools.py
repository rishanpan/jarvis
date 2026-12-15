"""V8.2 server autonomy: a small surface, and a denylist that is structure.

The hierarchy gives Jarvis control over its own host. The tests that matter
are the ones proving what the tools *cannot* express: no unit argument, no path
argument, no argv, and no route to the secrets directory, the firewall, swap,
reboot or billing.
"""

from __future__ import annotations

import sqlite3

import pytest

from jarvis_v6.tools import ToolContext, build_registry
from jarvis_v6.tools import server_tools


def make_ctx(db, upstream) -> ToolContext:
    return ToolContext(
        db=db,
        upstream=upstream,
        device_id="dev_test",
        session_id="sess_test",
        turn_id="turn_test",
    )


def test_the_tools_are_registered(registry) -> None:
    names = {spec.name for spec in registry.specs()}
    assert {"server.health", "server.services", "server.backup"} <= names


def test_no_tool_accepts_a_unit_command_or_path(registry) -> None:
    """The denylist is structural: there is no argument that names a target."""
    for name in ("server.health", "server.services", "server.backup"):
        spec = registry.resolve(name)
        assert spec is not None
        schema = spec.input_schema
        assert schema["type"] == "object"
        assert schema["properties"] == {}
        assert schema["additionalProperties"] is False


def test_every_denylisted_thing_is_absent_from_the_code() -> None:
    # Read as source, not as a promise: the constants are the review surface.
    assert "reboot" in server_tools.DENYLIST
    assert not any("/opt/jarvis/secrets" == unit for unit in server_tools.SERVICE_UNITS)
    assert all(unit.endswith(".service") for unit in server_tools.SERVICE_UNITS)


@pytest.mark.asyncio
async def test_health_reports_measured_values(db, upstream) -> None:
    result = await server_tools.server_health({}, make_ctx(db, upstream))
    assert result.ok
    data = result.data
    assert data["host"] == "server"
    assert isinstance(data["memory"]["total_mb"], int)
    assert data["memory"]["total_mb"] > 0
    assert data["disk"]["free_gb"] > 0
    assert {row["unit"] for row in data["services"]} == set(server_tools.SERVICE_UNITS)


@pytest.mark.asyncio
async def test_backup_is_a_real_database_and_opens(db, upstream) -> None:
    db.execute("INSERT INTO meta(key,value) VALUES('backup-marker','yes')")
    result = await server_tools.server_backup({}, make_ctx(db, upstream))
    assert result.ok, result.error
    path = result.data["path"]
    with sqlite3.connect(path) as copy:
        row = copy.execute("SELECT value FROM meta WHERE key='backup-marker'").fetchone()
    assert row and row[0] == "yes"
    assert result.data["integrity"] == "ok"


@pytest.mark.asyncio
async def test_backups_are_pruned_to_ten(db, upstream) -> None:
    for _ in range(12):
        await server_tools.server_backup({}, make_ctx(db, upstream))
    backups = sorted((db.path.parent.parent / "backups").glob("jarvis-*.sqlite3"))
    assert len(backups) <= 10
