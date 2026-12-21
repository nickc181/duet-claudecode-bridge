"""Isolated, offline harness for tests of the Duet Bridge Lite runner.

Run from the repo root: python3 -m unittest discover -s lite/mac/tests
"""
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

RUNNER = Path(__file__).resolve().parents[1] / "duet-bridge-lite.py"


class RunnerTestCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="duet-lite-runner-test-")
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.config = self.home / "settings" / "runner.toml"
        self.config.parent.mkdir()
        self.token_file = self.home / ".duet-bridge-lite-token"
        self.token_file.write_text(" file-token\n", encoding="utf-8")
        # No real home paths or inherited bridge settings reach the imported runner.
        env = {
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "DUET_LITE_CONFIG": str(self.config),
            "DUET_LITE_PROJECTS": str(self.home / "projects"),
        }
        self.enterContext(mock.patch.dict(os.environ, env, clear=True))
        # Any accidental external call fails the test before it can do anything.
        self.process = self.enterContext(mock.patch(
            "subprocess.run", side_effect=AssertionError("unexpected subprocess")))
        self.popen = self.enterContext(mock.patch(
            "subprocess.Popen", side_effect=AssertionError("unexpected subprocess")))
        self.urlopen = self.enterContext(mock.patch(
            "urllib.request.urlopen", side_effect=AssertionError("unexpected network call")))

    def load_runner(self, config="", env=None):
        self.config.write_text('log_file = "~/runner.log"\n' + config, encoding="utf-8")
        if env:
            os.environ.update(env)
        spec = importlib.util.spec_from_file_location("duet_bridge_lite_runner", RUNNER)
        runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runner)
        return runner

    def tool_values(self, flags, option):
        start = flags.index(option) + 1
        end = next((i for i in range(start, len(flags)) if flags[i].startswith("--")), len(flags))
        return flags[start:end]
