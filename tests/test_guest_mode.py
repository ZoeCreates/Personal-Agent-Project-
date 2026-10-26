from __future__ import annotations

import importlib
import json
import unittest
from unittest.mock import patch

from core.guest import GuestLimiter
from core.security.tool_permission import ToolPermissionGate
from core.security.workspace_policy import DENY


class Clock:
    def __init__(self, now=1_700_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


class GuestLimiterTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.limiter = GuestLimiter(clock=self.clock)
        patcher = patch.dict(
            "os.environ",
            {
                "GUEST_MAX_PER_VISITOR": "3",
                "GUEST_MAX_PER_IP": "5",
                "GUEST_MAX_PER_DAY": "6",
                "GUEST_MAX_PER_MINUTE": "100",
                "GUEST_MAX_CHARS": "20",
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_visitor_cap_and_remaining(self):
        for expected in (2, 1, 0):
            decision = self.limiter.check_and_count("v1", "1.1.1.1", "hi")
            self.assertTrue(decision.allowed)
            self.assertEqual(decision.remaining, expected)
        self.assertFalse(self.limiter.check_and_count("v1", "1.1.1.1", "hi").allowed)
        self.assertEqual(self.limiter.remaining("v1"), 0)

    def test_new_cookie_same_ip_hits_ip_cap(self):
        for i in range(5):
            self.assertTrue(
                self.limiter.check_and_count(f"v{i}", "2.2.2.2", "hi").allowed
            )
        self.assertFalse(self.limiter.check_and_count("v9", "2.2.2.2", "hi").allowed)

    def test_global_daily_cap(self):
        for i in range(6):
            self.assertTrue(
                self.limiter.check_and_count(f"v{i}", f"9.9.9.{i}", "hi").allowed
            )
        decision = self.limiter.check_and_count("new", "8.8.8.8", "hi")
        self.assertFalse(decision.allowed)
        self.assertIn("daily limit", decision.reason)

    def test_caps_reset_next_utc_day(self):
        for _ in range(3):
            self.limiter.check_and_count("v1", "1.1.1.1", "hi")
        self.assertFalse(self.limiter.check_and_count("v1", "1.1.1.1", "hi").allowed)
        self.clock.now += 24 * 3600
        self.assertTrue(self.limiter.check_and_count("v1", "1.1.1.1", "hi").allowed)

    def test_long_message_rejected_without_counting(self):
        decision = self.limiter.check_and_count("v1", "1.1.1.1", "x" * 21)
        self.assertFalse(decision.allowed)
        self.assertEqual(self.limiter.remaining("v1"), 3)

    def test_per_minute_burst_limit(self):
        with patch.dict("os.environ", {"GUEST_MAX_PER_MINUTE": "2"}):
            self.assertTrue(self.limiter.check_and_count("a", "3.3.3.3", "hi").allowed)
            self.assertTrue(self.limiter.check_and_count("b", "3.3.3.3", "hi").allowed)
            self.assertFalse(self.limiter.check_and_count("c", "3.3.3.3", "hi").allowed)
            self.clock.now += 61
            self.assertTrue(self.limiter.check_and_count("c", "3.3.3.3", "hi").allowed)


class GuestToolsTest(unittest.TestCase):
    def test_gate_denies_side_effect_tools_even_with_auto_approve(self):
        gate = ToolPermissionGate()
        with patch.dict(
            "os.environ", {"GUEST_MODE": "1", "MY_AGENT_AUTO_APPROVE_TOOLS": "1"}
        ):
            for name in (
                "write_file",
                "read_file",
                "list_files",
                "set_reminder",
                "get_notion_todos",
                "github__create_issue",
                "filesystem__read_file",
            ):
                self.assertEqual(gate.check(name, {}).action, DENY, name)
            for name in ("calculator", "search", "get_weather", "get_current_time"):
                self.assertTrue(gate.check(name, {}).allowed, name)

    def test_gate_unchanged_outside_guest_mode(self):
        gate = ToolPermissionGate()
        with patch.dict("os.environ", {"GUEST_MODE": ""}):
            self.assertTrue(gate.check("calculator", {}).allowed)

    def test_loop_exposes_only_guest_tools(self):
        from core.loop import AgentLoop

        with patch.dict("os.environ", {"GUEST_MODE": "1"}), patch(
            "core.loop.load_history", return_value=[]
        ), patch("core.loop.save_message"):
            loop = AgentLoop(user_id="guest_x", mcp=None)
            names = {t["function"]["name"] for t in loop.build_context("hi").tools}
            self.assertEqual(loop.runner.max_tool_steps, 3)
            self.assertIn("public demo", loop.system_prompt)
        self.assertEqual(
            names,
            {"calculator", "search", "get_stock_price", "get_current_time", "load_skill"},
        )


class GuestWebTest(unittest.TestCase):
    def setUp(self):
        env = {
            "GUEST_MODE": "1",
            "WEB_PASSWORD": "should-be-ignored",
            "GUEST_MAX_PER_VISITOR": "2",
            "GUEST_MAX_PER_IP": "50",
            "GUEST_MAX_PER_DAY": "500",
            "GUEST_MAX_PER_MINUTE": "100",
            "MY_AGENT_DISABLE_MCP": "true",
        }
        self.env = patch.dict("os.environ", env)
        self.env.start()
        import web_ui

        self.web_ui = importlib.reload(web_ui)
        from core.guest import get_guest_limiter

        get_guest_limiter()._day = ""  # force counters to reset
        self.client = self.web_ui.app.test_client()

    def tearDown(self):
        self.env.stop()
        importlib.reload(self.web_ui)

    def _stream(self, client, text):
        with patch.object(self.web_ui, "has_llm_credentials", return_value=True), patch.object(
            self.web_ui.bus, "stream", return_value=iter([("text", "ok"), ("done", None)])
        ):
            body = client.get("/chat/stream", query_string={"message": text}).get_data(as_text=True)
        return [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: ")]

    def test_no_login_required_and_status(self):
        self.assertEqual(self.client.get("/").status_code, 200)
        status = self.client.get("/api/guest-status").get_json()
        self.assertEqual(status, {"guest": True, "remaining": 2, "limit": 2})

    def test_visitor_cap_over_stream(self):
        self.assertEqual(self._stream(self.client, "hi")[0]["type"], "text")
        self.assertEqual(self._stream(self.client, "hi")[0]["type"], "text")
        events = self._stream(self.client, "hi")
        self.assertEqual(events[0]["type"], "error")
        self.assertIn("free demo messages", events[0]["data"])
        self.assertEqual(self.client.get("/api/guest-status").get_json()["remaining"], 0)

    def test_visitors_have_separate_sessions(self):
        other = self.web_ui.app.test_client()
        self._stream(self.client, "hi")
        self.assertEqual(other.get("/api/guest-status").get_json()["remaining"], 2)

    def test_dream_and_admin_endpoints_blocked(self):
        self.assertEqual(self._stream(self.client, "/dream")[0]["type"], "error")
        self.assertEqual(self.client.get("/api/guest-status").get_json()["remaining"], 2)
        self.assertEqual(self.client.get("/api/workspace-policy").status_code, 403)
        self.assertEqual(self.client.post("/api/settings", json={"github_username": "x"}).status_code, 403)
        self.assertEqual(self.client.get("/settings").status_code, 302)

    def test_chat_post_returns_429_over_cap(self):
        with patch.object(self.web_ui, "has_llm_credentials", return_value=True):
            for _ in range(2):
                with patch.object(self.web_ui.bus, "process") as process:
                    process.return_value = self.web_ui.web_channel.last_response or type(
                        "R", (), {"success": True, "text": "ok", "error": None, "channel": "web", "user_id": "x", "metadata": {}}
                    )()
                    self.client.post("/chat", json={"message": "hi"})
            response = self.client.post("/chat", json={"message": "hi"})
        self.assertEqual(response.status_code, 429)


if __name__ == "__main__":
    unittest.main()
