from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from core import memory, memory_compressor


class MemoryCompressionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        sessions = Path(tmp.name) / "sessions"
        sessions.mkdir()
        for target, value in (
            (memory, sessions),
            (memory_compressor, sessions),
        ):
            p = patch.object(target, "SESSIONS_DIR", value)
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(memory_compressor, "MEMORY_FILE", Path(tmp.name) / "MEMORY.md")
        p.start()
        self.addCleanup(p.stop)
        p = patch.object(memory_compressor, "_update_memory_md")
        self.update_memory = p.start()
        self.addCleanup(p.stop)
        self.session_file = sessions / "u1.jsonl"

    def _fill(self, n: int) -> None:
        lines = [
            json.dumps({"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i}"})
            for i in range(n)
        ]
        self.session_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _contents(self) -> list[str]:
        return [
            json.loads(l)["content"]
            for l in self.session_file.read_text(encoding="utf-8").splitlines()
            if l.strip()
        ]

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

        self.assertEqual(self._contents()[0], "summary")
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

        contents = self._contents()
        self.assertEqual(contents[0], "summary")
        self.assertEqual(len(contents), 1 + memory_compressor.KEEP_RECENT + 2)
        self.assertEqual(contents[-2:], ["new question", "new answer"])

    def test_cleared_session_is_not_overwritten(self):
        self._fill(memory_compressor.COMPRESS_THRESHOLD)

        def summary_while_user_clears(_messages):
            memory.clear_history("u1")
            return "summary"

        with patch.object(
            memory_compressor, "_summarize", side_effect=summary_while_user_clears
        ):
            self.assertFalse(memory_compressor.compress("u1"))

        self.assertFalse(self.session_file.exists())
        self.update_memory.assert_not_called()

    def test_short_session_is_not_compressed(self):
        self._fill(4)
        with patch.object(memory_compressor, "_summarize") as summarize:
            self.assertFalse(memory_compressor.maybe_compress("u1"))
        summarize.assert_not_called()


if __name__ == "__main__":
    unittest.main()
