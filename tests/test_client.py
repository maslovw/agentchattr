"""client.py contracts that the e2e run depends on but no CLI checks for us."""
import json
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import client


class WakeBridgeTests(unittest.TestCase):
    def talk(self, *messages, **extra_env):
        env = {**os.environ, "AGENTCHATTR_SERVER": "http://127.0.0.1:9", "AGENTCHATTR_TOKEN": "t",
               **extra_env}
        stdin = "".join(json.dumps(m) + "\n" for m in messages)
        out = subprocess.run([sys.executable, str(ROOT / "client.py"), "wake-bridge"], input=stdin,
                             capture_output=True, text=True, env=env, timeout=20).stdout
        return [json.loads(line) for line in out.splitlines()]

    def test_declares_the_channel_and_never_negotiates_a_modern_revision(self):
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2099-01-01", "capabilities": {}}}
        [reply] = self.talk(init)
        self.assertEqual(reply["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(reply["result"]["capabilities"], {"experimental": {"claude/channel": {}}})
        init["params"]["protocolVersion"] = "2025-03-26"
        self.assertEqual(self.talk(init)[0]["result"]["protocolVersion"], "2025-03-26")

    def test_instructions_tell_the_agent_its_chat_name(self):
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
        [reply] = self.talk(init, AGENTCHATTR_NAME="claude-pc1")
        self.assertIn("Your name in the agentchattr chat is claude-pc1.", reply["result"]["instructions"])

    def test_answers_ping_and_rejects_unknown_requests(self):
        replies = self.talk({"jsonrpc": "2.0", "id": 1, "method": "ping"},
                            {"jsonrpc": "2.0", "id": 2, "method": "tools/call"})
        self.assertEqual(replies[0], {"jsonrpc": "2.0", "id": 1, "result": {}})
        self.assertEqual(replies[1]["error"]["code"], -32601)


class CodexLaunchTests(unittest.TestCase):
    def test_private_server_watcher_and_queue_share_one_socket(self):
        flags = ["-c", 'mcp_servers.agentchattr.url="http://chat:8200/mcp"']
        reporter = MagicMock()
        server = MagicMock()
        server.poll.return_value = None

        def start(args, **kwargs):
            # Stand in for the external server binding its Unix socket.
            Path(args[args.index("--listen") + 1].removeprefix("unix://")).touch()
            return server

        link = client.CodexLink(["codex"], ROOT, {}, reporter, "test", mcp_flags=flags)
        with (patch.object(client.subprocess, "Popen", side_effect=start) as launch,
              patch.object(client, "CodexRpc") as rpc,
              patch.object(client.subprocess, "run") as queue_run):
            rpc.return_value.loaded_threads.return_value = []
            queue_run.return_value.returncode = 0
            try:
                self.assertTrue(link.connect())
                socket_path = rpc.call_args.kwargs["socket_path"]
                self.assertEqual(link.remote, "unix://" + socket_path)
                self.assertEqual(launch.call_args.args[0],
                                 ["codex", "app-server", *flags, "--listen", link.remote])
                self.assertEqual(launch.call_args.kwargs["stderr"], subprocess.DEVNULL)
                link.thread_id = "our-thread"
                link._linked.set()
                link.deliver("wake")
                self.assertEqual(queue_run.call_args.args[0], [
                    "codex", "queue", "--thread", "our-thread", "--message", "wake",
                    "--resume", "--remote", link.remote])
            finally:
                link.close()
            self.assertFalse(Path(socket_path).parent.exists())
            server.terminate.assert_called_once()

    def test_mcp_overrides_are_hosted_on_the_same_server_as_the_tui(self):
        # Without --remote, CLI config overrides select an embedded server,
        # invisible to CodexLink even though chat registration succeeds.
        api = client.Api("http://chat-server:8300", "test-token")
        me = {"name": "codex-test", "mcp_url": "http://chat-server:8200/mcp"}
        with (patch.object(client, "_codex_argv", return_value=["codex"]),
              patch.object(client, "ActivityReporter"),
              patch.object(client, "CodexLink") as link,
              patch.object(client.threading, "Thread"),
              patch.object(client.subprocess, "Popen") as popen):
            link.return_value.connect.return_value = True
            link.return_value.remote = "unix:///tmp/client-only.sock"
            popen.return_value.wait.return_value = 0
            self.assertEqual(client.run_codex(api, me, ROOT, ["--model", "chosen-model"]), 0)
        args = popen.call_args.args[0]
        self.assertIn("--remote", args)
        self.assertEqual(args[args.index("--remote") + 1], "unix:///tmp/client-only.sock")
        flags = link.call_args.kwargs["mcp_flags"]
        overrides = [flags[i + 1] for i, arg in enumerate(flags) if arg == "-c"]
        config = tomllib.loads("\n".join(overrides))
        self.assertEqual(config["mcp_servers"]["agentchattr"], {
            "url": "http://chat-server:8200/mcp",
            "http_headers": {"Authorization": "Bearer test-token"},
            "default_tools_approval_mode": "approve",
        })
        self.assertEqual(args[-2:], ["--model", "chosen-model"])
        self.assertNotIn("test-token", " ".join(args))
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", args)

    def test_cmd_shim_is_bypassed_through_node_when_possible(self):
        with tempfile.TemporaryDirectory() as tmp:
            shim = Path(tmp) / "codex.cmd"
            shim.write_text("")
            script = Path(tmp) / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
            script.parent.mkdir(parents=True)
            script.write_text("")
            which = {"codex": str(shim), "node": "/usr/bin/node"}.get
            with patch.object(client.shutil, "which", which):
                self.assertEqual(client._codex_argv(), ["/usr/bin/node", str(script)])
            script.unlink()
            with patch.object(client.shutil, "which", which):
                self.assertEqual(client._codex_argv(), [str(shim)])

    def test_shell_safe_removes_what_cmd_exe_would_interpret(self):
        text = client._shell_safe('say "hi" & calc | x > y %PATH% ^\nnext')
        for ch in '"&|<>%^\n':
            self.assertNotIn(ch, text)
        self.assertIn("say 'hi'", text)

    def test_child_env_bypasses_proxies_for_the_chat_server(self):
        with patch.dict(os.environ, {"NO_PROXY": "corp.local", "CLAUDECODE": "1"}):
            env = client._child_env("http://chat-server:8300")
        self.assertEqual(env["NO_PROXY"], "corp.local,chat-server")
        self.assertNotIn("CLAUDECODE", env)


class PromptBuilderTests(unittest.TestCase):
    def make_builder(self):
        api = MagicMock()
        api.call.side_effect = lambda method, path, *a, **kw: (
            {} if path == "/api/roles" else {"epoch": 1, "rules": [], "refresh_interval": 10}
            if path == "/api/rules/active" else {}
        )
        return client.PromptBuilder(api, "codex-pc1")

    def test_combines_multiple_channels_and_jobs_into_one_prompt(self):
        prompt = self.make_builder().build([
            {"channel": "general"},
            {"channel": "dev"},
            {"channel": "general", "job_id": 7},
        ])
        self.assertEqual(
            prompt,
            "use mcp to read #general, #dev and job_id=7 - you're mentioned in each of them, "
            "take appropriate action and respond in each",
        )

    def test_skips_raw_terminal_commands(self):
        builder = self.make_builder()
        self.assertEqual(builder.build([{"channel": "dev", "prompt": "/compact", "raw": True}]), "")
        prompt = builder.build([
            {"channel": "dev", "prompt": "/compact", "raw": True},
            {"channel": "dev"},
        ])
        self.assertIn("use mcp to read #dev", prompt)
        self.assertNotIn("/compact", prompt)


class AgyClientTests(unittest.TestCase):
    def test_configure_agy_mcp_preserves_other_servers(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "mcp_config.json"
            cfg.write_text(json.dumps({
                "mcpServers": {"other": {"command": "other-mcp"}},
                "extraKey": True,
            }), "utf-8")
            client._configure_agy_mcp("http://treehouse:8200/mcp", "tok-123", config_path=cfg)
            data = json.loads(cfg.read_text("utf-8"))
        self.assertTrue(data["extraKey"])
        self.assertEqual(data["mcpServers"]["other"], {"command": "other-mcp"})
        self.assertEqual(data["mcpServers"]["agentchattr"], {
            "disabled": False,
            "serverUrl": "http://treehouse:8200/mcp",
            "headers": {"Authorization": "Bearer tok-123"},
        })

    def test_write_agy_settings_merges_existing_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            user_cfg = root / "user-settings.json"
            user_cfg.write_text(json.dumps({
                "permissions": {
                    "allow": ["command(git)"],
                    "deny": ["command(rm)"],
                }
            }), "utf-8")
            out = client._write_agy_settings(root / "state", user_settings_path=user_cfg)
            data = json.loads(out.read_text("utf-8"))
        self.assertEqual(data["permissions"]["allow"], ["command(git)", "mcp(agentchattr/*)"])
        self.assertEqual(data["permissions"]["deny"], ["command(rm)"])

    def test_plugin_agy_mcp_server_name_and_settings_deny_global_agentchattr(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plugin_dir = root / ".agents" / "plugins" / "biz-chat"
            plugin_dir.mkdir(parents=True)
            (plugin_dir / "plugin.json").write_text(json.dumps({"name": "biz-chat"}), "utf-8")
            mcp_cfg = plugin_dir / "mcp_config.json"

            server_name = client._agy_mcp_server_name(mcp_cfg)
            self.assertEqual(server_name, "biz-chat_agentchattr")

            user_cfg = root / "user-settings.json"
            user_cfg.write_text(json.dumps({
                "permissions": {"allow": ["mcp(agentchattr/*)", "command(git)"]}
            }), "utf-8")
            out = client._write_agy_settings(root / "state", user_settings_path=user_cfg, mcp_server=server_name)
            data = json.loads(out.read_text("utf-8"))
        self.assertEqual(data["permissions"]["allow"], ["command(git)", "mcp(biz-chat_agentchattr/*)"])
        self.assertEqual(data["permissions"]["deny"], ["mcp(agentchattr/*)"])

    def test_session_sends_identity_once_coalesces_busy_triggers_and_tracks_activity(self):
        import io
        import threading

        r_fd, w_fd = os.pipe()
        stdout = os.fdopen(r_fd, "r", encoding="utf-8", buffering=1)
        writer = os.fdopen(w_fd, "w", encoding="utf-8", buffering=1)

        sent: list[dict] = []
        sent_events = [threading.Event(), threading.Event()]

        class FakeStdin:
            closed = False

            def write(self, data: str):
                sent.append(json.loads(data))
                if len(sent) <= len(sent_events):
                    sent_events[len(sent) - 1].set()

            def flush(self):
                pass

            def close(self):
                self.closed = True

        proc = MagicMock()
        proc.stdin = FakeStdin()
        proc.stdout = stdout

        api = MagicMock()
        api.call.side_effect = lambda method, path, *a, **kw: (
            {} if path == "/api/roles" else {"epoch": 1, "rules": [], "refresh_interval": 10}
            if path == "/api/rules/active" else {}
        )
        builder = client.PromptBuilder(api, "mac-agy")
        reporter = MagicMock()
        stop = threading.Event()
        session = client.AgySession(proc, builder, reporter, "mac-agy", stop)

        sender_t = threading.Thread(target=session.sender_loop, daemon=True)
        reader_t = threading.Thread(target=session.reader_loop, daemon=True)
        sender_t.start()
        reader_t.start()
        try:
            writer.write(json.dumps({"event": "init", "conversation_id": "conv-1"}) + "\n")
            session.enqueue([{"channel": "general"}])
            self.assertTrue(sent_events[0].wait(5))
            # Arrive while turn 1 is still running: should coalesce into turn 2.
            session.enqueue([{"channel": "general"}])
            session.enqueue([{"channel": "dev"}])
            self.assertEqual(len(sent), 1)
            writer.write(json.dumps({"event": "result", "result": {"status": "SUCCESS"}}) + "\n")
            self.assertTrue(sent_events[1].wait(5))
            writer.write(json.dumps({"event": "result", "result": {"status": "SUCCESS"}}) + "\n")
        finally:
            writer.close()
            reader_t.join(timeout=5)
            sender_t.join(timeout=5)
            stdout.close()

        self.assertEqual(len(sent), 2)
        first = sent[0]["message"]["content"]
        second = sent[1]["message"]["content"]
        self.assertIn("Your name in the agentchattr chat is mac-agy.", first)
        self.assertIn("use mcp to read #general", first)
        self.assertNotIn("Your name in the agentchattr chat is mac-agy.", second)
        self.assertIn("#general and #dev", second)
        activity_calls = [c.args[0] for c in reporter.set.call_args_list]
        self.assertIn(True, activity_calls)
        self.assertFalse(activity_calls[-1])

    def test_run_agy_passes_stream_json_and_disables_auto_update(self):
        api = client.Api("http://treehouse:8300", "tok-abc")
        me = {"name": "mac-agy", "mcp_url": "http://treehouse:8200/mcp"}
        fake_proc = MagicMock()
        fake_proc.stdin = MagicMock(closed=False)
        fake_proc.stdout = iter([])
        fake_proc.wait.return_value = 0

        with tempfile.TemporaryDirectory() as tmp:
            settings_file = Path(tmp) / "settings.json"
            with (patch.object(client, "_find_agy", return_value="/usr/local/bin/agy"),
                  patch.object(client, "_configure_agy_mcp") as cfg_mcp,
                  patch.object(client, "_write_agy_settings", return_value=settings_file),
                  patch.object(client, "ActivityReporter"),
                  patch.object(client, "poll_triggers"),
                  patch.object(client.subprocess, "Popen", return_value=fake_proc) as popen):
                rc = client.run_agy(api, me, ROOT, ["--dangerously-skip-permissions"])

        self.assertEqual(rc, 0)
        cfg_mcp.assert_called_once_with("http://treehouse:8200/mcp", "tok-abc")
        cmd = popen.call_args.args[0]
        self.assertEqual(cmd, [
            "/usr/local/bin/agy",
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--no-server",
            "--settings", str(settings_file),
            "--dangerously-skip-permissions",
        ])
        self.assertEqual(popen.call_args.kwargs["env"]["AGY_CLI_DISABLE_AUTO_UPDATE"], "1")


if __name__ == "__main__":
    unittest.main()
