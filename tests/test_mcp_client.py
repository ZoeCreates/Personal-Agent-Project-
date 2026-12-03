from __future__ import annotations

import asyncio
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from core.mcp_client import MCPClient

FAKE_SERVER = str(Path(__file__).with_name("fake_mcp_server.py"))


class PersistentMCPClientTest(unittest.TestCase):
    def setUp(self):
        self.mcp = MCPClient()
        self.addCleanup(self.mcp.close)
        self.mcp.connect(
            server_name="fake",
            command=sys.executable,
            args=[FAKE_SERVER],
            env=dict(os.environ),
            timeout=30,
        )

    def test_tools_are_registered_with_server_prefix(self):
        names = {t["function"]["name"] for t in self.mcp.tools}
        self.assertTrue({"fake__whoami", "fake__slow", "fake__crash"} <= names)

    def test_calls_reuse_one_server_process(self):
        first = self.mcp.call_tool_sync("fake__whoami", {})
        second = self.mcp.call_tool_sync("fake__whoami", {})
        self.assertTrue(first.isdigit())
        self.assertEqual(first, second)

    def test_works_inside_a_running_event_loop(self):
        # Telegram handlers run inside an event loop; asyncio.run would raise here.
        async def handler():
            return self.mcp.call_tool_sync("fake__whoami", {})

        self.assertTrue(asyncio.run(handler()).isdigit())

    def test_reconnects_after_server_dies(self):
        before = self.mcp.call_tool_sync("fake__whoami", {})
        try:
            self.mcp.call_tool_sync("fake__crash", {})
        except Exception:
            pass  # the call itself fails because the process exits mid-request
        after = self.mcp.call_tool_sync("fake__whoami", {})
        self.assertTrue(after.isdigit())
        self.assertNotEqual(before, after)

    def test_slow_call_times_out_and_next_call_reconnects(self):
        with patch.dict(os.environ, {"MY_AGENT_MCP_CALL_TIMEOUT": "1"}):
            result = self.mcp.call_tool_sync("fake__slow", {"seconds": 5})
        self.assertIn("超时", result)
        self.assertTrue(self.mcp.call_tool_sync("fake__whoami", {}).isdigit())

    def test_unknown_tool(self):
        self.assertIn("未知工具", self.mcp.call_tool_sync("fake__nope", {}))


if __name__ == "__main__":
    unittest.main()
