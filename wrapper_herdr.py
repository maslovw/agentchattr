"""Mac/Linux agent injection via Herdr — hosts agents in one Herdr session and targets exact panes.

Called by wrapper.py when `--backend herdr` (or `[terminal] backend = "herdr"`,
`AGENTCHATTR_BACKEND=herdr`, or `--herdr-*` options) is selected. Requires the
`herdr` CLI to be installed on PATH.

How it works:
  1. Hosts all agents inside one shared Herdr session and workspace by default
     (one tab per agent), or places an agent into an explicitly specified
     session, workspace, tab, and/or pane.
  2. When targeting an existing pane (`--herdr-pane w1:p2`), launches the agent
     CLI if the pane is an idle shell, or binds directly if an agent/command is
     already running there (or when `--attach-existing` is passed).
  3. Queue watcher delivers prompts strictly to that agent's exact pane ID:
     uses `herdr agent prompt <pane_id> <text>` when Herdr recognizes the agent
     (honoring bracketed paste + atomic Enter + blocked-dialog protection), and
     falls back to `herdr pane send-text` + `herdr pane send-keys enter` for
     unrecognized CLIs or raw panes.
  4. Activity monitoring, liveness tracking, watchdog screen capture, and Ctrl+C
     cleanup all target that exact pane ID — never the UI-focused pane.
"""

from dataclasses import dataclass
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time

from wrapper_unix import _without_codex_input_animation

HERDR_COMMAND_TIMEOUT = 10.0

_WORKSPACE_ID_RE = re.compile(r"^w\d+$")
_TAB_ID_RE = re.compile(r"^w\d+:t\d+$")
_PANE_ID_RE = re.compile(r"^w\d+:p\d+$")


@dataclass(frozen=True)
class HerdrTarget:
    """Requested Herdr destination for an agent."""
    session: str | None = None      # session name ("agentchattr", "default", or None = inherited)
    workspace: str | None = None    # workspace ID ("w1") or label
    tab: str | None = None          # tab ID ("w1:t1") or label
    pane: str | None = None         # pane ID ("w1:p2")


@dataclass(frozen=True)
class HerdrPaneInfo:
    """Concrete, resolved Herdr pane metadata."""
    session: str | None
    workspace_id: str
    workspace_label: str
    tab_id: str
    tab_label: str
    pane_id: str
    terminal_id: str = ""
    owned: bool = True
    launched: bool = True

    @property
    def address(self) -> str:
        sess = self.session or "default"
        return f"herdr:{sess}/{self.workspace_id}/{self.tab_id}/{self.pane_id}"

    @property
    def watchdog_target(self) -> str:
        """Exact target string reported to the server for watchdog screen reads."""
        sess = self.session or "default"
        return f"herdr:{sess}:{self.pane_id}"


class HerdrPaneRef:
    """Thread-safe holder for the agent's currently active Herdr pane."""

    def __init__(self, pane: HerdrPaneInfo | None = None):
        self._lock = threading.Lock()
        self._pane: HerdrPaneInfo | None = pane

    def set(self, pane: HerdrPaneInfo | None) -> None:
        with self._lock:
            self._pane = pane

    def clear(self) -> None:
        self.set(None)

    def get(self) -> HerdrPaneInfo | None:
        with self._lock:
            return self._pane

    @property
    def pane_id(self) -> str | None:
        pane = self.get()
        return pane.pane_id if pane else None

    def get_pane_id(self) -> str | None:
        return self.pane_id

    def get_watchdog_target(self) -> str | None:
        pane = self.get()
        return pane.watchdog_target if pane else None


def _check_herdr() -> None:
    """Verify `herdr` is installed, exit with a helpful message if not."""
    if shutil.which("herdr"):
        return
    print("\n  Error: herdr is required when using --backend herdr.")
    print("  Install: https://herdr.dev")
    sys.exit(1)


def _base_cmd(session: str | None) -> list[str]:
    cmd = ["herdr"]
    if session:
        cmd.extend(["--session", session])
    return cmd


_HERDR_CONTEXT_VARS = (
    "HERDR_ENV",
    "HERDR_SESSION",
    "HERDR_SOCKET_PATH",
    "HERDR_WORKSPACE_ID",
    "HERDR_TAB_ID",
    "HERDR_PANE_ID",
)


def _clean_herdr_env(session: str | None, env: dict | None) -> dict | None:
    """Strip inherited Herdr pane context when targeting an explicit session."""
    if not session:
        return env
    base = env if env is not None else os.environ
    if not any(k in base for k in _HERDR_CONTEXT_VARS):
        return env
    return {k: v for k, v in base.items() if k not in _HERDR_CONTEXT_VARS}


def _run_herdr(
    session: str | None,
    args: list[str],
    *,
    env: dict | None = None,
    timeout: float = HERDR_COMMAND_TIMEOUT,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        _base_cmd(session) + args,
        capture_output=True,
        timeout=timeout,
        env=_clean_herdr_env(session, env),
    )


def _decode(raw: bytes | str | None) -> str:
    if raw is None:
        return ""
    return raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)


def _parse_json(raw: bytes | str | None) -> dict | None:
    text = _decode(raw).strip()
    if not text:
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _error_info(res: subprocess.CompletedProcess) -> tuple[str, str]:
    """Return (error_code, error_message) from a failed herdr CLI call."""
    payload = _parse_json(res.stderr) or _parse_json(res.stdout)
    if payload and isinstance(payload.get("error"), dict):
        err = payload["error"]
        return str(err.get("code", "")), str(err.get("message", ""))
    msg = _decode(res.stderr).strip() or _decode(res.stdout).strip()
    return "", msg


def _ensure_session_running(session: str | None, *, env: dict | None = None, timeout: float = 10.0) -> None:
    """Ensure the target Herdr session server is reachable, starting a headless server if needed."""
    probe = _run_herdr(session, ["workspace", "list"], env=env, timeout=3.0)
    if probe.returncode == 0:
        return

    # Start a detached headless server for this session without leaving an unreaped child.
    server_cmd = _base_cmd(session) + ["server"]
    subprocess.run(
        ["/bin/sh", "-c", '"$@" </dev/null >/dev/null 2>&1 &', "herdr-server-launcher", *server_cmd],
        start_new_session=True,
        env=_clean_herdr_env(session, env),
        timeout=3.0,
    )
    deadline = time.monotonic() + timeout
    last_err = ""
    while time.monotonic() < deadline:
        time.sleep(0.15)
        try:
            probe = _run_herdr(session, ["workspace", "list"], env=env, timeout=3.0)
        except subprocess.TimeoutExpired:
            continue
        if probe.returncode == 0:
            return
        _, last_err = _error_info(probe)
    sess_label = session or "default"
    raise RuntimeError(f"Failed to start or connect to herdr session {sess_label!r}: {last_err or 'timed out'}")


def _list_workspaces(session: str | None, *, env: dict | None = None) -> list[dict]:
    res = _run_herdr(session, ["workspace", "list"], env=env)
    if res.returncode != 0:
        return []
    data = _parse_json(res.stdout)
    return list((data or {}).get("result", {}).get("workspaces", []))


def _list_tabs(session: str | None, *, workspace_id: str | None = None, env: dict | None = None) -> list[dict]:
    args = ["tab", "list"]
    if workspace_id:
        args.extend(["--workspace", workspace_id])
    res = _run_herdr(session, args, env=env)
    if res.returncode != 0:
        return []
    data = _parse_json(res.stdout)
    return list((data or {}).get("result", {}).get("tabs", []))


def _list_panes(session: str | None, *, workspace_id: str | None = None, env: dict | None = None) -> list[dict]:
    args = ["pane", "list"]
    if workspace_id:
        args.extend(["--workspace", workspace_id])
    res = _run_herdr(session, args, env=env)
    if res.returncode != 0:
        return []
    data = _parse_json(res.stdout)
    return list((data or {}).get("result", {}).get("panes", []))


def _get_pane(session: str | None, pane_id: str, *, env: dict | None = None) -> dict | None:
    res = _run_herdr(session, ["pane", "get", pane_id], env=env)
    if res.returncode != 0:
        return None
    data = _parse_json(res.stdout)
    pane = (data or {}).get("result", {}).get("pane")
    return pane if isinstance(pane, dict) else None


def _get_agent(session: str | None, pane_id: str, *, env: dict | None = None) -> dict | None:
    res = _run_herdr(session, ["agent", "get", pane_id], env=env)
    if res.returncode != 0:
        return None
    data = _parse_json(res.stdout)
    agent = (data or {}).get("result", {}).get("agent")
    return agent if isinstance(agent, dict) else None


def _get_process_info(session: str | None, pane_id: str, *, env: dict | None = None) -> dict | None:
    res = _run_herdr(session, ["pane", "process-info", "--pane", pane_id], env=env)
    if res.returncode != 0:
        return None
    data = _parse_json(res.stdout)
    info = (data or {}).get("result", {}).get("process_info")
    return info if isinstance(info, dict) else None


def _is_idle_shell(process_info: dict | None) -> bool:
    """Return True if the pane's foreground is only its own interactive shell."""
    if not process_info:
        return False
    shell_pid = process_info.get("shell_pid")
    fg = process_info.get("foreground_processes") or []
    if not fg:
        return True
    if shell_pid is None:
        return False
    return all(proc.get("pid") == shell_pid for proc in fg)


def _wait_shell_ready(session: str | None, pane_id: str, *, env: dict | None = None, timeout: float = 2.0) -> None:
    """Wait briefly until a newly spawned pane reports a live shell_pid."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        info = _get_process_info(session, pane_id, env=env)
        if info and info.get("shell_pid"):
            return
        time.sleep(0.05)


def _pane_exists(session: str | None, pane_id: str, *, env: dict | None = None) -> bool:
    return _get_pane(session, pane_id, env=env) is not None


def _pane_alive(pane: HerdrPaneInfo, *, env: dict | None = None) -> bool:
    """Return True while the agent is still alive in `pane`.

    - Owned pane (created by us and launched with `exec`): alive while pane exists.
    - Existing pane we launched into (without `exec`): alive while pane exists AND
      a foreground command other than the shell is running (or Herdr recognizes an agent).
    - Bound existing pane (`launched=False`): alive while the pane exists.
    """
    if not _pane_exists(pane.session, pane.pane_id, env=env):
        return False
    if pane.owned or not pane.launched:
        return True
    if _get_agent(pane.session, pane.pane_id, env=env) is not None:
        return True
    info = _get_process_info(pane.session, pane.pane_id, env=env)
    return not _is_idle_shell(info)


def _choose_split_direction(session: str | None, pane_id: str, *, env: dict | None = None) -> str:
    """Split wide panes to the right and tall/narrow panes down."""
    res = _run_herdr(session, ["pane", "layout", "--pane", pane_id], env=env)
    if res.returncode == 0:
        data = _parse_json(res.stdout) or {}
        panes = data.get("result", {}).get("layout", {}).get("panes", [])
        for entry in panes:
            if entry.get("pane_id") == pane_id:
                rect = entry.get("rect") or {}
                width = rect.get("width", 0)
                height = rect.get("height", 0)
                if width and height:
                    return "right" if width >= height * 2 else "down"
    return "right"


def inject(
    text: str,
    *,
    pane_id: str,
    session: str | None = None,
    delay: float = 0.3,
    env: dict | None = None,
) -> bool:
    """Deliver text strictly to `pane_id` in Herdr, then press Enter.

    First attempts `herdr agent prompt <pane_id> <text>`, which honors live
    bracketed-paste mode, submits text + Enter atomically, and refuses to type
    into a blocked approval/question dialog. If Herdr does not recognize an
    agent in `pane_id` (`agent_not_found`), falls back to exact-pane
    `herdr pane send-text` + `herdr pane send-keys enter`.
    """
    if not pane_id:
        print("  INJECT FAILED: no active herdr pane", flush=True)
        return False
    try:
        return _deliver(text, pane_id=pane_id, session=session, delay=delay, env=env)
    except Exception as exc:
        print(f"  INJECT FAILED: {type(exc).__name__}: {exc}", flush=True)
        return False


def _deliver(
    text: str,
    *,
    pane_id: str,
    session: str | None,
    delay: float,
    env: dict | None,
) -> bool:
    # 1. Prefer native Herdr agent prompt (bracketed paste + atomic Enter + dialog guard).
    prompted = _run_herdr(session, ["agent", "prompt", pane_id, text], env=env)
    if prompted.returncode == 0:
        return True

    code, msg = _error_info(prompted)
    if code == "agent_blocked":
        print(f"  INJECT FAILED: herdr agent in {pane_id} is blocked on a dialog: {msg}", flush=True)
        return False
    if code != "agent_not_found":
        print(f"  INJECT FAILED: herdr agent prompt exit {prompted.returncode} ({code}): {msg}", flush=True)
        return False

    # 2. Unrecognized CLI / raw pane fallback: exact-pane send-text + Enter.
    sent = _run_herdr(session, ["pane", "send-text", pane_id, text], env=env)
    if sent.returncode != 0:
        s_code, s_msg = _error_info(sent)
        print(f"  INJECT FAILED: herdr pane send-text exit {sent.returncode} ({s_code}): {s_msg}", flush=True)
        return False

    time.sleep(max(delay, len(text) * 0.001))
    entered = _run_herdr(session, ["pane", "send-keys", pane_id, "enter"], env=env)
    if entered.returncode != 0:
        e_code, e_msg = _error_info(entered)
        print(f"  INJECT FAILED: herdr pane send-keys enter exit {entered.returncode} ({e_code}): {e_msg}", flush=True)
        return False
    return True


def get_activity_checker(target, trigger_flag=None, *, session: str | None = None, provider: str = ""):
    """Return a callable that detects Herdr pane output by hashing visible screen text.

    `target` may be a `HerdrPaneRef`, a callable returning `HerdrPaneInfo | str | None`,
    or a static pane ID string (e.g. 'w1:p2').
    """
    last_hash = [None]

    def check():
        if trigger_flag is not None and trigger_flag[0]:
            trigger_flag[0] = False
            return True
        if isinstance(target, HerdrPaneRef):
            resolved = target.get()
        elif callable(target):
            resolved = target()
        else:
            resolved = target
        if isinstance(resolved, HerdrPaneInfo):
            pane_id = resolved.pane_id
            eff_session = resolved.session
        else:
            pane_id = resolved
            eff_session = session
        if not pane_id:
            return False
        try:
            res = _run_herdr(eff_session, ["pane", "read", pane_id, "--source", "visible"], timeout=2.0)
            if res.returncode != 0:
                return False
            output = res.stdout
            if provider == "codex":
                output = _without_codex_input_animation(output)
            h = hash(output)
            changed = last_hash[0] is not None and h != last_hash[0]
            last_hash[0] = h
            return changed
        except Exception:
            return False

    return check


def _find_workspace(workspaces: list[dict], spec: str) -> dict | None:
    for ws in workspaces:
        if ws.get("workspace_id") == spec:
            return ws
    for ws in workspaces:
        if ws.get("label") == spec:
            return ws
    return None


def _find_tab(tabs: list[dict], spec: str, *, workspace_id: str | None = None) -> dict | None:
    scoped = [t for t in tabs if not workspace_id or t.get("workspace_id") == workspace_id]
    for tab in scoped:
        if tab.get("tab_id") == spec:
            return tab
    for tab in scoped:
        if tab.get("label") == spec:
            return tab
    return None


def _launch_in_herdr(
    target: HerdrTarget,
    *,
    default_workspace_label: str,
    default_tab_label: str,
    abs_cwd: str,
    agent_cmd: str,
    env: dict | None = None,
    attach_existing: bool = False,
) -> HerdrPaneInfo:
    """Create, split, or attach to the target Herdr pane and start `agent_cmd` when appropriate."""
    effective_env = env if env is not None else os.environ
    self_pane = effective_env.get("HERDR_PANE_ID", "").strip()
    session = target.session or effective_env.get("HERDR_SESSION", "").strip() or None

    _ensure_session_running(session, env=env)

    workspaces = _list_workspaces(session, env=env)
    tabs = _list_tabs(session, env=env)
    panes = _list_panes(session, env=env)

    ws_labels = {w.get("workspace_id", ""): w.get("label", "") for w in workspaces}
    tab_labels = {t.get("tab_id", ""): t.get("label", "") for t in tabs}

    def _run_in_pane(pane_id: str, cmd: str) -> None:
        res = _run_herdr(session, ["pane", "run", pane_id, cmd], env=env)
        if res.returncode != 0:
            code, msg = _error_info(res)
            raise RuntimeError(f"Failed to start command in herdr pane {pane_id} ({code}): {msg}")

    def _create_workspace_with_tab(ws_label: str, tab_label: str) -> HerdrPaneInfo:
        res = _run_herdr(
            session,
            ["workspace", "create", "--cwd", abs_cwd, "--label", ws_label, "--no-focus"],
            env=env,
        )
        if res.returncode != 0:
            code, msg = _error_info(res)
            raise RuntimeError(f"Failed to create herdr workspace {ws_label!r} ({code}): {msg}")
        result = (_parse_json(res.stdout) or {}).get("result", {})
        ws_obj = result.get("workspace", {})
        tab_obj = result.get("tab", {})
        pane_obj = result.get("root_pane", {})
        ws_id = ws_obj.get("workspace_id", "")
        tab_id = tab_obj.get("tab_id", "")
        pane_id = pane_obj.get("pane_id", "")
        if not pane_id:
            raise RuntimeError(f"herdr workspace create returned no pane_id: {_decode(res.stdout)!r}")
        if tab_id and tab_label:
            _run_herdr(session, ["tab", "rename", tab_id, tab_label], env=env)
        _wait_shell_ready(session, pane_id, env=env)
        _run_in_pane(pane_id, f"exec {agent_cmd}")
        return HerdrPaneInfo(
            session=session,
            workspace_id=ws_id,
            workspace_label=ws_obj.get("label", ws_label),
            tab_id=tab_id,
            tab_label=tab_label or tab_obj.get("label", ""),
            pane_id=pane_id,
            terminal_id=pane_obj.get("terminal_id", ""),
            owned=True,
            launched=True,
        )

    def _create_tab(ws_obj: dict, tab_label: str) -> HerdrPaneInfo:
        ws_id = ws_obj["workspace_id"]
        res = _run_herdr(
            session,
            ["tab", "create", "--workspace", ws_id, "--cwd", abs_cwd, "--label", tab_label, "--no-focus"],
            env=env,
        )
        if res.returncode != 0:
            code, msg = _error_info(res)
            raise RuntimeError(f"Failed to create herdr tab {tab_label!r} in {ws_id} ({code}): {msg}")
        result = (_parse_json(res.stdout) or {}).get("result", {})
        tab_obj = result.get("tab", {})
        pane_obj = result.get("root_pane", {})
        pane_id = pane_obj.get("pane_id", "")
        if not pane_id:
            raise RuntimeError(f"herdr tab create returned no pane_id: {_decode(res.stdout)!r}")
        _wait_shell_ready(session, pane_id, env=env)
        _run_in_pane(pane_id, f"exec {agent_cmd}")
        return HerdrPaneInfo(
            session=session,
            workspace_id=ws_id,
            workspace_label=ws_obj.get("label", ""),
            tab_id=tab_obj.get("tab_id", ""),
            tab_label=tab_obj.get("label", tab_label),
            pane_id=pane_id,
            terminal_id=pane_obj.get("terminal_id", ""),
            owned=True,
            launched=True,
        )

    def _split_tab(tab_obj: dict) -> HerdrPaneInfo:
        tab_id = tab_obj["tab_id"]
        ws_id = tab_obj["workspace_id"]
        tab_panes = [p for p in panes if p.get("tab_id") == tab_id]
        if not tab_panes:
            tab_panes = [p for p in _list_panes(session, workspace_id=ws_id, env=env) if p.get("tab_id") == tab_id]
        if not tab_panes:
            raise RuntimeError(f"herdr tab {tab_id!r} has no panes to split")
        seed_pane_id = tab_panes[-1]["pane_id"]
        direction = _choose_split_direction(session, seed_pane_id, env=env)
        res = _run_herdr(
            session,
            ["pane", "split", seed_pane_id, "--direction", direction, "--cwd", abs_cwd, "--no-focus"],
            env=env,
        )
        if res.returncode != 0:
            code, msg = _error_info(res)
            raise RuntimeError(f"Failed to split herdr pane {seed_pane_id} ({code}): {msg}")
        pane_obj = (_parse_json(res.stdout) or {}).get("result", {}).get("pane", {})
        pane_id = pane_obj.get("pane_id", "")
        if not pane_id:
            raise RuntimeError(f"herdr pane split returned no pane_id: {_decode(res.stdout)!r}")
        _wait_shell_ready(session, pane_id, env=env)
        _run_in_pane(pane_id, f"exec {agent_cmd}")
        return HerdrPaneInfo(
            session=session,
            workspace_id=ws_id,
            workspace_label=ws_labels.get(ws_id, ""),
            tab_id=tab_id,
            tab_label=tab_obj.get("label", ""),
            pane_id=pane_id,
            terminal_id=pane_obj.get("terminal_id", ""),
            owned=True,
            launched=True,
        )

    # 1. Explicit pane ID (e.g. w1:p2)
    if target.pane:
        pane_obj = next((p for p in panes if p.get("pane_id") == target.pane), None)
        if pane_obj is None:
            pane_obj = _get_pane(session, target.pane, env=env)
        if pane_obj is None:
            raise RuntimeError(f"herdr pane {target.pane!r} does not exist")

        ws_id = pane_obj.get("workspace_id", "")
        tab_id = pane_obj.get("tab_id", "")
        ws_label = ws_labels.get(ws_id, "")
        tab_label = tab_labels.get(tab_id, "")

        if target.workspace and target.workspace not in (ws_id, ws_label):
            raise RuntimeError(
                f"herdr pane {target.pane!r} belongs to workspace {ws_id} ({ws_label!r}), "
                f"not {target.workspace!r}"
            )
        if target.tab and target.tab not in (tab_id, tab_label):
            raise RuntimeError(
                f"herdr pane {target.pane!r} belongs to tab {tab_id} ({tab_label!r}), "
                f"not {target.tab!r}"
            )

        launched = False
        if not attach_existing:
            existing_agent = _get_agent(session, target.pane, env=env)
            proc_info = _get_process_info(session, target.pane, env=env)
            if existing_agent is None and _is_idle_shell(proc_info):
                if self_pane and target.pane == self_pane:
                    raise RuntimeError(
                        f"Cannot launch inside herdr pane {target.pane} because wrapper.py is running inside it. "
                        "Start wrapper.py from another pane/terminal or omit --herdr-pane."
                    )
                _run_in_pane(target.pane, f"cd {shlex.quote(abs_cwd)} && {agent_cmd}")
                # Give the command a moment to become the foreground process before liveness polling.
                time.sleep(0.25)
                launched = True

        return HerdrPaneInfo(
            session=session,
            workspace_id=ws_id,
            workspace_label=ws_label,
            tab_id=tab_id,
            tab_label=tab_label,
            pane_id=pane_obj["pane_id"],
            terminal_id=pane_obj.get("terminal_id", ""),
            owned=False,
            launched=launched,
        )

    # Resolve workspace if specified (or shared default workspace)
    ws_spec = target.workspace or default_workspace_label
    existing_ws = _find_workspace(workspaces, ws_spec)

    # 2. Explicit tab (no pane)
    if target.tab:
        ws_filter = existing_ws["workspace_id"] if existing_ws else None
        existing_tab = _find_tab(tabs, target.tab, workspace_id=ws_filter)
        if existing_tab is not None:
            if target.workspace and existing_ws is None:
                # User specified a workspace that doesn't match the found tab
                if target.workspace not in (existing_tab.get("workspace_id"), ws_labels.get(existing_tab.get("workspace_id"), "")):
                    raise RuntimeError(
                        f"herdr tab {target.tab!r} belongs to workspace {existing_tab.get('workspace_id')!r}, "
                        f"not {target.workspace!r}"
                    )
            return _split_tab(existing_tab)

        if _TAB_ID_RE.match(target.tab):
            raise RuntimeError(f"herdr tab {target.tab!r} does not exist")

        if existing_ws is None:
            if _WORKSPACE_ID_RE.match(ws_spec):
                raise RuntimeError(f"herdr workspace {ws_spec!r} does not exist")
            return _create_workspace_with_tab(ws_spec, target.tab)

        return _create_tab(existing_ws, target.tab)

    # 3. Default shared workspace, one tab per agent
    if existing_ws is None:
        if _WORKSPACE_ID_RE.match(ws_spec):
            raise RuntimeError(f"herdr workspace {ws_spec!r} does not exist")
        return _create_workspace_with_tab(ws_spec, default_tab_label)

    return _create_tab(existing_ws, default_tab_label)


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
    herdr_target: HerdrTarget | None = None,
    workspace_label: str | None = None,
    tab_label: str | None = None,
    pane_ref: HerdrPaneRef | None = None,
    attach: bool | None = None,
    attach_existing: bool = False,
):
    """Run (or bind to) an agent inside a Herdr pane and inject prompts strictly to that pane."""
    _check_herdr()

    if herdr_target is None:
        herdr_target = HerdrTarget(session=session_name or "agentchattr")
    default_ws_label = workspace_label or herdr_target.session or "agentchattr"
    default_tab_label = tab_label or agent
    active_pane = pane_ref if pane_ref is not None else HerdrPaneRef()

    agent_cmd = " ".join(
        [shlex.quote(command)] + [shlex.quote(a) for a in extra_args]
    )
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

    from pathlib import Path
    abs_cwd = str(Path(cwd).resolve())

    def _inject_to_agent_pane(text: str) -> bool:
        pane = active_pane.get()
        if pane is None:
            print(f"  INJECT FAILED: no active herdr pane for {agent}", flush=True)
            return False
        return inject(text, pane_id=pane.pane_id, session=pane.session, delay=inject_delay, env=env)

    start_watcher(_inject_to_agent_pane)

    effective_env = env if env is not None else os.environ
    inside_herdr = effective_env.get("HERDR_ENV") == "1"
    should_attach = (not inside_herdr) if attach is None else bool(attach)

    try:
        while True:
            try:
                pane = _launch_in_herdr(
                    herdr_target,
                    default_workspace_label=default_ws_label,
                    default_tab_label=default_tab_label,
                    abs_cwd=abs_cwd,
                    agent_cmd=agent_cmd,
                    env=env,
                    attach_existing=attach_existing,
                )
            except RuntimeError as exc:
                print(f"  Error: {exc}")
                break

            active_pane.set(pane)
            mode_note = "bound to existing pane" if not pane.launched else (
                "launched in existing pane" if not pane.owned else "launched"
            )
            print(f"  Using herdr address: {pane.address} ({mode_note}; "
                  f"workspace={pane.workspace_id} [{pane.workspace_label}], "
                  f"tab={pane.tab_id} [{pane.tab_label}], pane={pane.pane_id})")

            attach_hint = f"herdr session attach {shlex.quote(pane.session)}" if pane.session and pane.session != "default" else "herdr"

            try:
                if should_attach:
                    print(f"  Attach: {attach_hint}\n")
                    _run_herdr(pane.session, ["workspace", "focus", pane.workspace_id], env=env)
                    _run_herdr(pane.session, ["tab", "focus", pane.tab_id], env=env)
                    attach_cmd = (
                        ["herdr", "session", "attach", pane.session]
                        if pane.session and pane.session != "default"
                        else ["herdr"]
                    )
                    subprocess.run(attach_cmd, env=env)

                    if _pane_alive(pane, env=env):
                        print(f"\n  Detached. {agent.capitalize()} still running in herdr ({pane.address}).")
                        print(f"  Reattach: {attach_hint}")
                        while _pane_alive(pane, env=env):
                            time.sleep(1)
                        break
                else:
                    print(f"  Running detached in herdr ({pane.address}).")
                    print(f"  Attach: {attach_hint}\n")
                    while _pane_alive(pane, env=env):
                        time.sleep(1)

                active_pane.clear()

                # Do not restart if we only bound to a pre-existing running pane.
                if no_restart or not pane.launched:
                    break

                print(f"\n  {agent.capitalize()} exited ({pane.address}).")
                print("  Restarting in 3s... (Ctrl+C to quit)")
                time.sleep(3)
            except KeyboardInterrupt:
                if pane.owned:
                    # Close only the pane we created — never stop the shared Herdr session.
                    _run_herdr(pane.session, ["pane", "close", pane.pane_id], env=env)
                elif pane.launched:
                    # Send Ctrl+C to the process we launched without destroying the user's pane.
                    _run_herdr(pane.session, ["pane", "send-keys", pane.pane_id, "ctrl+c"], env=env)
                break
    finally:
        active_pane.clear()
