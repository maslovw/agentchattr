"""Agents that got a message but do not react must be visible."""
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from watchdog import Watchdog, notice, read_screen

PROMPT = "\n────────\n❯ \n────────\n  ➜  project | bypass permissions on\n"


class ScreenTests(unittest.TestCase):
    def test_claude_limit_with_reset(self):
        self.assertEqual(read_screen("  ⎿  You've hit your 5-hour limit · resets 6:10pm (Europe/Berlin)" + PROMPT),
                         ("limit", "6:10pm"))

    def test_limit_wrapped_in_a_narrow_window(self):
        self.assertEqual(read_screen("  ⎿  You've hit your\n     5-hour limit · resets\n     6:10pm" + PROMPT),
                         ("limit", "6:10pm"))

    def test_pi_limits(self):
        for text in ('Error: 429: {"code":"1308","message":"Usage limit reached for 5 hour. '
                     'Your limit will reset at 2026-12-25 16:51:39"}',
                     "Weekly/Monthly Limit Exhausted. Your limit will reset at 2026-12-25 00:53:11"):
            self.assertEqual(read_screen(text + PROMPT)[0], "limit")

    def test_codex_limit(self):
        # Real wording, curly apostrophe included, wrapped as in an 80-column window.
        screen = ("■ You’ve hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro),\n"
                  "visit https://chatgpt.com/settings/usage to purchase more credits or try again\n"
                  "at Dec 27th, 2026 9:15 AM.\n\n› Ask Codex to do anything\n")
        self.assertEqual(read_screen(screen), ("limit", "Dec 27 9:15 AM"))
        self.assertEqual(read_screen(screen.replace("Dec 27th, 2026 ", "")), ("limit", "9:15 AM"))

    def test_old_limit_while_working_again(self):
        old = "■ You’ve hit your usage limit. Upgrade to Pro, or try again\nat Dec 27th, 2026 9:15 AM.\n› read #general\n"
        self.assertEqual(read_screen(old + "Working (5s • esc to interrupt)\n› Ask Codex to do anything\n"), ("", ""))
        # The other way round it is a new limit.
        self.assertEqual(read_screen("Working (5s • esc to interrupt)\n" + old)[0], "limit")

    def test_open_question(self):
        screen = ("Session paused — safeguards flagged this message.\n❯ 1. Switch model\n  2. Stop\n"
                  "enter to confirm · esc to cancel\n")
        self.assertEqual(read_screen(screen)[0], "question")

    def test_permission_question(self):
        screen = "Do you want to proceed?\n❯ 1. Yes\n  2. No\n\n Esc to cancel · Tab to amend\n"
        self.assertEqual(read_screen(screen)[0], "question")

    def test_numbered_message_from_a_person_is_no_dialog(self):
        self.assertEqual(read_screen("❯ 1. The token is saved\n  2. No and no\n\n● Thanks." + PROMPT), ("", ""))

    def test_harmless_screens(self):
        for text in ("pi told me: You've hit your 5-hour limit, so I waited.", "⚠ weekly limit: only 5% left · /status",
                     "1. first point\n2. second point", "All tests passed."):
            self.assertEqual(read_screen(text + PROMPT), ("", ""), text)

    def test_old_limit_far_up_does_not_count(self):
        self.assertEqual(read_screen("You've hit your 5-hour limit\n" + "work\n" * 20 + PROMPT), ("", ""))


class WatchdogTests(unittest.TestCase):
    def setUp(self):
        self.now, self.screen = 1_000_000.0, PROMPT
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.dog = Watchdog(self.dir, slug="proj", screen=lambda names: self.screen, clock=lambda: self.now)

    def run_for(self, seconds, active=False, remote=False):
        posts = []
        for i in range(int(seconds // 3)):
            self.now += 3
            busy = active(i) if callable(active) else active
            posts += self.dog.check({"pi": {"active": busy, "remote": remote, "base": "pi", "slot": 1}})[1]
        return posts

    def test_unread_and_still_is_stuck_and_posted_once(self):
        self.dog.woke("pi", "misc")
        self.assertEqual(self.run_for(81), [])
        posts = self.run_for(600)
        self.assertEqual([(p["reason"], p["channel"]) for p in posts], [("unread", "misc")])
        self.assertEqual(self.dog.state("pi")["level"], "stuck")
        self.assertNotIn("@", notice(posts[0]))

    def test_the_same_missed_message_is_not_posted_again(self):
        self.dog.woke("pi", "misc")
        self.assertEqual(len(self.run_for(3 * 3600)), 1)
        self.dog.seen("pi")
        self.dog.woke("pi", "misc")
        self.assertEqual(len(self.run_for(300)), 1)

    def test_reading_clears_it(self):
        self.dog.woke("pi", "misc")
        self.run_for(200)
        self.dog.seen("pi", "general")
        self.run_for(3)
        self.assertIsNotNone(self.dog.state("pi"))
        self.dog.seen("pi", "misc")
        self.run_for(3)
        self.assertIsNone(self.dog.state("pi"))

    def test_busy_agent_is_only_waiting(self):
        self.dog.woke("pi")
        self.assertEqual(self.run_for(590, active=True), [])
        self.assertIsNone(self.dog.state("pi"))
        self.assertEqual(self.run_for(60, active=True), [])
        self.assertEqual(self.dog.state("pi")["level"], "waiting")

    def test_a_ticking_clock_is_not_work(self):
        self.dog.woke("pi")
        self.assertEqual(len(self.run_for(200, active=lambda i: i % 20 == 0)), 1)

    def test_limit_shows_even_when_the_message_was_read(self):
        self.screen = "You've hit your 5-hour limit · resets 6:10pm" + PROMPT
        posts = self.run_for(120)
        self.assertEqual(posts[0]["reason"], "limit")
        self.assertIn("6:10pm", notice(posts[0]))

    def test_quiet_agent_without_messages_is_fine(self):
        self.assertEqual(self.run_for(3600), [])
        self.assertIsNone(self.dog.state("pi"))

    def test_wrapper_that_does_not_pick_up(self):
        (self.dir / "pi_queue.jsonl").write_text("{}\n")
        self.dog.woke("pi")
        self.assertEqual(self.run_for(120)[0]["reason"], "undelivered")

    def test_remote_agent_gets_more_time_and_no_screen(self):
        self.screen = "You've hit your 5-hour limit"
        self.dog.woke("pi")
        self.assertEqual(self.run_for(890, remote=True), [])
        self.assertEqual(self.run_for(30, remote=True)[0]["reason"], "unread")

    def test_timer_prompt_counts_as_received_once_it_worked(self):
        self.dog.woke("pi", custom=True)
        self.run_for(30, active=True)
        self.assertEqual(self.run_for(300), [])

    def test_job_messages_need_the_job_read(self):
        self.dog.woke("pi", "general", job_id=7)
        self.dog.seen("pi", "general")
        self.assertEqual(len(self.run_for(120)), 1)
        self.dog.seen("pi", job_id=7)
        self.run_for(3)
        self.assertIsNone(self.dog.state("pi"))

    def test_rename_and_forget(self):
        self.dog.woke("agy", "misc")
        self.dog.rename("agy", "pi")
        self.assertEqual(len(self.run_for(120)), 1)
        self.assertEqual([w["channel"] for w in self.dog.forget("pi")], ["misc"])
        self.assertIsNone(self.dog.state("pi"))

    def test_exact_pane_target_used_and_preserved_across_rename(self):
        seen_targets = []
        dog = Watchdog(self.dir, slug="proj",
                       screen=lambda targets: (seen_targets.append(list(targets)), PROMPT)[1],
                       clock=lambda: self.now)
        dog.set_target("agy", "%42")
        dog.rename("agy", "pi")
        dog.woke("pi")
        for _ in range(30):
            self.now += 3
            dog.check({"pi": {"active": False, "remote": False, "base": "pi", "slot": 1}})
        self.assertTrue(seen_targets)
        self.assertTrue(all(t == ["%42"] for t in seen_targets), seen_targets)
        dog.forget("pi")
        seen_targets.clear()
        dog.woke("pi")
        for _ in range(30):
            self.now += 3
            dog.check({"pi": {"active": False, "remote": False, "base": "pi", "slot": 1}})
        self.assertTrue(all(t == ["agentchattr-proj-pi"] for t in seen_targets), seen_targets)


class LookBackTests(unittest.TestCase):
    """After a server restart the wake-ups in memory are gone; the saved read positions are not."""

    def test_only_mentions_the_agent_has_not_read(self):
        import app
        import mcp_bridge
        from agents import AgentTrigger
        from registry import RuntimeRegistry
        from router import Router
        from store import MessageStore
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        store = MessageStore(str(Path(tmp) / "log.jsonl"))
        reg = RuntimeRegistry(data_dir=tmp)
        trigger = AgentTrigger(reg, data_dir=tmp)
        read = store.add("ben", "@pi one", channel="misc")
        store.add("ben", "@pi two", channel="misc")
        store.add("ben", "@codex @pi three", channel="new")
        store.add("pi", "@pi me", channel="misc")
        cursors = {"pi": {"misc": read["id"]}}
        with patch.multiple(app, store=store, registry=reg, agents=trigger, router=Router(["pi", "codex"], "none"),
                            room_settings={}, _started_at=time.time() + 1), \
                patch.object(mcp_bridge, "_cursors", cursors):
            app._find_unread_mentions({"pi", "codex"})
        self.assertEqual([w["channel"] for w in trigger.watchdog.forget("pi")], ["misc", "new"])
        self.assertEqual(trigger.watchdog.forget("codex"), [])

    def test_lan_agents_are_woken_again_once_per_channel(self):
        import app
        import mcp_bridge
        from agents import AgentTrigger, RemoteOutbox
        from registry import RuntimeRegistry
        from router import Router
        from store import MessageStore
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        store = MessageStore(str(Path(tmp) / "log.jsonl"))
        reg = RuntimeRegistry(data_dir=tmp)
        reg._fixed_bases = {"mac"}
        box = RemoteOutbox()
        first = store.add("ben", "@mac zero", channel="misc")
        store.add("ben", "@mac one", channel="misc")
        store.add("ben", "@mac two", channel="misc")
        with patch.multiple(app, store=store, registry=reg, agents=AgentTrigger(reg, data_dir=tmp, remote=box),
                            remote_outbox=box, router=Router(["mac"], "none"), room_settings={},
                            _started_at=time.time() + 1), \
                patch.object(mcp_bridge, "_cursors", {"mac": {"misc": first["id"]}}):
            app._find_unread_mentions({"mac"})
        self.assertEqual([e["channel"] for _, e in box.take("mac")], ["misc"])


class ServerRestartTests(unittest.TestCase):
    def test_a_client_with_an_old_number_still_gets_new_wakeups(self):
        """The first poll after a restart is empty, the next one sends the old number with the new boot."""
        from agents import RemoteOutbox
        before = RemoteOutbox()
        for _ in range(540):
            before.push("mac", {"n": "old"})
        old_number = before.take("mac")[-1][0]
        time.sleep(0.6)
        after = RemoteOutbox()
        self.assertEqual(after.take("mac", old_number, before.boot), [])
        after.push("mac", {"n": "new"})
        self.assertEqual([e["n"] for _, e in after.take("mac", old_number, after.boot)], ["new"])
        self.assertEqual([e["n"] for _, e in after.take("mac", 540, after.boot)], ["new"])


class BacktickTagTests(unittest.TestCase):
    def test_sender_learns_that_a_quoted_tag_woke_nobody(self):
        import mcp_bridge
        from router import Router

        class Registry:
            is_registered = staticmethod(lambda name: name in ("pi", "agy"))
            unclear_tag_note = staticmethod(lambda names: "")

        with patch.multiple(mcp_bridge, router=Router(["pi", "agy", "codex"], "none"), registry=Registry()):
            self.assertIn("pi got no notification", mcp_bridge._tag_notes("ask `@pi` please", "agy"))
            for text in ("ask @pi please", "@pi see `@pi`", "I am `@agy`", "`@codex` is closed"):
                self.assertEqual(mcp_bridge._tag_notes(text, "agy"), "", text)


if __name__ == "__main__":
    unittest.main()
