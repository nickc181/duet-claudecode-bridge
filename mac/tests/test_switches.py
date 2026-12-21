"""Offline tests for the work-mode and open_on_mac configuration switches."""
import unittest
from unittest import mock

from runner_harness import RunnerTestCase


class ConfigSwitchTests(RunnerTestCase):
    def setUp(self):
        super().setUp()
        self.session = {
            "id": "test-session", "claude_id": "test-conversation", "name": "Test session",
            "workspace": "default", "mode": "work", "turns": 0,
        }
        self.messages = [{"body": "Test request"}]

    def assert_turn_runs(self, runner, permission_mode):
        with mock.patch.object(runner, "run_bg_turn", return_value=(0, "Test answer", "")) as run:
            self.assertEqual(runner.run_turn(self.session, self.messages), (True, "Test answer", False))
        run.assert_called_once()
        flags = run.call_args.args[2]
        self.assertEqual(flags[flags.index("--permission-mode") + 1], permission_mode)

    def test_work_mode_defaults_on(self):
        # In this fork work mode is also opt-in per workspace (work_workspaces / [work_default]); the switch itself
        # defaults on, so a workspace that opts in runs work turns.
        runner = self.load_runner('work_workspaces = ["default"]\n[workspaces]\ndefault = "~"\n')
        self.assertNotIn("allow_work_mode", runner.CFG)
        self.assert_turn_runs(runner, "auto")

    def test_disabled_work_turn_is_refused_before_start(self):
        runner = self.load_runner('allow_work_mode = false\n[workspaces]\ndefault = "~"\n')
        for started in (False, True):
            with self.subTest(started=started):
                with mock.patch.object(runner, "conversation_exists", return_value=started) as exists, \
                        mock.patch.object(runner, "workspace_dir") as workspace, \
                        mock.patch.object(runner, "run_bg_turn") as run:
                    self.assertEqual(runner.run_turn(self.session, self.messages), (
                        False, "Work mode is disabled (allow_work_mode = false in config.toml).", started))
                exists.assert_called_once_with(self.session["claude_id"])
                workspace.assert_not_called()
                run.assert_not_called()

    def test_read_turn_still_runs_when_work_mode_is_off(self):
        runner = self.load_runner('allow_work_mode = false\n[workspaces]\ndefault = "~"\n')
        self.session["mode"] = "read"
        self.assert_turn_runs(runner, "dontAsk")

    def test_open_on_mac_defaults_on(self):
        runner = self.load_runner('[workspaces]\ndefault = "~"\n',
                                  env={"DUET_BRIDGE_OPENER": "test-opener"})
        self.assertNotIn("allow_open_on_mac", runner.CFG)
        with mock.patch.object(runner, "find_agent", return_value=None), \
                mock.patch.object(runner, "stop_bg") as stop, \
                mock.patch.object(runner.subprocess, "run") as run:
            runner.open_on_mac(self.session)
        launcher = runner.REPO / "windows" / "duet-code.ps1" if runner.IS_WINDOWS else runner.HERE / "duet-code"
        run.assert_called_once_with([
            "test-opener", str(self.home), str(launcher), "--dir", str(self.home),
            "--session", self.session["id"], "--name", self.session["name"],
            "--resume", self.session["claude_id"],
        ], check=False, timeout=30)
        stop.assert_called_once_with(None)

    def test_disabled_open_on_mac_skips_all_launch_work(self):
        runner = self.load_runner('allow_open_on_mac = false\n[workspaces]\ndefault = "~"\n')
        with mock.patch.object(runner, "log") as log, \
                mock.patch.object(runner, "workspace_dir") as workspace, \
                mock.patch.object(runner, "find_agent") as find, \
                mock.patch.object(runner, "stop_bg") as stop:
            runner.open_on_mac(self.session)
        log.assert_called_once_with("open_on_mac test-session: disabled by allow_open_on_mac; skipped")
        workspace.assert_not_called()
        find.assert_not_called()
        stop.assert_not_called()
        self.process.assert_not_called()
        self.popen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
