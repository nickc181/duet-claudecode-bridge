"""Multi-machine routing, runner side (docs/MULTI-MACHINE.md): runner_id, state_dir, the registry payload, release.

Run: python3 -m pytest -q mac/tests/test_multi.py
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from test_bridge import TMP, Done, db

import bridge_lanes

MAC = Path(__file__).resolve().parents[1]
PROBE = """
import importlib.util, json, sys
sys.path.insert(0, %r)
spec = importlib.util.spec_from_file_location("duet_bridge", %r)
db = importlib.util.module_from_spec(spec); spec.loader.exec_module(db)
import bridge_continue, bridge_events
print(json.dumps({"id": db.RUNNER_ID, "state": str(db.STATE_DIR), "log": str(db.LOG),
  "files": [str(p) for p in (db.BG_MAP, db.INFLIGHT, db.REPORTS_FILE, db.MCP_FILE, bridge_continue.STATE,
                             bridge_events.STATE, bridge_events.TURNS)],
  "off": str(db.OFF_FILE)}))
""" % (str(MAC), str(MAC / "duet-bridge.py"))


def probe(config: str) -> dict:
    d = Path(tempfile.mkdtemp(prefix="duet-multi-"))
    (d / "config.toml").write_text(config)
    env = {**os.environ, "DUET_BRIDGE_CONFIG": str(d / "config.toml")}
    out = subprocess.run([sys.executable, "-c", PROBE], capture_output=True, text=True, env=env, timeout=60)
    assert out.returncode == 0, out.stderr
    return {"dir": d, **json.loads(out.stdout)}


class Identity(unittest.TestCase):
    def test_defaults_unchanged(self):
        p = probe(f'log_file = "{(TMP / "x.log").as_posix()}"\n')
        self.assertEqual(p["id"], socket.gethostname().split(".")[0][:60])
        self.assertEqual(Path(p["state"]), p["dir"])
        self.assertTrue(all(Path(f).parent == p["dir"] for f in p["files"]))

    def test_default_log_unchanged_without_state_dir(self):
        want = "AppData/Local/duet-bridge/duet-bridge.log" if db.IS_WINDOWS else "Library/Logs/duet-bridge.log"
        self.assertEqual(Path(probe("")["log"]), Path.home() / want)

    def test_runner_id_and_state_dir(self):
        state = Path(tempfile.mkdtemp(prefix="duet-state-")) / "runner-b"
        p = probe(f'runner_id = "runner-b"\nstate_dir = "{state.as_posix()}"\n')
        self.assertEqual(p["id"], "runner-b")
        self.assertTrue(state.is_dir(), "state_dir is created")
        self.assertEqual(sorted(Path(f).name for f in p["files"]),
                         sorted(["duet-bg-sessions.json", "duet-inflight.json", "duet-reports.json", "duet-mcp-readonly.json",
                                 "duet-continue-state.json", "duet-events-state.json", "duet-turns.jsonl"]))
        self.assertTrue(all(Path(f).parent == state for f in p["files"]))
        self.assertEqual(Path(p["log"]), state / "duet-bridge.log")
        self.assertEqual(Path(p["off"]).parent, p["dir"], "the kill switch stays beside the config")

    def test_two_runners_share_no_file(self):
        root = Path(tempfile.mkdtemp(prefix="duet-two-"))
        a = probe(f'runner_id = "runner-a"\nstate_dir = "{(root / "a").as_posix()}"\n')
        b = probe(f'runner_id = "runner-b"\nstate_dir = "{(root / "b").as_posix()}"\n')
        self.assertFalse(set(a["files"] + [a["log"]]) & set(b["files"] + [b["log"]]))

    def test_unknown_time_zone_stops_with_the_fix(self):
        d = Path(tempfile.mkdtemp(prefix="duet-tz-"))
        (d / "config.toml").write_text(f'log_file = "{(d / "log").as_posix()}"\ntimezone = "No/Such_Zone"\n')
        out = subprocess.run([sys.executable, "-c", PROBE], capture_output=True, text=True, timeout=60,
                             env={**os.environ, "DUET_BRIDGE_CONFIG": str(d / "config.toml")})
        self.assertNotEqual(out.returncode, 0)
        self.assertNotIn("Traceback", out.stderr)
        self.assertIn("No/Such_Zone", out.stderr)
        self.assertIn("pip install tzdata", out.stderr)

    def test_runner_id_is_sanitised(self):
        self.assertEqual(probe('runner_id = "mac 1 a/../x"\n')["id"], "mac1a..x")


class Payload(unittest.TestCase):
    def test_runner_info_lists_only_workspaces_with_a_folder(self):
        here = Path(tempfile.mkdtemp(prefix="duet-ws-"))
        with mock.patch.dict(db.CFG, {"workspaces": {"there": str(here), "gone": str(here / "nope")},
                                      "work_min_free_pct": 20}):
            i = db.runner_info(42)
        self.assertEqual(i["workspaces"], ["there"])
        self.assertEqual((i["id"], i["free_pct"], i["min_free_pct"]), (db.RUNNER_ID, 42, 20))
        self.assertTrue(i["sha"])

    def test_work_body_carries_the_runner_and_keeps_slots(self):
        with mock.patch.object(bridge_lanes, "free_pct", return_value=33):
            b = db.work_body({Done(): ("read", "ses-0")}, 3, 2)
        self.assertEqual(b["slots"], {"busy": 1, "max": 3, "work_busy": 0, "work_max": 2, "sessions": ["ses-0"]})
        self.assertEqual((b["runner"]["id"], b["runner"]["free_pct"]), (db.RUNNER_ID, 33))

    def test_free_pct_on_linux(self):
        meminfo = "MemTotal:       16000000 kB\nMemFree:  100 kB\nMemAvailable:    4000000 kB\n"
        with mock.patch.object(bridge_lanes.sys, "platform", "linux"), \
             mock.patch.object(bridge_lanes.Path, "read_text", return_value=meminfo):
            self.assertEqual(bridge_lanes.free_pct(), 25)
        with mock.patch.object(bridge_lanes.sys, "platform", "linux"), \
             mock.patch.object(bridge_lanes.Path, "read_text", side_effect=OSError):
            self.assertIsNone(bridge_lanes.free_pct())


def turn(bid: str, turns: int = 0, mode: str = "read", ws: str = "example") -> dict:
    return {"session": {"id": bid, "claude_id": "c-" + bid, "name": bid, "workspace": ws, "mode": mode, "turns": turns},
            "messages": [{"id": "m-" + bid, "body": "hi", "created_at": "2026-12-21T00:00:00Z"}]}


class Release(unittest.TestCase):
    def setUp(self):
        db.INFLIGHT.unlink(missing_ok=True)
        db.PARKED.clear()
        db.REPO_OF.clear()
        db.CHECKOUT_OF.clear()
        self.pool = mock.Mock(spec=ThreadPoolExecutor)
        self.pool.submit.side_effect = lambda *a: object()
        self.calls = []
        for p in (mock.patch.object(db, "call", side_effect=lambda *a: self.calls.append(a) or {}),
                  mock.patch.object(db, "transcript", return_value=None)):
            p.start()
            self.addCleanup(p.stop)
        db.ROUTED[0] = True
        self.addCleanup(lambda: db.ROUTED.__setitem__(0, False))

    def test_no_folder_here_releases_a_new_session(self):
        with mock.patch.object(db, "workspace_dir", return_value=None):
            db.take_turn(self.pool, {}, turn("s1"))
        self.assertEqual(self.calls, [("POST", "turns/s1/release", {"messages": ["m-s1"]})])
        self.assertEqual(db.PARKED, [])
        self.pool.submit.assert_not_called()

    def test_without_routing_nothing_is_released(self):
        db.ROUTED[0] = False
        with mock.patch.object(db, "workspace_dir", return_value=None):
            db.take_turn(self.pool, {}, turn("s1"))
        self.assertEqual(self.calls, [])
        self.pool.submit.assert_called_once()  # runs, and answers "no folder" as before

    def test_a_session_with_history_is_never_released(self):
        with mock.patch.object(db, "workspace_dir", return_value=None):
            db.take_turn(self.pool, {}, turn("s1", turns=2))
        self.assertEqual(self.calls, [])

    def test_full_repo_releases_a_new_session_and_parks_an_old_one(self):
        repo = str(Path(tempfile.mkdtemp(prefix="duet-repo-")))
        running = {Done(): ("work", "busy-1")}
        db.REPO_OF["busy-1"], db.CHECKOUT_OF["busy-1"] = repo, repo
        with mock.patch.object(db, "workspace_dir", return_value=Path(repo)), \
             mock.patch.object(db, "is_work", return_value=True), \
             mock.patch.object(db, "turn_place", return_value=(repo, repo, False)):
            db.take_turn(self.pool, running, turn("new", mode="work"))
            db.take_turn(self.pool, running, turn("old", turns=1, mode="work"))
        self.assertEqual([c[1] for c in self.calls], ["turns/new/release"])
        self.assertEqual([t["session"]["id"] for t in db.PARKED], ["old"])

    def test_a_failed_release_parks_as_before(self):
        repo = str(Path(tempfile.mkdtemp(prefix="duet-repo-")))
        db.REPO_OF["busy-1"], db.CHECKOUT_OF["busy-1"] = repo, repo
        with mock.patch.object(db, "call", side_effect=OSError("down")), \
             mock.patch.object(db, "workspace_dir", return_value=Path(repo)), \
             mock.patch.object(db, "is_work", return_value=True), \
             mock.patch.object(db, "turn_place", return_value=(repo, repo, False)):
            db.take_turn(self.pool, {Done(): ("work", "busy-1")}, turn("new", mode="work"))
        self.assertEqual([t["session"]["id"] for t in db.PARKED], ["new"])


class RoutedFinish(unittest.TestCase):
    def setUp(self):
        db.INFLIGHT.unlink(missing_ok=True)
        self.calls = []
        for p in (mock.patch.object(db, "call", side_effect=lambda *a: self.calls.append(a) or {}),
                  mock.patch.object(db, "flush_reports"), mock.patch.object(db.bridge_events, "record_turn")):
            p.start()
            self.addCleanup(p.stop)

    def test_finish_names_its_turn(self):
        db.finish_turn("s1", True, "answer", True, "n", None, None, turn_id="turn-1")
        self.assertEqual(self.calls, [("POST", "turns/s1/finish", {"ok": True, "reply": "answer", "started": True, "turn_id": "turn-1"})])

    def test_turn_id_rides_on_the_session(self):
        with mock.patch.object(db.bridge_continue, "after_turn"):
            db.finish_turn("s1", True, "a", True, "n", {"id": "s1", "turn_id": "turn-9", "mode": "read", "workspace": "x"})
        self.assertEqual(self.calls[0][2]["turn_id"], "turn-9")

    def test_unrouted_finish_body_is_unchanged(self):
        db.finish_turn("s1", False, "no", False)
        self.assertEqual(self.calls, [("POST", "turns/s1/finish", {"ok": False, "reply": "no", "started": False})])

    def test_take_turn_keeps_the_turn_id_with_the_session(self):
        t = turn("s1")
        t["turn_id"] = "turn-5"
        pool = mock.Mock(spec=ThreadPoolExecutor)
        pool.submit.side_effect = lambda *a: object()
        with mock.patch.object(db, "workspace_dir", return_value=Path("/tmp")), mock.patch.object(db.bridge_continue, "drop"):
            db.take_turn(pool, {}, t)
        self.assertEqual(t["session"]["turn_id"], "turn-5")


class VersionFallback(unittest.TestCase):
    def test_git_first_then_version_file_then_question_mark(self):
        import bridge_common as bc
        d = Path(tempfile.mkdtemp(prefix="duet-version-"))
        fail = mock.Mock(stdout="", returncode=128)
        with mock.patch.object(bc, "REPO", d), mock.patch.object(bc.subprocess, "run", return_value=fail):
            self.assertEqual(bc.git_sha(), "?")
            (d / "VERSION").write_text("9402E7B\n")
            self.assertEqual(bc.git_sha(), "9402e7b")
        with mock.patch.object(bc, "REPO", d), mock.patch.object(bc.subprocess, "run", side_effect=OSError):
            self.assertEqual(bc.git_sha(), "9402e7b")
        with mock.patch.object(bc, "REPO", d), mock.patch.object(bc.subprocess, "run", return_value=mock.Mock(stdout="abc1234\n")):
            self.assertEqual(bc.git_sha(), "abc1234", "a git checkout still wins")


class KillSwitch(unittest.TestCase):
    def test_off_body_takes_nothing_but_reports_slots(self):
        with mock.patch.object(bridge_lanes, "free_pct", return_value=40):
            b = db.off_body({}, 3, 2)
        self.assertEqual((b["turns"], b["jobs"], b["work_turns"]), (False, False, False))
        self.assertEqual(b["slots"]["max"], 3)
        self.assertEqual(b["runner"]["id"], db.RUNNER_ID)


LOCK_PROBE = """
import importlib.util, sys, time
sys.path.insert(0, %r)
spec = importlib.util.spec_from_file_location("duet_bridge", %r)
db = importlib.util.module_from_spec(spec); spec.loader.exec_module(db)
print(db.hold_runner_lock(), db.INSTANCE, flush=True)
time.sleep(float(sys.argv[1]))
""" % (str(MAC), str(MAC / "duet-bridge.py"))


class OneProcessPerId(unittest.TestCase):
    def run_probe(self, config: Path, lockdir: Path, hold: float):
        env = {**os.environ, "DUET_BRIDGE_CONFIG": str(config), "DUET_BRIDGE_LOCK_DIR": str(lockdir)}
        return subprocess.Popen([sys.executable, "-c", LOCK_PROBE, str(hold)], stdout=subprocess.PIPE, text=True, env=env)

    def test_second_process_with_the_same_id_is_refused_other_ids_are_not(self):
        d = Path(tempfile.mkdtemp(prefix="duet-lock-"))
        for name, rid in (("a.toml", "runner-a"), ("b.toml", "runner-b"), ("dflt.toml", "")):
            (d / name).write_text((f'runner_id = "{rid}"\n' if rid else "") + f'state_dir = "{(d / (rid or "dflt")).as_posix()}"\n')
        first = self.run_probe(d / "a.toml", d / "locks", 5)
        held, inst1 = first.stdout.readline().split()
        self.assertEqual(held, "True")
        same = self.run_probe(d / "a.toml", d / "locks", 0)
        other = self.run_probe(d / "b.toml", d / "locks", 0)
        self.assertEqual(same.communicate(timeout=30)[0].split()[0], "False")
        self.assertEqual(other.communicate(timeout=30)[0].split()[0], "True")
        dflt1 = self.run_probe(d / "dflt.toml", d / "locks", 5)  # runner_id unset: the hostname, once per machine
        self.assertEqual(dflt1.stdout.readline().split()[0], "True")
        dflt2 = self.run_probe(d / "dflt.toml", d / "locks", 0)
        held2, inst2 = dflt2.communicate(timeout=30)[0].split()
        self.assertEqual(held2, "False")
        self.assertNotEqual(inst1, inst2, "each process has its own instance nonce")
        for p in (first, dflt1):
            p.kill()
            p.communicate()


if __name__ == "__main__":
    unittest.main()
