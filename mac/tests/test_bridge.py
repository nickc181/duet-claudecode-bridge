"""Tests for the runner's slot split, in-flight ledger, restart recovery, no-pid grace and watchdog.

Run: python3 -m unittest discover -s mac/tests -v
The module is loaded from duet-bridge.py with a throwaway config, so nothing touches the real log or ledger.
"""
import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

TMP = Path(tempfile.mkdtemp(prefix="duet-bridge-test-"))
# "trusted" is the work-mode workspace the scheduling tests use (with no work_workspaces and no [work_default],
# no workspace may run work mode).
(TMP / "config.toml").write_text(f'log_file = "{(TMP / "test.log").as_posix()}"\nwork_workspaces = ["trusted"]\n')
os.environ["DUET_BRIDGE_CONFIG"] = str(TMP / "config.toml")
_spec = importlib.util.spec_from_file_location("duet_bridge", Path(__file__).resolve().parents[1] / "duet-bridge.py")
db = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(db)


class Done:
    """Stands in for a running future."""
    def done(self):
        return False


class WorkBody(unittest.TestCase):
    def body(self, kinds, width=3, wmax=2):
        return db.work_body({Done(): (k, f"ses-{i}") for i, k in enumerate(kinds)}, width, wmax)

    def test_free(self):
        b = self.body(["read"])
        self.assertEqual((b["turns"], b["jobs"], b["work_turns"]), (True, True, True))
        self.assertEqual(b["slots"], {"busy": 1, "max": 3, "work_busy": 0, "work_max": 2, "sessions": ["ses-0"]})

    def test_work_slots_full(self):
        b = self.body(["work", "work"])
        self.assertEqual((b["turns"], b["jobs"], b["work_turns"]), (True, True, False))
        self.assertEqual(b["slots"]["work_busy"], 2)

    def test_all_full(self):
        b = self.body(["work", "work", "job"])
        self.assertEqual((b["turns"], b["jobs"], b["work_turns"]), (False, False, False))
        self.assertEqual(b["slots"]["sessions"], ["ses-0", "ses-1", "ses-2"])


class Ledger(unittest.TestCase):
    def setUp(self):
        db.INFLIGHT.unlink(missing_ok=True)

    def test_put_and_drop(self):
        db.ledger_put("ses-a", {"sid": "s1"})
        db.ledger_put("ses-b", {"sid": "s2"})
        self.assertEqual(json.loads(db.INFLIGHT.read_text(encoding="utf-8")), {"ses-a": {"sid": "s1"}, "ses-b": {"sid": "s2"}})
        db.ledger_drop("ses-a")
        self.assertEqual(db.ledger(), {"ses-b": {"sid": "s2"}})
        db.ledger_drop("ses-missing")  # no error
        self.assertFalse(db.INFLIGHT.with_suffix(".json.tmp").exists())

    def test_run_bg_turn_records_entry(self):
        with mock.patch.object(db, "launch_bg", return_value=(0, "sid-1", 42, "")), \
             mock.patch.object(db, "wait_bg", side_effect=lambda *a: (0, json.dumps(db.ledger()), "")):
            rc, out, _ = db.run_bg_turn("cid", "n", [], "p", TMP, 100, "lbl",
                                        {"session_id": "ses-x", "claude_id": "cid", "mode": "work"})
        e = json.loads(out)["ses-x"]
        self.assertEqual((e["sid"], e["offset"], e["mode"], e["claude_id"], e["label"]), ("sid-1", 42, "work", "cid", "lbl"))
        self.assertAlmostEqual(e["deadline"] - e["started"], 100)

    def test_finish_drops_entry(self):
        db.ledger_put("ses-a", {"sid": "s1"})
        with mock.patch.object(db, "call") as call:
            db.finish_turn("ses-a", True, "hi", True)
        call.assert_called_once_with("POST", "turns/ses-a/finish", {"ok": True, "reply": "hi", "started": True})
        self.assertEqual(db.ledger(), {})

    def test_failed_finish_keeps_entry(self):
        db.ledger_put("ses-a", {"sid": "s1"})
        with mock.patch.object(db, "call", side_effect=OSError("down")):
            with self.assertRaises(OSError):
                db.finish_turn("ses-a", True, "hi", True)
        self.assertIn("ses-a", db.ledger())


class Reconcile(unittest.TestCase):
    def setUp(self):
        db.INFLIGHT.unlink(missing_ok=True)

    def test_actions(self):
        self.assertEqual(db.reconcile_action(None), "lost")
        self.assertEqual(db.reconcile_action({"state": "failed"}), "lost")
        self.assertEqual(db.reconcile_action({"state": "working", "status": "busy", "pid": 9}), "reattach")
        self.assertEqual(db.reconcile_action({"state": "working"}), "reattach")  # no pid yet: wait_bg's grace decides
        self.assertEqual(db.reconcile_action({"state": "done", "status": "idle", "pid": 9}), "done")

    def entry(self, sid):
        return {"sid": sid, "claude_id": "c-" + sid, "offset": 0, "deadline": time.time() + 600,
                "timeout": 3600, "label": "turn x", "mode": "work"}

    def test_reconcile(self):
        db.ledger_put("ses-busy", self.entry("busy"))
        db.ledger_put("ses-done", self.entry("done"))
        db.ledger_put("ses-gone", self.entry("gone"))
        agents = {"busy": {"state": "working", "status": "busy", "pid": 1},
                  "done": {"state": "done", "status": "idle", "pid": 2}}
        pool = mock.Mock(spec=ThreadPoolExecutor)
        pool.submit.return_value = "fut"
        with mock.patch.object(db, "find_agent", side_effect=lambda sid: agents.get(sid)), \
             mock.patch.object(db, "transcript", return_value=Path("/x")), \
             mock.patch.object(db, "final_text", return_value="the answer"), \
             mock.patch.object(db, "conversation_exists", return_value=True), \
             mock.patch.object(db, "call") as call:
            running = db.reconcile(pool)
        self.assertEqual(running, {"fut": ("work", "ses-busy")})
        pool.submit.assert_called_once()
        self.assertEqual(pool.submit.call_args.args[:2], (db.reattach, "ses-busy"))
        finishes = {c.args[1]: c.args[2] for c in call.call_args_list if c.args[0] == "POST"}  # GET: the ended check
        self.assertEqual(finishes["turns/ses-done/finish"], {"ok": True, "reply": "the answer", "started": True})
        self.assertEqual(finishes["turns/ses-gone/finish"], {"ok": False, "reply": db.LOST_REPLY, "started": True})
        self.assertEqual(set(db.ledger()), {"ses-busy"})  # stays until the re-attached turn finishes

    def test_reattach_finishes_normally(self):
        db.ledger_put("ses-busy", self.entry("busy"))
        with mock.patch.object(db, "wait_bg", return_value=(0, "late answer", "")), \
             mock.patch.object(db, "conversation_exists", return_value=True), \
             mock.patch.object(db, "call") as call:
            db.reattach("ses-busy", db.ledger()["ses-busy"])
        call.assert_called_once_with("POST", "turns/ses-busy/finish", {"ok": True, "reply": "late answer", "started": True})
        self.assertEqual(db.ledger(), {})

    def test_reattach_uses_original_deadline(self):
        e = self.entry("busy")
        with mock.patch.object(db, "wait_bg", return_value=(-1, "", "stopped")) as w, \
             mock.patch.object(db, "conversation_exists", return_value=True), \
             mock.patch.object(db, "call") as call:
            db.reattach("ses-busy", e)
        self.assertEqual(w.call_args.args[2], e["deadline"])
        self.assertFalse(call.call_args.args[2]["ok"])


class NoPidGrace(unittest.TestCase):
    def test_grace(self):
        row = {"state": "working", "status": "busy"}  # listed, no pid yet
        self.assertFalse(db.looks_dead(row, grace_until=time.time() + 30))
        self.assertTrue(db.looks_dead(row, grace_until=time.time() - 1))
        self.assertFalse(db.looks_dead({"state": "done"}, grace_until=0))
        self.assertFalse(db.looks_dead({"state": "working", "pid": 5}, grace_until=0))
        self.assertTrue(db.looks_dead(None, grace_until=time.time() + 30))
        self.assertTrue(db.looks_dead({"state": "failed", "pid": 5}, grace_until=time.time() + 30))

    def test_wait_bg_rides_out_missing_pid(self):
        rows = iter([{"state": "working", "status": "busy"},          # boot race: no pid
                     {"state": "working", "status": "busy", "pid": 7},
                     {"state": "done", "status": "idle", "pid": 7}])
        with mock.patch.object(db, "BG_POLL_SECS", 0), \
             mock.patch.object(db, "find_agent", side_effect=lambda sid: next(rows)), \
             mock.patch.object(db, "transcript", return_value=Path("/x")), \
             mock.patch.object(db, "final_text", return_value="answer"):
            self.assertEqual(db.wait_bg("sid", 0, time.time() + 60, 60, "lbl"), (0, "answer", ""))

    def test_wait_bg_gives_up_after_grace(self):
        with mock.patch.object(db, "BG_POLL_SECS", 0), mock.patch.object(db, "NO_PID_GRACE_SECS", 0), \
             mock.patch.object(db, "find_agent", return_value={"state": "working"}), \
             mock.patch.object(db.subprocess, "run", return_value=mock.Mock(stdout="", stderr="")):
            rc, _, err = db.wait_bg("sid", 0, time.time() + 60, 60, "lbl")
        self.assertEqual(rc, 1)
        self.assertIn("working", err)


class Watchdog(unittest.TestCase):
    def test_stall_detection(self):
        self.assertIsNone(db.stalled_for(1000.0, 1000.0 - 60))
        self.assertIsNone(db.stalled_for(1000.0 + db.STALL_SECS, 1000.0))
        self.assertAlmostEqual(db.stalled_for(1000.0 + db.STALL_SECS + 5, 1000.0), db.STALL_SECS + 5)

    def test_watchdog_exits_on_stall(self):
        db._last_tick[0] = time.time() - db.STALL_SECS - 10
        with mock.patch.object(db.time, "sleep"), mock.patch.object(db.os, "_exit", side_effect=SystemExit(3)) as ex:
            with self.assertRaises(SystemExit):
                db.watchdog()
        ex.assert_called_once_with(3)


class JobTimeout(unittest.TestCase):
    def test_timeout_kills_process_group(self):
        """A job's grandchild must die with it: run a stand-in claude that starts a long sleep, then times out."""
        pidfile = TMP / "child.pid"
        if db.IS_WINDOWS:  # a .cmd, as an npm-installed claude is; the program between it and the sleeper has ended
            fake, seconds = TMP / "fake-claude.cmd", 10
            sleeper = "import time; time.sleep(300)"
            between = ("import subprocess, sys; n = subprocess.DEVNULL; print(subprocess.Popen("
                       f"[sys.executable, '-c', {sleeper!r}], stdin=n, stdout=n, stderr=n).pid)")
            (TMP / "fake-claude.py").write_text(
                "import pathlib, subprocess, sys, time\n"
                f"out = subprocess.run([sys.executable, '-c', {between!r}], capture_output=True, text=True).stdout\n"
                f"pathlib.Path({str(pidfile)!r}).write_text(out)\ntime.sleep(300)\n", encoding="utf-8")
            fake.write_text(f'@"{sys.executable}" "{TMP / "fake-claude.py"}"\n', encoding="utf-8")
        else:
            fake, seconds = TMP / "fake-claude", 1
            fake.write_text(f"#!/bin/sh\nsleep 300 &\necho $! > {pidfile}\nwait\n")
            fake.chmod(0o755)
        with mock.patch.object(db, "CLAUDE", str(fake)):
            rc, _, err = db.run_claude([], "prompt", TMP, seconds, "job t")
        self.assertEqual(rc, -1)
        child = int(pidfile.read_text(encoding="utf-8"))
        time.sleep(0.2)
        if db.IS_WINDOWS:  # os.kill(pid, 0) would send Ctrl+C there
            self.assertFalse(db.alive(child))
            return
        with self.assertRaises(ProcessLookupError):
            os.kill(child, 0)


if __name__ == "__main__":
    unittest.main()
