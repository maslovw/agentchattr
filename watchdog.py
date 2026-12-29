"""Notices agents that got a message but cannot read or answer it.

The wrapper's heartbeat only proves that the wrapper lives: an agent that has hit
its usage limit, or waits for a yes/no in its terminal, looked online for hours.
This module compares three things the server already has: which wake-ups are still
unread, whether the agent's screen moves, and what the last lines of a local
agent's tmux window say. Nothing from the screen is repeated in the chat, only one
of the fixed reasons below and a reset time.
"""

import os
import re
import subprocess
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

UNREAD_IDLE = 90          # unread this long while nothing moves: stuck
UNREAD_IDLE_REMOTE = 900  # LAN agents can look idle during a long command (seen: 5 min of tests)
UNREAD_BUSY = 600         # unread this long while it works: only "waiting"
IDLE_WINDOW = 60          # a screen counts as still if it hardly moved in this time
IDLE_BLIPS = 2            # ...a clock in the status line may tick now and then
NOTICE_REPEAT = 1800      # the same trouble is not posted again within this time
TAIL_LINES = 16

_BULLETS = " \t│┃|⎿└●■•⚠✗×*·"
_LIMIT = re.compile(r"(you['’]ve hit your\b.{0,20}\blimit|usage limit reached|(weekly|monthly|weekly/monthly) limit exhausted"
                    r"|(error: ?)?429\b)", re.I)
_LOGIN = re.compile(r"(please run /login|invalid api key|not logged in|please log ?in)", re.I)
_ERROR = re.compile(r"(api error\b|stream disconnected)", re.I)
_CHOICE = re.compile(r"\s*[│┃|]?\s*[❯›>▶]\s*\d+[.)]\s+\S")
# A person's own message can start with "1." too; only a dialog says how to answer it.
_DIALOG = re.compile(r"\besc to (cancel|exit|reject)|\b(enter|return) to (confirm|select|continue|submit)", re.I)
_TYPED = re.compile(r"\s*[│┃|]?\s*[❯›>]\s*use mcp to read\b", re.I)
_RESET_ISO = re.compile(r"reset at (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)")
_RESET_CODEX = re.compile(r"try again\s+at (?:([A-Z][a-z]{2} \d{1,2})(?:st|nd|rd|th)?, \d{4} )?(\d{1,2}:\d\d [AP]M)")
_RESET = re.compile(r"resets? (?:at |on )?((?:[A-Z][a-z]{2} \d{1,2},? (?:at )?)?\d{1,2}(?::\d\d)? ?[ap]m|\d{1,2}:\d\d)\b")

REASONS = {
    "limit": "has reached its usage limit",
    "question": "is waiting for an answer in its terminal",
    "login": "needs to be logged in again",
    "error": "stopped with an error",
    "typed": "has the message in its terminal but did not start on it",
    "undelivered": "is not picking up messages (its wrapper does not respond)",
    "unread": "is not reacting",
}
SHORT = {"limit": "limit", "question": "needs an answer", "login": "needs login", "error": "error",
         "typed": "not reacting", "undelivered": "not reachable", "unread": "not reacting"}


def _reset_time(text: str, now: float) -> str:
    m = _RESET_ISO.search(text)
    if m:
        # Only z.ai writes it like this, and it means Chinese time.
        when = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=ZoneInfo("Asia/Shanghai"))
        local = when.astimezone()
        same_day = local.date() == datetime.fromtimestamp(now).date()
        return local.strftime("%H:%M" if same_day else "%d %b %H:%M")
    m = _RESET_CODEX.search(text)
    if m:
        return " ".join(filter(None, m.groups()))
    m = _RESET.search(text)
    return m.group(1) if m else ""


def read_screen(screen: str, now: float | None = None) -> tuple[str, str]:
    """(reason, reset time) from the last lines of a terminal, or ("", "").

    A phrase only counts at the start of a line, so an agent that writes about
    limits in the middle of a sentence is not taken for one that hit them.
    """
    lines = [l for l in screen.splitlines() if l.strip()][-TAIL_LINES:]
    if any(_CHOICE.match(l) for l in lines) and _DIALOG.search(" ".join(l.strip(_BULLETS) for l in lines)):
        return "question", ""
    for i in range(len(lines) - 1, -1, -1):
        if "esc to interrupt" in lines[i]:
            break  # Working again: a limit or error further up is an old one.
        # Narrow windows wrap the message, so look at this line and the next few together.
        text = " ".join(l.strip(_BULLETS) for l in lines[i:i + 5])
        if _LIMIT.match(text):
            return "limit", _reset_time(text, now or time.time())
        if _LOGIN.match(text):
            return "login", ""
        if _ERROR.match(text):
            return "error", ""
    if any(_TYPED.match(l) for l in lines[-8:]):
        return "typed", ""
    return "", ""


def tmux_screen(names: list[str]) -> str | None:
    """The visible text of the first of these terminal targets that exists.

    Supported target formats:
      - 'herdr:<session>:<pane_id>' (exact Herdr pane read via `herdr pane read`)
      - '%<N>' (exact tmux pane ID via `tmux capture-pane -t %N`)
      - '<session_name>' (legacy tmux session name via `tmux capture-pane -t =<name>:`)
    """
    for name in names:
        run_env = None
        if name.startswith("herdr:"):
            parts = name.split(":", 2)
            if len(parts) != 3 or not parts[2]:
                continue
            _, sess, pane_id = parts
            cmd = ["herdr"]
            if sess:
                cmd.extend(["--session", sess])
                if any(k in os.environ for k in ("HERDR_SOCKET_PATH", "HERDR_SESSION", "HERDR_ENV")):
                    run_env = {
                        k: v for k, v in os.environ.items()
                        if k not in ("HERDR_ENV", "HERDR_SESSION", "HERDR_SOCKET_PATH",
                                     "HERDR_WORKSPACE_ID", "HERDR_TAB_ID", "HERDR_PANE_ID")
                    }
            cmd.extend(["pane", "read", pane_id, "--source", "visible"])
        else:
            target = name if name.startswith("%") else f"={name}:"
            cmd = ["tmux", "capture-pane", "-p", "-t", target]
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=2, env=run_env)
        except (OSError, subprocess.SubprocessError):
            return None
        if r.returncode == 0:
            return r.stdout.decode("utf-8", errors="replace")
    return None


class Watchdog:
    def __init__(self, data_dir: str | Path = "./data", *, slug: str = "", screen=tmux_screen, clock=time.time):
        self._data_dir = Path(data_dir)
        # The launcher names sessions after the project folder that holds .agentchattr.
        if not slug and self._data_dir.name == ".agentchattr":
            slug = self._data_dir.resolve().parent.name
        self._slug = re.sub(r"[^\w-]+", "-", slug.strip())
        self._screen = screen
        self._now = clock
        self._lock = threading.Lock()
        self._unread: dict[str, list[dict]] = {}
        self._moved: dict[str, deque] = {}
        self._since: dict[str, float] = {}     # first look at each agent
        self._state: dict[str, dict] = {}
        self._targets: dict[str, str] = {}     # agent name -> exact tmux pane ID (e.g. "%25")
        self._posted: dict[tuple[str, str], tuple] = {}  # -> (when, oldest unread message)

    def set_target(self, name: str, target: str | None):
        """Record the exact tmux pane ID reported by a local wrapper."""
        cleaned = (target or "").strip()
        with self._lock:
            if cleaned:
                self._targets[name] = cleaned
            else:
                self._targets.pop(name, None)

    def _get_target(self, name: str) -> str:
        with self._lock:
            return self._targets.get(name, "")

    # --- what happens in the chat ---

    def woke(self, name: str, channel: str = "general", job_id: int | None = None, custom: bool = False,
             at: float | None = None):
        with self._lock:
            self._unread.setdefault(name, []).append(
                {"at": at or self._now(), "channel": channel, "job_id": job_id or None, "custom": custom, "moved": 0})

    def seen(self, name: str, channel: str = "", job_id: int = 0):
        """The agent read or wrote here. No channel and no job means it read everything."""
        with self._lock:
            left = [w for w in self._unread.get(name, []) if not (
                w["custom"]
                or (job_id and w["job_id"] == job_id)
                or (not job_id and not w["job_id"] and channel in ("", w["channel"])))]
            self._unread[name] = left

    def rename(self, old: str, new: str):
        with self._lock:
            for d in (self._unread, self._moved, self._since, self._state, self._targets):
                if old in d:
                    d[new] = d.pop(old)

    def forget(self, name: str) -> list[dict]:
        """Drop an agent that is gone; returns the wake-ups it never read."""
        with self._lock:
            for d in (self._moved, self._since, self._state, self._targets):
                d.pop(name, None)
            return self._unread.pop(name, [])

    # --- what the page shows ---

    def state(self, name: str) -> dict | None:
        with self._lock:
            return self._state.get(name)

    def _sessions(self, name: str, base: str, slot: int) -> list[str]:
        # A renamed agent keeps the session name it was started with.
        names = [name] + ([base] if slot == 1 and base != name else [])
        prefix = f"agentchattr-{self._slug}-" if self._slug else "agentchattr-"
        return [prefix + n for n in names]

    def check(self, agents: dict[str, dict]) -> tuple[bool, list[dict]]:
        """agents: name -> {active, remote, base, slot}. Returns (changed, new troubles to post)."""
        now = self._now()
        changed, posts = False, []
        for name, info in agents.items():
            with self._lock:
                self._since.setdefault(name, now)
                moved = self._moved.setdefault(name, deque())
                if info["active"]:
                    moved.append(now)
                while moved and moved[0] < now - IDLE_WINDOW:
                    moved.popleft()
                idle = len(moved) <= IDLE_BLIPS and now - self._since[name] >= IDLE_WINDOW
                for w in self._unread.get(name, []):
                    w["moved"] += bool(info["active"])
                # A timer's own prompt need not touch the chat: work after it is enough.
                self._unread[name] = [w for w in self._unread.get(name, [])
                                      if not (w["custom"] and w["moved"] > IDLE_BLIPS)]
                unread = list(self._unread[name])
            new = self._judge(name, info, idle, unread, now)
            with self._lock:
                old = self._state.get(name)
                if new and old and (old["level"], old["reason"]) == (new["level"], new["reason"]):
                    new["since"] = old["since"]
                if new != old:
                    changed = True
                    self._state.pop(name, None)
                    if new:
                        self._state[name] = new
                if new and new["level"] == "stuck":
                    key = (name, new["reason"])
                    at, about = self._posted.get(key, (-NOTICE_REPEAT, None))
                    oldest = min((w["at"] for w in unread), default=None)
                    # One line per missed message; the pill stays red until it is read.
                    if now - at >= NOTICE_REPEAT and (oldest is None or oldest != about):
                        self._posted[key] = (now, oldest)
                        posts.append({"name": name, "channel": unread[0]["channel"] if unread else "", **new})
        with self._lock:
            for name in [n for n in self._state if n not in agents]:
                del self._state[name]
                changed = True
        return changed, posts

    def _judge(self, name, info, idle, unread, now) -> dict | None:
        oldest = min((w["at"] for w in unread), default=now)
        age = now - oldest

        def result(level, reason, resets=""):
            text = f"{name} {REASONS[reason]}" if level == "stuck" else f"{name} is busy, a message is waiting"
            if resets:
                text += f" (resets {resets})"
            short = SHORT[reason] if level == "stuck" else "message waiting"
            if resets:
                short += f" until {resets}"
            return {"level": level, "reason": reason, "short": short, "text": text,
                    "since": oldest if unread else now, "unread": len(unread)}

        if not idle:
            return result("waiting", "unread") if age >= UNREAD_BUSY else None
        reason, resets = "", ""
        if not info.get("remote"):
            exact_target = info.get("tmux_target") or self._get_target(name)
            targets = [exact_target] if exact_target else self._sessions(name, info.get("base") or name, info.get("slot", 1))
            screen = self._screen(targets)
            if screen:
                reason, resets = read_screen(screen, now)
        if reason and reason != "typed":
            return result("stuck", reason, resets)
        if age < (UNREAD_IDLE_REMOTE if info.get("remote") else UNREAD_IDLE):
            return None
        queue = self._data_dir / f"{name}_queue.jsonl"
        if not info.get("remote") and queue.exists() and queue.stat().st_size:
            reason = "undelivered"
        return result("stuck", reason or "unread")


def notice(trouble: dict) -> str:
    """The line posted in the chat. No @: it must not wake anybody."""
    text = trouble["text"]
    if trouble["unread"]:
        n = trouble["unread"]
        since = datetime.fromtimestamp(trouble["since"]).strftime("%H:%M")
        text += f". {n} unread message{'s' if n > 1 else ''} since {since}"
    return text + "."
