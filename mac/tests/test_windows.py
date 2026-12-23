"""What differs on Windows, checked on every OS: text encoding, the PATH separator and the launchd-only tools.

Run: python3 -m unittest discover -s mac/tests -v
"""
import ast
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from contextlib import nullcontext, redirect_stderr
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from unittest import mock

import test_policy  # first: it puts mac/ on sys.path
import test_fleet
import test_restart

import bridge_common
import bridge_lanes
import bridge_signed_approval
import bridge_turns
import bridge_windows

ROOT = Path(__file__).resolve().parents[2]
REAL_CWDS = bridge_windows.process_cwds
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

    def test_a_windows_path_with_spaces_goes_as_far_as_it_exists(self):
        """On a real disk, on every system: ~ stands for a temp folder here. Windows also tries the drive letter."""
        with tempfile.TemporaryDirectory() as t:
            home = Path(t).resolve()
            for repo in ("Ann Lee/my app", "Ann", "tools (x86)", "O'Brien x", "plain"):
                (home / repo / ".git").mkdir(parents=True)
            (home / "Ann Lee" / "my app" / "src dir").mkdir()

            def locate(p):
                top = next((q for q in (p, *p.parents) if (q / ".git").exists()), None)
                return top and (str(top), str(top))
            cases = (("Repo: {}Ann Lee/my app", "Ann Lee/my app"), ('open "{}Ann Lee/my app/src dir/new file.py" now', "Ann Lee/my app"),
                     ("fix `{}Ann Lee/my app`, please", "Ann Lee/my app"), ("'{}Ann Lee/my app/x.py' is broken", "Ann Lee/my app"),
                     ("{}Ann Lee/my app/not there yet/x y.py", "Ann Lee/my app"), ("In {}Ann Lee/my app, fix it.", "Ann Lee/my app"),
                     ("{}Ann is a folder too", "Ann"), ("({}tools (x86)/a b)", "tools (x86)"), ('"{}O\'Brien x/f"', "O'Brien x"),
                     ("{}plain and {}Ann Lee/my app", "plain"), ('"{}plain is broken" {}Ann', "plain"), ('"{}Ann Lee/my app is broken"', "Ann Lee/my app"),
                     ('"{}plain new/x.py" {}Ann', "Ann"), ('"{}plain/new file.py"', "plain"), ('"{}Ann Lee/my app new/x"', None),
                     ('"{}plain/ is broken"', "plain"), ("{}plain see src/.. for more", "plain"),
                     ('"{}plain see src/.. for more"', "plain"), ("{}plain see src/... more", "plain"),
                     ("'{}plain is broken", "plain"),
                     ('"{}Ann Leeson/new"', None), ('"{}Ann Lee/none yet/a b" {}plain', "plain"),
                     ("{}plain see src/../../Ann Lee/my app", "plain"), ('"{}plain see/../Ann Lee/my app"', "plain"),
                     ("'{}O'Brien x/f'", "O'Brien x"), ("{}plain\nAnn Lee", "plain"),
                     ("{}nowhere at all, then {}plain", "plain"), ("{}no such/folder", None))
            roots = ["~/", "~\\", f"{home}\\"] if sys.platform == "win32" else ["~/"]
            with mock.patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home)}), \
                    mock.patch.object(bridge_turns, "IS_WINDOWS", True), \
                    mock.patch.object(bridge_turns, "PATH_RE", bridge_turns.WINDOWS_PATH_RE), \
                    mock.patch.object(bridge_turns, "locate", locate):
                for root in roots:
                    for text, repo in cases:
                        found, _, named = bridge_turns.place(text.replace("{}", root), t + "/none")
                        self.assertEqual((found, named), (str(home / repo), True) if repo else (t + "/none", False), (root, text))

    def test_spaces_do_not_open_the_way_to_a_server(self):
        seen = []

        def look(path):
            seen.append(str(path).removeprefix("./"))  # ./C:/x off Windows
            return seen[-1] in ("C:\\", "C:/")
        text = (r'"\\h\my share\x" "//h/my share/x" "/\h\my share" "\\?\UNC\h\my share" `\\.\pipe\a b` file://h/a b'
                '\n' r'"C:\a b\\h\c d" C:\a \\h\my share')
        with mock.patch.object(bridge_turns, "IS_WINDOWS", True), \
                mock.patch.object(bridge_turns, "PATH_RE", bridge_turns.WINDOWS_PATH_RE), \
                mock.patch.object(bridge_turns.os, "getcwd", return_value="C:\\run"), \
                mock.patch.object(bridge_turns.Path, "exists", look), \
                mock.patch.object(bridge_turns, "locate", return_value=None):
            bridge_turns.place(text, "FB")
        self.assertTrue(any(" b" in p for p in seen), seen)
        self.assertEqual([p for p in seen if not p.startswith("C:") and p != "."], [])

    def under(self, windows, home):
        """place's rules for Windows or for macOS and Linux, on every system, with ~ as home."""
        for p in (mock.patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home)}),
                  mock.patch.object(bridge_turns, "IS_WINDOWS", windows),
                  mock.patch.object(bridge_turns, "PATH_RE",
                                    bridge_turns.WINDOWS_PATH_RE if windows else bridge_turns.POSIX_PATH_RE),
                  mock.patch.object(bridge_turns, "locate", lambda p: (str(p),) * 2 if os.path.exists(p / ".git") else None)):
            p.start()
            self.addCleanup(p.stop)

    def test_a_folder_that_may_not_be_looked_into_counts_as_not_found(self):
        real, denied = Path.exists, []

        def exists(path):  # as Python 3.11 to 3.13 do; later ones answer False themselves
            if "locked" in path.parts[:-1]:
                denied.append(path)
                raise PermissionError(13, "denied", str(path))
            return real(path)
        for windows in (True, False):
            with self.subTest(windows=windows), tempfile.TemporaryDirectory() as t:
                home = Path(t).resolve()
                (home / "app" / ".git").mkdir(parents=True)
                (home / "locked").mkdir()
                self.under(windows, home)
                for text in ("~/locked/Bob Smith/x then ~/app", '"~/locked/Bob Smith/x" ~/app', "~/" + "n" * 300 + " ~/app"):
                    with mock.patch.object(bridge_turns.Path, "exists", exists):
                        self.assertEqual(bridge_turns.place(text, "FB"), (str(home / "app"),) * 2 + (True,), text[:40])
                (home / "locked").chmod(0)  # the real thing; Windows only makes it read-only
                try:
                    self.assertEqual(bridge_turns.place("~/locked/x ~/app", "FB")[0], str(home / "app"))
                    self.assertEqual(bridge_turns.place("~/locked/x", str(home / "locked" / "ws"))[2], False)
                finally:
                    (home / "locked").chmod(0o700)
        self.assertTrue(denied)

    def test_a_workspace_that_may_not_be_looked_at_counts_as_missing(self):
        with tempfile.TemporaryDirectory() as t:
            (Path(t) / "ws").mkdir()
            with mock.patch.dict(bridge_common.CFG, {"workspaces": {"a": f"{t}/ws", "b": f"{t}/none"}}):
                self.assertEqual((bridge_common.workspace_dir("a"), bridge_common.workspace_dir("b")), (Path(t) / "ws", None))
                with mock.patch.object(bridge_common.Path, "is_dir", side_effect=PermissionError(13, "denied")):
                    self.assertIsNone(bridge_common.workspace_dir("a"))
                if sys.platform != "win32":  # chmod only makes a folder read-only there
                    Path(t).chmod(0)
                    try:
                        self.assertIsNone(bridge_common.workspace_dir("a"))
                    finally:
                        Path(t).chmod(0o700)

    def test_a_worktree_that_may_not_be_looked_at_counts_as_missing(self):
        with tempfile.TemporaryDirectory() as t:
            lanes = Path(t)
            (lanes / "app" / "s1").mkdir(parents=True)
            with mock.patch.object(bridge_lanes, "LANES", lanes), \
                    mock.patch.object(bridge_lanes, "git_root", return_value="/code/app") as root:
                self.assertEqual(bridge_lanes.existing("/code/app", "s1", self.fail), str(lanes / "app" / "s1"))
                root.reset_mock()
                with mock.patch.object(bridge_lanes.Path, "is_dir", side_effect=PermissionError(13, "denied")), \
                        mock.patch.object(bridge_lanes.Path, "glob", return_value=[lanes / "app" / "s1"]):
                    self.assertIsNone(bridge_lanes.existing("/code/app", "s1", self.fail))
                    bridge_lanes.sweep({"s1"}, set(), self.fail)
                root.assert_not_called()
            self.assertTrue((lanes / "app" / "s1").is_dir())

    def test_looks_at_the_disk_for_spaces_are_limited(self):
        with tempfile.TemporaryDirectory() as t:
            home, looks = Path(t).resolve(), []
            (home / "app" / ".git").mkdir(parents=True)
            self.under(True, home)
            real = bridge_turns.on_disk

            def on_disk(path, check="exists"):
                looks.append(str(path))
                return real(path, check)
            with mock.patch.object(bridge_turns, "on_disk", on_disk), mock.patch.object(bridge_turns, "MAX_LOOKS", 100):
                line = "~/none a b c d e f g h i j k l m n o p q r s t u v w x y z\n"
                self.assertEqual(bridge_turns.place(line * 20 + "~/app", "FB")[0], str(home / "app"), "still found")
                extended = [p for p in looks if "none a" in p]
                self.assertLessEqual(len(extended), 101)
                self.assertGreater(len(extended), 90)
                looks.clear()
                bridge_turns.place("~/none a", "FB")
                self.assertEqual(len([p for p in looks if p.endswith("none a")]), 1, "one spelling, one look")

    def test_never_looks_past_dots(self):
        """Windows drops the folder before a "..", so C:\\app see src\\.. would exist."""
        for after in (" for more", "' for more", "` for more"):
            text, looks = "C:\\app see src\\.." + after, []
            with self.subTest(after), mock.patch.object(bridge_turns, "on_disk", lambda p: looks.append(p) or p == "C:\\"):
                path = bridge_turns.windows_path(text, bridge_turns.WINDOWS_PATH_RE.search(text), [99])
            self.assertEqual(path, "C:\\app")
            self.assertIn("C:\\app see src", looks)
            self.assertEqual([p for p in looks if ".." in p], [])

    def test_a_missing_drive_is_looked_at_once(self):
        text = "Q:\\a b c d e"
        with mock.patch.object(bridge_turns.Path, "exists", return_value=False) as exists:
            m = bridge_turns.WINDOWS_PATH_RE.search(text)
            self.assertEqual(bridge_turns.windows_path(text, m, [9]), "Q:\\a")
        self.assertEqual(exists.call_count, 1)

    def test_only_windows_uses_the_windows_pattern(self):
        want = bridge_turns.WINDOWS_PATH_RE if sys.platform == "win32" else bridge_turns.POSIX_PATH_RE
        self.assertIs(bridge_turns.PATH_RE, want)


def Utf16(n: int):
    """ctypes.create_unicode_buffer as it is on Windows."""
    class Buffer(bridge_windows.ctypes.c_uint16 * n):
        def __getitem__(self, i):
            return "".join(map(chr, super().__getitem__(i)))
    return Buffer()


class InUse(unittest.TestCase):
    """bridge_windows.in_use with stand-ins for the system calls. test_parallel_repo.Sweep uses the real ones on Windows."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="duet-in-use-")).resolve()
        self.addCleanup(shutil.rmtree, self.dir)
        self.lane = self.dir / "lane"
        (self.lane / "sub").mkdir(parents=True)
        (self.lane / "sub" / "f").write_text("x", encoding="utf-8")
        self.cwds, self.unsure, self.errors, self.asked = {os.getpid(): os.getcwd()}, [], {}, []
        for p in (mock.patch.object(bridge_windows, "process_cwds", lambda: (self.cwds, self.unsure)),
                  mock.patch.object(bridge_windows, "_open_error", self.open_error)):
            p.start()
            self.addCleanup(p.stop)

    def open_error(self, path):
        self.asked.append(path.removeprefix("\\\\?\\"))
        return self.errors.get(self.asked[-1], 0)

    def test_nobody_there(self):
        self.cwds[42] = str(self.dir / "lane-2")
        self.assertEqual(bridge_windows.in_use(self.lane), "")
        self.assertEqual(sorted(self.asked), sorted(str(p) for p in (self.lane, self.lane / "sub", self.lane / "sub" / "f")))

    def test_a_working_folder_inside(self):
        self.cwds.update({42: str(self.lane), 43: str(self.lane / "sub") + os.sep, 44: str(self.dir)})
        self.assertEqual(bridge_windows.in_use(self.lane), "42, 43")

    def test_something_held_open(self):
        self.errors[str(self.lane / "sub" / "f")] = bridge_windows.SHARING_VIOLATION
        self.assertIn(str(self.lane / "sub" / "f"), bridge_windows.in_use(self.lane))

    def test_what_cannot_be_told_keeps_it(self):
        self.errors[str(self.lane / "sub")] = 5  # access denied
        self.assertRegex(bridge_windows.in_use(self.lane), "^unknown: ")
        self.errors.clear()
        for cwds in ({}, {42: "x"}, {os.getpid(): str(self.dir)}, {os.getpid(): ""}):  # this process missing or misread
            with mock.patch.object(bridge_windows, "process_cwds", return_value=(cwds, [])):
                self.assertRegex(bridge_windows.in_use(self.lane), "^unknown: ", cwds)
        self.cwds[42] = "\\\\?\\PIPE\\"
        self.assertRegex(bridge_windows.in_use(self.lane), "^unknown: 42")
        with mock.patch.object(bridge_windows, "process_cwds", side_effect=OSError("no")):
            self.assertEqual(bridge_windows.in_use(self.lane), "unknown: no")

    def test_a_process_that_may_hide_keeps_it_and_is_named(self):
        self.unsure += [f"process {n} may work anywhere" for n in range(5)]
        self.assertEqual(bridge_windows.in_use(self.lane), "unknown: process 0 may work anywhere; process 1 may work "
                                                           "anywhere; process 2 may work anywhere and 2 more")
        self.cwds[42] = str(self.lane)  # a sure answer comes first
        self.assertEqual(bridge_windows.in_use(self.lane), "42")

    def test_reads_the_working_folder_from_a_process(self):
        text = "C:\\code\\é\\".encode("utf-16-le")
        memory = {(0x7000 + 0x20, 8): (0x9000).to_bytes(8, "little"), (0xA000, len(text)): text,
                  (0x9000 + 0x38, 16): len(text).to_bytes(2, "little") + bytes(6) + (0xA000).to_bytes(8, "little")}

        def query(process, kind, basic, size, _):
            basic[1] = peb
            return 0
        with mock.patch.object(bridge_windows, "_dlls", return_value=(None, SimpleNamespace(NtQueryInformationProcess=query))), \
                mock.patch.object(bridge_windows, "_read", lambda process, address, size: memory[address, size]):
            peb = 0x7000
            self.assertEqual(bridge_windows._cwd(5), "C:\\code\\é\\")
            memory[0x9000 + 0x38, 16], memory[0, 0] = bytes(16), b""  # an empty folder is no answer
            self.assertRaises(OSError, bridge_windows._cwd, 5)
            peb = None  # nor is a process without parameters
            self.assertRaises(OSError, bridge_windows._cwd, 5)

    def test_a_process_that_cannot_be_read_is_judged_alone(self):
        """One such process (Windows has some of its own) does not hide the others; it counts only while it runs."""
        k = mock.Mock()
        k.OpenProcess.side_effect = lambda access, inherit, pid: pid
        for code, why, unsure in ((0, "bash", []), (bridge_windows.STILL_ACTIVE, "", []),
                                  (bridge_windows.STILL_ACTIVE, "bash", ["bash"])):
            def exit_code(process, out, code=code):
                out._obj.value = code
                return 1
            k.GetExitCodeProcess.side_effect = exit_code
            with mock.patch.object(bridge_windows, "_dlls", return_value=(k, None)), \
                    mock.patch.object(bridge_windows, "_pids", return_value=[2, 3, 4]), \
                    mock.patch.object(bridge_windows, "_may_hide", return_value=why), \
                    mock.patch.object(bridge_windows, "_cwd", side_effect=["C:\\x", OSError(998, "no access"), "C:\\y"]):
                self.assertEqual(REAL_CWDS(), ({2: "C:\\x", 4: "C:\\y"}, unsure))

    def test_a_process_that_cannot_be_opened(self):
        """Left out only when held_open is sure to see its working folder."""
        k = mock.Mock()
        k.OpenProcess.return_value = None
        device = "\\Device\\HarddiskVolume3\\"
        files = {"svc.exe": b"MZ..KERNEL32.dll..", "bash.exe": b"MZ..msys-2.0.dll..", "ls.exe": b"MZ..CYGWIN1.DLL..",
                 "linux": b"\x7fELF.."}
        for name, data in files.items():
            (self.dir / name).write_bytes(data)
        real_open = open

        def fake_open(path, mode):
            self.assertTrue(path.startswith(("\\\\?\\GLOBALROOT" + device, "\\\\?\\GLOBALROOT\\SystemRoot\\")), path)
            return real_open(self.dir / path.rsplit("\\", 1)[1], mode)
        for program, sure in ((device + "svc.exe", True), ("\\SystemRoot\\svc.exe", True), ("", True), (None, True), (device + "bash.exe", False),
                              (device + "ls.exe", False), (device + "linux", False), (device + "missing.exe", False),
                              ("\\Device\\Mup\\host\\share\\svc.exe", False), (OSError("hidden"), False)):
            bridge_windows._like_git_bash.cache_clear()
            with mock.patch.object(bridge_windows, "_dlls", return_value=(k, None)), \
                    mock.patch.object(bridge_windows, "_pids", return_value=[7]), \
                    mock.patch.object(bridge_windows, "_program", side_effect=[program]), \
                    mock.patch.object(bridge_windows, "open", fake_open, create=True):
                found, unsure = REAL_CWDS()
            self.assertEqual((found, len(unsure)), ({}, 0 if sure else 1), program)
            self.assertTrue(sure or unsure[0].startswith("process 7 may work anywhere ("), unsure)
        bridge_windows._like_git_bash.cache_clear()

    def test_reads_the_program_of_any_process(self):
        answer, status = "\\Device\\HarddiskVolume3\\é\\x.exe", 0

        def query(kind, ask, size, _):
            self.assertEqual((kind, ask[0], ask[1] >> 16 & 0xFFFF), (88, 7, 2 * 32766 - 2))
            raw = answer.encode("utf-16-le")
            bridge_windows.ctypes.memmove(ask[2], raw, len(raw))
            ask[1] = ask[1] & ~0xFFFF | len(raw)
            return status
        n = SimpleNamespace(NtQuerySystemInformation=query)
        # A wchar_t has two bytes on Windows and four here.
        wide = mock.patch.object(bridge_windows.ctypes, "create_unicode_buffer", lambda n: Utf16(n))
        with mock.patch.object(bridge_windows, "_dlls", return_value=(None, n)), wide:
            self.assertEqual(bridge_windows._program(7), answer)
            answer = "Registry"
            self.assertEqual(bridge_windows._program(7), "")
            status = bridge_windows.NO_SUCH_PROCESS
            self.assertIsNone(bridge_windows._program(7))
            status = 0xC0000022
            self.assertRaises(OSError, bridge_windows._program, 7)

    def test_the_sweep_asks_it_on_windows(self):
        with mock.patch.object(bridge_lanes, "sys", SimpleNamespace(platform="win32")), \
                mock.patch.object(bridge_windows, "in_use", return_value="7") as in_use:
            self.assertEqual(bridge_lanes._in_use(self.lane), "7")
        in_use.assert_called_once_with(self.lane)


class StopsAndLocks(unittest.TestCase):
    def test_a_timed_out_run_is_stopped_with_its_job(self):
        db = test_policy.db
        proc = mock.Mock(pid=42)
        proc.communicate.side_effect = [db.subprocess.TimeoutExpired("claude", 1), ("", "")]
        with mock.patch.object(db, "IS_WINDOWS", True), mock.patch.object(db.subprocess, "Popen", return_value=proc) as popen, \
                mock.patch.object(bridge_windows, "start_in_job", return_value=9) as start, \
                mock.patch.object(bridge_windows, "kill_tree") as kill, mock.patch.object(bridge_windows, "close") as close:
            self.assertEqual(db.run_claude([], "p", ROOT, 1, "job t")[0], -1)
        self.assertEqual(popen.call_args.kwargs["creationflags"], bridge_windows.CREATE_SUSPENDED)
        start.assert_called_once_with(proc)
        kill.assert_called_once_with(proc, 9)
        close.assert_called_once_with(9)

    def test_a_run_starts_only_once_it_is_in_its_job(self):
        for resumed in (0, -1):
            k, n, proc, order = mock.Mock(), mock.Mock(), mock.Mock(pid=42), mock.Mock()
            order.attach_mock(k.AssignProcessToJobObject, "assign")
            order.attach_mock(n.NtResumeProcess, "resume")
            n.NtResumeProcess.return_value = resumed
            with mock.patch.object(bridge_windows, "_dlls", return_value=(k, n)):
                if resumed == 0:
                    self.assertIs(bridge_windows.start_in_job(proc), k.CreateJobObjectW.return_value)
                else:  # it would hang there for ever
                    self.assertRaises(OSError, bridge_windows.start_in_job, proc)
            self.assertEqual([c[0] for c in order.mock_calls], ["assign", "resume"])
            self.assertEqual(proc.kill.called, resumed < 0)

    def test_without_a_job_the_tree_is_stopped_by_taskkill(self):
        for job, ended, taskkill in ((9, 1, False), (9, 0, True), (None, 1, True)):
            k, proc = mock.Mock(), mock.Mock(pid=42)
            k.TerminateJobObject.return_value = ended
            with mock.patch.object(bridge_windows, "_dlls", return_value=(k, None)), \
                    mock.patch.object(bridge_windows.subprocess, "run") as run:
                bridge_windows.kill_tree(proc, job)
            self.assertEqual(run.called, taskkill, (job, ended))
            if taskkill:
                self.assertEqual(run.call_args.args[0][1:], ["/PID", "42", "/T", "/F"])
            proc.kill.assert_called_once_with()

    def test_runner_lock_without_fcntl(self):
        with tempfile.TemporaryDirectory() as t, mock.patch.object(bridge_common, "LOCK_DIR", Path(t)), \
                mock.patch.object(bridge_common, "fcntl", None), mock.patch.object(bridge_common, "_lock_fd", []) as held, \
                mock.patch.object(bridge_common, "msvcrt", create=True) as msvcrt:
            self.assertTrue(bridge_common.hold_runner_lock())
            self.assertEqual(msvcrt.locking.call_args.args[1:], (msvcrt.LK_NBLCK, 1))
            self.assertFalse(held[0].closed, "the lock lasts as long as the file is open")
            msvcrt.locking.side_effect = PermissionError
            self.assertFalse(bridge_common.hold_runner_lock())
            held[0].close()

    def private(self, ours, right=(), opened=(55,), take=None, take_over=True, fd=(3,)):
        """open_private with stand-ins: what _is_ours and _has_access answer in turn, what _open and _take raise."""
        want = "O:S-1-5-21-7D:P(A;;FA;;;S-1-5-21-7)"
        with mock.patch.object(bridge_windows, "_my_sid", return_value="S-1-5-21-7"), \
                mock.patch.object(bridge_windows, "_open", side_effect=opened) as open_, \
                mock.patch.object(bridge_windows, "_is_ours", side_effect=ours), \
                mock.patch.object(bridge_windows, "_take", side_effect=take) as taken, \
                mock.patch.object(bridge_windows, "_has_access", side_effect=right), \
                mock.patch.object(bridge_windows, "_replace_access") as replace, \
                mock.patch.object(bridge_windows, "_to_fd", side_effect=fd) as to_fd, \
                mock.patch.object(bridge_windows, "close") as close:
            fd, notes = bridge_windows.open_private(Path("f"), 9, take_over)
        open_.assert_called_once_with("f", want, take_over)
        for call in (taken, replace):  # on the open file, not on its path
            self.assertIn(call.call_args_list, ([], [mock.call(55, want)]))
        self.assertIn(to_fd.call_args_list, ([], [mock.call(55, 9)]) if fd is None else ([mock.call(55, 9)],))
        self.assertEqual(close.call_args_list, [mock.call(55)] if fd is None and opened == (55,) else [])
        return notes, fd, taken.called, replace.called

    def test_open_private_checks_the_access_list_every_time(self):
        self.assertEqual(self.private([True], [True]), ([], 3, False, False))
        notes, *rest = self.private([True], [False, True])
        self.assertEqual((notes, rest), (["its access list was not this user alone; now it is"], [3, False, True]))
        notes, *rest = self.private([True], [False, False])
        self.assertRegex(notes[0], "^could not be limited to this user.*tries again: ")
        self.assertEqual(rest, [3, False, True])
        notes, *rest = self.private([True], [False, False], take_over=False)  # the store of used approvals
        self.assertRegex(notes[0], "^WARNING: not used, .*its access list did not change")
        self.assertEqual((len(notes), rest), (1, [None, False, True]))

    def test_open_private_takes_over_or_refuses_another_accounts_file(self):
        notes, *rest = self.private([False, True], [True])
        self.assertRegex(notes[0], "^WARNING: another account owned it")
        self.assertEqual((len(notes), rest), (1, [3, True, False]))
        for how in ({"ours": [False, False]}, {"ours": [False], "take": OSError("denied")}, {"ours": OSError("denied")},
                    {"ours": [], "opened": OSError("denied")}, {"ours": [False], "take_over": False}):
            notes, fd, taken, replaced = self.private(**how)
            self.assertRegex(notes[0], "^WARNING: not used, .*(denied|did not change|does not own it).*remove it$", how)
            self.assertEqual((len(notes), fd, replaced), (1, None, False), how)
            self.assertFalse(taken and how.get("take_over") is False)
        notes, fd, *_ = self.private([False, True], [True], fd=OSError("no descriptor"))  # refused after the take-over
        self.assertIsNone(fd)
        self.assertRegex(notes[0], "^WARNING: another account owned it")
        self.assertRegex(notes[1], "^WARNING: not used, .*no descriptor")

    def test_opens_with_fewer_rights_when_it_may_not_correct_the_file(self):
        for take_over, denied, tried in ((True, 0, 1), (True, 2, 3), (False, 1, 2), (True, 9, 3)):
            k = mock.Mock()
            k.CreateFileW.side_effect = [bridge_windows.INVALID_HANDLE] * min(denied, 3) + [55]
            with mock.patch.object(bridge_windows, "_dlls", return_value=(k, None)), \
                    mock.patch.object(bridge_windows, "_descriptor", lambda _: nullcontext(bridge_windows.c_void_p(1))), \
                    mock.patch.object(bridge_windows.ctypes, "get_last_error", return_value=5, create=True), \
                    mock.patch.object(bridge_windows.ctypes, "WinError", OSError, create=True):
                if denied == 9:
                    self.assertRaises(OSError, bridge_windows._open, "f", "sddl", take_over)
                else:
                    self.assertEqual(bridge_windows._open("f", "sddl", take_over), 55)
            self.assertEqual(k.CreateFileW.call_count, tried)
            self.assertEqual(bool(k.CreateFileW.call_args_list[0].args[1] & 0x80000), take_over, "WRITE_OWNER")

    def test_who_counts_as_the_owner(self):
        for owner, admin, ours in (("O:X", False, True), ("O:Y", True, False), ("O:BA", True, True), ("O:BA", False, False),
                                   ("", True, False)):
            shell = SimpleNamespace(IsUserAnAdmin=lambda: admin)
            with mock.patch.object(bridge_windows, "_now_and_wanted", return_value=(owner, "O:X")), \
                    mock.patch.object(bridge_windows.ctypes, "WinDLL", return_value=shell, create=True):
                self.assertEqual(bridge_windows._is_ours(55, "sddl"), ours, (owner, admin))

    def test_an_approval_does_not_count_when_its_file_may_be_another_accounts(self):
        import bridge_approval
        from test_work_guards import BLOCK
        with mock.patch.object(bridge_common, "IS_WINDOWS", True), mock.patch.object(bridge_common, "log") as log, \
                mock.patch.object(bridge_windows, "open_private", return_value=(None, ["WARNING: x"])) as opened, \
                tempfile.TemporaryDirectory() as t, \
                mock.patch.object(bridge_approval, "APPROVALS_LOG", Path(t) / "log"), \
                mock.patch.object(bridge_signed_approval, "NONCE_STORE", Path(t) / "nonces"):
            ok, bad = bridge_approval.collect({"id": "b1"}, [{"id": "m", "body": BLOCK}], {"relayed_approval": True})
            self.assertEqual((ok, [b["reason"] for b in bad]), ([], [bridge_approval.NOT_LOGGED]))
            with self.assertRaisesRegex(bridge_signed_approval.Reject, "another account"):
                bridge_signed_approval.use_nonce("n", 2, 1)
            self.assertEqual(list(Path(t).iterdir()), [], "nothing written")
        self.assertEqual(log.call_count, 2)
        self.assertEqual([c.args[2] for c in opened.call_args_list], [True, False], "only the log may be taken over")

    def test_the_lock_waits_without_fcntl(self):
        busy = PermissionError(bridge_common.errno.EACCES, "busy")
        with mock.patch.object(bridge_common, "fcntl", None), mock.patch.object(bridge_common.time, "sleep") as sleep, \
                mock.patch.object(bridge_common, "log") as log, \
                mock.patch.object(bridge_common, "msvcrt", create=True) as msvcrt:
            msvcrt.locking.side_effect = [busy] * 40 + [None, None]
            with bridge_common.file_lock(mock.Mock()):
                pauses = [c.args[0] for c in sleep.call_args_list]
            self.assertEqual((len(pauses), pauses[0], max(pauses)), (40, 0.01, 0.5))
            log.assert_called_once()  # after about ten of its seventeen seconds
            self.assertEqual(msvcrt.locking.call_args.args[1:], (msvcrt.LK_UNLCK, 1))
            msvcrt.locking.side_effect = OSError(bridge_common.errno.EBADF, "bad file")  # no lock will ever come
            with self.assertRaises(OSError), bridge_common.file_lock(mock.Mock()):
                self.fail("not locked")

    def test_the_whole_access_list_must_match(self):
        a = mock.Mock()
        a.GetSecurityInfo.return_value = 0
        want = "D:P(A;;FA;;;LA)"  # Windows' short name for the built-in administrator
        for has, right in ((want, True), ("D:PAI(A;;FA;;;LA)", True), ("D:AI(A;;FA;;;LA)", False), ("D:P", False),
                           ("D:P(A;;FA;;;LA)(A;;FA;;;SY)", False), ("D:P(A;;FR;;;LA)", False), ("D:NO_ACCESS_CONTROL", False)):
            with mock.patch.object(bridge_windows, "_security", return_value=(a, mock.Mock())), \
                    mock.patch.object(bridge_windows, "_text", side_effect=[want, has]):
                self.assertEqual(bridge_windows._has_access(55, "D:P(A;;FA;;;S-1-5-21-7-500)"), right, has)

    def test_every_open_of_a_private_file_checks_it_on_windows(self):
        for windows, calls in ((True, 2), (False, 0)):
            with tempfile.TemporaryDirectory() as t, mock.patch.object(bridge_common, "IS_WINDOWS", windows), \
                    mock.patch.object(bridge_common, "log") as log, \
                    mock.patch.object(bridge_windows, "open_private", side_effect=lambda p, flags, take_over: (
                        os.open(p, flags), ["note"])) as private:
                for _ in range(2):
                    os.close(bridge_common.open_private(Path(t) / "a" / "f", os.O_WRONLY | os.O_CREAT))
                self.assertEqual((private.call_count, log.call_count), (calls, calls))


@unittest.skipUnless(sys.platform == "win32", "the real Windows calls")
class RealWindows(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="duet-real-")).resolve()
        self.addCleanup(shutil.rmtree, self.dir)

    def test_an_ordinary_program_blocks_the_deletion_of_its_working_folder(self):
        """What bridge_windows leaves to held_open: a process it cannot look into."""
        sub = self.dir / "a" / "sub"
        sub.mkdir(parents=True)
        self.assertEqual(bridge_windows.held_open(str(self.dir)), "")
        job = subprocess.Popen([sys.executable, "-c", "import time; print('up', flush=True); time.sleep(60)"], cwd=sub,
                               stdout=subprocess.PIPE)
        try:
            job.stdout.readline()  # it opens its working folder while it starts
            self.assertEqual(bridge_windows.held_open(str(self.dir)), str(sub))
            self.assertRaises(PermissionError, sub.rmdir)
        finally:
            job.kill()
            job.communicate()
        self.assertEqual(bridge_windows.held_open(str(self.dir)), "")
        sub.rmdir()

    def entries(self, path):
        acl = subprocess.run(["icacls", str(path)], capture_output=True, text=True, check=True).stdout
        return [line for line in acl.splitlines() if ":(" in line]

    def write(self, path, text, take_over=False):
        """open_private's notes, after text went into the file; None when the file was refused."""
        fd, notes = bridge_windows.open_private(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, take_over)
        if fd is None:
            return None
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(text)
        return notes

    def test_knows_its_own_account(self):
        whoami = Path(os.environ["SystemRoot"]) / "System32" / "whoami.exe"  # Git has another one
        out = subprocess.run([whoami, "/user", "/fo", "csv", "/nh"], capture_output=True, text=True, check=True).stdout
        self.assertIn(f'"{bridge_windows._my_sid()}"', out)

    def test_private_from_the_start_and_corrected_later(self):
        new, old = self.dir / "new", self.dir / "old"
        me = bridge_windows._my_sid()
        sddl = f"O:{me}D:P(A;;FA;;;{me})"
        file = bridge_windows._open(str(new), sddl, False)
        try:
            self.assertEqual(len(self.entries(new)), 1, self.entries(new))
            owner, want = bridge_windows._now_and_wanted(file, sddl, bridge_windows.OWNER)
            self.assertEqual(owner, want)
            self.assertFalse(bridge_windows._is_ours(file, "O:SY"))
        finally:
            bridge_windows.close(file)
        self.assertEqual((self.write(new, "a\n"), self.write(new, "b\n")), ([], []))
        self.assertEqual(new.read_text(encoding="utf-8"), "a\nb\n")
        old.write_text("kept ", encoding="utf-8")
        subprocess.run(["icacls", str(old), "/grant", "*S-1-5-32-545:R"], capture_output=True, check=True)  # Users
        self.assertGreater(len(self.entries(old)), 1)
        self.assertEqual(self.write(old, "x"), ["its access list was not this user alone; now it is"])
        self.assertEqual(len(self.entries(old)), 1, self.entries(old))
        self.assertEqual(self.write(old, "y"), [])
        self.assertEqual(old.read_text(encoding="utf-8"), "kept xy")

    def test_the_store_of_used_approvals(self):
        store = self.dir / "nonces.jsonl"
        with mock.patch.object(bridge_signed_approval, "NONCE_STORE", store), mock.patch.object(bridge_common, "log") as log:
            bridge_signed_approval.use_nonce("first", 5, 1)
            bridge_signed_approval.use_nonce("second", 9, 1)
            with self.assertRaisesRegex(bridge_signed_approval.Reject, "nonce reused"):
                bridge_signed_approval.use_nonce("first", 5, 1)
            bridge_signed_approval.use_nonce("third", 9, 6)  # read, cut short and written again: the first has expired
        self.assertEqual([json.loads(x)["nonce"] for x in store.read_text(encoding="utf-8").splitlines()], ["second", "third"])
        self.assertEqual((len(self.entries(store)), log.called), (1, False))
        fd, notes = bridge_windows.open_private(store, os.O_RDWR | os.O_CREAT, False)
        self.addCleanup(os.close, fd)
        self.assertEqual((notes, os.get_inheritable(fd)), ([], False))

    def test_a_file_of_another_account(self):
        path = self.dir / "theirs"
        path.write_text("theirs ", encoding="utf-8")
        given = subprocess.run(["icacls", str(path), "/setowner", "*S-1-5-18"], capture_output=True).returncode == 0  # SYSTEM
        self.assertEqual(given, bool(bridge_windows.ctypes.WinDLL("shell32").IsUserAnAdmin()))
        if not given:
            self.skipTest("needs an administrator")  # only one can give a file away; the CI machine's user is
        before = self.entries(path)
        self.assertIsNone(self.write(path, "x"))
        with mock.patch.object(bridge_signed_approval, "NONCE_STORE", path), mock.patch.object(bridge_common, "log"), \
                self.assertRaisesRegex(bridge_signed_approval.Reject, "another account"):
            bridge_signed_approval.use_nonce("n", 2, 1)
        self.assertEqual((path.read_text(encoding="utf-8"), self.entries(path)), ("theirs ", before), "left as it is")
        notes = self.write(path, "x", take_over=True)
        self.assertRegex(notes[0], "^WARNING: another account owned it")
        self.assertEqual((path.read_text(encoding="utf-8"), len(self.entries(path))), ("theirs x", 1))
        self.assertEqual(self.write(path, ""), [])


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
