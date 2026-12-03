import os
from datetime import datetime, timedelta

from core.db import connect

# Reminder past due more than this many hours is discarded (not delivered).
MAX_OVERDUE_HOURS = int(os.getenv("REMINDER_MAX_OVERDUE_HOURS", "2"))
TIME_FMT = "%Y-%m-%d %H:%M"


def save_reminder(user_id: str, message: str, remind_time: str) -> str:
    with connect() as conn:
        conn.execute(
            "INSERT INTO reminders (user_id, message, remind_at, sent, created_at)"
            " VALUES (?, ?, ?, 0, ?)",
            (user_id, message, remind_time, datetime.now().isoformat(timespec="seconds")),
        )
    return remind_time


def _row_to_dict(row) -> dict:
    return {
        "id": row["id"],
        "user_id": row["user_id"],
        "message": row["message"],
        "time": row["remind_at"],
        "sent": bool(row["sent"]),
    }


def _parse_remind_time(remind_time: str) -> datetime | None:
    try:
        return datetime.strptime(remind_time, TIME_FMT)
    except (TypeError, ValueError):
        return None


def _is_stale(remind_time: str, now: datetime | None = None) -> bool:
    """True if remind_time is more than MAX_OVERDUE_HOURS in the past."""
    due_at = _parse_remind_time(remind_time)
    if due_at is None:
        return True
    now = now or datetime.now()
    return due_at < now - timedelta(hours=MAX_OVERDUE_HOURS)


def get_pending_reminders() -> list:
    with connect() as conn:
        rows = conn.execute(
            "SELECT id, user_id, message, remind_at, sent FROM reminders"
            " WHERE sent = 0 ORDER BY remind_at, id"
        ).fetchall()
    return [_row_to_dict(r) for r in rows]


def discard_stale_reminders(now: datetime | None = None) -> int:
    """Mark unsent, overdue-beyond-limit reminders as sent. Returns how many discarded."""
    now = now or datetime.now()
    discarded = 0
    for r in get_pending_reminders():
        if _is_stale(r.get("time", ""), now):
            mark_sent(r["user_id"], r["message"], r["time"], reminder_id=r["id"])
            discarded += 1
            print(
                f"  [Reminder] Discarded stale (> {MAX_OVERDUE_HOURS}h): "
                f"{r['user_id']} @ {r['time']}: {r['message']}"
            )
    return discarded


def get_due_reminders(user_id: str | None = None, now: datetime | None = None) -> list:
    """Return due reminders that are still within the overdue window.

    Stale reminders (past due more than MAX_OVERDUE_HOURS) are discarded first.
    """
    now = now or datetime.now()
    discard_stale_reminders(now)
    now_str = now.strftime(TIME_FMT)
    due = []
    for r in get_pending_reminders():
        if user_id is not None and r.get("user_id") != user_id:
            continue
        if r.get("time", "") <= now_str and not _is_stale(r.get("time", ""), now):
            due.append(r)
    return due


def mark_sent(
    user_id: str, message: str, remind_time: str, reminder_id: int | None = None
) -> bool:
    """Mark a reminder sent. Returns False if it was already sent.

    The UPDATE only matches unsent rows, so when two pollers (say, two browser
    tabs) see the same due reminder, only the first one to mark it gets True.
    """
    with connect() as conn:
        if reminder_id is not None:
            cur = conn.execute(
                "UPDATE reminders SET sent = 1 WHERE id = ? AND sent = 0", (reminder_id,)
            )
        else:
            cur = conn.execute(
                "UPDATE reminders SET sent = 1"
                " WHERE user_id = ? AND message = ? AND remind_at = ? AND sent = 0",
                (user_id, message, remind_time),
            )
    return cur.rowcount > 0
