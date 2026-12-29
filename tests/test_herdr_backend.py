"""Unit and real-Herdr integration tests for the Herdr terminal backend.

Integration tests run in a private named Herdr session (`agentchattr-test-<pid>`)
that is stopped and deleted in tearDown, leaving the user's running Herdr
sessions untouched.
"""

import json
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
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config_loader  # noqa: E402
import watchdog  # noqa: E402
import wrapper  # noqa: E402
import wrapper_herdr  # noqa: E402

HAVE_HERDR = shutil.which("herdr") is not None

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


def _wait_file(path: Path, expected: str, timeout: float = 12.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if path.exists() and expected in path.read_text("utf-8", errors="replace"):
            return True
        time.sleep(0.05)
    return False


class HerdrConfigAndResolutionTests(unittest.TestCase):
    def test_backend_defaults_to_tmux_and_respects_precedence(self):
        self.assertEqual(wrapper._resolve_unix_backend({}, {}, environ={}), "tmux")
        self.assertEqual(
            wrapper._resolve_unix_backend({"terminal": {"backend": "herdr"}}, {}, environ={}),
            "herdr",
        )
        self.assertEqual(
            wrapper._resolve_unix_backend(
                {"terminal": {"backend": "herdr"}},
                {"backend": "tmux"},
                environ={},
            ),
            "tmux",
        )
        self.assertEqual(
            wrapper._resolve_unix_backend(
                {"terminal": {"backend": "tmux"}},
                {"backend": "tmux"},
                environ={"AGENTCHATTR_BACKEND": "herdr"},
            ),
            "herdr",
        )
        self.assertEqual(
            wrapper._resolve_unix_backend(
                {}, {}, cli_backend="tmux", environ={"AGENTCHATTR_BACKEND": "herdr"},
            ),
            "tmux",
        )
        # Implicitly selects herdr when explicit herdr flags/env/agent config are set.
        self.assertEqual(
            wrapper._resolve_unix_backend({}, {}, cli_herdr_pane="w1:p2", environ={}),
            "herdr",
        )
        self.assertEqual(
            wrapper._resolve_unix_backend({}, {}, environ={"AGENTCHATTR_HERDR_SESSION": "swarm"}),
            "herdr",
        )
        with self.assertRaises(ValueError):
            wrapper._resolve_unix_backend({}, {}, cli_backend="screen", environ={})

    def test_herdr_target_resolution_precedence_and_inside_herdr_context(self):
        cfg = {"herdr": {"session": "cfg-sess", "workspace": "cfg-ws"}}
        agent_cfg = {
            "herdr_session": "agent-sess",
            "herdr_workspace": "w2",
            "herdr_tab": "agents",
            "herdr_pane": "w2:p3",
        }
        self.assertEqual(
            wrapper._resolve_herdr_target(cfg, agent_cfg, environ={}),
            ("agent-sess", "w2", "agents", "w2:p3"),
        )
        self.assertEqual(
            wrapper._resolve_herdr_target(
                cfg, agent_cfg,
                environ={"AGENTCHATTR_HERDR_SESSION": "env-sess", "AGENTCHATTR_HERDR_TAB": "w2:t1"},
            ),
            ("env-sess", "w2", "w2:t1", "w2:p3"),
        )
        self.assertEqual(
            wrapper._resolve_herdr_target(
                cfg, agent_cfg,
                cli_session="cli-sess", cli_workspace="w5", cli_tab="w5:t2", cli_pane="w5:p9",
                environ={"AGENTCHATTR_HERDR_SESSION": "env-sess"},
            ),
            ("cli-sess", "w5", "w5:t2", "w5:p9"),
        )
        # Inside HERDR_ENV=1 with explicit pane and no explicit session -> inherits HERDR_SESSION.
        self.assertEqual(
            wrapper._resolve_herdr_target(
                {"herdr": {"session": "default-cfg"}}, {},
                cli_pane="w1:p4",
                environ={"HERDR_ENV": "1", "HERDR_SESSION": "conduit"},
            ),
            ("conduit", None, None, "w1:p4"),
        )
        # Default falls back to repo-slug shared session.
        self.assertEqual(
            wrapper._resolve_herdr_target({}, {}, environ={"AGENTCHATTR_REPO_SLUG": "my-repo"}),
            ("agentchattr-my-repo", None, None, None),
        )

    def test_agent_env_overrides_allow_herdr_and_backend_keys(self):
        cfg = wrapper._apply_agent_env_overrides(
            {},
            {
                "AGENTCHATTR_AGENT_BACKEND": "herdr",
                "AGENTCHATTR_AGENT_HERDR_SESSION": "swarm",
                "AGENTCHATTR_AGENT_HERDR_WORKSPACE": "w1",
                "AGENTCHATTR_AGENT_HERDR_TAB": "w1:t2",
                "AGENTCHATTR_AGENT_HERDR_PANE": "w1:p4",
            },
        )
        self.assertEqual(
            cfg,
            {
                "backend": "herdr",
                "herdr_session": "swarm",
                "herdr_workspace": "w1",
                "herdr_tab": "w1:t2",
                "herdr_pane": "w1:p4",
            },
        )

    def test_config_loader_handles_backend_and_herdr_session_as_plain_strings(self):
        saved = {k: os.environ.get(k) for k in ("AGENTCHATTR_BACKEND", "AGENTCHATTR_HERDR_SESSION")}
        try:
            os.environ.pop("AGENTCHATTR_BACKEND", None)
            os.environ.pop("AGENTCHATTR_HERDR_SESSION", None)
            config_loader.apply_cli_overrides([
                "wrapper.py", "claude", "--backend", "herdr", "--herdr-session", "swarm",
                "--", "--backend", "ignored",
            ])
            cfg = config_loader.load_config(ROOT)
            self.assertEqual(cfg["terminal"]["backend"], "herdr")
            self.assertEqual(cfg["herdr"]["session"], "swarm")
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


class HerdrInjectAndLifecycleUnitTests(unittest.TestCase):
    def test_inject_uses_agent_prompt_when_recognized(self):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, stdout=b'{"result":{"ok":true}}', stderr=b"")

        with mock.patch.object(wrapper_herdr.subprocess, "run", side_effect=fake_run):
            ok = wrapper_herdr.inject("hello agent", pane_id="w1:p2", session="hub", delay=0)

        self.assertTrue(ok)
        self.assertEqual(calls, [["herdr", "--session", "hub", "agent", "prompt", "w1:p2", "hello agent"]])

    def test_inject_refuses_when_agent_blocked(self):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(argv)
            err = json.dumps({"error": {"code": "agent_blocked", "message": "waiting on dialog"}}).encode()
            return subprocess.CompletedProcess(argv, 1, stdout=b"", stderr=err)

        with mock.patch.object(wrapper_herdr.subprocess, "run", side_effect=fake_run):
            ok = wrapper_herdr.inject("hello", pane_id="w1:p2", session="hub", delay=0)

        self.assertFalse(ok)
        self.assertEqual(len(calls), 1, "must NOT fall back to send-text when agent is blocked")

    def test_inject_falls_back_to_pane_send_text_and_enter_when_agent_not_found(self):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(argv)
            if "prompt" in argv:
                err = json.dumps({"error": {"code": "agent_not_found", "message": "not found"}}).encode()
                return subprocess.CompletedProcess(argv, 1, stdout=b"", stderr=err)
            return subprocess.CompletedProcess(argv, 0, stdout=b"", stderr=b"")

        with mock.patch.object(wrapper_herdr.subprocess, "run", side_effect=fake_run), \
             mock.patch.object(wrapper_herdr.time, "sleep"):
            ok = wrapper_herdr.inject("raw prompt", pane_id="w1:p2", session="hub", delay=0)

        self.assertTrue(ok)
        self.assertEqual(
            calls,
            [
                ["herdr", "--session", "hub", "agent", "prompt", "w1:p2", "raw prompt"],
                ["herdr", "--session", "hub", "pane", "send-text", "w1:p2", "raw prompt"],
                ["herdr", "--session", "hub", "pane", "send-keys", "w1:p2", "enter"],
            ],
        )

    def test_inject_does_not_send_enter_after_failed_send_text(self):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(argv)
            if "prompt" in argv:
                err = json.dumps({"error": {"code": "agent_not_found", "message": "not found"}}).encode()
                return subprocess.CompletedProcess(argv, 1, stdout=b"", stderr=err)
            err = json.dumps({"error": {"code": "pane_not_found", "message": "gone"}}).encode()
            return subprocess.CompletedProcess(argv, 1, stdout=b"", stderr=err)

        with mock.patch.object(wrapper_herdr.subprocess, "run", side_effect=fake_run):
            ok = wrapper_herdr.inject("raw prompt", pane_id="w1:p99", session="hub", delay=0)

        self.assertFalse(ok)
        self.assertFalse(any("send-keys" in c for c in calls))

    def test_ctrl_c_closes_only_owned_pane_and_leaves_bound_pane_untouched(self):
        owned_pane = wrapper_herdr.HerdrPaneInfo(
            session="hub", workspace_id="w1", workspace_label="agentchattr",
            tab_id="w1:t1", tab_label="claude", pane_id="w1:p1", owned=True, launched=True,
        )
        bound_pane = wrapper_herdr.HerdrPaneInfo(
            session="hub", workspace_id="w1", workspace_label="agentchattr",
            tab_id="w1:t2", tab_label="codex", pane_id="w1:p2", owned=False, launched=False,
        )

        # Case 1: owned pane -> Ctrl+C runs `pane close w1:p1`, never stops server
        closed = []
        with mock.patch.object(wrapper_herdr, "_check_herdr"), \
             mock.patch.object(wrapper_herdr, "_launch_in_herdr", return_value=owned_pane), \
             mock.patch.object(wrapper_herdr, "_pane_alive", return_value=True), \
             mock.patch.object(wrapper_herdr, "_run_herdr", side_effect=lambda s, a, **kw: closed.append((s, a))), \
             mock.patch.object(wrapper_herdr.time, "sleep", side_effect=KeyboardInterrupt):
            wrapper_herdr.run_agent(
                command="claude", extra_args=[], cwd=".", env={},
                queue_file=Path("q.jsonl"), agent="claude", no_restart=False,
                start_watcher=lambda fn: None, attach=False,
            )
        self.assertEqual(closed, [("hub", ["pane", "close", "w1:p1"])])

        # Case 2: bound existing pane -> Ctrl+C does NOT close or send Ctrl+C to user's agent
        actions = []
        with mock.patch.object(wrapper_herdr, "_check_herdr"), \
             mock.patch.object(wrapper_herdr, "_launch_in_herdr", return_value=bound_pane), \
             mock.patch.object(wrapper_herdr, "_pane_alive", return_value=True), \
             mock.patch.object(wrapper_herdr, "_run_herdr", side_effect=lambda s, a, **kw: actions.append((s, a))), \
             mock.patch.object(wrapper_herdr.time, "sleep", side_effect=KeyboardInterrupt):
            wrapper_herdr.run_agent(
                command="codex", extra_args=[], cwd=".", env={},
                queue_file=Path("q.jsonl"), agent="codex", no_restart=False,
                start_watcher=lambda fn: None, attach=False, attach_existing=True,
            )
        self.assertEqual(actions, [])

    def test_watchdog_screen_and_heartbeat_support_herdr_target(self):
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

        with mock.patch.multiple(app, registry=reg, agents=trigger, session_token="tok"), \
             mock.patch.object(mcp_bridge, "_presence", {}), \
             mock.patch.object(mcp_bridge, "_activity", {}):
            client = TestClient(app.app)
            resp = client.post(
                f"/api/heartbeat/{inst['name']}",
                json={"active": False, "screen_target": "herdr:swarm:w1:p2"},
                headers={"Authorization": f"Bearer {inst['token']}"},
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(trigger.watchdog._get_target(inst["name"]), "herdr:swarm:w1:p2")

        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return SimpleNamespace(returncode=0, stdout=b"You've hit your 5-hour limit")

        with mock.patch.object(watchdog.subprocess, "run", side_effect=fake_run):
            text = watchdog.tmux_screen(["herdr:swarm:w1:p2"])
        self.assertEqual(text, "You've hit your 5-hour limit")
        self.assertEqual(calls, [["herdr", "--session", "swarm", "pane", "read", "w1:p2", "--source", "visible"]])


@unittest.skipIf(sys.platform == "win32", "Herdr Unix integration tests")
@unittest.skipUnless(HAVE_HERDR, "herdr not installed")
class RealHerdrSharedSessionTests(unittest.TestCase):
    def setUp(self):
        self.session = f"agentchattr-test-{os.getpid()}-{int(time.time() * 1000) % 100000}"
        self.tmp = Path(tempfile.mkdtemp(prefix="agentchattr-herdr-test-"))
        self.sink = self.tmp / "sink.py"
        self.sink.write_text(LINE_SINK, encoding="utf-8")

    def tearDown(self):
        subprocess.run(["herdr", "session", "stop", self.session], capture_output=True)
        subprocess.run(["herdr", "session", "delete", self.session], capture_output=True)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _sink_cmd(self, name: str, banner: str | None = None) -> tuple[str, Path, Path]:
        out = self.tmp / f"{name}.out"
        ready = self.tmp / f"{name}.ready"
        cmd = " ".join(shlex.quote(x) for x in (
            sys.executable, str(self.sink), str(out), str(ready), banner or f"BANNER:{name}",
        ))
        return cmd, out, ready

    def test_shared_session_workspace_tabs_exact_injection_activity_and_watchdog(self):
        cmd_a, out_a, ready_a = self._sink_cmd("claude", "HERDR_CLAUDE_SCREEN")
        cmd_b, out_b, ready_b = self._sink_cmd("codex", "HERDR_CODEX_SCREEN")

        pane_a = wrapper_herdr._launch_in_herdr(
            wrapper_herdr.HerdrTarget(session=self.session),
            default_workspace_label="agentchattr",
            default_tab_label="claude",
            abs_cwd=str(self.tmp),
            agent_cmd=cmd_a,
        )
        pane_b = wrapper_herdr._launch_in_herdr(
            wrapper_herdr.HerdrTarget(session=self.session),
            default_workspace_label="agentchattr",
            default_tab_label="codex",
            abs_cwd=str(self.tmp),
            agent_cmd=cmd_b,
        )

        # Both live in ONE workspace, separate tabs, distinct pane IDs.
        workspaces = wrapper_herdr._list_workspaces(self.session)
        self.assertEqual(len(workspaces), 1)
        self.assertEqual(pane_a.workspace_id, pane_b.workspace_id)
        self.assertNotEqual(pane_a.tab_id, pane_b.tab_id)
        self.assertNotEqual(pane_a.pane_id, pane_b.pane_id)

        self.assertTrue(_wait_file(ready_a, "READY"))
        self.assertTrue(_wait_file(ready_b, "READY"))

        # Focus tab B (codex) so tab A (claude) is in the background.
        wrapper_herdr._run_herdr(self.session, ["tab", "focus", pane_b.tab_id])

        # Inject strictly to pane A — focused pane B must receive nothing.
        ok = wrapper_herdr.inject("hello-herdr-claude", pane_id=pane_a.pane_id, session=self.session, delay=0.05)
        self.assertTrue(ok)
        self.assertTrue(_wait_file(out_a, "hello-herdr-claude"))
        time.sleep(0.25)
        self.assertFalse(out_b.exists(), "focused pane B must NOT receive prompts addressed to pane A")

        # Watchdog captures exact background pane A, NOT focused pane B.
        screen_a = watchdog.tmux_screen([pane_a.watchdog_target])
        self.assertIsNotNone(screen_a)
        self.assertIn("HERDR_CLAUDE_SCREEN", screen_a)
        self.assertNotIn("HERDR_CODEX_SCREEN", screen_a)

        # Closing pane A leaves pane B alive in the shared session.
        wrapper_herdr._run_herdr(self.session, ["pane", "close", pane_a.pane_id])
        self.assertFalse(wrapper_herdr._pane_alive(pane_a))
        self.assertTrue(wrapper_herdr._pane_alive(pane_b))

    def test_existing_tab_splits_and_existing_pane_launches_or_binds(self):
        cmd_a, out_a, ready_a = self._sink_cmd("a")
        cmd_b, out_b, ready_b = self._sink_cmd("b")

        # Launch into named tab "agents" -> creates tab; second launch splits a pane in that tab.
        pane_a = wrapper_herdr._launch_in_herdr(
            wrapper_herdr.HerdrTarget(session=self.session, tab="agents"),
            default_workspace_label="agentchattr",
            default_tab_label="claude",
            abs_cwd=str(self.tmp),
            agent_cmd=cmd_a,
        )
        pane_b = wrapper_herdr._launch_in_herdr(
            wrapper_herdr.HerdrTarget(session=self.session, tab="agents"),
            default_workspace_label="agentchattr",
            default_tab_label="codex",
            abs_cwd=str(self.tmp),
            agent_cmd=cmd_b,
        )
        self.assertEqual(pane_a.tab_id, pane_b.tab_id)
        self.assertNotEqual(pane_a.pane_id, pane_b.pane_id)
        self.assertTrue(_wait_file(ready_a, "READY"))
        self.assertTrue(_wait_file(ready_b, "READY"))

        # Create an idle shell pane via Herdr directly, then target it by exact pane ID.
        split_res = wrapper_herdr._run_herdr(
            self.session,
            ["pane", "split", pane_b.pane_id, "--direction", "down", "--cwd", str(self.tmp), "--no-focus"],
        )
        self.assertEqual(split_res.returncode, 0, split_res.stderr)
        idle_pane_id = json.loads(split_res.stdout)["result"]["pane"]["pane_id"]
        wrapper_herdr._wait_shell_ready(self.session, idle_pane_id)

        # 1. Idle shell pane -> starts agent CLI in that exact pane (owned=False, launched=True).
        cmd_c, out_c, ready_c = self._sink_cmd("c", "LAUNCHED_IN_EXISTING")
        pane_c = wrapper_herdr._launch_in_herdr(
            wrapper_herdr.HerdrTarget(session=self.session, pane=idle_pane_id),
            default_workspace_label="agentchattr",
            default_tab_label="pi",
            abs_cwd=str(self.tmp),
            agent_cmd=cmd_c,
        )
        self.assertEqual(pane_c.pane_id, idle_pane_id)
        self.assertFalse(pane_c.owned)
        self.assertTrue(pane_c.launched)
        self.assertTrue(_wait_file(ready_c, "READY"))

        # 2. Same pane is now running a foreground process -> binding again does NOT relaunch!
        bound = wrapper_herdr._launch_in_herdr(
            wrapper_herdr.HerdrTarget(session=self.session, pane=idle_pane_id),
            default_workspace_label="agentchattr",
            default_tab_label="pi",
            abs_cwd=str(self.tmp),
            agent_cmd="echo SHOULD_NOT_RUN",
        )
        self.assertEqual(bound.pane_id, idle_pane_id)
        self.assertFalse(bound.owned)
        self.assertFalse(bound.launched)

        # Inject to bound pane C works and does not touch pane A or B.
        self.assertTrue(wrapper_herdr.inject("bound-msg-c", pane_id=bound.pane_id, session=self.session, delay=0.05))
        self.assertTrue(_wait_file(out_c, "bound-msg-c"))
        time.sleep(0.2)
        self.assertFalse(out_a.exists())
        self.assertFalse(out_b.exists())

        # Nonexistent pane/tab and workspace mismatch fail cleanly.
        with self.assertRaises(RuntimeError):
            wrapper_herdr._launch_in_herdr(
                wrapper_herdr.HerdrTarget(session=self.session, pane="w99:p99"),
                default_workspace_label="agentchattr",
                default_tab_label="pi",
                abs_cwd=str(self.tmp),
                agent_cmd="sleep 10",
            )
        with self.assertRaises(RuntimeError):
            wrapper_herdr._launch_in_herdr(
                wrapper_herdr.HerdrTarget(session=self.session, workspace="wrong-ws", pane=idle_pane_id),
                default_workspace_label="agentchattr",
                default_tab_label="pi",
                abs_cwd=str(self.tmp),
                agent_cmd="sleep 10",
            )

    def test_activity_checker_tracks_exact_background_herdr_pane(self):
        cmd_a = f"{shlex.quote(sys.executable)} -c 'import time; print(\"IDLE_HERDR_A\", flush=True); time.sleep(60)'"
        cmd_b = (
            f"{shlex.quote(sys.executable)} -c "
            "'import time\nfor i in range(60):\n print(f\"TICK_HERDR_B_{i}\", flush=True)\n time.sleep(0.1)'"
        )
        pane_a = wrapper_herdr._launch_in_herdr(
            wrapper_herdr.HerdrTarget(session=self.session),
            default_workspace_label="agentchattr",
            default_tab_label="claude",
            abs_cwd=str(self.tmp),
            agent_cmd=cmd_a,
        )
        pane_b = wrapper_herdr._launch_in_herdr(
            wrapper_herdr.HerdrTarget(session=self.session),
            default_workspace_label="agentchattr",
            default_tab_label="codex",
            abs_cwd=str(self.tmp),
            agent_cmd=cmd_b,
        )
        wrapper_herdr._run_herdr(self.session, ["tab", "focus", pane_b.tab_id])
        time.sleep(0.6)

        check_a = wrapper_herdr.get_activity_checker(wrapper_herdr.HerdrPaneRef(pane_a))
        check_b = wrapper_herdr.get_activity_checker(wrapper_herdr.HerdrPaneRef(pane_b))

        self.assertFalse(check_a())
        self.assertFalse(check_b())
        time.sleep(0.4)
        self.assertTrue(check_b(), "focused ticking pane B must report activity")
        self.assertFalse(check_a(), "background idle pane A must NOT pick up pane B's activity")


if __name__ == "__main__":
    unittest.main()
