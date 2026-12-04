from __future__ import annotations

import unittest
from unittest.mock import patch

from core import memory
from core.context import RunnerResult, ToolTrace
from core.loop import AgentLoop
from db_helper import use_temp_db


class _FakeRunner:
    """Runner that 'calls' one tool and replies, without an LLM."""

    def __init__(self, trace: ToolTrace, reply: str):
        self.trace = trace
        self.reply = reply
        self.seen_contexts = []

    def run(self, context):
        self.seen_contexts.append(context)
        return RunnerResult(content=self.reply, tool_traces=[self.trace])

    def stream(self, context):
        self.seen_contexts.append(context)
        yield ("tool", f"Using: {self.trace.name}")
        yield ("trace", self.trace)
        yield ("text", self.reply)
        yield ("final", self.reply)
        yield ("done", None)


class ToolHistoryTest(unittest.TestCase):
    def setUp(self):
        use_temp_db(self)
        self._patches = [
            patch("core.memory_compressor.maybe_compress_async"),
        ]
        for p in self._patches:
            p.start()
            self.addCleanup(p.stop)

    def _lines(self, user_id):
        return memory.load_messages(user_id)

    def test_last_assistant_reply_is_kept_in_history(self):
        memory.save_message("u", "user", "my name is Zoe")
        memory.save_message("u", "assistant", "Nice to meet you")
        memory.save_message("u", "user", "what is 2+2")
        memory.save_message("u", "assistant", "4")

        history = memory.load_history("u")

        self.assertEqual([m["role"] for m in history], ["user", "assistant"] * 2)
        self.assertTrue(history[-1]["content"].endswith("4"))

    def test_unanswered_user_message_is_still_dropped(self):
        memory.save_message("u", "user", "hi")
        memory.save_message("u", "assistant", "hello")
        memory.save_message("u", "user", "this one never got a reply")

        history = memory.load_history("u")

        self.assertEqual([m["role"] for m in history], ["user", "assistant"])

    def test_run_saves_tool_result_and_next_turn_sees_it(self):
        trace = ToolTrace(name="get_stock_price", args={"symbol": "AAPL"}, result="AAPL: 231.5")
        runner = _FakeRunner(trace, "Apple is at 231.5.")
        loop = AgentLoop(user_id="u", runner=runner)

        loop.run("how is apple doing?")
        saved = self._lines("u")[-1]
        self.assertEqual(saved["role"], "assistant")
        self.assertEqual(saved["tools"][0]["name"], "get_stock_price")
        self.assertEqual(saved["tools"][0]["result"], "AAPL: 231.5")

        loop.run("what was the exact number?")
        history = runner.seen_contexts[-1].history
        self.assertIn("get_stock_price", history[-1]["content"])
        self.assertIn("AAPL: 231.5", history[-1]["content"])
        self.assertIn("Apple is at 231.5.", history[-1]["content"])

    def test_stream_saves_tool_result_without_sending_trace_to_channel(self):
        trace = ToolTrace(name="search", args={"query": "weather"}, result="sunny")
        loop = AgentLoop(user_id="u", runner=_FakeRunner(trace, "It's sunny."))

        events = list(loop.stream("weather?"))

        self.assertNotIn("trace", [e for e, _ in events])
        saved = self._lines("u")[-1]
        self.assertEqual(saved["content"], "It's sunny.")
        self.assertEqual(saved["tools"][0]["result"], "sunny")

    def test_long_tool_results_are_truncated(self):
        trace = ToolTrace(name="read_file", args={"path": "big.txt"}, result="x" * 5000)
        loop = AgentLoop(user_id="u", runner=_FakeRunner(trace, "done"))

        loop.run("read it")

        result = self._lines("u")[-1]["tools"][0]["result"]
        self.assertLess(len(result), 1000)
        self.assertIn("5000", result)

    def test_reply_without_tools_has_no_tools_field(self):
        memory.save_message("u", "user", "hi")
        memory.save_message("u", "assistant", "hello", tools=[])
        self.assertNotIn("tools", self._lines("u")[-1])


if __name__ == "__main__":
    unittest.main()
