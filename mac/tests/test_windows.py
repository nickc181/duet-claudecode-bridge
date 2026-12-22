"""What differs on Windows, checked on every OS: text encoding, the PATH separator and the launchd-only tools.

Run: python3 -m unittest discover -s mac/tests -v
"""
import ast
import io
import os
import tomllib
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

import test_policy  # first: it puts mac/ on sys.path
import test_fleet
import test_restart

ROOT = Path(__file__).resolve().parents[2]
SOURCES = [*(ROOT / "mac").glob("*.py"), ROOT / "mac" / "tools" / "duet-policy", *(ROOT / "lite" / "mac").glob("*.py")]


def text_without_encoding(call: ast.Call) -> bool:
    """A call that reads or writes text in the computer's own code page (cp1252 on most Windows PCs)."""
    name = getattr(call.func, "attr", getattr(call.func, "id", ""))
    kw = {k.arg: k.value for k in call.keywords}
    if "encoding" in kw:
        return False
    if name in ("run", "Popen", "check_output"):
        return "text" in kw or "universal_newlines" in kw
    if name in ("read_text", "write_text"):
        return True
    if name in ("open", "fdopen", "NamedTemporaryFile"):
        on_os = getattr(getattr(call.func, "value", None), "id", "") == "os" and name == "open"  # a file descriptor
        modes = [a.value for a in [*call.args, *kw.values()] if isinstance(a, ast.Constant) and isinstance(a.value, str)]
        return not on_os and not any("b" in m for m in modes if set(m) <= set("rwaxbt+"))
    return False


class Encoding(unittest.TestCase):
    def test_the_check_sees_each_kind(self):
        for code, bad in (("p.read_text()", True), ("p.open('a')", True), ("open(p)", True), ("run(c, text=True)", True),
                          ("p.open('rb')", False), ("os.open(p, 1)", False), ("run(c)", False),
                          ("p.read_text(encoding='utf-8')", False)):
            self.assertEqual(text_without_encoding(ast.parse(code).body[0].value), bad, code)

    def test_every_text_file_and_pipe_names_its_encoding(self):
        found = [f"{p.relative_to(ROOT)}:{n.lineno}" for p in SOURCES
                 for n in ast.walk(ast.parse(p.read_text(encoding="utf-8")))
                 if isinstance(n, ast.Call) and text_without_encoding(n)]
        self.assertEqual(found, [])


    def test_a_prompt_that_is_not_valid_text_stops_before_claude_starts(self):
        db = test_policy.db
        with mock.patch.object(db.subprocess, "Popen") as popen, self.assertRaises(UnicodeEncodeError):
            db.run_claude([], "bad \ud800 text", ROOT, 10, "job t")
        self.assertFalse(popen.called)


class PathSeparator(unittest.TestCase):
    def test_policy_path_round_trips_with_the_windows_separator(self):
        d = test_policy.write(test_policy.MINI.replace('"/a", "/b"', '"C:/a", "D:/b"'))
        with mock.patch.object(os, "pathsep", ";"):
            keys = test_policy.policy.compile_policy(test_policy.policy.load(d / "policy.toml"))
            self.assertEqual(keys["work_default"]["env"]["PATH"], "C:/a;D:/b")
            out = test_policy.policy.import_config({"workspaces": {"mf": "/tmp"}, **keys}, "")
            self.assertEqual(test_policy.policy.compile_policy(tomllib.loads(out)), keys)


class LaunchdOnly(unittest.TestCase):
    def test_restart_runner_refuses_and_touches_nothing(self):
        for argv in (["go", "--target", "abc1234"], ["arm", "--target", "abc1234"], ["disarm"]):
            err = io.StringIO()
            with mock.patch.object(test_restart.rr.sys, "platform", "win32"), \
                    mock.patch.object(test_restart.rr.sys, "argv", ["restart-runner.py", *argv]), \
                    mock.patch.object(test_restart.rr, "go") as go, mock.patch.object(test_restart.rr, "arm") as arm, \
                    mock.patch.object(test_restart.rr, "disarm") as disarm, redirect_stderr(err):
                self.assertEqual(test_restart.rr.main(), 2)
            self.assertIn("macOS only", err.getvalue())
            self.assertFalse(go.called or arm.called or disarm.called)

    def test_restart_runner_dry_run_still_works(self):
        for argv, rc, calls in ((["go", "--target", "abc1234", "--dry-run"], 0, 1),
                                (["go", "--target", "abc1234", "--dry-run", "--then-bootout"], 2, 0)):  # ends in launchctl
            with mock.patch.object(test_restart.rr.sys, "platform", "linux"), redirect_stderr(io.StringIO()), \
                    mock.patch.object(test_restart.rr.sys, "argv", ["restart-runner.py", *argv]), \
                    mock.patch.object(test_restart.rr, "go", return_value=0) as go:
                self.assertEqual(test_restart.rr.main(), rc)
            self.assertEqual(go.call_count, calls)

    def test_fleet_install_refuses(self):
        for cmd in ("install", "uninstall", "status"):
            err = io.StringIO()
            with mock.patch.object(test_fleet.fleet.sys, "platform", "win32"), redirect_stderr(err), \
                    mock.patch.object(test_fleet.fleet.subprocess, "run", side_effect=AssertionError("ran a command")):
                self.assertEqual(test_fleet.fleet.main([cmd]), 2)
            self.assertIn("macOS only", err.getvalue())


if __name__ == "__main__":
    unittest.main()
