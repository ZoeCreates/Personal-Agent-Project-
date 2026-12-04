from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from core import db, memory, memory_compressor, reminder
from core.security.approval_store import PENDING, ApprovalStore
from db_helper import use_temp_db


class LegacyImportTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        p = patch.dict(os.environ, {"MY_AGENT_DB": str(self.root / "agent.db")})
        p.start()
        self.addCleanup(p.stop)

        sessions = self.root / "sessions"
        sessions.mkdir()
        (sessions / "12345.jsonl").write_text(
            "\n".join(
                json.dumps(m, ensure_ascii=False)
                for m in [
                    {"role": "summary", "content": "earlier chat", "timestamp": "2026-12-01 09:00"},
                    {"role": "user", "content": "AAPL?", "timestamp": "2026-12-01 10:00"},
                    {
                        "role": "assistant",
                        "content": "231.5",
                        "timestamp": "2026-12-01 10:00",
                        "tools": [{"name": "get_stock_price", "args": {}, "result": "231.5"}],
                    },
                ]
            )
            + "\nnot json\n",
            encoding="utf-8",
        )
        (sessions / "web_abc123.jsonl").write_text(
            json.dumps({"role": "user", "content": "hi from a visitor"}) + "\n", encoding="utf-8"
        )
        (self.root / "MEMORY.md").write_text("- Zoe is preparing for an interview", encoding="utf-8")
        (self.root / "reminders.jsonl").write_text(
            json.dumps({"user_id": "12345", "message": "stretch", "time": "2026-12-01 11:00", "sent": True})
            + "\n"
            + json.dumps({"user_id": "12345", "message": "call mom", "time": "2099-01-01 09:00", "sent": False})
            + "\n",
            encoding="utf-8",
        )
        (self.root / "approvals.json").write_text(
            json.dumps(
                [
                    {
                        "id": "a1",
                        "user_id": "web_user",
                        "tool_name": "write_file",
                        "args": {"path": "a.txt"},
                        "reason": "overwrite",
                        "risk": "medium",
                        "status": "pending",
                        "created_at": "2026-12-01T10:00:00",
                    }
                ]
            ),
            encoding="utf-8",
        )

    def test_old_files_are_imported_once(self):
        memory.init_db()

        messages = memory.load_messages("12345")
        self.assertEqual([m["role"] for m in messages], ["summary", "user", "assistant"])
        self.assertEqual(messages[2]["tools"][0]["name"], "get_stock_price")

        # The shared MEMORY.md goes to the owner's channels, not to web visitors.
        self.assertIn("interview", memory.get_memory("12345"))
        self.assertIn("interview", memory.get_memory("cli_user"))
        self.assertIn("interview", memory.get_memory("web_user"))
        self.assertEqual(memory.get_memory("web_abc123"), "")

        pending = reminder.get_pending_reminders()
        self.assertEqual([r["message"] for r in pending], ["call mom"])

        item = ApprovalStore().get("a1")
        self.assertEqual((item.status, item.args), (PENDING, {"path": "a.txt"}))

        # A second start (new process) must not import the files again.
        db._ready.clear()
        memory.init_db()
        self.assertEqual(len(memory.load_messages("12345")), 3)

        # The old files are left where they were.
        self.assertTrue((self.root / "MEMORY.md").exists())


class StorageTest(unittest.TestCase):
    def setUp(self):
        use_temp_db(self)
        p = patch.object(memory_compressor, "maybe_compress_async")
        p.start()
        self.addCleanup(p.stop)

    def test_clear_history_keeps_long_term_memory(self):
        memory.save_message("u1", "user", "hi")
        memory.set_memory("u1", "- likes tea")
        memory.clear_history("u1")
        self.assertEqual(memory.load_messages("u1"), [])
        self.assertEqual(memory.get_memory("u1"), "- likes tea")

    def test_users_do_not_see_each_others_messages(self):
        memory.save_message("alice", "user", "alice question")
        memory.save_message("alice", "assistant", "alice answer")
        self.assertEqual(memory.load_history("bob"), [])

    def test_reminder_is_delivered_only_once(self):
        due_at = (datetime.now() - timedelta(minutes=1)).strftime(reminder.TIME_FMT)
        reminder.save_reminder("u1", "drink water", due_at)

        (due,) = reminder.get_due_reminders(user_id="u1")
        self.assertTrue(reminder.mark_sent("u1", "drink water", due_at, reminder_id=due["id"]))
        # A second poller (another tab) loses the race and doesn't show it again.
        self.assertFalse(reminder.mark_sent("u1", "drink water", due_at, reminder_id=due["id"]))
        self.assertEqual(reminder.get_due_reminders(user_id="u1"), [])

    def test_idle_compactor_only_picks_idle_long_sessions(self):
        for i in range(memory_compressor.COMPRESS_THRESHOLD):
            memory.save_message("idle", "user" if i % 2 == 0 else "assistant", f"m{i}")
            memory.save_message("active", "user" if i % 2 == 0 else "assistant", f"m{i}")
        memory.save_message("short", "user", "hi")
        old = time.time() - (memory_compressor.IDLE_MINUTES + 1) * 60
        with db.connect() as conn:
            conn.execute("UPDATE messages SET created_at = ? WHERE user_id != 'active'", (old,))

        with patch.object(memory_compressor, "compress") as compress:
            memory_compressor.IdleCompactor()._check_all()

        compress.assert_called_once_with("idle")


if __name__ == "__main__":
    unittest.main()
