"""Tests for the 12/10 slots, the one-work-turn-per-checkout guard, oldest-first queue and ended sessions.

Run: python3 -m unittest discover -s mac/tests -v   (test_bridge.py loads the module with a throwaway config)
"""
import json
import subprocess
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from test_bridge import TMP, Done, db

import bridge_turns


def git_repo(root: Path) -> Path:
    root.mkdir(parents=True)
    for cmd in (["init", "-q"], ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "x"]):
        subprocess.run(["git", "-C", str(root), *cmd], check=True)
    return root


REPOS = Path(tempfile.mkdtemp(prefix="duet-bridge-repos-")).resolve()
A = git_repo(REPOS / "alpha")
B = git_repo(REPOS / "beta")
subprocess.run(["git", "-C", str(A), "worktree", "add", "-q", str(REPOS / "alpha-wt"), "-b", "wt"], check=True)


def turn(bid: str, body: str, mode: str = "work", turns: int = 0) -> dict:
    return {"session": {"id": bid, "claude_id": "c-" + bid, "name": bid, "workspace": "trusted", "mode": mode,
                        "turns": turns},
            "messages": [{"id": "m-" + bid, "body": body, "created_at": "2026-12-06T00:00:00Z"}]}


class Base(unittest.TestCase):
    def setUp(self):
        db.INFLIGHT.unlink(missing_ok=True)
        db.PARKED.clear()
        db.REPO_OF.clear()
        db.CHECKOUT_OF.clear()
        db.CANCELLED.clear()
        self.pool = mock.Mock(spec=ThreadPoolExecutor)
        self.pool.submit.side_effect = lambda *a: object()
        self.running = {}
        p = [mock.patch.object(db, "transcript", return_value=None),
             mock.patch.object(db, "workspace_dir", return_value=Path("/ws/trusted"))]
        for x in p:
            x.start()
            self.addCleanup(x.stop)

    def take(self, t):
        db.take_turn(self.pool, self.running, t)


class RepoKey(unittest.TestCase):
    def test_first_git_path_wins(self):
        self.assertEqual(bridge_turns.place(f"look at /nonexistent/x then {B}/src/new.py and {A}", "FB")[0], str(B))

    def test_tilde_and_punctuation(self):
        with mock.patch.dict("os.environ", {"HOME": str(REPOS), "USERPROFILE": str(REPOS)}):
            self.assertEqual(bridge_turns.place("Repo: ~/beta, then (~/alpha).", "FB")[0], str(B))
            self.assertEqual(bridge_turns.place("`~/alpha/new_file.py`", "FB")[0], str(A))

    def test_worktree_counts_as_its_repo(self):
        self.assertEqual(bridge_turns.place(f"work in {REPOS / 'alpha-wt'}", "FB")[0], str(A.resolve()))

    def test_fallback_when_no_repo_named(self):
        self.assertEqual(bridge_turns.place("no paths here, just /bridge/work and /tmp", "FB")[0], "FB")
        self.assertEqual(bridge_turns.place("", "FB")[0], "FB")

    def test_turn_place_falls_back_to_workspace_folder(self):
        with mock.patch.object(db, "transcript", return_value=None), \
             mock.patch.object(db, "workspace_dir", return_value=Path("/ws/trusted")):
            self.assertEqual(db.turn_place(turn("s1", "do the thing"))[0], str(Path("/ws/trusted")))

    def test_turn_place_reads_first_prompt_of_transcript(self):
        t = TMP / "conv.jsonl"
        t.write_text("\n".join(json.dumps(r) for r in [
            {"type": "system"}, {"type": "user", "message": {"content": f"Session from Duet: x\n\nRepo {B}"}},
            {"type": "user", "message": {"content": f"later {A}"}}]) + "\n")
        with mock.patch.object(db, "transcript", return_value=t):
            self.assertEqual(db.turn_place(turn("s1", f"follow-up about {A}", turns=3))[0], str(B))


class PerRepoGuard(Base):
    def test_same_repo_second_turn_queues(self):
        self.take(turn("s1", f"fix {A}"))
        self.take(turn("s2", f"also {A}/x.py"))
        self.assertEqual(self.pool.submit.call_count, 1)
        self.assertEqual([t["session"]["id"] for t in db.PARKED], ["s2"])
        e = db.ledger()["s2"]
        self.assertTrue(e["queued"])
        self.assertEqual(e["turn"]["session"]["repo"], str(A))  # survives a restart with its key
        self.assertEqual(sorted(b for _, b in self.running.values()), ["s1"])

    def test_worktree_turn_runs_beside_main_repo_turn(self):  # the guard is per checkout
        self.take(turn("s1", f"fix {A}"))
        self.take(turn("s2", f"in {REPOS / 'alpha-wt'}"))
        self.assertEqual(db.PARKED, [])

    def test_different_repos_run_in_parallel(self):
        self.take(turn("s1", f"fix {A}"))
        self.take(turn("s2", f"fix {B}"))
        self.take(turn("s3", "no repo named"))
        self.assertEqual(self.pool.submit.call_count, 3)
        self.assertEqual(db.PARKED, [])

    def test_read_turns_unaffected(self):
        self.take(turn("s1", f"fix {A}"))
        self.take(turn("s2", f"read {A}", mode="read"))
        self.take(turn("s3", f"read {A}", mode="read"))
        self.assertEqual(self.pool.submit.call_count, 3)
        self.assertEqual(db.PARKED, [])
        self.assertEqual(db.REPO_OF, {"s1": str(A)})

    def test_queued_turn_starts_when_first_ends(self):
        self.take(turn("s1", f"fix {A}"))
        self.take(turn("s2", f"more {A}"))
        self.assertEqual(db.ready_parked(db.PARKED, self.running, db.REPO_OF, 12, 10), [])  # s1 still runs
        f = next(iter(self.running))
        db.forget(self.running.pop(f)[1])  # what the serve loop does when s1's future is done
        ready = db.ready_parked(db.PARKED, self.running, db.REPO_OF, 12, 10)
        self.assertEqual([t["session"]["id"] for t in ready], ["s2"])

    def test_oldest_first_and_one_per_repo(self):
        for bid, r in (("old-a", A), ("old-b", B), ("new-a", A)):
            db.PARKED.append({**turn(bid, ""), "session": {**turn(bid, "")["session"], "repo": str(r)}})
        ready = db.ready_parked(db.PARKED, {}, {}, 12, 10)
        self.assertEqual([t["session"]["id"] for t in ready], ["old-a", "old-b"])  # new-a waits for old-a
        self.assertEqual([t["session"]["id"] for t in db.ready_parked(db.PARKED, {}, {}, 12, 1)], ["old-a"])

    def test_new_claim_waits_behind_parked_turn_of_same_repo(self):
        db.PARKED.append({**turn("p", ""), "session": {**turn("p", "")["session"], "repo": str(A)}})
        self.take(turn("s9", f"fix {A}"))
        self.assertEqual([t["session"]["id"] for t in db.PARKED], ["p", "s9"])
        self.pool.submit.assert_not_called()


class Slots(unittest.TestCase):
    def setUp(self):
        db.PARKED.clear()

    def body(self, kinds):
        return db.work_body({Done(): (k, f"ses-{i}") for i, k in enumerate(kinds)}, 12, 10)

    def test_ten_work_of_twelve(self):
        b = self.body(["work"] * 9 + ["read"])
        self.assertEqual((b["turns"], b["work_turns"]), (True, True))
        b = self.body(["work"] * 10)
        self.assertEqual((b["turns"], b["jobs"], b["work_turns"]), (True, True, False))  # 2 slots stay for reads
        self.assertEqual((b["slots"]["max"], b["slots"]["work_max"]), (12, 10))
        b = self.body(["work"] * 10 + ["read", "job"])
        self.assertEqual((b["turns"], b["jobs"]), (False, False))

    def test_parked_queue_full_stops_work_claims(self):
        db.PARKED.extend([{}] * 12)
        self.assertFalse(self.body([])["work_turns"])
        db.PARKED.clear()

    def test_ready_parked_respects_caps(self):
        parked = [{"session": {"id": f"p{i}", "repo": f"/r{i}"}} for i in range(5)]
        running = {Done(): ("work", f"w{i}") for i in range(8)}
        self.assertEqual(len(db.ready_parked(parked, running, {}, 12, 10)), 2)  # work cap 10
        running = {Done(): ("read", f"r{i}") for i in range(11)}
        self.assertEqual(len(db.ready_parked(parked, running, {}, 12, 10)), 1)  # slot cap 12


class EndedSessions(Base):
    def entry(self, sid, **kw):
        return {"sid": sid, "claude_id": "c-" + sid, "offset": 0, "deadline": time.time() + 600, "timeout": 3600,
                "label": "turn x", "mode": "work", "repo": str(A), **kw}

    def sessions(self, ended):
        return lambda m, path, body=None: ({"sessions": [{"id": i, "status": "ended"} for i in ended]}
                                           if m == "GET" else {})

    def test_ended_never_reattached_on_restart(self):
        db.ledger_put("ses-end", self.entry("end"))
        db.ledger_put("ses-live", self.entry("live"))
        agents = {"end": {"id": "e1", "sessionId": "end", "kind": "background", "status": "busy", "state": "working",
                          "pid": 1},
                  "live": {"state": "working", "status": "busy", "pid": 2}}
        with mock.patch.object(db, "call", side_effect=self.sessions(["ses-end"])) as call, \
             mock.patch.object(db, "find_agent", side_effect=lambda sid: agents.get(sid)), \
             mock.patch.object(db, "stop_bg") as stop, \
             mock.patch.object(db, "conversation_exists", return_value=True):
            running = db.reconcile(self.pool)
        self.assertEqual(sorted(running.values()), [("work", "ses-live")])
        stop.assert_called_once_with(agents["end"])
        call.assert_any_call("POST", "turns/ses-end/finish", {"ok": False, "reply": db.ENDED_REPLY, "started": True})
        self.assertEqual(set(db.ledger()), {"ses-live"})
        self.assertEqual(db.REPO_OF, {"ses-live": str(A)})

    def test_queued_entry_parks_again_unless_ended(self):
        t1, t2 = turn("q1", f"{A}"), turn("q2", f"{B}")
        t1["session"]["repo"], t2["session"]["repo"] = str(A), str(B)
        db.ledger_put("q1", {"queued": True, "turn": t1, "claude_id": "c-q1", "claimed": 2})
        db.ledger_put("q2", {"queued": True, "turn": t2, "claude_id": "c-q2", "claimed": 1})
        db.ledger_put("q3", {"queued": True, "turn": turn("q3", ""), "claude_id": "c-q3", "claimed": 0})
        with mock.patch.object(db, "call", side_effect=self.sessions(["q3"])), \
             mock.patch.object(db, "conversation_exists", return_value=False):
            self.assertEqual(db.reconcile(self.pool), {})
        self.assertEqual([t["session"]["id"] for t in db.PARKED], ["q2", "q1"])  # oldest claim first
        self.assertEqual(set(db.ledger()), {"q1", "q2"})

    def test_bridge_unreachable_reconciles_as_before(self):
        db.ledger_put("ses-live", self.entry("live"))
        def call(m, path, body=None):
            if m == "GET":
                raise OSError("down")
            return {}
        with mock.patch.object(db, "call", side_effect=call), \
             mock.patch.object(db, "find_agent", return_value={"state": "working", "status": "busy", "pid": 2}):
            self.assertEqual(sorted(db.reconcile(self.pool).values()), [("work", "ses-live")])

    def test_settle_ended_drops_parked_and_cancels_running(self):
        p = turn("parked", "")
        p["session"]["repo"] = str(A)
        db.PARKED.append(p)
        db.ledger_put("parked", {"queued": True, "turn": p, "claude_id": "c-parked", "claimed": 1})
        running = {Done(): ("work", "run-end"), Done(): ("read", "run-live")}
        with mock.patch.object(db, "call", side_effect=self.sessions(["parked", "run-end"])) as call, \
             mock.patch.object(db, "conversation_exists", return_value=False):
            db.settle_ended(running)
        self.assertEqual(db.PARKED, [])
        self.assertEqual(db.CANCELLED, {"run-end"})
        call.assert_any_call("POST", "turns/parked/finish", {"ok": False, "reply": db.ENDED_REPLY, "started": False})
        self.assertEqual(db.ledger(), {})

    def test_wait_bg_stops_a_cancelled_turn(self):
        db.CANCELLED.add("ses-x")
        a = {"id": "x", "sessionId": "sid", "kind": "background", "pid": 5, "status": "busy"}
        with mock.patch.object(db, "BG_POLL_SECS", 0), mock.patch.object(db, "find_agent", return_value=a), \
             mock.patch.object(db, "stop_bg") as stop:
            rc, out, err = db.wait_bg("sid", 0, time.time() + 60, 60, "lbl", "ses-x")
        self.assertEqual((rc, out, err), (1, "", db.ENDED_REPLY))
        stop.assert_called_once_with(a)
        self.assertEqual(db.CANCELLED, set())

    def test_run_bg_turn_passes_its_bridge_id(self):
        with mock.patch.object(db, "launch_bg", return_value=(0, "sid-1", 0, "")), \
             mock.patch.object(db, "wait_bg", return_value=(0, "ok", "")) as w:
            db.run_bg_turn("cid", "n", [], "p", TMP, 100, "lbl", {"session_id": "ses-x", "claude_id": "cid", "mode": "work"})
        self.assertEqual(w.call_args.args[5], "ses-x")


if __name__ == "__main__":
    unittest.main()
