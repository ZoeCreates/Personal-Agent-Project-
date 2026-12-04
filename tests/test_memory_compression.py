from __future__ import annotations

import threading
import time
import unittest
from unittest.mock import patch

from core import memory, memory_compressor
from db_helper import use_temp_db

KEEP = memory_compressor.KEEP_RECENT


class MemoryCompressionTest(unittest.TestCase):
    def setUp(self):
        use_temp_db(self)
        p = patch.object(memory_compressor, "_update_memory_md")
        self.update_memory = p.start()
        self.addCleanup(p.stop)

    def _fill(self, n: int) -> None:
        with patch.object(memory_compressor, "maybe_compress_async"):
            for i in range(n):
                memory.save_message("u1", "user" if i % 2 == 0 else "assistant", f"m{i}")

    def _contents(self) -> list[str]:
        return [m["content"] for m in memory.load_messages("u1")]

    def test_save_message_does_not_wait_for_compression(self):
        self._fill(memory_compressor.COMPRESS_THRESHOLD)
        started = threading.Event()
        release = threading.Event()

        def slow_summary(_messages):
            started.set()
            release.wait(5)
            return "summary"

        submitted = []
        real_async = memory_compressor.maybe_compress_async

        def track(user_id):
            future = real_async(user_id)
            submitted.append(future)
            return future

        with patch.object(memory_compressor, "_summarize", side_effect=slow_summary), patch.object(
            memory_compressor, "maybe_compress_async", side_effect=track
        ):
            t0 = time.perf_counter()
            memory.save_message("u1", "assistant", "reply")
            elapsed = time.perf_counter() - t0
            self.assertTrue(started.wait(5), "compression should start in the background")
            self.assertLess(elapsed, 1.0)
            release.set()
            self.assertTrue(submitted[0].result(timeout=5))

        self.assertIn("summary", self._contents())
        self.update_memory.assert_called_once()

    def test_message_saved_during_compression_is_kept(self):
        self._fill(memory_compressor.COMPRESS_THRESHOLD)

        def summary_while_user_writes(_messages):
            # A new turn lands while the LLM is summarizing.
            memory.save_message("u1", "user", "new question")
            memory.save_message("u1", "assistant", "new answer")
            return "summary"

        with patch.object(
            memory_compressor, "_summarize", side_effect=summary_while_user_writes
        ):
            self.assertTrue(memory_compressor.compress("u1"))

        messages = memory.load_messages("u1")
        roles = [m["role"] for m in messages]
        self.assertEqual(roles.count("summary"), 1)
        self.assertEqual(len(messages), 1 + memory_compressor.KEEP_RECENT + 2)
        contents = [m["content"] for m in messages]
        self.assertIn("summary", contents)
        self.assertEqual(contents[-3:-1], ["new question", "new answer"])
        # The 10 most recent old messages are kept untouched.
        self.assertEqual(contents[:KEEP], [f"m{i}" for i in range(30 - KEEP, 30)])

    def test_cleared_session_is_not_overwritten(self):
        self._fill(memory_compressor.COMPRESS_THRESHOLD)

        def summary_while_user_clears(_messages):
            memory.clear_history("u1")
            return "summary"

        with patch.object(
            memory_compressor, "_summarize", side_effect=summary_while_user_clears
        ):
            self.assertFalse(memory_compressor.compress("u1"))

        self.assertEqual(self._contents(), [])
        self.update_memory.assert_not_called()

    def test_short_session_is_not_compressed(self):
        self._fill(4)
        with patch.object(memory_compressor, "_summarize") as summarize:
            self.assertFalse(memory_compressor.maybe_compress("u1"))
        summarize.assert_not_called()


if __name__ == "__main__":
    unittest.main()
