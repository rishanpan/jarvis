#!/usr/bin/env python3
"""Refuse to stage a package whose versions disagree, or that replaces one with different bytes.

Two things bit us on 14 December, in different forms:

* The 8.2.1 line started life as a rebuild of 8.2.0. A bundle that says 8.2.0 while the
  source says 8.2.1 (or the reverse) is how a package ends up overwriting the installer a
  board is measuring. Every place that carries a version must agree before anything is
  copied into the release folder.
* A release file that is already staged was silently replaced by the next build. Anyone who
  downloaded it is then holding bytes that no longer match the name, and a checksum written
  earlier describes a file nobody can fetch.

Both are refusals with a stated reason, not warnings: the release folder is what other
people measure.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path


def die(message: str) -> "SystemExit":
    print(f"[build] FAILED: {message}", file=sys.stderr)
    return SystemExit(1)


def read_versions(args) -> dict[str, str]:
    versions = {}
    if args.package_json:
        versions["package.json"] = json.loads(Path(args.package_json).read_text())["version"]
    if args.tauri_conf:
        versions["tauri.conf.json"] = json.loads(Path(args.tauri_conf).read_text())["version"]
    if args.cargo_toml:
        text = Path(args.cargo_toml).read_text()
        match = re.search(r'^version\s*=\s*"([^"]+)"', text, re.MULTILINE)
        if match:
            versions["Cargo.toml"] = match.group(1)
    if args.cargo_lock:
        text = Path(args.cargo_lock).read_text()
        match = re.search(r'^name\s*=\s*"jarvis"\s*\nversion\s*=\s*"([^"]+)"', text, re.MULTILINE)
        if match:
            versions["Cargo.lock"] = match.group(1)
    return versions


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--version", required=True, help="the version the build is staging")
    parser.add_argument("--art", required=True, help="the bundle the bundler just wrote")
    parser.add_argument("--rel", required=True, help="the release folder")
    parser.add_argument("--package-json")
    parser.add_argument("--tauri-conf")
    parser.add_argument("--cargo-toml")
    parser.add_argument("--cargo-lock")
    parser.add_argument("--replace", action="store_true",
                        help="allow replacing an already staged file with different bytes")
    args = parser.parse_args()

    art = Path(args.art)
    if not art.is_file():
        raise die(f"the bundler wrote no {art}")

    # 1. Every version in the tree must be the version being staged. A stale
    #    tauri.conf.json ships a bundle named after the wrong release.
    versions = read_versions(args)
    disagree = {name: value for name, value in versions.items() if value != args.version}
    if disagree:
        detail = ", ".join(f"{name}={value}" for name, value in disagree.items())
        raise die(f"staging {args.version} but {detail}; bump every version together")

    # 2. The artifact's own name has to carry that version too, or the exe and the
    #    folder disagree about what it is.
    expected = f"Jarvis_{args.version}_x64-setup.exe"
    if art.name != expected:
        raise die(f"the bundle is {art.name}, expected {expected} for version {args.version}")

    # 3. Never silently replace a staged installer with different bytes.
    rel = Path(args.rel)
    dest = rel / f"Jarvis-Setup-{args.version}-x64.exe"
    if dest.is_file() and not args.replace:
        old, new = sha256(dest), sha256(art)
        if old != new:
            raise die(
                f"{dest} already exists with different bytes "
                f"(staged {old[:16]}…, this build {new[:16]}…); move it aside or pass --replace"
            )
        print(f"[build] {dest.name} already staged with identical bytes; nothing to replace")

    print(f"[build] version {args.version} agrees across {', '.join(sorted(versions)) or 'no manifests'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
