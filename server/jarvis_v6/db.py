"""SQLite store: one file, WAL, synchronous=NORMAL, one writer lock.

Schema follows Section F §2.1 exactly, plus the tables the API needs
(tokens, pairing codes, usage ledger, seen command ids). Backup is the sqlite3
backup API, never `cp`, because the box has no `sqlite3` CLI.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS turns (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  TEXT NOT NULL,
    device_id   TEXT NOT NULL,
    role        TEXT NOT NULL CHECK (role IN ('user','assistant','system')),
    text        TEXT NOT NULL,
    ts          REAL NOT NULL,
    tokens      INTEGER NOT NULL DEFAULT 0,
    interrupted INTEGER NOT NULL DEFAULT 0,
    turn_id     TEXT
);
CREATE INDEX IF NOT EXISTS turns_session_ts ON turns(session_id, ts);
CREATE INDEX IF NOT EXISTS turns_ts ON turns(ts);

CREATE VIRTUAL TABLE IF NOT EXISTS turns_fts USING fts5(
    text, content='turns', content_rowid='id', tokenize='porter unicode61'
);
CREATE TRIGGER IF NOT EXISTS turns_ai AFTER INSERT ON turns BEGIN
    INSERT INTO turns_fts(rowid, text) VALUES (new.id, new.text);
END;
CREATE TRIGGER IF NOT EXISTS turns_ad AFTER DELETE ON turns BEGIN
    INSERT INTO turns_fts(turns_fts, rowid, text) VALUES('delete', old.id, old.text);
END;

CREATE TABLE IF NOT EXISTS facts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    key         TEXT NOT NULL UNIQUE,
    value       TEXT NOT NULL,
    source_turn TEXT,
    confidence  REAL NOT NULL DEFAULT 0.8,
    created     REAL NOT NULL,
    last_used   REAL,
    expires     REAL
);

CREATE TABLE IF NOT EXISTS tasks (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    title   TEXT NOT NULL,
    due     TEXT,
    state   TEXT NOT NULL DEFAULT 'open',
    created REAL NOT NULL,
    notes   TEXT
);

CREATE TABLE IF NOT EXISTS summaries (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  TEXT NOT NULL,
    upto_turn   INTEGER NOT NULL,
    text        TEXT NOT NULL,
    ts          REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS tool_calls (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    turn_id         TEXT NOT NULL,
    tool            TEXT NOT NULL,
    args_json       TEXT NOT NULL,
    ok              INTEGER NOT NULL,
    error_code      TEXT,
    ms              INTEGER NOT NULL,
    ts              REAL NOT NULL,
    idempotency_key TEXT UNIQUE
);
CREATE INDEX IF NOT EXISTS tool_calls_turn ON tool_calls(turn_id);

CREATE TABLE IF NOT EXISTS devices (
    id         TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    platform   TEXT NOT NULL DEFAULT 'unknown',
    created    REAL NOT NULL,
    last_seen  REAL,
    revoked    INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS tokens (
    id         TEXT PRIMARY KEY,
    device_id  TEXT NOT NULL,
    kind       TEXT NOT NULL CHECK (kind IN ('device','refresh')),
    hash       TEXT NOT NULL UNIQUE,
    scopes     TEXT NOT NULL DEFAULT '',
    created    REAL NOT NULL,
    expires    REAL,
    revoked    INTEGER NOT NULL DEFAULT 0,
    family     TEXT
);
CREATE INDEX IF NOT EXISTS tokens_device ON tokens(device_id);

CREATE TABLE IF NOT EXISTS pairing_codes (
    code       TEXT PRIMARY KEY,
    created    REAL NOT NULL,
    expires    REAL NOT NULL,
    used       INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS ws_tickets (
    id         TEXT PRIMARY KEY,
    device_id  TEXT NOT NULL,
    hash       TEXT NOT NULL UNIQUE,
    created    REAL NOT NULL,
    expires    REAL NOT NULL,
    used       INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS usage (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ts            REAL NOT NULL,
    device_id     TEXT NOT NULL,
    kind          TEXT NOT NULL,
    input_tokens  INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    characters    INTEGER NOT NULL DEFAULT 0,
    usd           REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS usage_ts ON usage(ts);

CREATE TABLE IF NOT EXISTS seen_commands (
    id         TEXT PRIMARY KEY,
    ts         REAL NOT NULL,
    response   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- v7.2: the Server tab. Every persona edit keeps a version (the last 20 survive),
-- and every admin write lands in `audit` before the caller is told it worked.
CREATE TABLE IF NOT EXISTS persona_versions (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    ts     REAL NOT NULL,
    text   TEXT NOT NULL,
    author TEXT NOT NULL DEFAULT '',
    note   TEXT
);
CREATE TABLE IF NOT EXISTS audit (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        REAL NOT NULL,
    device_id TEXT NOT NULL,
    action    TEXT NOT NULL,
    target    TEXT,
    detail    TEXT
);
CREATE INDEX IF NOT EXISTS audit_ts ON audit(ts);
"""


MONTH_SECONDS = 30 * 86400


def budget_window_start(now: Optional[float] = None) -> float:
    """Start of the rolling 30-day window the budget gate counts against.

    One definition, used by both the orchestrator's refusal check and the
    /v1/usage endpoint: if these disagreed, a client would happily report
    headroom on a month the server refuses to spend.
    """
    now = time.time() if now is None else now
    return now - (now % MONTH_SECONDS)


def local_midnight(now: Optional[float] = None) -> float:
    """Epoch seconds for local midnight today (DST-safe)."""
    now = time.time() if now is None else now
    lt = time.localtime(now)
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))


class Database:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.path), check_same_thread=False, isolation_level=None, timeout=10.0
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(SCHEMA)
            # v7.2 columns on an existing v6 database. Additive only: a live DB
            # with a year of memories must open without a dump and reload.
            self.ensure_column("facts", "pinned", "INTEGER NOT NULL DEFAULT 0")
            self.ensure_column("facts", "updated", "REAL")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---------- plumbing ----------
    def ensure_column(self, table: str, column: str, ddl: str) -> None:
        """Additive migration: the v6 schema shipped without these columns and
        the live database must keep working without a dump/restore."""
        names = {row["name"] for row in self.query(f"PRAGMA table_info({table})")}
        if column not in names:
            self.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

    def execute(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, tuple(params))

    def executemany(self, sql: str, rows: Iterable[Iterable[Any]]) -> None:
        with self._lock:
            self._conn.executemany(sql, [tuple(r) for r in rows])

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._conn.execute(sql, tuple(params)).fetchall())

    def one(self, sql: str, params: Iterable[Any] = ()) -> Optional[sqlite3.Row]:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def transaction(self):
        return _Transaction(self)

    def backup_to(self, target: Path) -> Path:
        """Hot copy via the sqlite3 backup API (the box has no `sqlite3` CLI)."""
        target = Path(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            dest = sqlite3.connect(str(target))
            try:
                self._conn.backup(dest)
            finally:
                dest.close()
        return target

    # ---------- meta ----------
    def set_meta(self, key: str, value: str) -> None:
        self.execute(
            "INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    def get_meta(self, key: str, default: Optional[str] = None) -> Optional[str]:
        row = self.one("SELECT value FROM meta WHERE key=?", (key,))
        return row["value"] if row else default

    # ---------- turns ----------
    def add_turn(
        self,
        session_id: str,
        device_id: str,
        role: str,
        text: str,
        tokens: int = 0,
        interrupted: bool = False,
        turn_id: Optional[str] = None,
    ) -> int:
        cur = self.execute(
            "INSERT INTO turns(session_id,device_id,role,text,ts,tokens,interrupted,turn_id)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (session_id, device_id, role, text, time.time(), tokens, 1 if interrupted else 0, turn_id),
        )
        return int(cur.lastrowid or 0)

    def recent_turns(self, session_id: str, limit: int = 8) -> list[sqlite3.Row]:
        rows = self.query(
            "SELECT id,role,text,ts,tokens FROM turns WHERE session_id=? ORDER BY id DESC LIMIT ?",
            (session_id, limit),
        )
        return list(reversed(rows))

    def search_turns(self, query: str, limit: int = 5) -> list[sqlite3.Row]:
        if not query.strip():
            return []
        try:
            return self.query(
                "SELECT t.id,t.role,t.text,t.ts FROM turns_fts f JOIN turns t ON t.id=f.rowid"
                " WHERE turns_fts MATCH ? ORDER BY rank LIMIT ?",
                (_fts_query(query), limit),
            )
        except sqlite3.OperationalError:
            return []

    def prune_turns(self, older_than_days: int = 90) -> int:
        cutoff = time.time() - older_than_days * 86400
        cur = self.execute("DELETE FROM turns WHERE ts < ?", (cutoff,))
        return int(cur.rowcount or 0)

    # ---------- facts ----------
    def upsert_fact(self, key: str, value: str, source_turn: str, confidence: float) -> None:
        now = time.time()
        self.execute(
            "INSERT INTO facts(key,value,source_turn,confidence,created,last_used)"
            " VALUES(?,?,?,?,?,?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value,"
            " source_turn=excluded.source_turn, confidence=excluded.confidence, last_used=excluded.last_used",
            (key, value, source_turn, confidence, now, now),
        )

    def get_fact(self, key: str) -> Optional[sqlite3.Row]:
        return self.one("SELECT * FROM facts WHERE key=?", (key,))

    def facts_for_context(self, query: str, limit: int = 12) -> list[sqlite3.Row]:
        now = time.time()
        rows = self.query(
            "SELECT * FROM facts WHERE (expires IS NULL OR expires > ?)"
            " ORDER BY last_used DESC, created DESC LIMIT ?",
            (now, limit),
        )
        return rows

    def touch_facts(self, ids: list[int]) -> None:
        if not ids:
            return
        now = time.time()
        self.executemany("UPDATE facts SET last_used=? WHERE id=?", [(now, i) for i in ids])

    def delete_fact(self, key: str) -> bool:
        cur = self.execute("DELETE FROM facts WHERE key=?", (key,))
        return bool(cur.rowcount)

    def list_facts(self, limit: int = 100) -> list[sqlite3.Row]:
        return self.query("SELECT * FROM facts ORDER BY created DESC LIMIT ?", (limit,))

    # ---------- tasks ----------
    def add_task(self, title: str, due: Optional[str] = None, notes: Optional[str] = None) -> int:
        cur = self.execute(
            "INSERT INTO tasks(title,due,state,created,notes) VALUES(?,?,'open',?,?)",
            (title, due, time.time(), notes),
        )
        return int(cur.lastrowid or 0)

    def delete_tasks_since(self, since: float) -> list[sqlite3.Row]:
        """Remove test-created tasks and hand back what was removed.

        Only rows created at or after `since`, so a test run cleans up after
        itself without touching tasks that already existed (B2-018).
        """
        rows = self.query("SELECT id,title,created FROM tasks WHERE created >= ?", (since,))
        self.execute("DELETE FROM tasks WHERE created >= ?", (since,))
        return rows

    def open_tasks(self, limit: int = 8) -> list[sqlite3.Row]:
        return self.query(
            "SELECT * FROM tasks WHERE state='open' ORDER BY COALESCE(due,'9999') ASC LIMIT ?",
            (limit,),
        )

    # ---------- tool calls ----------
    def record_tool_call(
        self,
        turn_id: str,
        tool: str,
        args: dict,
        ok: bool,
        error_code: Optional[str],
        ms: int,
        idempotency_key: Optional[str],
    ) -> None:
        try:
            self.execute(
                "INSERT INTO tool_calls(turn_id,tool,args_json,ok,error_code,ms,ts,idempotency_key)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (
                    turn_id,
                    tool,
                    json.dumps(args, sort_keys=True, ensure_ascii=False),
                    1 if ok else 0,
                    error_code,
                    ms,
                    time.time(),
                    idempotency_key,
                ),
            )
        except sqlite3.IntegrityError:
            # duplicate idempotency key: the first result is the answer
            pass

    def find_idempotent(self, key: str) -> Optional[sqlite3.Row]:
        return self.one(
            "SELECT * FROM tool_calls WHERE idempotency_key=? AND ts > ?",
            (key, time.time() - 86400),
        )

    def prune_tool_calls(self, older_than_days: int = 30) -> int:
        cur = self.execute("DELETE FROM tool_calls WHERE ts < ?", (time.time() - older_than_days * 86400,))
        return int(cur.rowcount or 0)

    # ---------- devices and tokens ----------
    def add_device(self, device_id: str, name: str, platform: str) -> None:
        self.execute(
            "INSERT INTO devices(id,name,platform,created,last_seen) VALUES(?,?,?,?,?)",
            (device_id, name, platform, time.time(), time.time()),
        )

    def get_device(self, device_id: str) -> Optional[sqlite3.Row]:
        return self.one("SELECT * FROM devices WHERE id=?", (device_id,))

    def touch_device(self, device_id: str) -> None:
        self.execute("UPDATE devices SET last_seen=? WHERE id=?", (time.time(), device_id))

    def list_devices(self) -> list[sqlite3.Row]:
        return self.query("SELECT id,name,platform,created,last_seen,revoked FROM devices ORDER BY created")

    def revoke_device(self, device_id: str) -> None:
        self.execute("UPDATE devices SET revoked=1 WHERE id=?", (device_id,))
        self.execute("UPDATE tokens SET revoked=1 WHERE device_id=?", (device_id,))

    def add_token(
        self,
        token_id: str,
        device_id: str,
        kind: str,
        token_hash: str,
        scopes: str,
        expires: Optional[float],
        family: Optional[str] = None,
    ) -> None:
        self.execute(
            "INSERT INTO tokens(id,device_id,kind,hash,scopes,created,expires,family)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (token_id, device_id, kind, token_hash, scopes, time.time(), expires, family),
        )

    def find_token(self, token_hash: str) -> Optional[sqlite3.Row]:
        return self.one(
            "SELECT t.*, d.revoked AS device_revoked FROM tokens t"
            " JOIN devices d ON d.id=t.device_id WHERE t.hash=?",
            (token_hash,),
        )

    def revoke_token(self, token_id: str) -> None:
        self.execute("UPDATE tokens SET revoked=1 WHERE id=?", (token_id,))

    def revoke_family(self, family: str) -> None:
        self.execute("UPDATE tokens SET revoked=1 WHERE family=?", (family,))

    # ---------- pairing and tickets ----------
    def add_pairing(self, code: str, expires: float) -> None:
        self.execute(
            "INSERT INTO pairing_codes(code,created,expires,used) VALUES(?,?,?,0)",
            (code, time.time(), expires),
        )

    def consume_pairing(self, code: str) -> bool:
        row = self.one("SELECT * FROM pairing_codes WHERE code=?", (code,))
        if not row or row["used"] or row["expires"] < time.time():
            return False
        self.execute("UPDATE pairing_codes SET used=1 WHERE code=?", (code,))
        return True

    def add_ws_ticket(self, ticket_id: str, device_id: str, digest: str, expires: float) -> None:
        self.execute(
            "INSERT INTO ws_tickets(id,device_id,hash,created,expires,used) VALUES(?,?,?,?,?,0)",
            (ticket_id, device_id, digest, time.time(), expires),
        )

    def consume_ws_ticket(self, digest: str) -> Optional[str]:
        row = self.one("SELECT * FROM ws_tickets WHERE hash=?", (digest,))
        if not row or row["used"] or row["expires"] < time.time():
            return None
        self.execute("UPDATE ws_tickets SET used=1 WHERE id=?", (row["id"],))
        return row["device_id"]

    # ---------- idempotent commands ----------
    def seen_command(self, cmd_id: str) -> Optional[dict]:
        row = self.one(
            "SELECT response FROM seen_commands WHERE id=? AND ts > ?",
            (cmd_id, time.time() - 60),
        )
        if not row:
            return None
        try:
            return json.loads(row["response"])
        except json.JSONDecodeError:
            return None

    def remember_command(self, cmd_id: str, response: dict) -> None:
        self.execute(
            "INSERT OR REPLACE INTO seen_commands(id,ts,response) VALUES(?,?,?)",
            (cmd_id, time.time(), json.dumps(response, ensure_ascii=False)),
        )
        self.execute("DELETE FROM seen_commands WHERE ts < ?", (time.time() - 120,))


    # ---------- v7.2 memories (the facts table, with pin and edit) ----------
    def create_fact(self, key: str, value: str, confidence: float = 0.8,
                    pinned: bool = False, source_turn: str = "admin") -> int:
        now = time.time()
        cur = self.execute(
            "INSERT INTO facts(key,value,source_turn,confidence,created,last_used,pinned,updated)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (key, value, source_turn, confidence, now, now, 1 if pinned else 0, now),
        )
        return int(cur.lastrowid)

    def fact_by_id(self, fact_id: int) -> Optional[sqlite3.Row]:
        return self.one("SELECT * FROM facts WHERE id=?", (fact_id,))

    def update_fact(self, fact_id: int, **fields: Any) -> bool:
        allowed = {"key", "value", "confidence", "pinned", "expires"}
        sets, params = [], []
        for name, value in fields.items():
            if name not in allowed:
                continue
            sets.append(f"{name}=?")
            params.append(int(value) if name == "pinned" else value)
        if not sets:
            return False
        sets.append("updated=?")
        params.append(time.time())
        params.append(fact_id)
        cur = self.execute(f"UPDATE facts SET {','.join(sets)} WHERE id=?", params)
        return bool(cur.rowcount)

    def delete_fact_by_id(self, fact_id: int) -> bool:
        cur = self.execute("DELETE FROM facts WHERE id=?", (fact_id,))
        return bool(cur.rowcount)

    def search_facts(self, query: str = "", limit: int = 100) -> list[sqlite3.Row]:
        """Pinned first, then newest. `query` matches the key or the value."""
        if query:
            like = f"%{query}%"
            return self.query(
                "SELECT * FROM facts WHERE key LIKE ? OR value LIKE ?"
                " ORDER BY pinned DESC, COALESCE(last_used,created) DESC LIMIT ?",
                (like, like, limit),
            )
        return self.query(
            "SELECT * FROM facts ORDER BY pinned DESC, COALESCE(last_used,created) DESC LIMIT ?",
            (limit,),
        )

    def pinned_facts(self, limit: int = 24) -> list[sqlite3.Row]:
        return self.query(
            "SELECT * FROM facts WHERE pinned=1 AND (expires IS NULL OR expires > ?)"
            " ORDER BY id ASC LIMIT ?",
            (time.time(), limit),
        )

    # ---------- v7.2 persona versions ----------
    def persona_current(self) -> Optional[str]:
        return self.get_meta("persona.text")

    def persona_save(self, text: str, author: str = "", note: Optional[str] = None) -> int:
        cur = self.execute(
            "INSERT INTO persona_versions(ts,text,author,note) VALUES(?,?,?,?)",
            (time.time(), text, author, note),
        )
        version_id = int(cur.lastrowid)
        self.set_meta("persona.text", text)
        # Keep the last 20 by id; the oldest rows are deleted, never the current.
        self.execute(
            "DELETE FROM persona_versions WHERE id NOT IN"
            " (SELECT id FROM persona_versions ORDER BY id DESC LIMIT 20)"
        )
        return version_id

    def persona_versions(self, limit: int = 20) -> list[sqlite3.Row]:
        return self.query(
            "SELECT id,ts,author,note,length(text) AS chars FROM persona_versions"
            " ORDER BY id DESC LIMIT ?",
            (limit,),
        )

    def persona_version(self, version_id: int) -> Optional[sqlite3.Row]:
        return self.one("SELECT * FROM persona_versions WHERE id=?", (version_id,))

    # ---------- v7.2 audit ----------
    def audit(self, device_id: str, action: str, target: str = "", detail: str = "") -> None:
        self.execute(
            "INSERT INTO audit(ts,device_id,action,target,detail) VALUES(?,?,?,?,?)",
            (time.time(), device_id, action, target[:120], detail[:500]),
        )

    def audit_tail(self, limit: int = 50) -> list[sqlite3.Row]:
        return self.query("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,))

    # ---------- v7.2 usage for the Server tab ----------
    def usage_by_day(self, days: int = 14) -> list[sqlite3.Row]:
        """One row per local day, oldest first, including days with no calls."""
        start = local_midnight() - (days - 1) * 86400
        rows = self.query(
            "SELECT ts,usd,input_tokens,output_tokens FROM usage WHERE ts >= ?", (start,)
        )
        buckets: dict[str, dict[str, float]] = {}
        for offset in range(days):
            stamp = local_midnight() - (days - 1 - offset) * 86400
            buckets[time.strftime("%Y-%m-%d", time.localtime(stamp))] = {
                "usd": 0.0, "calls": 0, "input_tokens": 0, "output_tokens": 0,
            }
        for row in rows:
            key = time.strftime("%Y-%m-%d", time.localtime(row["ts"]))
            bucket = buckets.setdefault(key, {"usd": 0.0, "calls": 0, "input_tokens": 0, "output_tokens": 0})
            bucket["usd"] += float(row["usd"] or 0)
            bucket["input_tokens"] += int(row["input_tokens"] or 0)
            bucket["output_tokens"] += int(row["output_tokens"] or 0)
            bucket["calls"] += 1
        return [
            {"date": day, "usd": round(values["usd"], 6), "calls": int(values["calls"]),
             "input_tokens": int(values["input_tokens"]), "output_tokens": int(values["output_tokens"])}
            for day, values in sorted(buckets.items())
        ]

    def top_tools(self, since: float, limit: int = 8) -> list[sqlite3.Row]:
        return self.query(
            "SELECT tool AS name, COUNT(*) AS calls, SUM(CASE WHEN ok=1 THEN 1 ELSE 0 END) AS ok_calls,"
            " COALESCE(SUM(ms),0) AS ms FROM tool_calls WHERE ts >= ?"
            " GROUP BY tool ORDER BY calls DESC LIMIT ?",
            (since, limit),
        )

    # ---------- usage ----------
    def add_usage(
        self,
        device_id: str,
        kind: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
        characters: int = 0,
        usd: float = 0.0,
    ) -> None:
        self.execute(
            "INSERT INTO usage(ts,device_id,kind,input_tokens,output_tokens,characters,usd)"
            " VALUES(?,?,?,?,?,?,?)",
            (time.time(), device_id, kind, input_tokens, output_tokens, characters, usd),
        )

    def usage_since(self, since: float) -> sqlite3.Row:
        return self.one(
            "SELECT COALESCE(SUM(usd),0) AS usd, COALESCE(SUM(input_tokens),0) AS input_tokens,"
            " COALESCE(SUM(output_tokens),0) AS output_tokens,"
            " COALESCE(SUM(characters),0) AS characters, COUNT(*) AS calls,"
            " COALESCE(MAX(ts),0) AS last_call"
            " FROM usage WHERE ts >= ?",
            (since,),
        )

    def usage_by(self, since: float, column: str) -> list[sqlite3.Row]:
        """Totals grouped by one ledger column, biggest spend first."""
        if column not in ("kind", "device_id"):
            raise ValueError(f"cannot group the usage ledger by {column!r}")
        return self.query(
            f"SELECT {column} AS name, COALESCE(SUM(usd),0) AS usd,"
            " COALESCE(SUM(input_tokens),0) AS input_tokens,"
            " COALESCE(SUM(output_tokens),0) AS output_tokens,"
            " COALESCE(SUM(characters),0) AS characters, COUNT(*) AS calls"
            f" FROM usage WHERE ts >= ? GROUP BY {column} ORDER BY usd DESC, calls DESC",
            (since,),
        )

    def usage_month(self, now: Optional[float] = None) -> float:
        row = self.usage_since(budget_window_start(now))
        return float(row["usd"]) if row else 0.0


class _Transaction:
    def __init__(self, db: Database) -> None:
        self.db = db

    def __enter__(self) -> Database:
        self.db._lock.acquire()
        self.db._conn.execute("BEGIN")
        return self.db

    def __exit__(self, exc_type, exc, tb) -> bool:
        try:
            if exc_type is None:
                self.db._conn.execute("COMMIT")
            else:
                self.db._conn.execute("ROLLBACK")
        finally:
            self.db._lock.release()
        return False


def _fts_query(query: str) -> str:
    words = [w for w in "".join(c if (c.isalnum() or c.isspace()) else " " for c in query).split() if len(w) > 1]
    return " OR ".join(words) if words else '""'
