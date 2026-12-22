"""Tests for restart-runner.py: the idle check (a finished, undelivered turn counts as idle; a running one blocks),
--restore-file, the after-restart session check at the Worker's 50-session page, and the generic paths and names.
No launchd, no network, no git: everything outside the module is a stand-in.

Run: python3 -m unittest discover -s mac/tests -v
"""
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "restart-runner.py"
TMP = Path(tempfile.mkdtemp(prefix="restart-runner-test-"))


def load(env: dict | None = None):
    """A fresh copy of the module, loaded with the given environment (temp paths by default)."""
    env = {"DUET_BRIDGE_CONFIG": str(TMP / "none" / "config.toml"), **(env or {})}
    with mock.patch.dict(os.environ, env):
        for k in ("DUET_BRIDGE_LIVE_DIR", "DUET_BRIDGE_LABEL", "DUET_BRIDGE_TZ"):
            if k not in env:
                os.environ.pop(k, None)
        spec = importlib.util.spec_from_file_location("restart_runner", SCRIPT)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
    m.LOG = TMP / "restart.log"  # never the real log folder
    return m


rr = load()


def runner(agents: dict, answers: dict):
    """A stand-in for the live runner module: agent rows and transcript answers by session id."""
    return SimpleNamespace(find_agent=lambda sid: agents.get(sid),
                           transcript=lambda sid: TMP / f"{sid}.jsonl" if sid in answers else None,
                           final_text=lambda path, offset: answers[path.stem])


class Idle(unittest.TestCase):
    def setUp(self):
        self.inflight = TMP / "inflight.json"
        p = mock.patch.object(rr, "INFLIGHT", self.inflight)
        p.start()
        self.addCleanup(p.stop)

    def check(self, ledger: dict, rt, busy_sessions=(), slots_busy=0):
        self.inflight.write_text(json.dumps(ledger))
        sessions = [{"id": i, "status": "busy", "waiting_for_code": 0} for i in busy_sessions]

        def call(method, path):
            if path == "status":
                return {"last_mac_checkin": {"slots": {"busy": slots_busy, "sessions": []}}, "jobs": {}}
            return {"sessions": sessions}
        with mock.patch.object(rr, "RUNNER", [rt]):
            return rr.idle(call)

    def test_finished_undelivered_turn_is_idle(self):
        # The background session idles with its pid alive, the answer is written, the finish POST failed while the
        # Worker was down; the Worker still lists the session busy.
        rt = runner({"bg-1": {"status": "idle", "state": "working", "pid": 4242}}, {"bg-1": "the answer"})
        ok, why = self.check({"ses-a": {"sid": "bg-1", "offset": 0}}, rt, busy_sessions=["ses-a"])
        self.assertTrue(ok, why)
        self.assertIn("finished_undelivered=['ses-a']", why)

    def test_exited_process_with_answer_is_idle(self):
        rt = runner({}, {"bg-1": "the answer"})  # no agent row at all: the process is gone
        self.assertTrue(self.check({"ses-a": {"sid": "bg-1", "offset": 0}}, rt)[0])

    def test_busy_session_blocks_even_with_text(self):
        rt = runner({"bg-1": {"status": "busy", "state": "working", "pid": 1}}, {"bg-1": "partial text"})
        ok, why = self.check({"ses-a": {"sid": "bg-1", "offset": 0}}, rt)
        self.assertFalse(ok)
        self.assertIn("inflight=['ses-a']", why)

    def test_no_answer_blocks(self):
        rt = runner({"bg-1": {"status": "idle", "pid": 1}}, {"bg-1": ""})
        self.assertFalse(self.check({"ses-a": {"sid": "bg-1", "offset": 0}}, rt)[0])
        self.assertFalse(self.check({"ses-a": {"sid": "bg-2", "offset": 0}}, rt)[0])  # no transcript

    def test_queued_entry_blocks(self):
        rt = runner({}, {})
        self.assertFalse(self.check({"ses-a": {"queued": True, "turn": {}}}, rt)[0])

    def test_one_running_among_finished_blocks(self):
        rt = runner({"bg-1": {"status": "idle", "pid": 1}, "bg-2": {"status": "busy", "pid": 2}},
                    {"bg-1": "done", "bg-2": ""})
        ok, why = self.check({"ses-a": {"sid": "bg-1"}, "ses-b": {"sid": "bg-2"}}, rt, busy_sessions=["ses-a", "ses-b"])
        self.assertFalse(ok)
        self.assertIn("busy_sessions=['ses-b']", why)

    def test_other_guards_unchanged(self):
        rt = runner({"bg-1": {"status": "idle", "pid": 1}}, {"bg-1": "done"})
        self.assertFalse(self.check({"ses-a": {"sid": "bg-1"}}, rt, slots_busy=1)[0])  # a slot still busy
        self.assertFalse(self.check({}, rt, busy_sessions=["ses-z"])[0])  # a Worker-busy session with no entry
        self.assertTrue(self.check({}, rt)[0])

    def test_error_counts_as_running(self):
        def boom(sid):
            raise FileNotFoundError(2, "No such file or directory: 'claude'")  # launchd's bare PATH
        rt = SimpleNamespace(find_agent=boom, transcript=None, final_text=None)
        with mock.patch.object(rr, "log"):
            ok, why = self.check({"ses-a": {"sid": "bg-1"}}, rt)
        self.assertFalse(ok)
        self.assertIn("inflight=['ses-a']", why)

    def test_claude_path_given_to_the_runner_module(self):
        with mock.patch.dict(rr.os.environ, {}, clear=False), \
             mock.patch.object(rr.importlib.util, "spec_from_file_location", side_effect=RuntimeError("stop")):
            rr.os.environ.pop("DUET_BRIDGE_CLAUDE", None)
            with self.assertRaises(RuntimeError):
                rr.bridge()
            self.assertTrue(rr.os.environ["DUET_BRIDGE_CLAUDE"].endswith("claude"))

    def test_without_runner_module_nothing_counts_as_finished(self):
        with mock.patch.object(rr, "RUNNER", [None]):
            self.assertFalse(rr.turn_finished({"sid": "bg-1"}))


class RestoreFile(unittest.TestCase):
    """--restore-file SRC:DEST: copied next to --restore-config; DEST must stay inside the live mac/."""

    def setUp(self):
        self.live = Path(tempfile.mkdtemp(prefix="restart-live-"))
        (self.live / "mac").mkdir()
        self.src = self.live.parent / f"{self.live.name}-staged-policy.toml"
        self.src.write_text("version = 1\n")
        p = mock.patch.object(rr, "LIVE", self.live)
        p.start()
        self.addCleanup(p.stop)

    def test_pairs(self):
        self.assertEqual(rr.restore_pairs([f"{self.src}:mac/policy.toml"]),
                         [(self.src.resolve(), (self.live / "mac" / "policy.toml").resolve())])

    def test_refused(self):
        for spec in (f"{self.src}", f"{self.src}:../x.toml", f"{self.src}:/etc/x", f"{self.src}:README.md",
                     f"{self.src}.missing:mac/policy.toml"):
            with self.assertRaises(SystemExit, msg=spec):
                rr.restore_pairs([spec])

    def test_arm_passes_each_one_to_go(self):
        plist = self.live / "restart-once.plist"
        args = SimpleNamespace(target="abc1234", until="21:30", drain=False, now=True, restore_config="",
                               restore_file=[f"{self.src}:mac/policy.toml", f"{self.src}:mac/other.toml"])
        with mock.patch.object(rr, "PLIST", plist), mock.patch.object(rr, "log"), \
                mock.patch.object(rr.subprocess, "run", return_value=SimpleNamespace(returncode=0, stderr="")) as run:
            self.assertEqual(rr.arm(args), 0)
        prog = rr.plistlib.loads(plist.read_bytes())["ProgramArguments"]
        self.assertEqual([prog[i + 1] for i, x in enumerate(prog) if x == "--restore-file"], args.restore_file)
        self.assertEqual(run.call_args.args[0][:2], ["launchctl", "bootstrap"])  # stand-in: launchctl never ran

    def test_arm_refuses_a_bad_one_before_writing_the_plist(self):
        plist = self.live / "restart-once.plist"
        args = SimpleNamespace(target="abc1234", until="21:30", drain=False, now=True, restore_config="",
                               restore_file=[f"{self.src}:../outside.toml"])
        with mock.patch.object(rr, "PLIST", plist), mock.patch.object(rr, "log"), \
                mock.patch.object(rr.subprocess, "run") as run, self.assertRaises(SystemExit):
            rr.arm(args)
        self.assertFalse(plist.exists())
        run.assert_not_called()


def _sess(n: int, prefix: str, status: str = "open", kind: str = "headless") -> list:
    return [{"id": f"{prefix}{i:03d}", "status": status, "kind": kind} for i in range(n)]


class SessionCheck(unittest.TestCase):
    """A false 'LOST' alarm: before = open sessions (capped at 50), after = ?all=1 (also capped at 50, ended ones
    included), so the oldest open sessions fell off the after page and were flagged."""

    def test_cap_case_missing_is_unverified_not_lost(self):
        listed = _sess(50, "old")                      # the before page is full
        before = {s["id"]: "open" for s in listed}
        after_open = _sess(5, "new") + listed[:45]     # five newer sessions push the oldest five off the page
        after_all = _sess(12, "gone", "ended") + after_open[:38]
        lost, unverified = rr.session_check(before, True, after_open, after_all)
        self.assertEqual(lost, {})
        self.assertEqual(unverified, [f"old{i:03d}" for i in range(45, 50)])

    def test_the_old_comparison_would_have_flagged_them(self):
        listed = _sess(50, "old")
        after_all = _sess(12, "gone", "ended") + listed[:38]
        after = {s["id"]: s["status"] for s in after_all}
        self.assertEqual(len([i for i in listed if after.get(i["id"]) in (None, "ended")]), 12)
        self.assertEqual(rr.session_check({s["id"]: "open" for s in listed}, True, listed, after_all), ({}, []))

    def test_ended_session_is_lost_even_at_the_cap(self):
        listed = _sess(50, "old")
        after_open = listed[1:]
        after_all = [{"id": "old000", "status": "ended", "kind": "headless"}] + after_open
        lost, unverified = rr.session_check({s["id"]: "open" for s in listed}, True, after_open, after_all)
        self.assertEqual((lost, unverified), ({"old000": "ended"}, []))

    def test_missing_below_the_cap_is_lost(self):
        listed = _sess(10, "s")
        lost, unverified = rr.session_check({s["id"]: "open" for s in listed}, False, listed[1:], listed[1:])
        self.assertEqual((lost, unverified), ({"s000": "missing"}, []))

    def test_after_page_full_makes_missing_unverified(self):
        listed = _sess(47, "old")
        after_open = _sess(5, "new") + listed[:45]
        lost, unverified = rr.session_check({s["id"]: "open" for s in listed}, False, after_open, after_open)
        self.assertEqual((lost, unverified), ({}, ["old045", "old046"]))

    def test_verify_with_fake_responses_at_the_cap(self):
        listed = _sess(50, "old")
        before = {s["id"]: "open" for s in listed}
        after_open = _sess(3, "new") + listed[:47]
        after_all = _sess(20, "gone", "ended") + after_open[:30]
        n = [0]

        def call(method, path):
            if path == "status":
                n[0] += 1
                return {"last_mac_checkin": {"at": f"2999-01-01T00:00:{n[0]:02d}Z", "slots": {"max": 12, "work_max": 10}}}
            return {"sessions": {"sessions": after_open, "sessions?all=1": after_all}[path]}

        with tempfile.TemporaryDirectory() as d:
            runner_log, log = Path(d) / "runner.log", Path(d) / "restart.log"
            runner_log.write_text("[x] serve: started at abc1234 (...)\n")
            with mock.patch.object(rr, "RUNNER_LOG", runner_log), mock.patch.object(rr, "LOG", log), \
                    mock.patch.object(rr.time, "sleep"):
                rc = rr.verify(call, rr.time.time(), "abc1234", before, True)
            text = log.read_text(encoding="utf-8")
        self.assertEqual(rc, 0, text)
        self.assertIn("sessions OK, unverified (past the 50-session page) ['old047', 'old048', 'old049']", text)
        self.assertNotIn("LOST", text)
        self.assertIn("RESTART OK", text)


class Generic(unittest.TestCase):
    """Paths, names and the clock come from the checkout, the environment and the config file, never fixed values."""

    def test_defaults(self):
        m = load()
        self.assertEqual(m.LIVE, SCRIPT.resolve().parents[1])
        self.assertEqual(m.RUNNER_LABEL, "com.example.duet-bridge")
        self.assertEqual(m.LABEL, "com.example.duet-bridge.restart-once")
        self.assertTrue(m.SERVE.endswith("/com.example.duet-bridge"))
        self.assertEqual(m.TZ_NAME, "UTC")

    def test_environment_overrides(self):
        live = TMP / "live"
        m = load({"DUET_BRIDGE_LIVE_DIR": str(live), "DUET_BRIDGE_LABEL": "org.test.bridge",
                  "DUET_BRIDGE_TZ": "Europe/Berlin"})
        self.assertEqual(m.LIVE, live)
        self.assertEqual(m.LABEL, "org.test.bridge.restart-once")
        self.assertTrue(m.PLIST.name == "org.test.bridge.restart-once.plist")
        self.assertEqual(m.TZ_NAME, "Europe/Berlin")

    def test_live_config_and_runner_paths(self):
        live = TMP / "live2"
        (live / "mac").mkdir(parents=True, exist_ok=True)
        (live / "mac" / "config.toml").write_text('timezone = "Asia/Tokyo"\n')
        m = load({"DUET_BRIDGE_LIVE_DIR": str(live), "DUET_BRIDGE_CONFIG": ""})
        self.assertEqual(m.CONFIG, live / "mac" / "config.toml")
        self.assertEqual(m.OFF, live / "mac" / "duet-bridge.OFF")
        self.assertEqual(m.INFLIGHT, live / "mac" / "duet-inflight.json")
        self.assertEqual(m.TZ_NAME, "Asia/Tokyo")  # the config file wins over DUET_BRIDGE_TZ

    def test_state_dir_and_log_file_as_the_runner_reads_them(self):
        cfg = TMP / "cfg" / "config.toml"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        state = TMP / "state"
        cfg.write_text(f'state_dir = "{state.as_posix()}"\n')
        m = load({"DUET_BRIDGE_CONFIG": str(cfg)})
        self.assertEqual(m.OFF, cfg.parent / "duet-bridge.OFF")  # the kill switch stays next to the config
        self.assertEqual(m.INFLIGHT, state / "duet-inflight.json")
        self.assertEqual(m.RUNNER_LOG, state / "duet-bridge.log")
        cfg.write_text(f'state_dir = "{state.as_posix()}"\nlog_file = "{(TMP / "own.log").as_posix()}"\n')
        self.assertEqual(load({"DUET_BRIDGE_CONFIG": str(cfg)}).RUNNER_LOG, TMP / "own.log")

    def test_target_is_required(self):
        for cmd in ("arm", "go", "rollback"):
            with self.assertRaises(SystemExit, msg=cmd), mock.patch("sys.stderr"):
                rr.parser().parse_args([cmd])
            self.assertEqual(rr.parser().parse_args([cmd, "--target", "abc1234"]).target, "abc1234")

    def test_branch_is_read_at_run_time(self):
        with mock.patch.object(rr, "git", return_value="some-branch"):
            self.assertEqual(rr.current_branch(), "some-branch")
        with mock.patch.object(rr, "git", return_value="HEAD"), self.assertRaises(RuntimeError):
            rr.current_branch()  # detached HEAD: nothing to move

    def test_arm_plist_carries_the_generic_settings(self):
        plist = TMP / "arm.plist"
        plist.unlink(missing_ok=True)
        args = SimpleNamespace(target="abc1234", until="21:30", drain=False, now=False, restore_config="",
                               restore_file=[])
        with mock.patch.object(rr, "PLIST", plist), mock.patch.object(rr, "log"), \
                mock.patch.object(rr.subprocess, "run", return_value=SimpleNamespace(returncode=0, stderr="")):
            rr.arm(args)
        d = rr.plistlib.loads(plist.read_bytes())
        self.assertEqual(d["Label"], rr.LABEL)
        self.assertEqual(d["EnvironmentVariables"]["DUET_BRIDGE_LIVE_DIR"], str(rr.LIVE))
        self.assertEqual(d["EnvironmentVariables"]["DUET_BRIDGE_LABEL"], rr.RUNNER_LABEL)
        self.assertIn("--then-bootout", d["ProgramArguments"])


if __name__ == "__main__":
    unittest.main()
