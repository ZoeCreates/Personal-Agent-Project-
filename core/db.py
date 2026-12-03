"""SQLite storage for sessions, long-term memory, reminders and approvals.

One database file (default ~/.my-agent/agent.db, override with MY_AGENT_DB)
replaces the old per-user JSONL files, the single global MEMORY.md,
reminders.jsonl and approvals.json.

Each call opens its own short-lived connection, so any thread can use it.
WAL mode lets readers keep reading while one writer commits. Multi-step
read-then-write changes go through `transaction()`, which takes SQLite's
write lock up front (BEGIN IMMEDIATE) so two writers can't interleave.

The first time a database is created, data from the old files is imported
once (see `_import_legacy_files`). The old files are left in place.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    TEXT    NOT NULL,
    role       TEXT    NOT NULL CHECK (role IN ('user', 'assistant', 'summary')),
    content    TEXT    NOT NULL,
    tools      TEXT,                 -- JSON list of tool records, or NULL
    timestamp  TEXT    NOT NULL,     -- "YYYY-MM-DD HH:MM", shown to the model
    created_at REAL    NOT NULL      -- unix time, used for idle detection
);
CREATE INDEX IF NOT EXISTS idx_messages_user ON messages (user_id, id);

CREATE TABLE IF NOT EXISTS memories (
    user_id    TEXT PRIMARY KEY,
    content    TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reminders (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    TEXT    NOT NULL,
    message    TEXT    NOT NULL,
    remind_at  TEXT    NOT NULL,     -- "YYYY-MM-DD HH:MM"
    sent       INTEGER NOT NULL DEFAULT 0,
    created_at TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reminders_pending ON reminders (sent, remind_at);

CREATE TABLE IF NOT EXISTS approvals (
    id                 TEXT PRIMARY KEY,
    user_id            TEXT    NOT NULL,
    tool_name          TEXT    NOT NULL,
    args               TEXT    NOT NULL,   -- JSON object
    reason             TEXT    NOT NULL DEFAULT '',
    risk               TEXT    NOT NULL DEFAULT '',
    status             TEXT    NOT NULL,
    result             TEXT    NOT NULL DEFAULT '',
    error              TEXT    NOT NULL DEFAULT '',
    created_at         TEXT    NOT NULL,
    decided_at         TEXT    NOT NULL DEFAULT '',
    followup           TEXT    NOT NULL DEFAULT '',
    followup_delivered INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_approvals_user_status ON approvals (user_id, status);
"""

_ready: set[str] = set()
_ready_lock = threading.Lock()


def db_path() -> Path:
    return Path(
        os.getenv("MY_AGENT_DB") or Path.home() / ".my-agent" / "agent.db"
    ).expanduser()


def _open(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=10, isolation_level=None)  # autocommit
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def _ensure_schema(path: Path) -> None:
    key = str(path)
    if key in _ready:
        return
    with _ready_lock:
        if key in _ready:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = _open(path)
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("BEGIN IMMEDIATE")
            try:
                version = conn.execute("PRAGMA user_version").fetchone()[0]
                if version < 1:
                    for statement in _SCHEMA.split(";"):
                        if statement.strip():
                            conn.execute(statement)
                    _import_legacy_files(conn, path.parent, skip=path)
                    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()
        _ready.add(key)


@contextmanager
def connect(path: Path | None = None) -> Iterator[sqlite3.Connection]:
    """A short-lived autocommit connection: each statement commits on its own."""
    path = path or db_path()
    _ensure_schema(path)
    conn = _open(path)
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def transaction(path: Path | None = None) -> Iterator[sqlite3.Connection]:
    """All statements inside commit together, or not at all.

    BEGIN IMMEDIATE takes the write lock at the start, so a read made inside
    the block can't go stale before the block's writes land.
    """
    with connect(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")


# ---------------------------------------------------------------------------
# One-time import of the old file-based data
# ---------------------------------------------------------------------------


def _read_jsonl(path: Path) -> list[dict]:
    rows = []
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return rows
    for line in text.splitlines():
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


def _import_legacy_files(conn: sqlite3.Connection, root: Path, skip: Path | None = None) -> None:
    sessions_dir = root / "sessions"
    session_users = []
    if sessions_dir.is_dir():
        for session_file in sorted(sessions_dir.glob("*.jsonl")):
            user_id = session_file.stem
            session_users.append(user_id)
            mtime = session_file.stat().st_mtime
            for m in _read_jsonl(session_file):
                if m.get("role") not in ("user", "assistant", "summary"):
                    continue
                if not m.get("content"):
                    continue
                content = m["content"]
                if not isinstance(content, str):
                    content = json.dumps(content, ensure_ascii=False)
                conn.execute(
                    "INSERT INTO messages (user_id, role, content, tools, timestamp, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        user_id,
                        m["role"],
                        content,
                        json.dumps(m["tools"], ensure_ascii=False) if m.get("tools") else None,
                        m.get("timestamp", ""),
                        mtime,
                    ),
                )

    # The old MEMORY.md was shared by every user. Give a copy to the owner's
    # own channels (CLI, local web, Telegram), but not to per-browser web
    # sessions ("web_<random>"), which may be public-demo visitors.
    memory_file = root / "MEMORY.md"
    if memory_file.is_file():
        content = memory_file.read_text(encoding="utf-8").strip()
        owners = {"cli_user", "web_user"} | {
            u for u in session_users if not u.startswith("web_")
        }
        if content:
            now = datetime.now().isoformat(timespec="seconds")
            for user_id in sorted(owners):
                conn.execute(
                    "INSERT OR IGNORE INTO memories (user_id, content, updated_at) VALUES (?, ?, ?)",
                    (user_id, content, now),
                )

    reminders_file = root / "reminders.jsonl"
    if reminders_file.is_file():
        now = datetime.now().isoformat(timespec="seconds")
        for r in _read_jsonl(reminders_file):
            if not (r.get("user_id") and r.get("message") and r.get("time")):
                continue
            conn.execute(
                "INSERT INTO reminders (user_id, message, remind_at, sent, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (str(r["user_id"]), r["message"], r["time"], int(bool(r.get("sent"))), now),
            )

    approvals_file = root / "approvals.json"
    if approvals_file.is_file() and approvals_file != skip:
        try:
            items = json.loads(approvals_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):  # ValueError covers bad JSON and bad UTF-8
            items = []
        for a in items if isinstance(items, list) else []:
            if not (a.get("id") and a.get("user_id") and a.get("tool_name")):
                continue
            conn.execute(
                "INSERT OR IGNORE INTO approvals (id, user_id, tool_name, args, reason, risk,"
                " status, result, error, created_at, decided_at, followup, followup_delivered)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    a["id"],
                    a["user_id"],
                    a["tool_name"],
                    json.dumps(a.get("args") or {}, ensure_ascii=False),
                    a.get("reason", ""),
                    a.get("risk", ""),
                    a.get("status", "pending"),
                    a.get("result", ""),
                    a.get("error", ""),
                    a.get("created_at", ""),
                    a.get("decided_at", ""),
                    a.get("followup", ""),
                    int(bool(a.get("followup_delivered"))),
                ),
            )
