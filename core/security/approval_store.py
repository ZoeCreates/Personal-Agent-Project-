from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
from pathlib import Path
from threading import Lock
from typing import Any
from uuid import uuid4

PENDING = "pending"
RUNNING = "running"  # claimed by an approve request, tool is executing
DENIED = "denied"
EXECUTED = "executed"
FAILED = "failed"


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def default_approvals_file() -> Path:
    return Path(
        os.getenv("MY_AGENT_APPROVALS_FILE")
        or Path.home() / ".my-agent" / "approvals.json"
    ).expanduser()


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


class ApprovalStore:
    """Queue for human-approved tool execution, saved to a JSON file so pending
    approvals survive a restart. Pass path=None for a purely in-memory store."""

    def __init__(self, path: Path | None = None):
        self._items: dict[str, ApprovalRequest] = {}
        self._lock = Lock()
        self._path = path
        self._load()

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def _load(self) -> None:
        if self._path is None or not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"  [Approvals] 读取 {self._path} 失败，从空队列开始：{exc}")
            return
        for data in raw:
            item = ApprovalRequest.from_dict(data)
            if item.status == RUNNING:
                # The process died mid-execution; we can't know whether the tool
                # finished, so don't run it again automatically.
                item.status = FAILED
                item.error = "Interrupted by a restart while running; not retried."
                item.decided_at = item.decided_at or _now()
            self._items[item.id] = item

    def _save_locked(self) -> None:
        """Write all items atomically. Caller must hold self._lock."""
        if self._path is None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_name(self._path.name + ".tmp")
        tmp.write_text(
            json.dumps(
                [item.to_dict() for item in self._items.values()],
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        os.replace(tmp, self._path)  # readers never see a half-written file

    # ------------------------------------------------------------------
    # Queue operations
    # ------------------------------------------------------------------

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
        with self._lock:
            self._items[item.id] = item
            self._save_locked()
        return item

    def list(
        self,
        *,
        user_id: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._items.values())
        if user_id is not None:
            items = [item for item in items if item.user_id == user_id]
        if status is not None:
            items = [item for item in items if item.status == status]
        return [item.to_dict() for item in sorted(items, key=lambda item: item.created_at)]

    def get(self, approval_id: str) -> ApprovalRequest | None:
        with self._lock:
            return self._items.get(approval_id)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self._save_locked()

    def claim(self, approval_id: str) -> ApprovalRequest | None:
        """Atomically move a pending approval to RUNNING.

        Returns None if it is not pending, so a double click (or two tabs)
        can never execute the same tool twice.
        """
        with self._lock:
            item = self._items.get(approval_id)
            if item is None or item.status != PENDING:
                return None
            item.status = RUNNING
            self._save_locked()
            return item

    def deny(self, approval_id: str, reason: str = "") -> ApprovalRequest | None:
        with self._lock:
            item = self._items.get(approval_id)
            if item is None:
                return None
            if item.status != PENDING:
                return item
            item.status = DENIED
            item.error = reason or "Denied by user"
            item.decided_at = _now()
            self._save_locked()
            return item

    def mark_executed(
        self,
        approval_id: str,
        *,
        result: str,
        error: str = "",
    ) -> ApprovalRequest | None:
        with self._lock:
            item = self._items.get(approval_id)
            if item is None:
                return None
            item.status = FAILED if error else EXECUTED
            item.result = result
            item.error = error
            item.decided_at = _now()
            self._save_locked()
            return item

    def set_followup(self, approval_id: str, text: str) -> ApprovalRequest | None:
        with self._lock:
            item = self._items.get(approval_id)
            if item is None:
                return None
            item.followup = text
            item.followup_delivered = False
            self._save_locked()
            return item

    def take_followups(self, user_id: str) -> list[str]:
        """Return this user's undelivered follow-up replies and mark them delivered."""
        with self._lock:
            ready = sorted(
                (
                    item
                    for item in self._items.values()
                    if item.user_id == user_id
                    and item.followup
                    and not item.followup_delivered
                ),
                key=lambda item: item.decided_at,
            )
            for item in ready:
                item.followup_delivered = True
            if ready:
                self._save_locked()
            return [item.followup for item in ready]


_default_store: ApprovalStore | None = None
_default_lock = Lock()


def get_approval_store() -> ApprovalStore:
    global _default_store
    with _default_lock:
        if _default_store is None:
            _default_store = ApprovalStore(default_approvals_file())
        return _default_store
