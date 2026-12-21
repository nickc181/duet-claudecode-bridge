"""Isolated, offline harness for tests of the shared Python runner."""
import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


RUNNER = Path(__file__).resolve().parents[1] / "duet-bridge.py"


class RunnerTestCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="duet-runner-test-")
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.config = self.home / "settings" / "runner.toml"
        self.config.parent.mkdir()
        self.token_file = self.home / ".duet-bridge-token"
        self.token_file.write_text(" file-token\n", encoding="utf-8")
        # No real home paths or inherited bridge settings reach the imported runner.
        env = {
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "DUET_BRIDGE_CONFIG": str(self.config),
            "DUET_BRIDGE_PROJECTS": str(self.home / "projects"),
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
        # The runner is split into bridge_*.py modules that read the config when imported. Load fresh copies for this
        # test, and put the cached ones back afterwards so other test modules keep theirs.
        saved = {k: v for k, v in sys.modules.items() if k.startswith("bridge_")}
        for k in saved:
            del sys.modules[k]

        def restore():
            for k in [k for k in sys.modules if k.startswith("bridge_")]:
                del sys.modules[k]
            sys.modules.update(saved)
        self.addCleanup(restore)
        spec = importlib.util.spec_from_file_location("duet_bridge_runner", RUNNER)
        runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runner)
        return runner

    def tool_values(self, flags, option):
        start = flags.index(option) + 1
        end = next((i for i in range(start, len(flags)) if flags[i].startswith("--")), len(flags))
        return flags[start:end]


