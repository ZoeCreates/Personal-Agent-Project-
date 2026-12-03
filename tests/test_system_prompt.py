from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.loop import AgentLoop


class SystemPromptTest(unittest.TestCase):
    def test_file_tool_rules_are_in_system_prompt(self):
        prompt = AgentLoop(user_id="test-user", runner=None).build_system_prompt()

        self.assertIn("For file operations, you MUST use the file tools", prompt)
        self.assertIn("Never claim that you created, wrote, updated", prompt)
        self.assertIn("Do not label the user's own file-operation request", prompt)

    def test_memory_updates_apply_on_next_turn(self):
        with tempfile.TemporaryDirectory() as home:
            agent_dir = Path(home) / ".my-agent"
            agent_dir.mkdir()
            memory_file = agent_dir / "MEMORY.md"
            memory_file.write_text("- likes coffee", encoding="utf-8")

            with patch("core.loop.Path.home", return_value=Path(home)), patch(
                "core.loop.load_history", return_value=[]
            ), patch("core.loop.save_message"):
                loop = AgentLoop(user_id="test-user", runner=None)
                self.assertIn("likes coffee", loop.build_context("hi").system_prompt)

                memory_file.write_text("- preparing for an interview", encoding="utf-8")
                prompt = loop.build_context("what am I busy with?").system_prompt

        self.assertIn("preparing for an interview", prompt)
        self.assertNotIn("likes coffee", prompt)


if __name__ == "__main__":
    unittest.main()
