#!/usr/bin/env bash
# Build Jarvis-Setup-<version>-x64.exe on this Linux box, with no root.
# Requires: rustup (stable, x86_64-pc-windows-msvc target), cargo-xwin,
# node (for the Tauri CLI), and the apt packages nsis/lld/llvm/clang
# documented in docs/setup.md.
set -euo pipefail

export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$HOME/.local/node/bin:$PATH"
export CARGO_BUILD_JOBS="${CARGO_BUILD_JOBS:-2}"
# The Tauri CLI asks pkg-config for the Linux appindicator even when it is
# bundling NSIS for Windows. This box has no pkg-config, so ~/.local/bin/pkg-config
# answers that one query; without it the CLI panics ("Can't detect any
# appindicator library") *after* a successful compile.
export TAURI_LINUX_AYATANA_APPINDICATOR=/usr/lib/x86_64-linux-gnu/libayatana-appindicator3.so.1

ROOT="$(cd "$(dirname "$0")/.." && pwd)"

preflight() {
  local missing=0
  for cmd in cargo-xwin rustc cargo node npx makensis lld-link llvm-lib clang; do
    if ! command -v "$cmd" >/dev/null; then
      echo "[preflight] MISSING: $cmd"
      missing=$((missing + 1))
    fi
  done
  if ! rustup target list --installed 2>/dev/null | grep -q x86_64-pc-windows-msvc; then
    echo "[preflight] MISSING: rustup target x86_64-pc-windows-msvc"
    missing=$((missing + 1))
  fi
  [ "$missing" -eq 0 ] && echo "[preflight] toolchain complete"
  return "$missing"
}

if [ "${1:-}" = "--check" ]; then
  preflight
  exit $?
fi
preflight || { echo "[build] fix the toolchain first (see docs/setup.md)"; exit 1; }
SECRETS="${JARVIS_DEVICE_JSON:-$ROOT/secrets/device.json}"
RES="$ROOT/src-tauri/resources/device.json"

cd "$ROOT"

# 1. Seal the device token into the build, or ship without one.
mkdir -p "$(dirname "$RES")"
if [ -f "$SECRETS" ]; then
  install -m 600 "$SECRETS" "$RES"
  echo "[build] device token sealed from secrets/device.json"
else
  echo '{}' > "$RES"
  echo "[build] WARNING: no secrets/device.json; the app will start unpaired"
fi

# 2. Stage the frontend. `frontendDist` points at this copy, not at ../ui, so
#    test-only pages stay in the repo and out of the installer. tools/ is dev
#    tooling and the qa fixtures are not app content either.
python3 - <<'STAGE'
import pathlib, shutil
src = pathlib.Path("ui")
dst = pathlib.Path("src-tauri/frontend")
EXCLUDE_DIRS = {"tests", "tools", "qa-fixtures", "__pycache__", "v110-baseline"}
EXCLUDE_FILES = {"livetest.html", "selftest.html"}
if dst.exists():
    shutil.rmtree(dst)
def ignore(dirpath, names):
    out = {n for n in names if n in EXCLUDE_DIRS or n in EXCLUDE_FILES or n.endswith(".pyc")}
    # Any page other than the app's own root index.html is a dev artefact: the
    # voice harnesses were only the ones we knew about. This makes the rule
    # complete instead of a list that grows one file at a time.
    for n in names:
        if n.endswith(".html") and n != "index.html":
            out.add(n)
    return out
shutil.copytree(src, dst, ignore=ignore)
missing = dst / "index.html"
assert missing.exists(), "staged frontend has no index.html"
for banned in {"selftest.html", "livetest.html"}:
    for hit in dst.rglob(banned):
        raise SystemExit(f"refusing to build: {hit} is in the packaged tree")
# Advisory: count demo/mock occurrences that could reach a user. Comments and
# huge base64 data lines are skipped, because a base64 blob matching "demo" is
# a false positive and a comment saying "nothing is labelled Demo" is not a hit.
suspicious = []
for f in list(dst.rglob("*.html")) + list(dst.rglob("*.js")):
    if "vendor" in f.parts:
        continue
    for n, line in enumerate(f.read_text(errors="ignore").splitlines(), 1):
        if len(line) > 300:
            continue
        st = line.strip()
        if st.startswith("//") or st.startswith("*") or st.startswith("/*"):
            continue
        low = line.lower()
        if "demo" in low or "mock" in low:
            suspicious.append(f"{f.relative_to(dst)}:{n}: {st[:100]}")
print(f"[stage] frontend staged: {sum(1 for _ in dst.rglob('*') if _.is_file())} files")
if suspicious:
    print(f"[stage] {len(suspicious)} demo/mock line(s) to eyeball (not fatal):")
    for line in suspicious[:6]:
        print("        " + line)
else:
    print("[stage] no demo/mock text in the packaged UI")
STAGE

# 2b. JS deps (only the Tauri CLI; the frontend itself is static).
if [ ! -x node_modules/.bin/tauri ]; then
  npm install --no-audit --no-fund --loglevel=error
fi

# 2c. Assert the Windows dependency graph really uses Schannel. `cargo tree`
# without --target answers for the HOST graph, where rustls is kept on purpose so
# the bridge tests build without OpenSSL; that is the query that made this look
# wrong twice. A feature-unification change elsewhere could still flip the
# windows graph, so fail the build rather than ship a silent regression.
echo "[tls] checking the windows-msvc dependency graph"
# No `-i reqwest`: there are two reqwest versions in this graph (ours is 0.12,
# something pulls 0.13), so a bare `-i reqwest` is ambiguous and prints nothing.
TLS_TREE="$(cd src-tauri && cargo tree --target x86_64-pc-windows-msvc -e features 2>/dev/null || true)"
# Match with [[ ]] rather than `printf | grep -q`: grep -q exits at the first
# match, printf gets SIGPIPE, and with `set -o pipefail` the pipeline reports
# failure *because the match succeeded*. That false negative failed a build once.
if [[ "$TLS_TREE" != *'reqwest feature "native-tls"'* ]]; then
  echo "[tls] FAIL: native-tls is not enabled for the windows target" >&2
  exit 1
fi
if [[ "$TLS_TREE" == *'reqwest feature "rustls'* ]]; then
  echo "[tls] FAIL: rustls is enabled on the windows target; something enabled it" >&2
  exit 1
fi
echo "[tls] windows graph: native-tls (Schannel), no rustls"

# 2d. Signing key for the updater artefact. It lives in desktop/secrets/ (gitignored,
# 0600); without it the bundler cannot produce a signed .nsis.zip and the
# app would have nothing it is allowed to install.
if [ -f "$ROOT/secrets/updater.key" ]; then
  export TAURI_SIGNING_PRIVATE_KEY
  TAURI_SIGNING_PRIVATE_KEY="$(cat "$ROOT/secrets/updater.key")"
  export TAURI_SIGNING_PRIVATE_KEY_PASSWORD=""
  echo "[build] updater signing key present; update artefact will be signed"
else
  echo "[build] WARNING: no updater key; the update artefact will be unsigned and unusable"
fi

# 3. Compile + bundle NSIS for Windows.
nice -n 10 npx tauri build \
  --runner cargo-xwin \
  --target x86_64-pc-windows-msvc \
  --bundles nsis \
  --verbose

# 4. Stage the artifact with a checksum.
VERSION="$(node -p "require('./package.json').version")"
OUT="$ROOT/src-tauri/target/x86_64-pc-windows-msvc/release/bundle/nsis"
ART="$OUT/Jarvis_${VERSION}_x64-setup.exe"
SIG="$ART.sig"
REL="${JARVIS_RELEASE_DIR:-$ROOT/release}"
mkdir -p "$REL"
# Refuse to stage a package whose versions disagree, or to replace an already staged
# installer with different bytes. Both happened on 14 December, in different forms.
python3 "$ROOT/scripts/check-stage.py" \
  --version "$VERSION" --art "$ART" --rel "$REL" \
  --package-json "$ROOT/package.json" \
  --tauri-conf "$ROOT/src-tauri/tauri.conf.json" \
  --cargo-toml "$ROOT/src-tauri/Cargo.toml" \
  --cargo-lock "$ROOT/src-tauri/Cargo.lock" \
  ${JARVIS_REPLACE_EXISTING:+--replace} || exit 1
cp "$ART" "$REL/Jarvis-Setup-${VERSION}-x64.exe"
# The updater signature must travel with the exe it signs. Staging only the exe
# left the previous build's .sig beside a new installer: 17,293,178
# bytes of 05:51 build with a 01:37 signature, so the pair verified on nothing.
# Copy it, and refuse to stage a pair whose trusted comment is older than the exe.
if [ ! -f "$SIG" ]; then
  echo "[build] FAILED: the bundler wrote no .sig for $ART; staging it would ship an unsigned updater artefact"
  exit 1
fi
cp "$SIG" "$REL/Jarvis-Setup-${VERSION}-x64.exe.sig"
python3 - "$REL/Jarvis-Setup-${VERSION}-x64.exe" "$REL/Jarvis-Setup-${VERSION}-x64.exe.sig" "$ROOT/src-tauri/tauri.conf.json" <<'CHECK'
import base64, json, os, re, subprocess, sys, tempfile

exe, sig, conf = sys.argv[1:4]
raw = base64.b64decode(open(sig).read().strip())
text = raw.decode("utf-8", "replace")
stamp = int(re.search(r"timestamp:(\d+)", text).group(1))
# A signature is only worth what it proves. The bundler signs the updater artefact and
# writes the installer a moment later, so comparing the trusted comment with the exe's
# mtime calls a good pair stale (three seconds was enough to stop a build). Verify the
# signature against the updater key in tauri.conf.json instead; fall back to the clock
# only when minisign is unavailable, and say that the check is weaker.
key = base64.b64decode(json.load(open(conf))["plugins"]["updater"]["pubkey"])
with tempfile.TemporaryDirectory() as tmp:
    sig_path = os.path.join(tmp, "sig")
    key_path = os.path.join(tmp, "key")
    open(sig_path, "wb").write(raw)
    open(key_path, "wb").write(key)
    try:
        result = subprocess.run(["minisign", "-V", "-p", key_path, "-x", sig_path, "-m", exe],
                                capture_output=True, text=True)
    except FileNotFoundError:
        result = None

if result is not None:
    if result.returncode != 0:
        sys.exit(f"[build] FAILED: {sig} does not verify against {exe}: {(result.stderr or result.stdout).strip()}")
    print(f"[build] signature verified against the updater key (timestamp {stamp})")
else:
    mtime = int(os.path.getmtime(exe))
    if stamp + 120 < mtime:
        sys.exit(f"[build] FAILED: {sig} was made {mtime - stamp}s before {exe} and no verifier is installed; it signs another build")
    print(f"[build] minisign not installed: only the timestamp ({stamp}) could be checked, not the signature")
CHECK
# One checksum file per release line, plus an aggregate that still describes the
# earlier installers sitting in this folder. Writing only the newest build into
# SHA256SUMS silently undid the record for a package that is still downloadable.
( cd "$REL" && sha256sum "Jarvis-Setup-${VERSION}-x64.exe" > "SHA256SUMS-${VERSION}.txt" )
( cd "$REL" && sha256sum Jarvis-Setup-*-x64.exe > SHA256SUMS )
echo "[build] staged $REL/Jarvis-Setup-${VERSION}-x64.exe (+ .sig)"
