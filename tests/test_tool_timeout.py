from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core.runner import AgentRunner


class BuiltinToolTimeoutTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.audit_file = Path(tmp.name) / "audit.jsonl"
        env = patch.dict(
            os.environ,
            {
                "MY_AGENT_TOOL_TIMEOUT": "0.5",
                "MY_AGENT_TOOL_AUDIT_FILE": str(self.audit_file),
                "MY_AGENT_AUTO_APPROVE_TOOLS": "",
            },
        )
        env.start()
        self.addCleanup(env.stop)
        self.release = threading.Event()
        self.addCleanup(self.release.set)

        def hangs() -> str:
            self.release.wait(10)
            return "too late"

        def quick(x: int) -> str:
            return f"got {x}"

        def broken() -> str:
            raise ValueError("boom")

        tools = patch.dict(
            "core.runner.TOOL_FUNCTIONS",
            {"hangs": hangs, "quick": quick, "broken": broken},
        )
        tools.start()
        self.addCleanup(tools.stop)
        self.context = SimpleNamespace(user_id="u1", mcp=None)

    def run_tool(self, name, args=None):
        return AgentRunner._execute_tool_by_name(
            context=self.context, name=name, args=dict(args or {})
        )

    def test_hung_tool_times_out_instead_of_blocking(self):
        start = time.perf_counter()
        result, trace = self.run_tool("hangs")
        elapsed = time.perf_counter() - start

        self.assertLess(elapsed, 3)
        self.assertIn("工具执行超时", result)
        self.assertFalse(trace.success)

        entry = json.loads(self.audit_file.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(entry["tool_name"], "hangs")
        self.assertTrue(entry["allowed"])
        self.assertFalse(entry["success"])
        self.assertIn("timeout", entry["error"])

    def test_fast_tool_still_returns_its_result(self):
        result, trace = self.run_tool("quick", {"x": 3})
        self.assertEqual(result, "got 3")
        self.assertTrue(trace.success)

    def test_tool_exception_is_still_reported_as_failure(self):
        result, trace = self.run_tool("broken")
        self.assertIn("工具执行失败: boom", result)
        self.assertFalse(trace.success)


if __name__ == "__main__":
    unittest.main()
