#!/usr/bin/env bash
# Hot backup: the sqlite3 backup API (this box has no `sqlite3` CLI), zstd, and
# the retention ladder. Runs every fifteen minutes under jarvis-backup.timer.
#
#   ./backup.sh [destination]
#
# Deliberately narrow: it reads only the live database and writes only under the
# destination. Nothing outside the Jarvis prefix is in scope, so a mistake here cannot
# touch the bots' data.
set -euo pipefail

PREFIX="${JARVIS_PREFIX:-/opt/jarvis}"
DATA="${JARVIS_DATA_DIR:-$PREFIX/data}"
DEST="${1:-${JARVIS_BACKUP_DIR:-$PREFIX/backups}}"

install -d -m 0750 "$DEST"

stamp=$(date -u +%Y%m%dT%H%M%SZ)
raw="$DEST/jarvis-$stamp.sqlite3"

integrity=$("$PREFIX/.venv/bin/python" - "$DATA/jarvis.sqlite3" "$raw" <<'PY'
import sqlite3, sys
source, target = sys.argv[1], sys.argv[2]
with sqlite3.connect(source) as src, sqlite3.connect(target) as dst:
    src.backup(dst)
    print(dst.execute("PRAGMA integrity_check").fetchone()[0])
PY
)

if [[ "$integrity" != "ok" ]]; then
  rm -f "$raw"
  echo "backup FAILED: integrity_check said '$integrity'" >&2
  exit 1
fi

if command -v zstd >/dev/null; then
  zstd -q -f -19 "$raw"
  rm -f "$raw"
  final="$raw.zst"
else
  final="$raw"
fi
echo "backup: $final ($(du -h "$final" | cut -f1))"

# Retention is a pure, tested function (server/jarvis_v6/backups.py): keep all
# of the last day, hourly for a week, daily for a month, then delete.
"$PREFIX/.venv/bin/python" -m jarvis_v6.cli prune --dir "$DEST"
