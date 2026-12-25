"""Editing a timer: text and time, without touching anything else."""
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app
from schedules import ScheduleStore


class ScheduleEditTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "s.json"
        self.store = ScheduleStore(str(self.path))
        self.every = self.store.create("look", ["claude"], channel="misc", interval_seconds=1800, created_by="claude")
        self.once = self.store.create("once", ["pi"], one_shot=True, send_at=time.time() + 5000)
        self.enterContext(patch.object(app, "schedules", self.store))
        self.client = TestClient(app.app)

    def patch(self, s, **body):
        return self.client.patch(f"/api/schedules/{s['id']}", json=body)

    def test_only_the_text(self):
        seen = []
        self.store.on_change(lambda action, s: seen.append((action, s["prompt"])))
        got = self.patch(self.every, prompt=" look twice\n").json()
        self.assertEqual(got, {**self.every, "prompt": "look twice"})  # also the next run
        self.assertEqual(seen, [("update", "look twice")])
        self.assertEqual(ScheduleStore(str(self.path)).get(self.every["id"]), got)

    def test_a_new_time_counts_from_now_and_the_same_time_changes_nothing(self):
        self.assertEqual(self.patch(self.every, prompt="look", spec="every 30m").json(), self.every)
        got = self.patch(self.every, prompt="look", spec="every 2h").json()
        self.assertEqual((got["interval_seconds"], got["daily_at"]), (7200, None))
        self.assertAlmostEqual(got["next_run"], time.time() + 7200, delta=5)
        got = self.patch(self.every, prompt="look", spec="daily at 09:05").json()
        self.assertEqual((got["interval_seconds"], got["daily_at"]), (86400, "09:05"))
        self.assertEqual(time.strftime("%H:%M", time.localtime(got["next_run"])), "09:05")
        self.assertEqual(self.patch(self.every, prompt="look", spec="every 1d").json()["daily_at"], None)

    def test_a_paused_timer_stays_paused(self):
        self.store.toggle(self.every["id"])
        self.assertFalse(self.patch(self.every, prompt="x", spec="every 1h").json()["active"])

    def test_a_single_one_moves_and_stays_single(self):
        at = time.time() + 9000
        got = self.patch(self.once, prompt="once", send_at=at).json()
        self.assertEqual((got["next_run"], got["one_shot"], got["daily_at"]), (at, True, None))
        self.assertEqual(self.patch(self.once, prompt="x", spec="every 1h").json()["next_run"], at)

    def test_nonsense_is_refused_and_nothing_changes(self):
        for s, body in [(self.every, {}), (self.every, {"prompt": "  "}), (self.every, {"prompt": 5}), (self.every, {"prompt": "x", "spec": "soon"}),
                        (self.once, {"prompt": "x", "send_at": time.time() - 5}), (self.once, {"prompt": "x", "send_at": "abc"}),
                        (self.once, {"prompt": "x", "send_at": 1e99}), (self.once, {"prompt": "x", "send_at": "nan"})]:
            self.assertEqual(self.patch(s, **body).status_code, 400, body)
        self.assertEqual(self.store.list_all(), [self.every, self.once])
        self.assertEqual(self.patch({"id": "gone"}, prompt="x").status_code, 404)


if __name__ == "__main__":
    unittest.main()
