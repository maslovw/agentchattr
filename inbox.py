"""Messages for one person: who tagged them, replied to them or asked something with buttons, and which are still unread.

Messages that only name them, without the @, are kept apart: there are far too many of them to count.

What has been read is kept here and not in the browser, so phone and computer show the same.
"""

import json
import os
import re
import threading
from pathlib import Path


def _buttons(m: dict) -> bool | None:
    """True: this message has buttons that wait for an answer. False: they have been answered. None: it has none."""
    meta = m.get("metadata") or {}
    if m.get("type") == "decision" and meta.get("choices"):
        return not meta.get("resolved")
    if m.get("type") in ("job_proposal", "rule_proposal"):
        return meta.get("status", "pending") == "pending"
    return None


class Inbox:
    def __init__(self, path: str, store):
        self._path = Path(path)
        self._store = store
        self._lock = threading.Lock()
        self._read: dict[str, dict] = {}  # name -> {"upto": id, "ids": [read ids above it]}
        try:
            data = json.loads(self._path.read_text("utf-8"))
            self._read = {k: {"upto": int(v["upto"]), "ids": [int(i) for i in v["ids"]]} for k, v in data.items()}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            print(f"  Warning: {self._path.name} is unreadable, starting with everything up to now as read")

    def _save(self):
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._read), "utf-8")
        os.replace(tmp, self._path)

    def _state(self, who: str, msgs: list[dict]) -> dict:
        """The first time, everything before the person's own newest message counts as read."""
        if who not in self._read:
            own = [m["id"] for m in msgs if m.get("sender", "").lower() == who]
            self._read[who] = {"upto": own[-1] if own else self._store.last_id, "ids": []}
            self._save()
        return self._read[who]

    def messages(self, name: str, named: bool = False) -> list[dict]:
        """Every message for this person, oldest first, each with "unread". Their own reply to one makes it read,
        and so does an answer with its buttons. With named=True: the others, whose text has the name without the @."""
        who = name.lower()
        tag = re.compile(rf"(?<![\w@-])@{re.escape(name)}(?![\w-])", re.IGNORECASE)
        plain = re.compile(rf"(?<![\w@/.-]){re.escape(name)}(?![\w@])", re.IGNORECASE)
        msgs = self._store.get_since(-1)
        with self._lock:
            state = self._state(who, msgs)
            upto, ids = state["upto"], set(state["ids"])
        own, answered = set(), set()
        for m in msgs:
            if m.get("sender", "").lower() == who:
                own.add(m["id"])
                answered.add(m.get("reply_to"))
        out = []
        for m in msgs:
            if m["id"] in own or m.get("type") in ("system", "join"):
                continue
            text, waiting = m.get("text", ""), _buttons(m)
            mine = m.get("reply_to") in own or waiting is not None or bool(tag.search(text))
            if not mine and named and plain.search(text) or mine and not named:
                unread = m["id"] > upto and m["id"] not in ids and m["id"] not in answered and waiting is not False
                out.append({**m, "unread": unread})
        return out

    def mark_read(self, name: str, ids: list[int]):
        who = name.lower()
        msgs = self._store.get_since(-1)
        with self._lock:
            state = self._state(who, msgs)
            state["ids"] = sorted({i for i in [*state["ids"], *ids] if i > state["upto"]})
            self._save()
