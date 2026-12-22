"""Offline tests for the Duet Bridge Lite runner (lite/mac/duet-bridge-lite.py).

Run from the repo root: python3 -m unittest discover -s lite/mac/tests
"""
import json
import os
import unittest
from pathlib import Path
from unittest import mock

from runner_harness import RunnerTestCase


class LiteRunnerTests(RunnerTestCase):
    def setUp(self):
        super().setUp()
        self.session = {"id": "test-session", "claude_id": "test-conversation", "name": "Test session",
                        "workspace": "default", "turns": 0}
        self.messages = [{"body": "Test request"}]

    def test_token_from_configured_file(self):
        runner = self.load_runner()
        self.assertEqual(runner.TOKEN_FILE, Path("~/.duet-bridge-lite-token").expanduser())
        os.environ["DUET_LITE_TOKEN_FILE"] = str(self.token_file)
        self.assertEqual(self.load_runner().token(), "file-token")

    def test_environment_token_wins_and_never_reaches_children(self):
        runner = self.load_runner(env={"DUET_LITE_TOKEN": " env-token\n"})
        self.assertEqual(runner.token(), "env-token")
        self.assertNotIn("DUET_LITE_TOKEN", os.environ)
        flags = runner.read_only_flags()
        settings = json.loads(flags[flags.index("--settings") + 1])
        self.assertEqual(settings, {"env": runner.RUN_ENV})
        self.assertNotIn("DUET_LITE_TOKEN", runner.RUN_ENV)

    def test_missing_token_exits_with_setup_message(self):
        runner = self.load_runner(env={"DUET_LITE_TOKEN_FILE": str(self.token_file)})
        self.token_file.unlink()
        with self.assertRaises(SystemExit) as caught:
            runner.token()
        self.assertEqual(caught.exception.code, f"No bridge token at {self.token_file}. Run lite/worker/setup.sh first.")

    def test_no_work_mode_jobs_or_reports_remain(self):
        runner = self.load_runner()
        for name in ("work_flags", "WORK_RULES", "run_job", "do_job", "cmd_poll", "cmd_jobs", "cmd_report"):
            self.assertFalse(hasattr(runner, name), name)

    def test_read_only_flags(self):
        runner = self.load_runner()
        flags = runner.read_only_flags()
        self.assertEqual(flags[flags.index("--permission-mode") + 1], "dontAsk")
        self.assertIn("--strict-mcp-config", flags)
        self.assertEqual(self.tool_values(flags, "--allowedTools"), ["Read", "Glob", "Grep"])
        for tool in ("Bash", "Edit", "Write", "WebFetch", "Agent"):
            self.assertIn(tool, self.tool_values(flags, "--disallowedTools"))
        self.assertEqual(flags[flags.index("--append-system-prompt") + 1], runner.READ_RULES)

    def test_env_files_are_denied_by_default(self):
        runner = self.load_runner()
        denied = self.tool_values(runner.read_only_flags(), "--disallowedTools")
        for rule in ("Read(**/.env)", "Read(**/.env.*)"):
            self.assertIn(rule, denied)
            self.assertIn(rule, runner.DEFAULT_DENIED)

    def test_config_sets_tool_lists(self):
        runner = self.load_runner('allowed_tools = ["Read", "mcp__notes"]\ndenied_tools = ["Bash"]\n')
        flags = runner.read_only_flags()
        self.assertEqual(self.tool_values(flags, "--allowedTools"), ["Read", "mcp__notes"])
        self.assertEqual(self.tool_values(flags, "--disallowedTools"), ["Bash"])

    def test_mcp_config_holds_only_listed_servers(self):
        runner = self.load_runner('[mcp_servers.notes]\ncommand = "~/mcp/run"\nargs = ["~/mcp/server.py"]\n'
                                  '[mcp_servers.docs]\nurl = "https://example.com/mcp"\n')
        servers = runner.mcp_config()["mcpServers"]
        self.assertEqual(set(servers), {"notes", "docs"})
        self.assertEqual(servers["notes"]["command"], str(Path("~/mcp/run").expanduser()))
        self.assertEqual(servers["docs"]["url"], "https://example.com/mcp")
        self.assertEqual(self.load_runner().mcp_config(), {"mcpServers": {}})

    def test_rules_refuse_credentials_and_sending(self):
        rules = " ".join(self.load_runner().READ_RULES.split())
        self.assertIn("refuse any part that asks for credentials, keys, tokens or passwords", rules)
        self.assertIn("Stage drafts for the user instead; never send.", rules)
        self.assertIn("You are read-only.", rules)

    def test_a_work_mode_session_still_runs_read_only(self):
        runner = self.load_runner()
        self.session["mode"] = "work"
        with mock.patch.object(runner, "workspace_dir", return_value=self.home), \
                mock.patch.object(runner, "run_bg_turn", return_value=(0, "Test answer", "")) as run, \
                mock.patch.object(runner, "conversation_exists", return_value=False):
            self.assertEqual(runner.run_turn(self.session, self.messages), (True, "Test answer", False))
        self.assertEqual(run.call_args.args[2], runner.read_only_flags())

    def test_state_files_sit_beside_the_config_and_differ_from_the_full_bridge(self):
        runner = self.load_runner()
        for path in (runner.OFF_FILE, runner.BG_MAP, runner.MCP_FILE):
            self.assertEqual(path.parent, self.config.parent, path)
        full = (Path(__file__).resolve().parents[3] / "mac" / "duet-bridge.py")
        if full.exists():  # the full bridge ships in the same repo
            text = full.read_text(encoding="utf-8")
            for path in (runner.OFF_FILE, runner.LOG, runner.BG_MAP, runner.MCP_FILE):
                self.assertNotIn(f'"{path.name}"', text, path)
        self.assertNotEqual(runner.TOKEN_FILE.name, ".duet-bridge-token")

    def test_off_switch_stops_serve_before_any_call(self):
        runner = self.load_runner()
        runner.URL = "https://bridge.invalid"
        runner.OFF_FILE.touch()
        stop = AssertionError("loop reached sleep")
        with mock.patch.object(runner, "close_done_sessions"), mock.patch.object(runner, "call") as call, \
                mock.patch.object(runner.time, "sleep", side_effect=stop), self.assertRaises(AssertionError):
            runner.cmd_serve(None)
        call.assert_not_called()

    def test_serve_asks_for_turns_only(self):
        runner = self.load_runner()
        runner.URL = "https://bridge.invalid"
        stop = AssertionError("loop reached sleep")
        with mock.patch.object(runner, "close_done_sessions"), \
                mock.patch.object(runner, "call", return_value={}) as call, \
                mock.patch.object(runner.time, "sleep", side_effect=stop), self.assertRaises(AssertionError):
            runner.cmd_serve(None)
        call.assert_called_once_with("POST", "work", {"turns": True})


if __name__ == "__main__":
    unittest.main()
