"""Agent trigger — writes to queue files picked up by visible worker terminals.

Token clients on other machines (tokens.py) have no shared disk, so their
wake-ups go to an in-memory outbox that client.py fetches by long-poll.
"""

import json
import logging
import os
import threading
import time
import uuid
from pathlib import Path

from watchdog import Watchdog

log = logging.getLogger(__name__)

# A note nobody picked up in this long is out of date, e.g. left by an agent closed last week.
NOTE_MAX_AGE = 60 * 60
COMMAND_MAX_AGE = 60  # "//clear" was meant for the session that was open then, not a later one


def take_notes(queue_file: Path) -> list[dict]:
    """The notes waiting for an agent, oldest first. Each note is handed out once."""
    taken = queue_file.with_suffix(".taken")  # still there only if a wrapper died while reading it
    if not taken.exists():
        if not queue_file.exists() or queue_file.stat().st_size == 0:
            return []
        # Move the file first, so a note written while we read starts a new file instead of being wiped.
        os.replace(queue_file, taken)
        time.sleep(0.05)  # the server may be finishing a line
    written = taken.stat().st_mtime
    lines = taken.read_text("utf-8", errors="replace").splitlines()
    taken.unlink()
    notes = []
    for line in lines:
        try:
            note = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(note, dict):
            continue
        max_age = COMMAND_MAX_AGE if note.get("raw") else NOTE_MAX_AGE
        if time.time() - note.get("at", written) < max_age:
            notes.append(note)
    return notes


def move_notes(old_file: Path, new_file: Path):
    """Keep the notes of an agent that was renamed before it read them."""
    try:
        notes = take_notes(old_file)
        if notes:
            with open(new_file, "a", encoding="utf-8") as f:
                f.writelines(json.dumps(note) + "\n" for note in notes)
    except OSError as exc:  # the agent's own watcher got there first, or the disk refused
        log.warning("Could not move notes from %s: %s", old_file.name, exc)


class RemoteOutbox:
    """Pending wake-ups per token client, fetched via GET /api/agent/wait.

    Entries carry a sequence number; the client acknowledges everything up to
    the last number it processed by passing it as `after` on its next poll.
    `boot` changes on every server start so a client never acknowledges new
    entries with a number left over from the previous run.
    """

    MAX_PENDING = 20

    def __init__(self):
        self._lock = threading.Lock()
        self._queues: dict[str, list[tuple[int, dict]]] = {}
        # Never start below an earlier run: clients in use keep their old number after a server
        # restart, and every wake-up numbered below it would be dropped as already received.
        self._seq = int(time.time() * 1000)
        self.boot = uuid.uuid4().hex[:12]

    def push(self, name: str, entry: dict):
        with self._lock:
            self._seq += 1
            queue = self._queues.setdefault(name, [])
            queue.append((self._seq, entry))
            del queue[:-self.MAX_PENDING]

    def take(self, name: str, after: int = 0, boot: str = "") -> list[tuple[int, dict]]:
        """Drop acknowledged entries (seq <= after) and return the rest."""
        if boot != self.boot:
            after = 0
        with self._lock:
            queue = self._queues.get(name, [])
            queue[:] = [(seq, e) for seq, e in queue if seq > after]
            return list(queue)

    def drop(self, name: str):
        with self._lock:
            self._queues.pop(name, None)


class AgentTrigger:
    def __init__(self, registry, data_dir: str = "./data", remote: RemoteOutbox | None = None):
        self._registry = registry
        self._data_dir = Path(data_dir)
        self._remote = remote
        self.watchdog = Watchdog(data_dir, slug=os.environ.get("AGENTCHATTR_REPO_SLUG", ""))

    def is_available(self, name: str) -> bool:
        # Token clients queue while offline and get the wake-up when they reconnect.
        return self._registry.is_registered(name) or self._registry.is_fixed(name)

    def _push_remote(self, agent_name: str, entry: dict) -> bool:
        if self._remote is None or not self._registry.is_fixed(agent_name):
            return False
        self._remote.push(agent_name, entry)
        log.info("Queued @%s remote trigger (ch=%s, job=%s)", agent_name,
                 entry.get("channel"), entry.get("job_id"))
        return True

    def get_status(self) -> dict:
        from mcp_bridge import is_online, is_active, get_role
        instances = self._registry.get_all()
        return {
            name: {
                "available": is_online(name),
                "busy": is_active(name),
                "label": info["label"],
                "color": info["color"],
                "role": get_role(name),
                "trouble": self.watchdog.state(name),
            }
            for name, info in instances.items()
        }

    async def trigger(self, agent_name: str, message: str = "", channel: str = "general",
                      job_id: int | None = None, **kwargs):
        """Write to the agent's queue file. The worker terminal picks it up."""
        queue_file = self._data_dir / f"{agent_name}_queue.jsonl"
        self._data_dir.mkdir(parents=True, exist_ok=True)

        entry = {
            "at": time.time(),
            "sender": message.split(":")[0].strip() if ":" in message else "?",
            "text": message,
            "time": time.strftime("%H:%M:%S"),
            "channel": channel,
        }
        custom_prompt = kwargs.get("prompt", "")
        if isinstance(custom_prompt, str) and custom_prompt.strip():
            entry["prompt"] = custom_prompt.strip()
            if kwargs.get("raw"):
                entry["raw"] = True  # typed exactly as it is: no role, rules or hints added
        if job_id is not None:
            entry["job_id"] = job_id

        if not entry.get("raw"):
            self.watchdog.woke(agent_name, channel, job_id, custom="prompt" in entry)

        if self._push_remote(agent_name, entry):
            return

        with open(queue_file, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")

        log.info("Queued @%s trigger (ch=%s, job=%s): %s", agent_name, channel, job_id, message[:80])

    def trigger_sync(self, agent_name: str, message: str = "", channel: str = "general",
                     job_id: int | None = None, **kwargs):
        """Synchronous version of trigger — writes to queue file without async."""
        queue_file = self._data_dir / f"{agent_name}_queue.jsonl"
        self._data_dir.mkdir(parents=True, exist_ok=True)

        entry = {
            "at": time.time(),
            "sender": message.split(":")[0].strip() if ":" in message else "?",
            "text": message,
            "time": time.strftime("%H:%M:%S"),
            "channel": channel,
        }
        custom_prompt = kwargs.get("prompt", "")
        if isinstance(custom_prompt, str) and custom_prompt.strip():
            entry["prompt"] = custom_prompt.strip()
            if kwargs.get("raw"):
                entry["raw"] = True  # typed exactly as it is: no role, rules or hints added
        if job_id is not None:
            entry["job_id"] = job_id

        if not entry.get("raw"):
            self.watchdog.woke(agent_name, channel, job_id, custom="prompt" in entry)

        if self._push_remote(agent_name, entry):
            return

        with open(queue_file, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")

        log.info("Queued @%s trigger (ch=%s, job=%s): %s", agent_name, channel, job_id, message[:80])
