"""Real-tmux integration tests for shared tmux sessions and exact-pane addressing.

Every test runs against a private tmux server (`TMUX_TMPDIR`) so it never touches
the user's live tmux sessions.
"""

import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import watchdog  # noqa: E402
import wrapper_unix  # noqa: E402

HAVE_TMUX = shutil.which("tmux") is not None

# Tiny script that runs inside a tmux pane, prints a marker, reads lines from
# stdin, and writes every received line to an output file.
LINE_SINK = textwrap.dedent("""\
    import sys
    out_path, ready_path, banner = sys.argv[1], sys.argv[2], sys.argv[3]
    print(banner, flush=True)
    with open(ready_path, "w", encoding="utf-8") as f:
        f.write("READY\\n")
    for line in sys.stdin:
        with open(out_path, "a", encoding="utf-8") as f:
            f.write(line)
""")


def _wait_file(path: Path, expected: str, timeout: float = 10.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if path.exists() and expected in path.read_text("utf-8", errors="replace"):
            return True
        time.sleep(0.05)
    return False


@unittest.skipIf(sys.platform == "win32", "tmux is Unix-only")
@unittest.skipUnless(HAVE_TMUX, "tmux not installed")
class SharedTmuxSessionTests(unittest.TestCase):
    def setUp(self):
        self._saved = {k: os.environ.get(k) for k in ("TMUX", "TMUX_PANE", "TMUX_TMPDIR")}
        os.environ.pop("TMUX", None)
        os.environ.pop("TMUX_PANE", None)
        self.tmp = Path(tempfile.mkdtemp(prefix="agentchattr-tmux-shared-"))
        os.environ["TMUX_TMPDIR"] = str(self.tmp)
        self.sink = self.tmp / "sink.py"
        self.sink.write_text(LINE_SINK, encoding="utf-8")

    def tearDown(self):
        subprocess.run(["tmux", "kill-server"], capture_output=True)
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _sink_cmd(self, name: str, banner: str | None = None) -> tuple[str, Path, Path]:
        out = self.tmp / f"{name}.out"
        ready = self.tmp / f"{name}.ready"
        cmd = " ".join(shlex.quote(x) for x in (
            sys.executable, str(self.sink), str(out), str(ready), banner or f"BANNER:{name}",
        ))
        return cmd, out, ready

    def _list_sessions(self) -> list[str]:
        res = subprocess.run(
            ["tmux", "list-sessions", "-F", "#{session_name}"],
            capture_output=True, text=True,
        )
        return [line for line in res.stdout.splitlines() if line] if res.returncode == 0 else []

    def test_multiple_agents_share_one_session_and_inject_to_exact_background_pane(self):
        cmd_a, out_a, ready_a = self._sink_cmd("claude", "SCREEN_CLAUDE_UNIQUE")
        cmd_b, out_b, ready_b = self._sink_cmd("codex", "SCREEN_CODEX_UNIQUE")

        pane_a = wrapper_unix._launch_in_tmux(
            wrapper_unix.TmuxTarget(session="hub"),
            default_window_name="claude",
            abs_cwd=str(self.tmp),
            agent_cmd=cmd_a,
        )
        pane_b = wrapper_unix._launch_in_tmux(
            wrapper_unix.TmuxTarget(session="hub"),
            default_window_name="codex",
            abs_cwd=str(self.tmp),
            agent_cmd=cmd_b,
        )

        self.assertEqual(self._list_sessions(), ["hub"])
        self.assertEqual(pane_a.session_name, "hub")
        self.assertEqual(pane_b.session_name, "hub")
        self.assertEqual(pane_a.window_name, "claude")
        self.assertEqual(pane_b.window_name, "codex")
        self.assertNotEqual(pane_a.window_id, pane_b.window_id)
        self.assertNotEqual(pane_a.pane_id, pane_b.pane_id)

        self.assertTrue(_wait_file(ready_a, "READY"))
        self.assertTrue(_wait_file(ready_b, "READY"))

        # Focus codex (pane_b) so claude (pane_a) is in an INACTIVE window.
        subprocess.run(["tmux", "select-window", "-t", pane_b.window_id], check=True)
        subprocess.run(["tmux", "select-pane", "-t", pane_b.pane_id], check=True)

        # Inject strictly to claude's exact pane ID.
        ok = wrapper_unix.inject("hello-claude-only", tmux_pane=pane_a.pane_id, delay=0.05)
        self.assertTrue(ok)
        self.assertTrue(_wait_file(out_a, "hello-claude-only"))
        time.sleep(0.2)
        self.assertFalse(out_b.exists(), "active pane B must NOT receive prompts addressed to pane A")

        # Also test exact addressing via (session, window_id, pane_index) while pane_b stays active.
        ok2 = wrapper_unix.inject(
            "second-for-claude",
            tmux_session="hub",
            tmux_window=pane_a.window_id,
            tmux_pane=pane_a.pane_index,
            delay=0.05,
        )
        self.assertTrue(ok2)
        self.assertTrue(_wait_file(out_a, "second-for-claude"))
        time.sleep(0.2)
        self.assertFalse(out_b.exists(), "active pane B must still be untouched")

        # Watchdog tmux_screen on exact pane_id reads background pane A, NOT active pane B.
        screen_a = watchdog.tmux_screen([pane_a.pane_id])
        self.assertIsNotNone(screen_a)
        self.assertIn("SCREEN_CLAUDE_UNIQUE", screen_a)
        self.assertNotIn("SCREEN_CODEX_UNIQUE", screen_a)

        # Killing pane A leaves pane B and session 'hub' alive.
        subprocess.run(["tmux", "kill-pane", "-t", pane_a.pane_id], check=True)
        self.assertFalse(wrapper_unix._pane_alive(pane_a.pane_id))
        self.assertTrue(wrapper_unix._pane_alive(pane_b.pane_id))
        self.assertEqual(self._list_sessions(), ["hub"])

    def test_existing_window_without_pane_splits_and_injects_per_pane(self):
        cmd_a, out_a, ready_a = self._sink_cmd("a")
        cmd_b, out_b, ready_b = self._sink_cmd("b")
        cmd_c, out_c, ready_c = self._sink_cmd("c")

        pane_a = wrapper_unix._launch_in_tmux(
            wrapper_unix.TmuxTarget(session="hub", window="agents"),
            default_window_name="claude",
            abs_cwd=str(self.tmp),
            agent_cmd=cmd_a,
        )
        pane_b = wrapper_unix._launch_in_tmux(
            wrapper_unix.TmuxTarget(session="hub", window="agents"),
            default_window_name="codex",
            abs_cwd=str(self.tmp),
            agent_cmd=cmd_b,
        )
        # Target by global @window_id without session
        pane_c = wrapper_unix._launch_in_tmux(
            wrapper_unix.TmuxTarget(window=pane_a.window_id),
            default_window_name="pi",
            abs_cwd=str(self.tmp),
            agent_cmd=cmd_c,
        )

        self.assertEqual({pane_a.window_id, pane_b.window_id, pane_c.window_id}, {pane_a.window_id})
        self.assertEqual(len({pane_a.pane_id, pane_b.pane_id, pane_c.pane_id}), 3)

        for ready in (ready_a, ready_b, ready_c):
            self.assertTrue(_wait_file(ready, "READY"))

        # Make pane_c active, then inject to pane_a and pane_b separately.
        subprocess.run(["tmux", "select-pane", "-t", pane_c.pane_id], check=True)
        self.assertTrue(wrapper_unix.inject("msg-for-a", tmux_pane=pane_a.pane_id, delay=0.05))
        self.assertTrue(wrapper_unix.inject("msg-for-b", tmux_pane=pane_b.pane_id, delay=0.05))

        self.assertTrue(_wait_file(out_a, "msg-for-a"))
        self.assertTrue(_wait_file(out_b, "msg-for-b"))
        time.sleep(0.2)
        self.assertNotIn("msg-for-b", out_a.read_text("utf-8"))
        self.assertNotIn("msg-for-a", out_b.read_text("utf-8"))
        self.assertFalse(out_c.exists())

    def test_explicit_pane_respawns_exact_pane_and_validates_mismatches(self):
        # Pre-create a session with 2 panes in one window.
        first = wrapper_unix._launch_in_tmux(
            wrapper_unix.TmuxTarget(session="hub", window="grid"),
            default_window_name="slot1",
            abs_cwd=str(self.tmp),
            agent_cmd="sleep 60",
        )
        second = wrapper_unix._launch_in_tmux(
            wrapper_unix.TmuxTarget(session="hub", window="grid"),
            default_window_name="slot2",
            abs_cwd=str(self.tmp),
            agent_cmd="sleep 60",
        )

        # Respawn second pane by global %pane_id alone (no session/window needed).
        cmd_s, out_s, ready_s = self._sink_cmd("respawned", "RESPAWNED_HERE")
        reused = wrapper_unix._launch_in_tmux(
            wrapper_unix.TmuxTarget(pane=second.pane_id),
            default_window_name="codex",
            abs_cwd=str(self.tmp),
            agent_cmd=cmd_s,
        )
        self.assertEqual(reused.pane_id, second.pane_id)
        self.assertEqual(reused.window_id, second.window_id)
        self.assertTrue(_wait_file(ready_s, "READY"))
        self.assertTrue(wrapper_unix._pane_alive(first.pane_id))

        # Respawn first pane by (session, window_index, pane_index).
        cmd_f, out_f, ready_f = self._sink_cmd("first-respawned", "FIRST_HERE")
        reused_first = wrapper_unix._launch_in_tmux(
            wrapper_unix.TmuxTarget(session="hub", window=first.window_index, pane=first.pane_index),
            default_window_name="claude",
            abs_cwd=str(self.tmp),
            agent_cmd=cmd_f,
        )
        self.assertEqual(reused_first.pane_id, first.pane_id)
        self.assertTrue(_wait_file(ready_f, "READY"))

        # Mismatched session for global pane ID must fail cleanly.
        with self.assertRaises(RuntimeError):
            wrapper_unix._launch_in_tmux(
                wrapper_unix.TmuxTarget(session="other-session", pane=second.pane_id),
                default_window_name="codex",
                abs_cwd=str(self.tmp),
                agent_cmd="sleep 60",
            )

        # Nonexistent global pane ID or window ID must fail (never fall back to active pane).
        with self.assertRaises(RuntimeError):
            wrapper_unix._launch_in_tmux(
                wrapper_unix.TmuxTarget(pane="%9999"),
                default_window_name="codex",
                abs_cwd=str(self.tmp),
                agent_cmd="sleep 60",
            )
        with self.assertRaises(RuntimeError):
            wrapper_unix._launch_in_tmux(
                wrapper_unix.TmuxTarget(window="@9999"),
                default_window_name="codex",
                abs_cwd=str(self.tmp),
                agent_cmd="sleep 60",
            )
        self.assertFalse(wrapper_unix.inject("nope", tmux_pane="%9999", delay=0.05))
        self.assertFalse(wrapper_unix.inject("nope", tmux_session="hub", tmux_window="nonexistent", delay=0.05))

        # Self-kill guard: refuse to respawn the pane wrapper.py itself runs inside.
        with self.assertRaises(RuntimeError) as ctx:
            wrapper_unix._launch_in_tmux(
                wrapper_unix.TmuxTarget(pane=second.pane_id),
                default_window_name="codex",
                abs_cwd=str(self.tmp),
                agent_cmd="sleep 60",
                env={**os.environ, "TMUX_PANE": second.pane_id},
            )
        self.assertIn("running inside it", str(ctx.exception))

    def test_activity_checker_tracks_exact_background_pane_not_active_pane(self):
        cmd_a = f"{shlex.quote(sys.executable)} -c 'import time; print(\"IDLE_A\", flush=True); time.sleep(60)'"
        cmd_b = (
            f"{shlex.quote(sys.executable)} -c "
            "'import time\nfor i in range(60):\n print(f\"TICK_B_{i}\", flush=True)\n time.sleep(0.1)'"
        )
        pane_a = wrapper_unix._launch_in_tmux(
            wrapper_unix.TmuxTarget(session="hub"),
            default_window_name="claude",
            abs_cwd=str(self.tmp),
            agent_cmd=cmd_a,
        )
        pane_b = wrapper_unix._launch_in_tmux(
            wrapper_unix.TmuxTarget(session="hub"),
            default_window_name="codex",
            abs_cwd=str(self.tmp),
            agent_cmd=cmd_b,
        )
        subprocess.run(["tmux", "select-window", "-t", pane_b.window_id], check=True)
        time.sleep(0.3)

        ref_a = wrapper_unix.PaneRef(pane_a)
        ref_b = wrapper_unix.PaneRef(pane_b)
        check_a = wrapper_unix.get_activity_checker(ref_a.get_pane_id)
        check_b = wrapper_unix.get_activity_checker(ref_b.get_pane_id)

        # Prime initial hashes
        self.assertFalse(check_a())
        self.assertFalse(check_b())

        time.sleep(0.35)
        # Active pane B is ticking, background pane A is completely still.
        self.assertTrue(check_b(), "active ticking pane B must report activity")
        self.assertFalse(check_a(), "background idle pane A must NOT pick up active pane B's activity")


class HeartbeatTmuxPaneTests(unittest.TestCase):
    def test_heartbeat_records_reported_tmux_pane_on_watchdog(self):
        from fastapi.testclient import TestClient
        import app
        import mcp_bridge
        from agents import AgentTrigger
        from registry import RuntimeRegistry

        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        reg = RuntimeRegistry(data_dir=str(tmp))
        reg.seed({"claude": {"command": "claude", "color": "#da7756", "label": "Claude"}})
        inst = reg.register("claude")
        trigger = AgentTrigger(reg, data_dir=str(tmp))

        with mock.patch.multiple(
            app,
            registry=reg,
            agents=trigger,
            session_token="test-session-token",
        ), mock.patch.object(mcp_bridge, "_presence", {}), mock.patch.object(mcp_bridge, "_activity", {}):
            client = TestClient(app.app)
            resp = client.post(
                f"/api/heartbeat/{inst['name']}",
                json={"active": False, "tmux_pane": "%86"},
                headers={"Authorization": f"Bearer {inst['token']}"},
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(trigger.watchdog._get_target(inst["name"]), "%86")

    def test_wrapper_and_run_cli_help_render_cleanly(self):
        for script in ("wrapper.py", "run.py"):
            res = subprocess.run(
                [sys.executable, str(ROOT / script), "--help"],
                capture_output=True, text=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("--tmux-session", res.stdout)


if __name__ == "__main__":
    unittest.main()
