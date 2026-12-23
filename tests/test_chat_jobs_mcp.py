"""Tests for the chat_jobs MCP tool (list + mark ready for review)."""

import json
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import mcp_bridge
import mcp_proxy
from jobs import JobStore


class ChatJobsMcpTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.tmp = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.jobs = JobStore(str(self.tmp / "jobs.json"))
        self.stack.enter_context(patch.object(mcp_bridge, "jobs", self.jobs))
        self.stack.enter_context(patch.object(mcp_bridge, "registry", None))

    def test_tool_registered_in_mcp_and_proxy(self):
        self.assertIn(mcp_bridge.chat_jobs, mcp_bridge._ALL_TOOLS)
        self.assertEqual(mcp_proxy._SENDER_PARAMS.get("chat_jobs"), "sender")

    def test_list_jobs_with_filters(self):
        j1 = self.jobs.create("Task A", "job", "general", "slava")
        j2 = self.jobs.create("Task B", "job", "business", "slava", status="open")
        self.jobs.update_status(j1["id"], "review")

        all_jobs = json.loads(mcp_bridge.chat_jobs(action="list", sender="agy"))
        self.assertEqual(len(all_jobs), 2)

        review_only = json.loads(mcp_bridge.chat_jobs(action="list", sender="agy", status="review"))
        self.assertEqual([j["id"] for j in review_only], [j1["id"]])

        biz_only = json.loads(mcp_bridge.chat_jobs(action="list", sender="agy", channel="business"))
        self.assertEqual([j["id"] for j in biz_only], [j2["id"]])

    def test_review_marks_job_and_posts_optional_note(self):
        j = self.jobs.create("Fix LEDs", "job", "general", "slava")
        raw = mcp_bridge.chat_jobs(
            action="review",
            sender="agy",
            job_id=j["id"],
            note="Verified live on both Echoes; ready for you to close.",
        )
        res = json.loads(raw)
        self.assertEqual(res["id"], j["id"])
        self.assertEqual(res["status"], "review")
        self.assertTrue(res["note_posted"])

        updated = self.jobs.get(j["id"])
        self.assertEqual(updated["status"], "review")
        self.assertEqual(len(updated["messages"]), 1)
        self.assertEqual(updated["messages"][0]["sender"], "agy")
        self.assertIn("Verified live", updated["messages"][0]["text"])

    def test_review_without_note_does_not_add_empty_message(self):
        j = self.jobs.create("Quiet check", "job", "general", "slava")
        res = json.loads(mcp_bridge.chat_jobs(action="review", sender="agy", job_id=j["id"]))
        self.assertEqual(res["status"], "review")
        self.assertFalse(res["note_posted"])
        self.assertEqual(self.jobs.get(j["id"])["messages"], [])

    def test_review_rejects_archived_and_missing_jobs(self):
        j = self.jobs.create("Already closed", "job", "general", "slava")
        self.jobs.update_status(j["id"], "archived")

        err_archived = mcp_bridge.chat_jobs(action="review", sender="agy", job_id=j["id"])
        self.assertIn("already closed", err_archived)
        self.assertEqual(self.jobs.get(j["id"])["status"], "archived")

        err_missing = mcp_bridge.chat_jobs(action="review", sender="agy", job_id=999)
        self.assertIn("not found", err_missing)

        err_action = mcp_bridge.chat_jobs(action="archive", sender="agy", job_id=j["id"])
        self.assertIn("Unknown action", err_action)


if __name__ == "__main__":
    unittest.main()
