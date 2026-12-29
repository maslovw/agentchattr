"""Mac/Linux agent injection — hosts agents in tmux and pastes prompts to exact panes.

Called by wrapper.py on Mac and Linux. Requires tmux to be installed.
  - Mac:   brew install tmux
  - Linux: apt install tmux  (or yum, pacman, etc.)

How it works:
  1. Hosts all agents inside one shared tmux session by default (one window per
     agent), or places an agent into an explicitly specified session, window,
     and/or pane.
  2. Records the agent's exact immutable tmux pane ID (e.g. '%25') at launch.
  3. Queue watcher delivers prompts directly to that exact pane as ONE bracketed
     paste ('tmux load-buffer' + 'tmux paste-buffer -p -t %25'), then presses
     Enter — never to whichever pane happens to be active.
  4. Activity monitoring, liveness tracking, and Ctrl+C cleanup all target that
     exact pane so other agents in the shared session are never disturbed.
"""

from dataclasses import dataclass
import os
import shlex
import shutil
import subprocess
import sys
import threading
import time
import uuid

TMUX_COMMAND_TIMEOUT = 5.0

_PANE_FORMAT = (
    "#{session_id}\t#{session_name}\t#{window_id}\t#{window_index}\t"
    "#{window_name}\t#{pane_id}\t#{pane_index}\t#{pane_dead}"
)


@dataclass(frozen=True)
class TmuxTarget:
    """Requested tmux destination for an agent.

    Any combination of session (name or $id), window (@id, index, or name),
    and pane (%id or index) may be supplied.
    """
    session: str | None = None
    window: str | None = None
    pane: str | None = None


@dataclass(frozen=True)
class PaneInfo:
    """Concrete, resolved tmux pane metadata."""
    session_id: str
    session_name: str
    window_id: str
    window_index: str
    window_name: str
    pane_id: str
    pane_index: str
    pane_dead: bool = False

    @property
    def address(self) -> str:
        """Human-readable exact address: session:window_id.pane_id."""
        return f"{self.session_name}:{self.window_id}.{self.pane_id}"


class PaneRef:
    """Thread-safe holder for the agent's currently active tmux pane."""

    def __init__(self, pane: PaneInfo | None = None):
        self._lock = threading.Lock()
        self._pane: PaneInfo | None = pane

    def set(self, pane: PaneInfo | None) -> None:
        with self._lock:
            self._pane = pane

    def clear(self) -> None:
        self.set(None)

    def get(self) -> PaneInfo | None:
        with self._lock:
            return self._pane

    @property
    def pane_id(self) -> str | None:
        pane = self.get()
        return pane.pane_id if pane else None

    def get_pane_id(self) -> str | None:
        return self.pane_id


def _exact(session_name: str) -> str:
    """A tmux target for this session and no other. A bare name also matches any
    session it is a prefix of, so 'agentchattr-claude' would otherwise reach
    'agentchattr-claude-2' whenever the first is gone. Session IDs ($N) are
    already exact."""
    if session_name.startswith("$"):
        return session_name
    return "=" + session_name


def _session_exists(session_name: str, *, env: dict | None = None) -> bool:
    """Return True while the tmux session is still alive."""
    result = subprocess.run(
        ["tmux", "has-session", "-t", _exact(session_name)],
        capture_output=True, env=env,
    )
    return result.returncode == 0


def _check_tmux():
    """Verify tmux is installed, exit with helpful message if not."""
    if shutil.which("tmux"):
        return
    print("\n  Error: tmux is required for auto-trigger on Mac/Linux.")
    if sys.platform == "darwin":
        print("  Install: brew install tmux")
    else:
        print("  Install: apt install tmux  (or yum/pacman equivalent)")
    sys.exit(1)


def _parse_pane_info(line: str) -> PaneInfo | None:
    parts = line.rstrip("\r\n").split("\t")
    if len(parts) != 8 or not parts[5]:
        return None
    return PaneInfo(
        session_id=parts[0],
        session_name=parts[1],
        window_id=parts[2],
        window_index=parts[3],
        window_name=parts[4],
        pane_id=parts[5],
        pane_index=parts[6],
        pane_dead=(parts[7] == "1"),
    )


def _list_panes(*, env: dict | None = None, timeout: float = TMUX_COMMAND_TIMEOUT) -> list[PaneInfo]:
    """Snapshot every pane known to the tmux server. Returns [] if no server runs."""
    result = subprocess.run(
        ["tmux", "list-panes", "-a", "-F", _PANE_FORMAT],
        capture_output=True, timeout=timeout, env=env,
    )
    if result.returncode != 0:
        return []
    panes: list[PaneInfo] = []
    for line in result.stdout.decode(errors="replace").splitlines():
        info = _parse_pane_info(line)
        if info is not None:
            panes.append(info)
    return panes


def _find_pane_by_id(pane_id: str, *, env: dict | None = None) -> PaneInfo | None:
    for pane in _list_panes(env=env):
        if pane.pane_id == pane_id:
            return pane
    return None


def _pane_alive(pane_id: str, *, env: dict | None = None) -> bool:
    """Return True while the exact pane exists and its process has not exited."""
    pane = _find_pane_by_id(pane_id, env=env)
    return pane is not None and not pane.pane_dead


def _match_session(pane: PaneInfo, session: str) -> bool:
    if session.startswith("$"):
        return pane.session_id == session
    return pane.session_name == session


def _filter_window(panes: list[PaneInfo], window: str) -> list[PaneInfo]:
    """Filter panes belonging to the requested window (@id, index, or exact name)."""
    if window.startswith("@"):
        return [p for p in panes if p.window_id == window]
    by_index = [p for p in panes if p.window_index == window]
    if by_index:
        return by_index
    return [p for p in panes if p.window_name == window]


def _match_pane(pane: PaneInfo, spec: str) -> bool:
    if spec.startswith("%"):
        return pane.pane_id == spec
    return pane.pane_index == spec


def _resolve_target_pane(
    target: TmuxTarget,
    *,
    panes: list[PaneInfo] | None = None,
    env: dict | None = None,
) -> PaneInfo | None:
    """Resolve an exact existing pane for `target`, never falling back to active pane."""
    all_panes = _list_panes(env=env) if panes is None else panes
    if target.pane and target.pane.startswith("%"):
        found = next((p for p in all_panes if p.pane_id == target.pane), None)
        if found is None:
            return None
        if target.session and not _match_session(found, target.session):
            return None
        if target.window and not _filter_window([found], target.window):
            return None
        return found

    candidates = list(all_panes)
    if target.session:
        candidates = [p for p in candidates if _match_session(p, target.session)]
    if target.window:
        candidates = _filter_window(candidates, target.window)
    if target.pane:
        candidates = [p for p in candidates if _match_pane(p, target.pane)]
    return candidates[0] if len(candidates) == 1 else None


def _pane_id(
    tmux_session: str | None = None,
    *,
    tmux_window: str | None = None,
    tmux_pane: str | None = None,
) -> str | None:
    """Resolve a tmux target to a concrete '%N' pane ID.

    When `tmux_window` or `tmux_pane` is specified, resolves strictly against
    `tmux list-panes -a` so an invalid window/pane can never fall back to the
    session's active pane. For legacy callers passing only `tmux_session`,
    preserves exact-session resolution via `display-message`.
    """
    if tmux_pane and tmux_pane.startswith("%") and not tmux_session and not tmux_window:
        return tmux_pane
    if tmux_window is not None or tmux_pane is not None:
        found = _resolve_target_pane(
            TmuxTarget(session=tmux_session, window=tmux_window, pane=tmux_pane)
        )
        return found.pane_id if found else None
    if not tmux_session:
        return None
    result = subprocess.run(
        ["tmux", "display-message", "-p", "-t", _exact(tmux_session) + ":", "#{pane_id}"],
        capture_output=True, timeout=TMUX_COMMAND_TIMEOUT,
    )
    if result.returncode != 0:
        return None
    pane = result.stdout.decode(errors="replace").strip()
    return pane or None


def _drop_buffer(name: str) -> None:
    subprocess.run(["tmux", "delete-buffer", "-b", name],
                   capture_output=True, timeout=TMUX_COMMAND_TIMEOUT)


def inject(
    text: str,
    *,
    tmux_pane: str | None = None,
    tmux_session: str | None = None,
    tmux_window: str | None = None,
    delay: float = 0.3,
) -> bool:
    """Deliver text to the agent CLI as ONE bracketed paste, then press Enter.

    Targets the agent's exact tmux pane (`tmux_pane='%N'`, or an exact
    session/window/pane address) so prompts never leak into whichever pane is
    currently active.

    Why a paste and not send-keys: a pty's raw input queue is finite (1024
    bytes on macOS), so a single long `send-keys -l` can reach the CLI as
    several reads. Claude Code treats a large read as a paste and, when typed
    text follows a paste before Enter, submits only the typed text: measured on
    macOS, a 1204-byte prompt arrived as its last 182 characters. With
    `paste-buffer -p`, tmux wraps the text in ESC[200~ / ESC[201~ when the CLI
    has enabled bracketed paste mode, and those delimiters let the CLI
    reassemble one paste across split reads. A CLI that never asked for
    bracketed paste gets the plain bytes, exactly as before.

    Returns True only when tmux accepted both the paste and Enter. On any
    failure, a non-zero exit, timeout or an exception launching tmux, it prints a
    diagnostic, cleans up its buffer on a best-effort basis, sends nothing
    further, and returns False (the queue watcher swallows exceptions, so a
    raise alone would be invisible). Each delivery and cleanup command has a
    time limit so a stuck tmux cannot block the queue watcher indefinitely.
    Failure does not imply that retrying is safe: a paste may have arrived.
    """
    buffer_name = f"agentchattr-inject-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    try:
        return _deliver(
            text,
            buffer_name=buffer_name,
            delay=delay,
            tmux_pane=tmux_pane,
            tmux_session=tmux_session,
            tmux_window=tmux_window,
        )
    except Exception as exc:  # launching tmux itself failed, not a non-zero exit
        print(f"  INJECT FAILED: {type(exc).__name__}: {exc}", flush=True)
        try:
            _drop_buffer(buffer_name)
        except Exception:
            pass
        return False


def _deliver(
    text: str,
    *,
    buffer_name: str,
    delay: float,
    tmux_pane: str | None = None,
    tmux_session: str | None = None,
    tmux_window: str | None = None,
) -> bool:
    """The paste-then-Enter sequence; every tmux exit status is checked."""
    if tmux_pane and tmux_pane.startswith("%") and not tmux_session and not tmux_window:
        pane = tmux_pane
    else:
        pane = _pane_id(tmux_session, tmux_window=tmux_window, tmux_pane=tmux_pane)
    if pane is None:
        desc = f"session={tmux_session!r} window={tmux_window!r} pane={tmux_pane!r}"
        print(f"  INJECT FAILED: no matching pane for tmux target ({desc})", flush=True)
        return False

    loaded = subprocess.run(
        ["tmux", "load-buffer", "-b", buffer_name, "-"],
        input=text.encode("utf-8"),
        capture_output=True, timeout=TMUX_COMMAND_TIMEOUT,
    )
    if loaded.returncode != 0:
        print(f"  INJECT FAILED: load-buffer exit {loaded.returncode}: "
              f"{loaded.stderr.decode(errors='replace').strip()}", flush=True)
        _drop_buffer(buffer_name)
        return False

    # -p: bracket the paste if the pane asked for it; -d: drop the buffer after.
    pasted = subprocess.run(
        ["tmux", "paste-buffer", "-p", "-d", "-b", buffer_name, "-t", pane],
        capture_output=True, timeout=TMUX_COMMAND_TIMEOUT,
    )
    if pasted.returncode != 0:
        print(f"  INJECT FAILED: paste-buffer exit {pasted.returncode}: "
              f"{pasted.stderr.decode(errors='replace').strip()}", flush=True)
        _drop_buffer(buffer_name)
        return False

    # Scale delay with text length so longer prompts get more processing time
    time.sleep(max(delay, len(text) * 0.001))
    entered = subprocess.run(
        ["tmux", "send-keys", "-t", pane, "Enter"],
        capture_output=True, timeout=TMUX_COMMAND_TIMEOUT,
    )
    if entered.returncode != 0:
        print(f"  INJECT FAILED: Enter exit {entered.returncode}: "
              f"{entered.stderr.decode(errors='replace').strip()}", flush=True)
        return False
    return True


def _without_codex_input_animation(output: bytes) -> bytes:
    """Ignore Codex's single-dot particles in and immediately around its prompt.

    Keep output above the composer intact, including real Braille output and
    progress spinners. Replacing particles with spaces preserves text columns.
    """
    dots = "⠁⠂⠄⠈⠐⠠⡀⢀"
    lines = output.decode("utf-8", errors="replace").splitlines()
    prompt = next((i for i in range(len(lines) - 1, -1, -1)
                   if lines[i].lstrip(" " + dots).startswith("›")), None)
    if prompt is None:
        return output
    translation = str.maketrans({dot: " " for dot in dots})
    lines[prompt] = lines[prompt].translate(translation).rstrip()
    for index in (prompt - 1, prompt + 1):
        if 0 <= index < len(lines) and not lines[index].strip(" \t" + dots):
            lines[index] = ""
    return "\n".join(lines).encode("utf-8")


def get_activity_checker(target, trigger_flag=None, *, provider=""):
    """Return a callable that detects tmux pane output by hashing content.

    `target` may be:
      - a callable returning the agent's current exact pane ID (e.g. '%25') or None
      - an exact tmux pane ID string (e.g. '%25')
      - a legacy tmux session name string (e.g. 'agentchattr-claude')
    """
    last_hash = [None]

    def check():
        # External trigger: queue watcher injected a message
        if trigger_flag is not None and trigger_flag[0]:
            trigger_flag[0] = False
            return True
        resolved = target() if callable(target) else target
        if not resolved:
            return False
        tmux_target = resolved if resolved.startswith("%") else _exact(resolved) + ":"
        try:
            result = subprocess.run(
                ["tmux", "capture-pane", "-t", tmux_target, "-p"],
                capture_output=True, timeout=2,
            )
            if result.returncode != 0:
                return False
            output = result.stdout
            if provider == "codex":
                output = _without_codex_input_animation(output)
            h = hash(output)
            changed = last_hash[0] is not None and h != last_hash[0]
            last_hash[0] = h
            return changed
        except Exception:
            return False

    return check


def _launch_in_tmux(
    target: TmuxTarget,
    *,
    default_window_name: str,
    abs_cwd: str,
    agent_cmd: str,
    env: dict | None = None,
) -> PaneInfo:
    """Create or respawn the target tmux pane running `agent_cmd`.

    Placement rules:
      - Explicit '%N' pane ID: must exist (and match any specified session/window);
        replaces its process via `respawn-pane -k`.
      - Explicit '@N' window ID: must exist (and match any specified session);
        if a pane index is given and exists -> `respawn-pane -k`, else `split-window`.
      - Session + window (name or index) + optional pane index:
        creates session/window if missing; if window exists and pane index exists
        -> `respawn-pane -k`, otherwise `split-window` inside that window.
      - Session only (default shared session):
        creates session with window `default_window_name` if missing, or adds a
        new window named `default_window_name` inside the existing session.
    """
    effective_env = env if env is not None else os.environ
    self_pane = effective_env.get("TMUX_PANE", "").strip()
    panes = _list_panes(env=env)

    def _stderr(res) -> str:
        raw = getattr(res, "stderr", b"") or b""
        return raw.decode(errors="replace").strip() if isinstance(raw, bytes) else str(raw).strip()

    def _parse_created(res, action: str) -> PaneInfo:
        raw = getattr(res, "stdout", b"") or b""
        text = raw.decode(errors="replace").strip() if isinstance(raw, bytes) else str(raw).strip()
        for line in text.splitlines():
            info = _parse_pane_info(line)
            if info is not None:
                return info
        raise RuntimeError(f"tmux {action} succeeded but returned unexpected output: {text!r}")

    def _respawn(pane: PaneInfo) -> PaneInfo:
        if self_pane and pane.pane_id == self_pane:
            raise RuntimeError(
                f"Cannot respawn pane {pane.pane_id} because wrapper.py is running inside it. "
                "Start wrapper.py from another pane/terminal or omit --tmux-pane."
            )
        res = subprocess.run(
            ["tmux", "respawn-pane", "-k", "-t", pane.pane_id, "-c", abs_cwd, agent_cmd],
            capture_output=True, env=env,
        )
        if res.returncode != 0:
            raise RuntimeError(f"Failed to respawn tmux pane {pane.pane_id}: {_stderr(res)}")
        return _find_pane_by_id(pane.pane_id, env=env) or PaneInfo(
            session_id=pane.session_id,
            session_name=pane.session_name,
            window_id=pane.window_id,
            window_index=pane.window_index,
            window_name=pane.window_name,
            pane_id=pane.pane_id,
            pane_index=pane.pane_index,
            pane_dead=False,
        )

    def _split_in_window(window_id: str) -> PaneInfo:
        cmd = [
            "tmux", "split-window", "-d", "-t", window_id,
            "-c", abs_cwd, "-P", "-F", _PANE_FORMAT, agent_cmd,
        ]
        res = subprocess.run(cmd, capture_output=True, env=env)
        if res.returncode != 0 and "no space" in _stderr(res).lower():
            subprocess.run(["tmux", "select-layout", "-t", window_id, "tiled"],
                           capture_output=True, env=env)
            res = subprocess.run(cmd, capture_output=True, env=env)
        if res.returncode != 0:
            raise RuntimeError(f"Failed to split tmux window {window_id}: {_stderr(res)}")
        return _parse_created(res, "split-window")

    def _create_session(session_name: str, win_name: str, win_index: str | None = None) -> PaneInfo | None:
        res = subprocess.run(
            [
                "tmux", "new-session", "-d", "-s", session_name,
                "-n", win_name, "-c", abs_cwd, "-P", "-F", _PANE_FORMAT, agent_cmd,
            ],
            capture_output=True, env=env,
        )
        if res.returncode != 0:
            # Handle race when two wrappers create the shared session concurrently.
            if _session_exists(session_name, env=env):
                return None
            raise RuntimeError(f"Failed to create tmux session {session_name!r}: {_stderr(res)}")
        pane = _parse_created(res, "new-session")
        if win_index is not None and pane.window_index != win_index:
            moved = subprocess.run(
                ["tmux", "move-window", "-s", pane.window_id, "-t", f"{_exact(pane.session_name)}:{win_index}"],
                capture_output=True, env=env,
            )
            if moved.returncode == 0:
                pane = _find_pane_by_id(pane.pane_id, env=env) or pane
        return pane

    def _create_window(session_name: str, win_name: str, win_index: str | None = None) -> PaneInfo:
        dest = f"{_exact(session_name)}:{win_index}" if win_index is not None else f"{_exact(session_name)}:"
        res = subprocess.run(
            [
                "tmux", "new-window", "-d", "-t", dest,
                "-n", win_name, "-c", abs_cwd, "-P", "-F", _PANE_FORMAT, agent_cmd,
            ],
            capture_output=True, env=env,
        )
        if res.returncode != 0:
            raise RuntimeError(f"Failed to create tmux window in session {session_name!r}: {_stderr(res)}")
        return _parse_created(res, "new-window")

    # 1. Global pane ID (%N)
    if target.pane and target.pane.startswith("%"):
        found = next((p for p in panes if p.pane_id == target.pane), None)
        if found is None:
            raise RuntimeError(f"tmux pane {target.pane!r} does not exist")
        if target.session and not _match_session(found, target.session):
            raise RuntimeError(
                f"tmux pane {target.pane!r} belongs to session {found.session_name!r}, "
                f"not {target.session!r}"
            )
        if target.window and not _filter_window([found], target.window):
            raise RuntimeError(
                f"tmux pane {target.pane!r} belongs to window {found.window_id} "
                f"({found.window_name!r}), not {target.window!r}"
            )
        return _respawn(found)

    # 2. Global window ID (@N)
    if target.window and target.window.startswith("@"):
        win_panes = [p for p in panes if p.window_id == target.window]
        if not win_panes:
            raise RuntimeError(f"tmux window {target.window!r} does not exist")
        if target.session and not _match_session(win_panes[0], target.session):
            raise RuntimeError(
                f"tmux window {target.window!r} belongs to session {win_panes[0].session_name!r}, "
                f"not {target.session!r}"
            )
        if target.pane:
            existing = next((p for p in win_panes if p.pane_index == target.pane), None)
            if existing is not None:
                return _respawn(existing)
        return _split_in_window(target.window)

    # 3. Session-scoped placement (shared session by default)
    session = target.session or "agentchattr"
    session_panes = [p for p in panes if _match_session(p, session)]
    if session.startswith("$") and not session_panes and not _session_exists(session, env=env):
        raise RuntimeError(f"tmux session {session!r} does not exist")

    # 3a. Session only -> one window per agent
    if not target.window and not target.pane:
        if not session_panes and not _session_exists(session, env=env):
            created = _create_session(session, default_window_name)
            if created is not None:
                return created
        return _create_window(session, default_window_name)

    # 3b. Session + window (index or name) + optional pane index
    if target.window:
        win_is_index = target.window.isdigit()
        win_name = default_window_name if win_is_index else target.window
        win_index = target.window if win_is_index else None

        if not session_panes and not _session_exists(session, env=env):
            created = _create_session(session, win_name, win_index=win_index)
            if created is not None:
                return created
            session_panes = [p for p in _list_panes(env=env) if _match_session(p, session)]

        win_panes = _filter_window(session_panes, target.window)
        if win_panes:
            if target.pane:
                existing = next((p for p in win_panes if p.pane_index == target.pane), None)
                if existing is not None:
                    return _respawn(existing)
            return _split_in_window(win_panes[0].window_id)

        return _create_window(session, win_name, win_index=win_index)

    # 3c. Session + pane index (no window specified)
    if not session_panes and not _session_exists(session, env=env):
        created = _create_session(session, default_window_name)
        if created is not None:
            return created
        session_panes = [p for p in _list_panes(env=env) if _match_session(p, session)]

    win_panes = _filter_window(session_panes, default_window_name)
    if not win_panes:
        distinct_windows = list(dict.fromkeys(p.window_id for p in session_panes))
        if len(distinct_windows) == 1:
            win_panes = session_panes
        else:
            raise RuntimeError(
                f"tmux session {session!r} has multiple windows; specify --tmux-window "
                f"when targeting pane index {target.pane!r}"
            )
    existing = next((p for p in win_panes if p.pane_index == target.pane), None)
    if existing is not None:
        return _respawn(existing)
    return _split_in_window(win_panes[0].window_id)


def run_agent(
    command,
    extra_args,
    cwd,
    env,
    queue_file,
    agent,
    no_restart,
    start_watcher,
    strip_env=None,
    pid_holder=None,
    session_name=None,
    inject_env=None,
    inject_delay: float = 0.3,
    *,
    tmux_target: TmuxTarget | None = None,
    window_name: str | None = None,
    pane_ref: PaneRef | None = None,
    attach: bool | None = None,
):
    """Run agent inside a tmux pane and inject prompts strictly to that pane."""
    _check_tmux()

    if tmux_target is None:
        tmux_target = TmuxTarget(session=session_name or "agentchattr")
    default_window_name = window_name or agent
    active_pane = pane_ref if pane_ref is not None else PaneRef()

    agent_cmd = " ".join(
        [shlex.quote(command)] + [shlex.quote(a) for a in extra_args]
    )

    # Build env(1) prefix for the command INSIDE the tmux pane.
    # subprocess.run(env=...) only affects the tmux client binary — the
    # pane shell inherits from the tmux server instead.  Use env(1)
    # to set (-u to unset, VAR=val to inject) vars in the actual pane.
    env_parts = []
    if strip_env:
        env_parts.extend(f"-u {shlex.quote(v)}" for v in strip_env)
    if inject_env:
        env_parts.extend(
            f"{shlex.quote(k)}={shlex.quote(v)}"
            for k, v in inject_env.items()
        )
    if env_parts:
        agent_cmd = f"env {' '.join(env_parts)} {agent_cmd}"

    # Resolve cwd to absolute path (tmux -c needs it)
    from pathlib import Path
    abs_cwd = str(Path(cwd).resolve())

    # Wire up injection strictly against the agent's exact resolved pane ID
    def _inject_to_agent_pane(text: str) -> bool:
        pane_id = active_pane.pane_id
        if not pane_id:
            print(f"  INJECT FAILED: no active tmux pane for {agent}", flush=True)
            return False
        return inject(text, tmux_pane=pane_id, delay=inject_delay)

    start_watcher(_inject_to_agent_pane)

    effective_env = env if env is not None else os.environ
    should_attach = (not bool(effective_env.get("TMUX"))) if attach is None else bool(attach)

    try:
        while True:
            try:
                pane = _launch_in_tmux(
                    tmux_target,
                    default_window_name=default_window_name,
                    abs_cwd=abs_cwd,
                    agent_cmd=agent_cmd,
                    env=env,
                )
            except RuntimeError as exc:
                print(f"  Error: {exc}")
                break

            active_pane.set(pane)
            print(f"  Using tmux address: {pane.address} "
                  f"(session={pane.session_name}, window={pane.window_id} [{pane.window_index}:{pane.window_name}], "
                  f"pane={pane.pane_id} [index {pane.pane_index}])")

            try:
                if should_attach:
                    print("  Detach: Ctrl+B, D  (agent keeps running)")
                    print(f"  Reattach: tmux attach -t {shlex.quote(pane.session_name)}\n")
                    subprocess.run(
                        ["tmux", "select-window", "-t", pane.window_id],
                        capture_output=True, env=env,
                    )
                    subprocess.run(
                        ["tmux", "select-pane", "-t", pane.pane_id],
                        capture_output=True, env=env,
                    )
                    subprocess.run(
                        ["tmux", "attach-session", "-t", _exact(pane.session_name)],
                        env=env,
                    )

                    # Check: did this agent's pane exit, or did the user detach?
                    if _pane_alive(pane.pane_id, env=env):
                        print(f"\n  Detached. {agent.capitalize()} still running in tmux ({pane.address}).")
                        print(f"  Reattach: tmux attach -t {shlex.quote(pane.session_name)}")
                        while _pane_alive(pane.pane_id, env=env):
                            time.sleep(1)
                        break
                else:
                    print(f"  Running detached in tmux ({pane.address}).")
                    print(f"  Jump: tmux select-window -t {pane.window_id} && tmux select-pane -t {pane.pane_id}")
                    print(f"  Attach: tmux attach -t {shlex.quote(pane.session_name)}\n")
                    while _pane_alive(pane.pane_id, env=env):
                        time.sleep(1)

                active_pane.clear()

                # Agent pane exited
                if no_restart:
                    break

                print(f"\n  {agent.capitalize()} exited ({pane.address}).")
                print("  Restarting in 3s... (Ctrl+C to quit)")
                time.sleep(3)
            except KeyboardInterrupt:
                # Kill only this agent's pane — leave other agents in the shared session alone.
                subprocess.run(
                    ["tmux", "kill-pane", "-t", pane.pane_id],
                    capture_output=True, env=env,
                )
                break
    finally:
        active_pane.clear()
