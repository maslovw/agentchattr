"""Messages for one person: tagged or replied to, and what they have read."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app
from inbox import Inbox
from store import MessageStore


class InboxTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = MessageStore(str(self.dir / "log.jsonl"))
        self.old = self.add("claude", "@Ben an old one")
        self.mine = self.add("Ben", "@claude please look")
        self.inbox = Inbox(str(self.dir / "inbox.json"), self.store)

    def add(self, sender, text, **kw):
        return self.store.add(sender, text, **kw)["id"]

    def unread(self, name="Ben"):
        return [m["id"] for m in self.inbox.messages(name) if m["unread"]]

    def test_tags_and_replies_count_and_nothing_else(self):
        self.unread()  # the page has been open before
        reply = self.add("claude", "done", reply_to=self.mine)
        tag = self.add("agy", "see (@ben), thanks", channel="other")
        self.add("agy", "@Benny and @Ben-2 and a@Ben and @claude")
        self.add("Ben", "@Ben a note to myself")
        self.add("system", "Ben: @Ben joined", msg_type="system")
        self.add("agy", "to claude", reply_to=reply)
        self.assertEqual(self.unread(), [reply, tag])

    def test_the_first_time_everything_before_your_own_newest_message_is_read(self):
        self.assertEqual([(m["id"], m["unread"]) for m in self.inbox.messages("Ben")], [(self.old, False)])

    def test_read_is_kept_across_a_restart_and_per_person(self):
        a, b = self.add("claude", "@Ben one @Ann"), self.add("claude", "@Ben two")
        self.assertEqual(self.unread(), [a, b])
        self.inbox.mark_read("BEN", [a, a])
        self.assertEqual(self.unread(), [b])
        self.inbox = Inbox(str(self.dir / "inbox.json"), self.store)
        self.assertEqual(self.unread("ben"), [b])
        self.assertEqual(self.unread("Ann"), [])  # someone who has never written starts with nothing unread
        later = self.add("claude", "@Ann hello")
        self.assertEqual(self.unread("Ann"), [later])

    def test_buttons_count_until_they_are_answered(self):
        self.unread()
        card = self.add("agy", "Which one?", msg_type="decision", metadata={"choices": ["A", "B"], "resolved": False})
        job = self.add("agy", "A job", msg_type="job_proposal", metadata={"title": "x", "status": "pending"})
        rule = self.add("agy", "A rule", msg_type="rule_proposal", metadata={"rule_id": 1, "status": "pending"})
        self.add("agy", "no buttons", msg_type="decision", metadata={})
        self.assertEqual(self.unread(), [card, job, rule])
        self.store.update_message(card, {"metadata": {"choices": ["A", "B"], "resolved": True, "chosen": "A"}})
        self.store.update_message(job, {"metadata": {"title": "x", "status": "accepted"}})
        self.assertEqual(self.unread(), [rule])
        self.assertEqual([m["id"] for m in self.inbox.messages("Ben")], [self.old, card, job, rule])
        self.inbox.mark_read("Ben", [rule])
        self.assertEqual(self.unread(), [])

    def test_the_name_without_the_at_is_a_list_of_its_own(self):
        self.unread()
        named = [self.add("agy", t) for t in ("waits for Ben's yes", "BEN: please", "a yes (ben)", "Ben-only")]
        self.add("agy", "Benny, @Ben-2, a@ben.org, /home/ben/x, ben@home, Reuben")
        tagged = self.add("agy", "@Ben, this is for Ben")
        self.add("Ben", "Ben was here")
        self.add("system", "Ben joined", msg_type="system")
        card = self.add("agy", "Ben, which one?", msg_type="decision", metadata={"choices": ["A"], "resolved": False})
        got = self.inbox.messages("Ben", named=True)
        self.assertEqual([m["id"] for m in got if m["unread"]], named)
        self.assertEqual(self.unread(), [tagged, card])
        self.inbox.mark_read("Ben", named[:3])
        self.assertEqual([m["id"] for m in self.inbox.messages("Ben", named=True) if m["unread"]], named[3:])

    def test_replying_makes_it_read(self):
        a = self.add("claude", "which one?", reply_to=self.mine)
        self.unread()
        self.add("Ben", "the first", reply_to=a)
        self.assertEqual(self.unread(), [])

    def test_a_broken_file_does_not_stop_the_chat(self):
        for text in ("{half", "[]", '{"ben": 5}'):
            (self.dir / "inbox.json").write_text(text)
            self.assertEqual(Inbox(str(self.dir / "inbox.json"), self.store).messages("Ben")[0]["unread"], False)

    def test_over_http(self):
        a = self.add("claude", "x" * 500, reply_to=self.mine)
        with patch.object(app, "store", self.store), patch.object(app, "inbox", self.inbox), \
                patch.dict(app.room_settings, {"username": "Ben"}):
            client = TestClient(app.app)
            got = client.get("/api/inbox").json()
            self.assertEqual((got["unread"], [m["id"] for m in got["messages"]]), (1, [a]))
            self.assertEqual(got["messages"][0]["reply_quote"]["sender"], "Ben")
            self.assertEqual([m["id"] for m in client.get("/api/inbox?all=1").json()["messages"]], [a, self.old])
            only = self.add("claude", "Ben knows")
            got = client.get("/api/inbox?named=1").json()
            self.assertEqual((got["unread"], [m["id"] for m in got["messages"]]), (1, [only]))
            for bad in ({}, [], {"ids": "1"}, {"ids": [True]}, {"ids": ["1"]}):
                self.assertEqual(client.post("/api/inbox/read", json=bad).status_code, 400, bad)
            self.assertEqual(client.post("/api/inbox/read", json={"ids": [a]}).status_code, 200)
            self.assertEqual(client.get("/api/inbox").json(), {"unread": 0, "messages": []})
        self.assertEqual(json.loads((self.dir / "inbox.json").read_text())["ben"]["ids"], [a])


if __name__ == "__main__":
    unittest.main()
