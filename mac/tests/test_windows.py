"""What differs on Windows, checked on every OS: text encoding, the PATH separator and the launchd-only tools.

Run: python3 -m unittest discover -s mac/tests -v
"""
import ast
import io
import os
import sys
import tomllib
import unittest
from contextlib import redirect_stderr
from pathlib import Path, PureWindowsPath
from unittest import mock

import test_policy  # first: it puts mac/ on sys.path
import test_fleet
import test_restart

import bridge_turns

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


class PathsInText(unittest.TestCase):
    """The paths found in a task decide which repo a work turn takes."""
    BOTH = (  # text, what macOS and Linux find, what Windows finds
        ("Repo: ~/code/proj, then (~/b).", ["~/code/proj,", "~/b)."], None),
        ("/a/b first\n/c second", ["/a/b", "/c"], None),
        ("`/a/x.py` '/b' \"/c\" [/d] </e> k=/f key:/g", ["/a/x.py", "/b", "/c", "/d]", "/e", "/f", "/g"], None),
        ("a/b ./c ../d x~/e /", [], None),
        ("~/ alone, ~ and ~user/x", ["~/"], None),
        ("see https://example.com/a/b", ["//example.com/a/b"], []),
        ("file:///a/b", ["///a/b"], []),
        ("Repo: C:/code/proj", ["/code/proj"], ["C:/code/proj"]),
        (r"Repo: C:\code\proj\x.py, d:\y", [], [r"C:\code\proj\x.py,", r"d:\y"]),
        (r"`C:\a b` (C:\c) x=C:\d", [], ["C:\\a", r"C:\c)", r"C:\d"]),
        (r"~\code\proj", [], [r"~\code\proj"]),
        (r"C:\a/b/c.py", [], [r"C:\a/b/c.py"]),
        (r"abC:\x C: C:x \\server\share", [], []),
        (r"/\host\share", [r"/\host\share"], []),
        (r"/\?\UNC\host\share", [r"/\?\UNC\host\share"], []),
        (r"/\.\pipe\x", [r"/\.\pipe\x"], []),
        (r"\\host\share", [], []),
        ("//host/share", ["//host/share"], []),
        (r"(\\?\UNC\host\share) \/host/share", [], []),
    )

    def test_posix_matches_are_the_same_as_before_windows_paths_were_added(self):
        for text, posix, _ in self.BOTH:
            self.assertEqual(bridge_turns.POSIX_PATH_RE.findall(text), posix, text)

    def test_windows_matches(self):
        for text, posix, windows in self.BOTH:
            self.assertEqual(bridge_turns.WINDOWS_PATH_RE.findall(text), posix if windows is None else windows, text)

    def test_no_path_from_a_task_reaches_a_server_or_a_device_on_windows(self):
        for raw, want in ((r"C:\code\x", r"C:\code\x"), ("d:/x", "d:/x"), ("/code/x", "C:/code/x"),
                          ("/??/UNC/host/share", "C:/??/UNC/host/share"),  # \??\ without the drive is a device path
                          (r"/\host\share", r"C:/\host\share"), ("//host/share", "C://host/share"),
                          (r"\\host\share", None), (r"\\?\UNC\host\share", None), (r"\\.\pipe\x", None),
                          (r"\??\UNC\host\share", None), (r"\/host/share", None), ("x", None), ("", None)):
            got = bridge_turns.on_a_drive(raw, "C:")
            self.assertEqual(got, want, raw)
            if got:
                self.assertRegex(str(PureWindowsPath(got)), r"^[A-Za-z]:\\")
        self.assertIsNone(bridge_turns.on_a_drive("/x", r"\\srv\share"), "the runner's own folder is on a server")

    def test_place_looks_up_only_drive_paths_on_windows(self):
        seen = []
        text = r"\\h\s /\h\s /\?\UNC\h\s /\.\pipe\x //h/s https://h/s /??/UNC/h/s C:\code\x"

        def look(path):
            seen.append(str(path))
            return True
        with mock.patch.object(bridge_turns, "IS_WINDOWS", True), \
                mock.patch.object(bridge_turns, "PATH_RE", bridge_turns.WINDOWS_PATH_RE), \
                mock.patch.object(bridge_turns.os, "getcwd", return_value="C:\\run"), \
                mock.patch.object(bridge_turns.Path, "exists", look), \
                mock.patch.object(bridge_turns.Path, "is_file", return_value=False), \
                mock.patch.object(bridge_turns, "locate", return_value=None) as locate:
            bridge_turns.place(text, "FB")
        looked = [p.removeprefix("./") for p in seen + [str(c.args[0]) for c in locate.call_args_list]]  # ./C:/x off Windows
        self.assertTrue(looked)
        self.assertEqual([p for p in looked if not p.startswith("C:")], [])

    def test_only_windows_uses_the_windows_pattern(self):
        want = bridge_turns.WINDOWS_PATH_RE if sys.platform == "win32" else bridge_turns.POSIX_PATH_RE
        self.assertIs(bridge_turns.PATH_RE, want)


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
