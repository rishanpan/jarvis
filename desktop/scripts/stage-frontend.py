#!/usr/bin/env python3
"""Copy ui/ into src-tauri/frontend, the tree that actually gets packaged.

`frontendDist` points at this copy, not at ui/, so anything test-only can stay in
the repo without shipping. Run by build-windows.sh and by CI before `tauri build`.

Rules, deliberately blunt:
  * only the app's own root index.html is a page; every other *.html is a dev
    harness and is dropped (livetest.html and selftest.html were only the ones we
    knew about).
  * tests/, tools/, qa-fixtures/ and v110-baseline/ are not app content.
  * a banned file that survives is a hard failure, not a warning.
  * demo/mock text is reported so a reader can eyeball it; comments and base64
    blobs are skipped because they produce noise, not signal.

v110-baseline/ is the read-only 7.0.1 archive from 8.0 section 12.1: it is the
old UI kept for comparison, so it still contains 7.0.1's demo copy and would ship
400 KB of a second app inside the installer. It is excluded here, and the QA
suite's banned-word scan (spec 07) reads the packaged tree, which is why shipping
it turned run 48166372156's acceptance suite red.

`--check` proves that precondition on Linux, in a temporary copy, without a
Windows runner: it stages, then runs the same scan spec 07 runs and exits 1 on a
hit. `local-check.js` calls it, so a banned word now fails the cheap gate.
"""

from __future__ import annotations

import pathlib
import re
import shutil
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
SRC = ROOT / "ui"
DST = ROOT / "src-tauri" / "frontend"

EXCLUDE_DIRS = {"tests", "tools", "qa-fixtures", "__pycache__", "v110-baseline"}
EXCLUDE_FILES = {"livetest.html", "selftest.html"}


def ignore(_dirpath: str, names: list[str]) -> set[str]:
    out = {n for n in names if n in EXCLUDE_DIRS or n in EXCLUDE_FILES or n.endswith(".pyc")}
    for name in names:
        if name.endswith(".html") and name != "index.html":
            out.add(name)
    return out


# The same list spec 07-strings.js applies to the packaged tree, kept in one
# place per language because a Python stager cannot import a JS spec. If one
# changes, change both: local-check.js fails loudly if the lists drift.
BANNED = [
    r"demo\b", r"\bmock\b", r"\blauncher\b", r"START JARVIS",
    r"REFERENCE PREVIEW", r"Use launcher", r"sample data", r"placeholder image",
]
SKIP_SCAN_DIRS = {"vendor", "node_modules", "target", ".git"}
SKIP_SCAN_FILES = {"selftest.html", "livetest.html"}


def scan_banned(root: pathlib.Path) -> list[str]:
    """Raw text scan, exactly the way spec 07 does it: comments count, because a
    word in the bundle is a word I can find in devtools."""
    hits: list[str] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in {".html", ".js", ".css", ".json"}:
            continue
        if any(part in SKIP_SCAN_DIRS for part in path.relative_to(root).parts):
            continue
        if path.name in SKIP_SCAN_FILES:
            continue
        text = path.read_text(errors="ignore")
        for pattern in BANNED:
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                hits.append(f"{path.relative_to(root)}: {match.group(0)}")
    return hits


def check() -> int:
    """Stage into a throwaway copy and scan it, so the Windows suite's
    precondition is proven on Linux in seconds instead of 30 minutes."""
    with tempfile.TemporaryDirectory() as tmp:
        target = pathlib.Path(tmp) / "frontend"
        shutil.copytree(SRC, target, ignore=ignore)
        hits = scan_banned(target)
        files = sum(1 for p in target.rglob("*") if p.is_file())
        if hits:
            print(f"[stage] {len(hits)} banned word(s) in the packaged tree ({files} files):", file=sys.stderr)
            for hit in hits[:20]:
                print("        " + hit, file=sys.stderr)
            print("[stage] spec 07 would fail the Windows acceptance suite on this", file=sys.stderr)
            return 1
        print(f"[stage] packaged tree is clean: {files} files, 0 banned words")
        return 0


def main() -> int:
    if "--check" in sys.argv[1:]:
        return check()
    if DST.exists():
        shutil.rmtree(DST)
    if not (SRC / "index.html").exists():
        print(f"[stage] refusing: {SRC}/index.html is missing", file=sys.stderr)
        return 1
    shutil.copytree(SRC, DST, ignore=ignore)

    for banned in EXCLUDE_FILES:
        for hit in DST.rglob(banned):
            print(f"[stage] refusing to build: {hit} is in the packaged tree", file=sys.stderr)
            return 1

    files = sum(1 for p in DST.rglob("*") if p.is_file())
    suspicious = []
    for path in list(DST.rglob("*.html")) + list(DST.rglob("*.js")):
        if "vendor" in path.parts:
            continue
        for number, line in enumerate(path.read_text(errors="ignore").splitlines(), 1):
            if len(line) > 300:
                continue
            stripped = line.strip()
            if stripped.startswith(("//", "*", "/*")):
                continue
            low = line.lower()
            if "demo" in low or "mock" in low:
                suspicious.append(f"{path.relative_to(DST)}:{number}: {stripped[:100]}")

    print(f"[stage] frontend staged: {files} files")
    if suspicious:
        print(f"[stage] {len(suspicious)} demo/mock line(s) to eyeball (not fatal):")
        for line in suspicious[:6]:
            print("        " + line)
    else:
        print("[stage] no demo/mock text in the packaged UI")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
