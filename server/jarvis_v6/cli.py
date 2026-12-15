"""Operator CLI. Everything a human runs by hand, in one place.

    python -m jarvis_v6.cli pair --name "Rishan desktop"
    python -m jarvis_v6.cli devices
    python -m jarvis_v6.cli revoke <device_id>
    python -m jarvis_v6.cli tools
    python -m jarvis_v6.cli backup [--dest PATH]
    python -m jarvis_v6.cli verify
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

from .auth import AuthService
from .config import BUILD_VERSION, load_settings
from .db import Database
from .tools import build_registry


def _context():
    settings = load_settings()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    db = Database(settings.db_path)
    return settings, db, AuthService(db, settings)


def cmd_pair(args: argparse.Namespace) -> int:
    settings, db, auth = _context()
    code, expires = auth.start_pairing()
    print(f"pairing code: {code}")
    print(f"expires in {int(expires - time.time())} seconds")
    print(f"device name will be recorded at pairing time; suggested: {args.name}")
    db.close()
    return 0


def cmd_devices(args: argparse.Namespace) -> int:
    settings, db, _ = _context()
    rows = db.list_devices()
    if not rows:
        print("no devices paired yet")
    for row in rows:
        seen = time.strftime("%Y-%m-%d %H:%M", time.localtime(row["last_seen"] or row["created"]))
        state = "revoked" if row["revoked"] else "active"
        print(f"{row['id']:<24} {row['platform']:<10} {state:<8} {seen}  {row['name']}")
    db.close()
    return 0


def cmd_revoke(args: argparse.Namespace) -> int:
    _, db, _ = _context()
    db.revoke_device(args.device_id)
    print(f"revoked {args.device_id}")
    db.close()
    return 0


def cmd_tools(args: argparse.Namespace) -> int:
    registry = build_registry()
    for entry in registry.entries():
        marker = "client" if entry["class"] == "client" else "server"
        side = "side-effect" if entry["side_effecting"] else ""
        print(f"{entry['name']:<20} {marker:<7} {entry['timeout_s']:>5}s  {side:<12} {entry['description'][:60]}")
    return 0


def cmd_backup(args: argparse.Namespace) -> int:
    settings, db, _ = _context()
    stamp = time.strftime("%Y%m%dT%H%M%S")
    dest = Path(args.dest) if args.dest else settings.data_dir / "backups"
    dest.mkdir(parents=True, exist_ok=True)
    raw = dest / f"jarvis-{stamp}.sqlite3"
    db.backup_to(raw)
    db.close()
    compressed = raw.with_suffix(".sqlite3.zst")
    try:
        subprocess.run(["zstd", "-q", "-f", "-19", str(raw)], check=True)
        raw.unlink(missing_ok=True)
        final = compressed
    except (FileNotFoundError, subprocess.CalledProcessError):
        final = raw
    print(final)
    return 0


def cmd_prune(args: argparse.Namespace) -> int:
    """Apply the retention ladder to a backup directory. Prints what it deletes."""
    from .backups import BackupFile, parse_stamp, select_backups_to_delete

    directory = Path(args.dir)
    if not directory.is_dir():
        print(f"no backup directory at {directory}")
        return 0
    now = time.time()
    files = []
    for path in directory.iterdir():
        if not path.is_file():
            continue
        stamp = parse_stamp(path.name)
        if stamp is None:
            continue
        files.append(BackupFile(str(path), now - stamp, path.stat().st_size))
    doomed = select_backups_to_delete(files, now)
    for target in doomed:
        Path(target).unlink(missing_ok=True)
        print(f"pruned: {target}")
    kept = len(files) - len(doomed)
    total = sum(item.size for item in files if item.path not in doomed)
    print(f"kept {kept} backups, {total / 1024 / 1024:.1f} MiB")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    """Read-only self-check: registry validation, DB integrity, schema shape."""
    settings, db, _ = _context()
    registry = build_registry()
    problems: list[str] = []
    for spec in registry.specs():
        if spec.input_schema.get("type") != "object":
            problems.append(f"{spec.name}: input schema is not an object")
        for name in ("description", "handler"):
            if not getattr(spec, name):
                problems.append(f"{spec.name}: missing {name}")
        if spec.side_effecting and not spec.idempotent:
            problems.append(f"{spec.name}: side-effecting but not idempotent")
    integrity = db.one("PRAGMA integrity_check")
    report = {
        "build": BUILD_VERSION,
        "db": str(settings.db_path),
        "integrity": integrity[0] if integrity else "unknown",
        "tools": len(registry.names()),
        "problems": problems,
        "facts": len(db.list_facts(limit=1000)),
        "devices": len(db.list_devices()),
    }
    db.close()
    print(json.dumps(report, indent=2))
    return 1 if problems else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="jarvis-v6", description="Jarvis v6 operator commands")
    sub = parser.add_subparsers(dest="command", required=True)

    pair = sub.add_parser("pair", help="mint a one-time pairing code")
    pair.add_argument("--name", default="new device")
    pair.set_defaults(func=cmd_pair)

    devices = sub.add_parser("devices", help="list paired devices")
    devices.set_defaults(func=cmd_devices)

    revoke = sub.add_parser("revoke", help="revoke a device and its tokens")
    revoke.add_argument("device_id")
    revoke.set_defaults(func=cmd_revoke)

    tools = sub.add_parser("tools", help="print the tool registry")
    tools.set_defaults(func=cmd_tools)

    backup = sub.add_parser("backup", help="hot backup of the SQLite database")
    backup.add_argument("--dest")
    backup.set_defaults(func=cmd_backup)

    prune = sub.add_parser("prune", help="apply backup retention")
    prune.add_argument("--dir", required=True)
    prune.set_defaults(func=cmd_prune)

    verify = sub.add_parser("verify", help="read-only health check")
    verify.set_defaults(func=cmd_verify)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
