"""Session key helper.

Sessions used to be JSONL files guarded by per-user locks. They now live in
SQLite, whose transactions do that job, so only the key normalisation is left
(used to track which users have a Dream compression running).
"""

from __future__ import annotations


def session_key(user_id: str) -> str:
    """Same normalisation as the old session file name (':' is not file-safe)."""
    return str(user_id).replace(":", "_")
