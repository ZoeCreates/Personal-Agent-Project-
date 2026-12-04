from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
from pathlib import Path
from threading import Lock
from typing import Any
from uuid import uuid4

from core.db import connect, db_path, transaction

PENDING = "pending"
RUNNING = "running"  # claimed by an approve request, tool is executing
DENIED = "denied"
EXECUTED = "executed"
FAILED = "failed"


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


@dataclass
class ApprovalRequest:
    id: str
    user_id: str
    tool_name: str
    args: dict[str, Any]
    reason: str
    risk: str
    status: str = PENDING
    result: str = ""
    error: str = ""
    created_at: str = field(default_factory=_now)
    decided_at: str = ""
    # The agent's reply after the approved tool ran, waiting to be shown in chat.
    followup: str = ""
    followup_delivered: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ApprovalRequest":
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})


_COLUMNS = [f.name for f in fields(ApprovalRequest)]


def _from_row(row) -> ApprovalRequest:
    data = dict(row)
    data["args"] = json.loads(data["args"] or "{}")
    data["followup_delivered"] = bool(data["followup_delivered"])
    return ApprovalRequest.from_dict(data)


class ApprovalStore:
    """Queue for human-approved tool execution, stored in SQLite so pending
    approvals survive a restart. `path` is the database file (default: the
    agent's main database)."""

    def __init__(self, path: Path | None = None):
        self._path = path or db_path()
        with connect(self._path) as conn:
            # The process died mid-execution; we can't know whether the tool
            # finished, so don't run it again automatically.
            conn.execute(
                "UPDATE approvals SET status = ?, error = ?,"
                " decided_at = CASE WHEN decided_at = '' THEN ? ELSE decided_at END"
                " WHERE status = ?",
                (FAILED, "Interrupted by a restart while running; not retried.", _now(), RUNNING),
            )

    def _get(self, conn, approval_id: str) -> ApprovalRequest | None:
        row = conn.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
        return _from_row(row) if row else None

    def create(
        self,
        *,
        user_id: str,
        tool_name: str,
        args: dict[str, Any],
        reason: str,
        risk: str,
    ) -> ApprovalRequest:
        item = ApprovalRequest(
            id=str(uuid4()),
            user_id=user_id,
            tool_name=tool_name,
            args=dict(args or {}),
            reason=reason,
            risk=risk,
        )
        data = item.to_dict()
        data["args"] = json.dumps(item.args, ensure_ascii=False)
        data["followup_delivered"] = int(item.followup_delivered)
        with connect(self._path) as conn:
            conn.execute(
                f"INSERT INTO approvals ({', '.join(_COLUMNS)})"
                f" VALUES ({', '.join('?' * len(_COLUMNS))})",
                [data[c] for c in _COLUMNS],
            )
        return item

    def list(
        self,
        *,
        user_id: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        query, params = "SELECT * FROM approvals WHERE 1 = 1", []
        if user_id is not None:
            query += " AND user_id = ?"
            params.append(user_id)
        if status is not None:
            query += " AND status = ?"
            params.append(status)
        query += " ORDER BY created_at, rowid"
        with connect(self._path) as conn:
            rows = conn.execute(query, params).fetchall()
        return [_from_row(r).to_dict() for r in rows]

    def get(self, approval_id: str) -> ApprovalRequest | None:
        with connect(self._path) as conn:
            return self._get(conn, approval_id)

    def clear(self) -> None:
        with connect(self._path) as conn:
            conn.execute("DELETE FROM approvals")

    def claim(self, approval_id: str) -> ApprovalRequest | None:
        """Atomically move a pending approval to RUNNING.

        The UPDATE only matches a pending row, so of two approve requests
        (a double click, two tabs, or two processes) exactly one gets the row
        and the other gets None. The tool can never run twice.
        """
        with transaction(self._path) as conn:
            cur = conn.execute(
                "UPDATE approvals SET status = ? WHERE id = ? AND status = ?",
                (RUNNING, approval_id, PENDING),
            )
            if cur.rowcount == 0:
                return None
            return self._get(conn, approval_id)

    def deny(self, approval_id: str, reason: str = "") -> ApprovalRequest | None:
        with transaction(self._path) as conn:
            conn.execute(
                "UPDATE approvals SET status = ?, error = ?, decided_at = ?"
                " WHERE id = ? AND status = ?",
                (DENIED, reason or "Denied by user", _now(), approval_id, PENDING),
            )
            return self._get(conn, approval_id)

    def mark_executed(
        self,
        approval_id: str,
        *,
        result: str,
        error: str = "",
    ) -> ApprovalRequest | None:
        with transaction(self._path) as conn:
            conn.execute(
                "UPDATE approvals SET status = ?, result = ?, error = ?, decided_at = ?"
                " WHERE id = ?",
                (FAILED if error else EXECUTED, result, error, _now(), approval_id),
            )
            return self._get(conn, approval_id)

    def set_followup(self, approval_id: str, text: str) -> ApprovalRequest | None:
        with transaction(self._path) as conn:
            conn.execute(
                "UPDATE approvals SET followup = ?, followup_delivered = 0 WHERE id = ?",
                (text, approval_id),
            )
            return self._get(conn, approval_id)

    def take_followups(self, user_id: str) -> list[str]:
        """Return this user's undelivered follow-up replies and mark them delivered."""
        with transaction(self._path) as conn:
            rows = conn.execute(
                "SELECT id, followup FROM approvals"
                " WHERE user_id = ? AND followup != '' AND followup_delivered = 0"
                " ORDER BY decided_at, rowid",
                (user_id,),
            ).fetchall()
            conn.executemany(
                "UPDATE approvals SET followup_delivered = 1 WHERE id = ?",
                [(r["id"],) for r in rows],
            )
        return [r["followup"] for r in rows]


_default_stores: dict[str, ApprovalStore] = {}
_default_lock = Lock()


def get_approval_store() -> ApprovalStore:
    """One store per database path (the path can change in tests via MY_AGENT_DB)."""
    path = db_path()
    with _default_lock:
        store = _default_stores.get(str(path))
        if store is None:
            store = _default_stores[str(path)] = ApprovalStore(path)
        return store
