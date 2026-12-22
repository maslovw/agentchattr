"""Tests for the chat_schedule MCP tool and agent self-wake routing."""

import asyncio
import json
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app
import mcp_bridge
import mcp_proxy
from schedules import ScheduleStore, parse_one_shot_at, parse_relative_delay
from store import MessageStore


class SpecParsingTests(unittest.TestCase):
    def test_relative_delay_specs(self):
        self.assertEqual(parse_relative_delay("in 30m"), 1800)
        self.assertEqual(parse_relative_delay("in 2h"), 7200)
        self.assertEqual(parse_relative_delay("in 2h 30m"), 9000)
        self.assertEqual(parse_relative_delay("in 1d 2h 15m"), 86400 + 7200 + 900)
        self.assertIsNone(parse_relative_delay("every 30m"))
        self.assertIsNone(parse_relative_delay("in 2 bananas"))
        self.assertIsNone(parse_relative_delay("in 0m"))

    def test_absolute_one_shot_specs(self):
        now = 2000000000.0
        ts = parse_one_shot_at("at 2035-01-02 14:30", now=now)
        self.assertIsNotNone(ts)
        self.assertGreater(ts, now)

        # Bare HH:MM moves to next occurrence after now
        ts_time = parse_one_shot_at("at 09:00", now=now)
        self.assertIsNotNone(ts_time)
        self.assertGreater(ts_time, now)
        self.assertLessEqual(ts_time - now, 86400)

        self.assertIsNone(parse_one_shot_at("at 25:99", now=now))
        self.assertIsNone(parse_one_shot_at("every 1h", now=now))


class ChatScheduleToolTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.tmp = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.sched = ScheduleStore(str(self.tmp / "schedules.json"))
        self.stack.enter_context(patch.object(mcp_bridge, "schedules", self.sched))
        self.stack.enter_context(patch.object(mcp_bridge, "registry", None))
        self.stack.enter_context(patch.dict(mcp_bridge._last_read_channel, {}, clear=True))

    def test_create_relative_one_shot_defaults_to_self_and_last_channel(self):
        mcp_bridge._last_read_channel["antigravity"] = "house-ops"
        now = 2000000000.0
        with patch("time.time", return_value=now):
            raw = mcp_bridge.chat_schedule(
                action="create",
                sender="antigravity",
                prompt="Check disk usage",
                spec="in 45m",
            )
        created = json.loads(raw)
        self.assertTrue(created["one_shot"])
        self.assertIsNone(created["daily_at"])
        self.assertEqual(created["targets"], ["antigravity"])
        self.assertEqual(created["channel"], "house-ops")
        self.assertEqual(created["created_by"], "antigravity")
        self.assertAlmostEqual(created["next_run"], now + 2700, places=2)

    def test_create_recurring_respects_min_interval_guardrail(self):
        too_fast = mcp_bridge.chat_schedule(
            action="create",
            sender="antigravity",
            prompt="Spam",
            spec="every 5m",
        )
        self.assertTrue(too_fast.startswith("Error:"))
        self.assertEqual(self.sched.list_all(), [])

        ok = mcp_bridge.chat_schedule(
            action="create",
            sender="antigravity",
            prompt="Check status",
            spec="every 30m",
            targets=["@antigravity", "claude"],
            channel="#general",
        )
        created = json.loads(ok)
        self.assertFalse(created["one_shot"])
        self.assertEqual(created["interval_seconds"], 1800)
        self.assertEqual(created["targets"], ["antigravity", "claude"])
        self.assertEqual(created["channel"], "general")

    def test_create_enforces_per_agent_schedule_limit(self):
        for i in range(mcp_bridge._AGENT_MAX_SCHEDULES):
            res = mcp_bridge.chat_schedule(
                action="create",
                sender="antigravity",
                prompt=f"Timer {i}",
                spec="in 1h",
            )
            self.assertIn('"id"', res)

        blocked = mcp_bridge.chat_schedule(
            action="create",
            sender="antigravity",
            prompt="One too many",
            spec="in 1h",
        )
        self.assertTrue(blocked.startswith("Error:"))
        self.assertIn("limit", blocked)

        # Another agent still has its own budget
        other = mcp_bridge.chat_schedule(
            action="create",
            sender="claude",
            prompt="Claude timer",
            spec="in 1h",
        )
        self.assertIn('"id"', other)

    def test_list_toggle_delete_enforce_ownership(self):
        human = self.sched.create(
            prompt="Human daily",
            targets=["antigravity"],
            daily_at="09:00",
            created_by="slava",
        )
        own = json.loads(mcp_bridge.chat_schedule(
            action="create",
            sender="antigravity",
            prompt="My check",
            spec="every 2h",
        ))

        listed = json.loads(mcp_bridge.chat_schedule(action="list", sender="antigravity"))
        self.assertEqual(len(listed), 2)

        # Cannot delete or toggle human's schedule
        self.assertTrue(mcp_bridge.chat_schedule(
            action="delete", sender="antigravity", schedule_id=human["id"]
        ).startswith("Error:"))
        self.assertTrue(mcp_bridge.chat_schedule(
            action="toggle", sender="antigravity", schedule_id=human["id"]
        ).startswith("Error:"))

        # Can toggle and delete own schedule
        toggled = json.loads(mcp_bridge.chat_schedule(
            action="toggle", sender="antigravity", schedule_id=own["id"]
        ))
        self.assertFalse(toggled["active"])

        deleted = json.loads(mcp_bridge.chat_schedule(
            action="delete", sender="antigravity", schedule_id=own["id"]
        ))
        self.assertEqual(deleted["deleted"], own["id"])
        self.assertEqual(len(self.sched.list_all()), 1)


class SelfWakeDeliveryTests(unittest.TestCase):
    """An agent-created self-wake schedule must actually wake that agent."""

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        for name in (
            "store", "rules", "summaries", "jobs", "schedules", "router", "agents",
            "registry", "session_store", "session_engine", "config", "_event_loop",
        ):
            self.stack.enter_context(patch.object(app, name, getattr(app, name)))
        self.stack.enter_context(patch.object(app, "_event_loop", None))
        with patch.object(app, "_install_security_middleware"), \
             patch.object(app, "_load_settings"), patch.object(app, "_load_hats"), \
             patch.object(app.threading, "Thread") as threads:
            app.configure({"server": {"data_dir": str(self.root)},
                           "agents": {"antigravity": {}, "claude": {}},
                           "routing": {"max_agent_hops": 2}})
        self.runner = next(
            call.kwargs["target"] for call in threads.call_args_list
            if call.kwargs["target"].__name__ == "_schedule_runner"
        )
        self.stack.enter_context(patch.object(mcp_bridge, "schedules", app.schedules))
        self.stack.enter_context(patch.object(mcp_bridge, "registry", None))
        self.socket = Mock(send_text=AsyncMock())
        self.stack.enter_context(patch.object(app, "ws_clients", {self.socket}))
        self.stack.enter_context(patch.object(app, "agents", Mock(
            is_available=Mock(return_value=True), trigger=AsyncMock(),
        )))
        self.stack.enter_context(patch("mcp_bridge.is_online", return_value=True))

    def test_agent_self_wake_triggers_self_even_after_loop_guard_pause(self):
        now = 2000000000.0
        # Simulate channel previously paused by loop guard
        app.router._get_ch("general")["paused"] = True
        app.router._get_ch("general")["hop_count"] = 99

        with patch("time.time", return_value=now):
            raw = mcp_bridge.chat_schedule(
                action="create",
                sender="antigravity",
                prompt="Run periodic house check",
                spec="in 30m",
            )
        created = json.loads(raw)
        due_at = created["next_run"]

        async def deliver():
            app._event_loop = asyncio.get_running_loop()
            with patch("time.time", return_value=due_at), \
                 patch("time.sleep", side_effect=[None, StopIteration]):
                with self.assertRaises(StopIteration):
                    self.runner()
            await asyncio.sleep(0)

        asyncio.run(deliver())

        expected_text = "@antigravity Run periodic house check"
        app.agents.trigger.assert_awaited_once_with(
            "antigravity",
            message="antigravity: " + expected_text,
            channel="general",
            prompt="",
        )
        # One-shot cleaned up after firing
        self.assertEqual(app.schedules.list_all(), [])

        # Loop guard still applies to subsequent agent-to-agent chatter
        self.assertEqual(app.router.get_targets("antigravity", "@claude hi", "general"), ["claude"])
        self.assertEqual(app.router.get_targets("claude", "@antigravity hey", "general"), ["antigravity"])
        self.assertEqual(app.router.get_targets("antigravity", "@claude loop", "general"), [])
        self.assertTrue(app.router.is_paused("general"))

    def test_mcp_proxy_maps_chat_schedule_sender(self):
        self.assertEqual(mcp_proxy._SENDER_PARAMS.get("chat_schedule"), "sender")


if __name__ == "__main__":
    unittest.main()
