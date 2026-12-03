"""Per-user locks for session files.

The session JSONL is appended by save_message and rewritten by Dream compression,
which may run on a background thread. Both take the same per-user lock so a
rewrite can never interleave with an append.
"""

from __future__ import annotations

import threading

_locks: dict[str, threading.Lock] = {}
_registry_lock = threading.Lock()


def session_key(user_id: str) -> str:
    """Same normalisation as the session file name (':' is not file-safe)."""
    return str(user_id).replace(":", "_")


def get_session_lock(user_id: str) -> threading.Lock:
    key = session_key(user_id)
    with _registry_lock:
        lock = _locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _locks[key] = lock
        return lock
