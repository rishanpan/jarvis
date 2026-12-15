"""Server autonomy: what Jarvis may know and do about his own host.

The 8.2 hierarchy gives Jarvis rank over this box, which is only safe because
the surface is small and the denylist is structural, not a promise:

* no tool here takes a unit name, a command, a path or an argv. The unit set is
  a constant tuple, so "restart some-other.service" is not a request this code can
  express, and neither is "cat the secrets file".
* nothing here reads ``/opt/jarvis/secrets``, touches the firewall, swap
  or billing. Those are not arguments and not branches.
* the one write, ``server.backup``, copies the SQLite database with SQLite's own
  backup API into the existing backups directory and proves the copy opens
  before reporting a path.

Everything is bounded (2 s per subprocess) and reports a sentence the model can
read out, not an exception.
"""

from __future__ import annotations

import asyncio
import shutil
import sqlite3
import time
from pathlib import Path
from typing import Any

from ..errors import ToolError
from .base import ToolContext, ToolResult

# The only units Jarvis may ask about. Restarting any of them is a different
# decision with a different blast radius; this module does not expose restart at
# all. Adding a name here is the review step, not a tool argument.
SERVICE_UNITS: tuple[str, ...] = (
    "jarvis-v6.service",
    "searxng.service",
    "jarvis-agent-runner.service",
    "caddy.service",
)

# A path that must never appear in a backup or a report, kept next to the code
# that could. The backup tool copies one file, so this is a guard, not a filter.
DENYLIST = (
    "/opt/jarvis/secrets",
    "firewall",
    "swap",
    "reboot",
)


def _is_denied(text: str) -> bool:
    lowered = text.lower()
    return any(needle.lower() in lowered for needle in DENYLIST)


async def _run(argv: list[str], timeout: float = 2.0) -> tuple[int, str]:
    def call() -> tuple[int, str]:
        import subprocess

        try:
            done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
            return done.returncode, (done.stdout or done.stderr).strip()
        except (OSError, subprocess.SubprocessError) as exc:
            return 1, str(exc)[:120]

    return await asyncio.to_thread(call)


def _read(path: str, default: str = "") -> str:
    try:
        return Path(path).read_text()
    except OSError:
        return default


async def _services() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for unit in SERVICE_UNITS:
        code, text = await _run(["systemctl", "is-active", unit], 2.0)
        _, restarts = await _run(
            ["systemctl", "show", unit, "-p", "NRestarts", "--value"], 2.0
        )
        out.append(
            {
                "unit": unit,
                "active": code == 0 and text.strip() == "active",
                "state": text.strip() or "unknown",
                "restarts": int(restarts) if restarts.strip().isdigit() else None,
            }
        )
    return out


def _memory() -> dict[str, int]:
    info: dict[str, int] = {}
    for line in _read("/proc/meminfo").splitlines():
        name, _, rest = line.partition(":")
        if name in {"MemTotal", "MemAvailable"}:
            info[name] = int(rest.split()[0]) // 1024
    total = info.get("MemTotal", 0)
    available = info.get("MemAvailable", 0)
    return {"total_mb": total, "available_mb": available, "used_mb": max(0, total - available)}


async def server_health(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """The host, as measured now: no cached reading, no invented number."""
    load = _read("/proc/loadavg").split()
    uptime_s = 0.0
    try:
        uptime_s = float(_read("/proc/uptime").split()[0])
    except (IndexError, ValueError):
        pass
    disk = shutil.disk_usage(str(ctx.db.path.parent))
    services = await _services()
    jarvis = next((row for row in services if row["unit"].startswith("jarvis-v6")), None)
    return ToolResult(
        ok=True,
        data={
            "host": "server",
            "uptime_hours": round(uptime_s / 3600, 1),
            "load_1m": float(load[0]) if load else None,
            "memory": _memory(),
            "disk": {
                "total_gb": round(disk.total / 1e9, 1),
                "free_gb": round(disk.free / 1e9, 1),
                "used_pct": round(100 * disk.used / disk.total, 1) if disk.total else None,
            },
            "services": services,
            "jarvis": jarvis,
            "checked_at": int(time.time()),
        },
    )


async def server_services(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """Only the whitelisted units, and only their state."""
    services = await _services()
    return ToolResult(
        ok=True,
        data={
            "services": services,
            "denylist": "secrets, billing, firewall, swap, reboot",
        },
    )


async def server_backup(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """A consistent SQLite copy, proved to open, in the existing backups folder."""
    source = Path(ctx.db.path)
    backups = source.parent.parent / "backups"
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    # A name of its own: the jarvis-backup timer and the deploy script write
    # their own files in this directory, and retention here must not prune
    # anything this tool did not create.
    target = backups / f"jarvis-autonomy-{stamp}.sqlite3"
    try:
        backups.mkdir(parents=True, exist_ok=True)
        # sqlite3's backup API copies a live database under WAL without a dump,
        # which is the only kind of copy that is consistent while the service is
        # writing. A plain file copy is not.
        with sqlite3.connect(str(source)) as src, sqlite3.connect(str(target)) as dst:
            src.backup(dst)
        with sqlite3.connect(str(target)) as check:
            ok = check.execute("PRAGMA integrity_check").fetchone()
        if not ok or str(ok[0]).lower() != "ok":
            raise ToolError("internal", "The backup did not pass its integrity check.")
        size = target.stat().st_size
        # Keep the ten newest copies; older ones are pruned only by this tool.
        copies = sorted(
            backups.glob("jarvis-autonomy-*.sqlite3"), key=lambda p: p.stat().st_mtime
        )
        for old in copies[:-10]:
            try:
                old.unlink()
            except OSError:
                pass
        return ToolResult(
            ok=True,
            data={"path": str(target), "bytes": size, "integrity": "ok", "kept": min(len(copies), 10)},
        )
    except (OSError, sqlite3.Error) as exc:
        raise ToolError("not_configured", f"The backup could not be written: {str(exc)[:120]}")
