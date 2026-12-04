from __future__ import annotations

import importlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import core.security.workspace_policy as workspace_policy
from core.loop import AgentLoop
from core.security.approval_store import (
    DENIED,
    EXECUTED,
    FAILED,
    PENDING,
    RUNNING,
    ApprovalStore,
    get_approval_store,
)
from core.security.workspace_policy import WorkspacePolicy


def _create(store, user_id="u1"):
    return store.create(
        user_id=user_id,
        tool_name="write_file",
        args={"path": "a.txt", "content": "x", "overwrite": True},
        reason="overwrite",
        risk="medium",
    )


class ApprovalStorePersistenceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "agent.db"

    def test_pending_approval_survives_restart(self):
        item = _create(ApprovalStore(self.path))

        restarted = ApprovalStore(self.path)  # simulates a new process
        reloaded = restarted.get(item.id)
        self.assertIsNotNone(reloaded)
        self.assertEqual(reloaded.status, PENDING)
        self.assertEqual(reloaded.args["path"], "a.txt")

    def test_decisions_are_saved(self):
        store = ApprovalStore(self.path)
        denied = _create(store)
        store.deny(denied.id)
        self.assertEqual(ApprovalStore(self.path).get(denied.id).status, DENIED)

    def test_running_at_restart_becomes_failed_and_is_not_retried(self):
        store = ApprovalStore(self.path)
        item = _create(store)
        store.claim(item.id)
        self.assertEqual(store.get(item.id).status, RUNNING)

        reloaded = ApprovalStore(self.path).get(item.id)
        self.assertEqual(reloaded.status, FAILED)
        self.assertIn("restart", reloaded.error)

    def test_claim_only_succeeds_once(self):
        store = ApprovalStore(self.path)
        item = _create(store)
        self.assertIsNotNone(store.claim(item.id))
        self.assertIsNone(store.claim(item.id))

    def test_followups_are_delivered_once_per_user(self):
        store = ApprovalStore(self.path)
        mine, theirs = _create(store, "u1"), _create(store, "u2")
        store.set_followup(mine.id, "done for u1")
        store.set_followup(theirs.id, "done for u2")

        self.assertEqual(store.take_followups("u1"), ["done for u1"])
        self.assertEqual(store.take_followups("u1"), [])
        self.assertEqual(ApprovalStore(self.path).take_followups("u2"), ["done for u2"])

    def test_two_processes_cannot_both_claim(self):
        # Two store objects on one database file, like the web app and a second
        # worker process: the conditional UPDATE lets only one of them win.
        item = _create(ApprovalStore(self.path))
        first, second = ApprovalStore(self.path), ApprovalStore(self.path)
        self.assertIsNotNone(first.claim(item.id))
        self.assertIsNone(second.claim(item.id))


class FakeRunner:
    def __init__(self, reply):
        self.reply = reply
        self.contexts = []

    def run(self, context):
        self.contexts.append(context)
        return SimpleNamespace(content=self.reply, tool_traces=[])


class ContinueAfterApprovalTest(unittest.TestCase):
    def test_result_goes_to_model_and_only_reply_is_saved(self):
        runner = FakeRunner("I updated a.txt for you.")
        saved = []
        with patch("core.loop.load_history", return_value=[]), patch(
            "core.loop.save_message", side_effect=lambda *a, **kw: saved.append((a, kw))
        ):
            loop = AgentLoop(user_id="u1", runner=runner)
            reply = loop.continue_after_approval(
                tool_name="write_file",
                args={"path": "a.txt"},
                result="已写入: a.txt",
                success=True,
            )

        self.assertEqual(reply, "I updated a.txt for you.")
        note = runner.contexts[0].user_input
        self.assertIn("approved", note)
        self.assertIn("已写入: a.txt", note)
        self.assertEqual(len(saved), 1)
        args, kwargs = saved[0]
        self.assertEqual(args, ("u1", "assistant", "I updated a.txt for you."))
        self.assertEqual(kwargs["tools"][0]["name"], "write_file")
        self.assertEqual(kwargs["tools"][0]["result"], "已写入: a.txt")


class WebApproveFlowTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        root = Path(self.temp_dir.name)
        self.workspace_root = root / "project" / "workspace"
        self.workspace_root.mkdir(parents=True)
        previous = workspace_policy._default_policy
        workspace_policy._default_policy = WorkspacePolicy(
            project_root=root / "project", workspace_root=self.workspace_root
        )
        self.addCleanup(setattr, workspace_policy, "_default_policy", previous)
        get_approval_store().clear()
        self.addCleanup(get_approval_store().clear)
        env = patch.dict(
            "os.environ",
            {
                "MY_AGENT_DISABLE_MCP": "true",
                "MY_AGENT_TOOL_AUDIT_FILE": str(root / "audit.jsonl"),
            },
        )
        env.start()
        self.addCleanup(env.stop)
        self.web_ui = importlib.import_module("web_ui")
        self.client = self.web_ui.app.test_client()

    def test_approve_continues_the_chat_and_runs_tool_once(self):
        target = self.workspace_root / "notes.txt"
        target.write_text("old", encoding="utf-8")
        approval = get_approval_store().create(
            user_id="web_user",
            tool_name="write_file",
            args={"path": "notes.txt", "content": "new", "overwrite": True},
            reason="overwrite",
            risk="medium",
        )

        with patch.object(
            AgentLoop, "continue_after_approval", return_value="Done, notes.txt is updated."
        ) as cont:
            first = self.client.post(f"/api/approvals/{approval.id}/approve")
            second = self.client.post(f"/api/approvals/{approval.id}/approve")

        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.get_json()["reply"], "Done, notes.txt is updated.")
        self.assertEqual(first.get_json()["approval"]["status"], EXECUTED)
        self.assertEqual(second.status_code, 409)
        cont.assert_called_once()
        self.assertTrue(cont.call_args.kwargs["success"])
        self.assertEqual(target.read_text(encoding="utf-8"), "new")

        followups = self.client.get("/api/approvals/followups").get_json()["messages"]
        self.assertEqual(followups, ["Done, notes.txt is updated."])
        again = self.client.get("/api/approvals/followups").get_json()["messages"]
        self.assertEqual(again, [])


if __name__ == "__main__":
    unittest.main()
