from __future__ import annotations

import unittest
from unittest.mock import patch

from core.loop import AgentLoop
from core.memory import set_memory
from db_helper import use_temp_db


class SystemPromptTest(unittest.TestCase):
    def test_file_tool_rules_are_in_system_prompt(self):
        prompt = AgentLoop(user_id="test-user", runner=None).build_system_prompt()

        self.assertIn("For file operations, you MUST use the file tools", prompt)
        self.assertIn("Never claim that you created, wrote, updated", prompt)
        self.assertIn("Do not label the user's own file-operation request", prompt)

    def test_memory_updates_apply_on_next_turn(self):
        use_temp_db(self)
        set_memory("test-user", "- likes coffee")

        with patch("core.loop.load_history", return_value=[]), patch("core.loop.save_message"):
            loop = AgentLoop(user_id="test-user", runner=None)
            self.assertIn("likes coffee", loop.build_context("hi").system_prompt)

            set_memory("test-user", "- preparing for an interview")
            prompt = loop.build_context("what am I busy with?").system_prompt

        self.assertIn("preparing for an interview", prompt)
        self.assertNotIn("likes coffee", prompt)

    def test_each_user_sees_only_their_own_memory(self):
        use_temp_db(self)
        set_memory("alice", "- Alice's secret project")
        set_memory("bob", "- Bob likes tea")

        bob_prompt = AgentLoop(user_id="bob", runner=None).build_system_prompt()
        guest_prompt = AgentLoop(user_id="web_guest", runner=None).build_system_prompt()

        self.assertIn("Bob likes tea", bob_prompt)
        self.assertNotIn("Alice", bob_prompt)
        self.assertNotIn("Long-term memory", guest_prompt)


if __name__ == "__main__":
    unittest.main()
