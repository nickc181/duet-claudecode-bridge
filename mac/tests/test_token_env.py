"""Offline tests for the bridge token environment override."""
import json
import os
import unittest
from unittest import mock

from runner_harness import RunnerTestCase


class TokenEnvironmentTests(RunnerTestCase):
    def test_environment_token_wins_over_file(self):
        runner = self.load_runner(env={"DUET_BRIDGE_TOKEN": " env-token\n"})
        self.assertEqual(runner.token(), "env-token")
        self.token_file.unlink()
        self.assertEqual(runner.token(), "env-token")

    def test_empty_environment_token_falls_back_to_file(self):
        runner = self.load_runner(env={"DUET_BRIDGE_TOKEN": ""})
        self.assertEqual(runner.token(), "file-token")

    def test_import_removes_token_from_inherited_environment(self):
        self.load_runner(env={"DUET_BRIDGE_TOKEN": "env-token"})
        self.assertNotIn("DUET_BRIDGE_TOKEN", os.environ)

    def test_child_environments_and_settings_exclude_token(self):
        runner = self.load_runner('[job_env]\nDUET_BRIDGE_TOKEN = "job-token"\nKEEP_ME = "yes"\n',
                                  env={"DUET_BRIDGE_TOKEN": "env-token"})
        self.assertNotIn("DUET_BRIDGE_TOKEN", runner.RUN_ENV)
        self.assertEqual(runner.RUN_ENV["KEEP_ME"], "yes")
        for flags in (runner.read_only_flags(runner.JOB_RULES), runner.work_flags()):
            settings = json.loads(flags[flags.index("--settings") + 1])
            self.assertNotIn("DUET_BRIDGE_TOKEN", settings["env"])
            self.assertEqual(settings["env"]["KEEP_ME"], "yes")
        # A failed start returns immediately, without a real Claude process or polling.
        # This fork's run_claude uses Popen (its own process group, so a timeout kills everything the run started).
        proc = mock.Mock(returncode=1)
        proc.communicate.return_value = ("", "test: no process started")
        with mock.patch.object(runner.subprocess, "Popen", return_value=proc) as popen, \
                mock.patch.object(runner.bridge_windows, "start_in_job", return_value=None):  # no process to put in a job
            runner.run_claude([], "test prompt", self.home, 10, "test job")
            child_env = popen.call_args.kwargs["env"]
            self.assertNotIn("DUET_BRIDGE_TOKEN", child_env)
            self.assertEqual(child_env["KEEP_ME"], "yes")
        result = mock.Mock(returncode=1, stdout="", stderr="test: no process started")
        with mock.patch.object(runner.subprocess, "run", return_value=result) as run:
            runner.run_bg_turn("test-id", "test session", [], "test prompt", self.home, 10, "test turn")
            self.assertEqual(run.call_count, 1)
            self.assertIn("--bg", run.call_args.args[0])
            self.assertNotIn("DUET_BRIDGE_TOKEN", run.call_args.kwargs.get("env", os.environ))


if __name__ == "__main__":
    unittest.main()
