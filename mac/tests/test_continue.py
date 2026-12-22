"""Tests for continue mode (bridge_continue.py): chains, STOP, cap, failures, quiet hours, kill switch, slot and repo
guards, sessions not in continue mode, restart. The serve loop's start step (start_ready) runs against a fake pool;
claude, the Worker and the clock are stand-ins.

Run: python3 -m unittest discover -s mac/tests -v
"""
import json
import unittest
from datetime import datetime, timedelta
from unittest import mock

from test_bridge import TMP, db

import bridge_continue as bc

_ORIG_RUN_TURN = db.run_turn  # the real one; Base patches it
T0 = datetime(2026, 12, 7, 9, 0, tzinfo=bc.CT)  # a Monday morning, outside quiet hours


class Fut:
    def __init__(self):
        self.finished = False

    def done(self):
        return self.finished


class Pool:
    """Runs nothing until the test says so, like turns that take a while."""
    def __init__(self):
        self.queue = []

    def submit(self, fn, *a):
        f = Fut()
        self.queue.append((f, fn, a))
        return f

    def run_all(self):
        jobs, self.queue = self.queue, []
        for f, fn, a in jobs:
            fn(*a)
            f.finished = True


def sess(sid="ses-1", mode="read", workspace="sandboxed", repo=None):
    s = {"id": sid, "claude_id": "c-" + sid, "name": "N-" + sid, "workspace": workspace, "mode": mode, "turns": 3}
    if repo:
        s["repo"] = repo
    return s


def duet_turn(s, body="go"):
    return {"session": dict(s), "messages": [{"id": "m", "body": body, "created_at": "2026-12-07T15:00:00Z"}]}


class Base(unittest.TestCase):
    def setUp(self):
        for f in (db.INFLIGHT, bc.STATE, bc.CONFIG, bc.OFF, db.REPORTS_FILE):
            f.unlink(missing_ok=True)
        db.PARKED.clear()
        db.REPO_OF.clear()
        db.CHECKOUT_OF.clear()
        db.CANCELLED.clear()
        self.t = [T0]
        self.posts = []
        self.replies = []   # what each claude turn answers, in order: (ok, reply)
        self.prompts = []
        self.pool, self.running = Pool(), {}

        def run_turn(s, msgs, auto=None):
            self.prompts.append((s["id"], auto, bc.prompt(auto) if auto else msgs[0]["body"]))
            ok, reply = self.replies.pop(0)
            return ok, reply, True

        def call(method, path, body=None):
            self.posts.append((method, path, body))
            return {"sessions": []} if path.startswith("sessions?") else {}

        for p in (mock.patch.object(bc, "now", lambda: self.t[0]),
                  mock.patch.object(db, "run_turn", side_effect=run_turn),
                  mock.patch.object(db, "call", side_effect=call),
                  mock.patch.object(db, "conversation_exists", return_value=True),
                  mock.patch.object(db, "turn_place", return_value=("/repo/r", "/repo/r", True))):
            p.start()
            self.addCleanup(p.stop)

    def on(self, sid="ses-1", **kw):
        lines = [f'[sessions."{sid}"]'] + [f"{k} = {json.dumps(v)}" for k, v in kw.items()]
        with bc.CONFIG.open("a") as f:
            f.write("\n".join(lines) + "\n")

    def tick(self, width=12, wmax=10):
        """One serve-loop pass: drop finished turns, start what may start."""
        for f in [f for f in self.running if f.done()]:
            db.forget(self.running.pop(f)[1])
        db.start_ready(self.pool, self.running, width, wmax)

    def step(self, width=12, wmax=10):
        self.tick(width, wmax)
        self.pool.run_all()

    def claim(self, turn):
        """The Worker hands the runner a Duet turn."""
        db.take_turn(self.pool, self.running, turn)

    def reports(self):
        """Reports posted, then those still in the outbox (the serve loop flushes it on its next poll)."""
        box = json.loads(db.REPORTS_FILE.read_text(encoding="utf-8")) if db.REPORTS_FILE.exists() else {"pending": {}}
        return [b["title"] for m, p, b in self.posts if p == "reports"] + [r["title"] for r in box["pending"].values()]

    def messages(self, sid="ses-1"):
        return [b["body"] for m, p, b in self.posts if p == f"sessions/{sid}/messages"]

    def worker_finishes(self, sid="ses-1"):
        return [b for m, p, b in self.posts if p == f"turns/{sid}/finish"]


class Parse(unittest.TestCase):
    def test_only_the_final_non_empty_line(self):
        self.assertEqual(bc.parse_next("work\nCONTINUE: step two\n\n   \n"), ("continue", "step two"))
        self.assertIsNone(bc.parse_next("CONTINUE: step two\nand then some words"))
        self.assertEqual(bc.parse_next("BRIDGE-STATE: done\nSTOP: finished"), ("stop", "finished"))
        self.assertIsNone(bc.parse_next("CONTINUE:   "))
        self.assertIsNone(bc.parse_next("continue: lower case"))
        self.assertIsNone(bc.parse_next("**CONTINUE: in markdown**"))
        self.assertIsNone(bc.parse_next(""))

    def test_quiet_window(self):
        q = [h for h in range(24) if bc.quiet(T0.replace(hour=h))]
        self.assertEqual(q, [0, 1, 2, 3, 4, 5, 6, 7, 22, 23])
        with mock.patch.object(bc, "QUIET", (13, 14)):
            self.assertEqual([h for h in range(24) if bc.quiet(T0.replace(hour=h))], [13])


class Chain(Base):
    def test_continue_chains_and_stop_ends(self):
        self.on()
        self.replies = [(True, "did A\nCONTINUE: do B"), (True, "did B\nBRIDGE-STATE: done\nCONTINUE: do C"),
                        (True, "did C\nSTOP: all done")]
        self.claim(duet_turn(sess()))
        self.pool.run_all()
        self.assertEqual(len(self.worker_finishes()), 1)  # the Duet turn finishes on the Worker as before
        self.step()
        self.step()
        self.step()  # nothing left
        self.assertEqual([(a or {}).get("n") for _, a, _ in self.prompts], [None, 1, 2])
        self.assertIn("do B", self.prompts[1][2])
        self.assertIn("Auto-turn 1/24", self.prompts[1][2])
        self.assertEqual(len(self.worker_finishes()), 1)  # auto-turns are not Worker turns
        msgs = self.messages()
        self.assertTrue(msgs[0].startswith("[auto-turn 1/24] Step: do B\n\ndid B"))
        self.assertTrue(msgs[1].startswith("[auto-turn 2/24] Step: do C"))
        self.assertEqual(self.reports(), ["N-ses-1 — auto-turn 1/24 — done", "N-ses-1 — auto-turn 2/24 — stop"])
        self.assertEqual(db.ledger(), {})
        self.assertEqual(bc.state("ses-1")["count"], 2)
        self.assertIsNone(bc.state("ses-1")["pending"])

    def test_no_line_ends(self):
        self.on()
        self.replies = [(True, "CONTINUE: B"), (True, "did B, nothing else to say")]
        self.claim(duet_turn(sess()))
        self.pool.run_all()
        self.step()
        self.step()
        self.assertEqual(len(self.prompts), 2)
        self.assertEqual(self.reports(), ["N-ses-1 — auto-turn 1/24 — end"])
        self.assertEqual(bc.pending_turns(), [])

    def test_continue_not_on_final_line_is_ignored(self):
        self.on()
        self.replies = [(True, "CONTINUE: B\nthen a trailing remark")]
        self.claim(duet_turn(sess()))
        self.pool.run_all()
        self.step()
        self.assertEqual(len(self.prompts), 1)

    def test_prompt_carries_the_protocol(self):
        self.on(cap=5)
        with mock.patch.object(db, "run_bg_turn", return_value=(0, "ok", "")) as rb, \
             mock.patch.object(db, "workspace_dir", return_value=TMP):
            _ORIG_RUN_TURN(sess(), [{"body": "hello"}])
            _ORIG_RUN_TURN(sess("ses-off"), [{"body": "hello"}])
            _ORIG_RUN_TURN(sess(), [], {"prompt": "step B", "n": 2, "cap": 5})
        on, off, auto = (c.args[3] for c in rb.call_args_list)
        self.assertIn("CONTINUE MODE is on for this session", on)
        self.assertIn("up to 5 a day", on)
        self.assertNotIn("CONTINUE", off)
        self.assertTrue(auto.startswith("Auto-turn 2/5 (continue mode)."))
        self.assertIn("step B", auto)
        entry = rb.call_args_list[2].args[7]
        self.assertEqual((entry["key"], entry["auto"]["n"]), ("ses-1#auto", 2))
        self.assertIn("auto-turn 2/5", rb.call_args_list[2].args[6])




class Guards(Base):
    def test_daily_cap_from_config_then_next_day(self):
        self.on(cap=2)
        self.replies = [(True, "CONTINUE: 1"), (True, "CONTINUE: 2"), (True, "CONTINUE: 3")]
        self.claim(duet_turn(sess()))
        self.pool.run_all()
        for _ in range(4):
            self.step()
        self.assertEqual([(a or {}).get("n") for _, a, _ in self.prompts], [None, 1, 2])
        self.assertIn("N-ses-1 — continue mode: stopped by the daily cap guard", self.reports())
        self.assertEqual(bc.pending_turns(), [])
        # a new day: the count starts again
        self.t[0] = T0 + timedelta(days=1)
        self.replies = [(True, "CONTINUE: again"), (True, "STOP: ok")]
        self.claim(duet_turn(sess()))
        self.pool.run_all()
        self.step()
        self.assertEqual(self.prompts[-1][1]["n"], 1)

    def test_two_failures_in_a_row_fail_then_timeout(self):
        self.on()
        self.replies = [(True, "CONTINUE: B"),
                        (False, "Claude Code exited with code 1. boom"),
                        (False, "The run went longer than 3600 seconds and was stopped.")]
        self.claim(duet_turn(sess()))
        self.pool.run_all()
        self.step()  # B fails: retried once
        self.assertTrue(bc.pending_turns()[0]["auto"]["retry"])
        self.step()  # the retry times out: stop
        self.step()
        self.assertEqual(len(self.prompts), 3)
        self.assertIn("retry after a failed turn", self.prompts[2][2])
        self.assertIn("N-ses-1 — continue mode: stopped by the failures guard", self.reports())
        self.assertIn("N-ses-1 — auto-turn 1/24 — failed", self.reports())
        self.assertTrue(self.messages()[0].startswith("[auto-turn 1/24] Step: B\n\nClaude Code could not finish"))
        self.assertEqual(bc.pending_turns(), [])

    def test_success_resets_the_failure_count(self):
        self.on()
        self.replies = [(True, "CONTINUE: B"), (False, "boom"), (True, "CONTINUE: C"), (False, "boom"),
                        (True, "STOP: done")]
        self.claim(duet_turn(sess()))
        self.pool.run_all()
        for _ in range(5):
            self.step()
        self.assertEqual(len(self.prompts), 5)
        self.assertFalse(any("failures guard" in t for t in self.reports()))

    def test_quiet_hours_hold_then_release_at_8(self):
        self.on()
        self.t[0] = T0.replace(hour=23, minute=10)
        self.replies = [(True, "CONTINUE: night step"), (True, "STOP: ok")]
        self.claim(duet_turn(sess()))
        self.pool.run_all()
        self.assertIn("N-ses-1 — continue mode: held for quiet hours", self.reports())
        self.assertEqual(bc.state("ses-1")["held"]["prompt"], "night step")
        self.t[0] = T0.replace(hour=7, minute=59) + timedelta(days=1)
        self.step()
        self.step()
        self.assertEqual(len(self.prompts), 1)
        self.assertEqual(sum("held for quiet hours" in t for t in self.reports()), 1)  # one report, not one per poll
        self.t[0] = T0.replace(hour=8, minute=0) + timedelta(days=1)
        self.step()
        self.assertEqual(len(self.prompts), 2)
        self.assertIn("night step", self.prompts[1][2])

    def test_quiet_override_for_one_session_only(self):
        self.on("ses-1", quiet="13:30-14:15")
        self.on("ses-2")
        self.assertEqual(bc.window("ses-1"), (810, 855))
        self.assertEqual(bc.window("ses-2"), (1320, 480))  # default 22:00-08:00
        self.assertEqual([bc.quiet(T0.replace(hour=h, minute=m), "ses-1") for h, m in
                          [(13, 29), (13, 30), (14, 14), (14, 15), (23, 0)]], [False, True, True, False, False])
        self.assertTrue(bc.quiet(T0.replace(hour=23), "ses-2"))
        self.t[0] = T0.replace(hour=13, minute=45)
        self.replies = [(True, "CONTINUE: s1 step"), (True, "CONTINUE: s2 step"), (True, "STOP: a"), (True, "STOP: b")]
        self.claim(duet_turn(sess("ses-1")))
        self.claim(duet_turn(sess("ses-2")))
        self.pool.run_all()
        self.step()  # ses-2 runs at 13:45; ses-1 is held
        self.assertEqual([(sid, (a or {}).get("prompt")) for sid, a, _ in self.prompts][2:], [("ses-2", "s2 step")])
        self.assertIn(f"Held until 14:15 {bc.TZ_NAME}: s1 step", [b["body"] for _, p, b in self.posts if p == "reports"])
        self.t[0] = T0.replace(hour=14, minute=15)
        self.step()
        self.assertEqual(self.prompts[-1][1]["prompt"], "s1 step")

    def test_quiet_override_none_and_bad_value(self):
        self.on("ses-1", quiet="00:00-00:00")
        self.assertFalse(any(bc.quiet(T0.replace(hour=h), "ses-1") for h in range(24)))
        bc.CONFIG.write_text("")
        self.on("ses-1", quiet="late evening")
        self.assertEqual(bc.window("ses-1"), (1320, 480))

    def test_pending_step_reaching_quiet_hours_is_held_at_start(self):
        self.on()
        self.t[0] = T0.replace(hour=21, minute=59)
        self.replies = [(True, "CONTINUE: late")]
        self.claim(duet_turn(sess()))
        self.pool.run_all()
        self.t[0] = T0.replace(hour=22, minute=0)
        self.step()
        self.assertEqual(len(self.prompts), 1)
        self.assertEqual(bc.state("ses-1")["held"]["prompt"], "late")

    def test_kill_switch_checked_right_before_start(self):
        self.on()
        self.replies = [(True, "CONTINUE: B")]
        self.claim(duet_turn(sess()))
        self.pool.run_all()
        bc.OFF.touch()
        self.step()
        self.assertEqual(len(self.prompts), 1)
        self.assertIn("N-ses-1 — continue mode: stopped by the kill switch guard", self.reports())
        self.assertEqual(bc.pending_turns(), [])
        bc.OFF.unlink()

    def test_switched_off_between_turns(self):
        self.on()
        self.replies = [(True, "CONTINUE: B")]
        self.claim(duet_turn(sess()))
        self.pool.run_all()
        bc.CONFIG.write_text("")
        self.step()
        self.assertEqual(len(self.prompts), 1)
        self.assertIn("N-ses-1 — continue mode: stopped by the switch guard", self.reports())


class Slots(Base):
    def test_waits_for_a_slot(self):
        self.on()
        self.replies = [(True, "CONTINUE: B"), (True, "STOP: x")]
        self.claim(duet_turn(sess()))
        self.pool.run_all()
        self.running[Fut()] = ("read", "ses-other")
        self.step(width=1)
        self.assertEqual(len(self.prompts), 1)
        self.running.clear()
        self.step(width=1)
        self.assertEqual(len(self.prompts), 2)

    def test_per_repo_guard_and_work_slots(self):
        self.on("ses-w")
        w = sess("ses-w", mode="work", workspace="trusted")
        self.replies = [(True, "CONTINUE: B"), (True, "STOP: x")]
        self.claim(duet_turn(w))
        self.pool.run_all()
        busy = Fut()
        self.running[busy] = ("work", "ses-x")
        db.REPO_OF["ses-x"] = "/repo/r"  # another session's work turn on the same repo
        self.step()
        self.assertEqual(len(self.prompts), 1)
        db.REPO_OF["ses-x"] = "/repo/other"
        self.step(wmax=1)  # repo free, but the one work slot is taken
        self.assertEqual(len(self.prompts), 1)
        self.step(wmax=2)
        self.assertEqual(len(self.prompts), 2)
        self.assertEqual(self.prompts[1][1]["n"], 1)

    def test_duet_turn_during_auto_turn_waits_then_replaces_the_next_step(self):
        self.on()
        self.replies = [(True, "CONTINUE: B"), (True, "CONTINUE: C"), (True, "Duet's answer")]
        self.claim(duet_turn(sess()))
        self.pool.run_all()
        self.tick()  # auto-turn B starts (not run yet)
        self.claim(duet_turn(sess(), "new orders"))  # Duet writes meanwhile
        self.assertEqual(len(db.PARKED), 1)
        self.assertEqual(db.ledger()["ses-1"]["queued"], True)
        self.pool.run_all()  # B ends with CONTINUE: C
        self.step()  # the Duet turn goes first and drops C
        self.step()
        self.assertEqual([p for _, _, p in self.prompts][2], "new orders")
        self.assertEqual(len(self.prompts), 3)
        self.assertIn("N-ses-1 — continue mode: auto-turn replaced", self.reports())


class Unchanged(Base):
    def test_session_not_in_continue_mode(self):
        self.on("ses-someone-else")
        self.replies = [(True, "answer\nCONTINUE: B")]
        self.claim(duet_turn(sess()))
        self.pool.run_all()
        self.step()
        self.assertEqual(len(self.prompts), 1)
        self.assertEqual(self.worker_finishes(), [{"ok": True, "reply": "answer\nCONTINUE: B", "started": True}])
        self.assertEqual(self.reports(), [])
        self.assertEqual(bc.state("ses-1"), {})
        self.assertFalse(bc.STATE.exists() and "ses-1" in json.loads(bc.STATE.read_text(encoding="utf-8")))

    def test_no_config_file(self):
        self.replies = [(True, "CONTINUE: B")]
        self.claim(duet_turn(sess()))
        self.pool.run_all()
        self.step()
        self.assertEqual(len(self.prompts), 1)


class Restart(Base):
    def test_pending_step_survives_a_restart(self):
        self.on()
        self.replies = [(True, "CONTINUE: B"), (True, "STOP: x")]
        self.claim(duet_turn(sess()))
        self.pool.run_all()
        self.pool, self.running = Pool(), {}  # a new runner: nothing in memory
        db.PARKED.clear()
        self.step()
        self.assertEqual(self.prompts[1][1]["prompt"], "B")

    def test_running_auto_turn_reconciled_as_auto(self):
        self.on()
        s = sess()
        db.ledger_put("ses-1#auto", {"session_id": "ses-1", "claude_id": "c-ses-1", "mode": "read", "name": "N-ses-1",
                                     "sid": "bg-1", "offset": 0, "timeout": 60, "label": "l", "session": s,
                                     "auto": {"prompt": "B", "n": 4, "cap": 24}})
        with mock.patch.object(db, "ended_sessions", return_value=set()), \
             mock.patch.object(db, "find_agent", return_value={"state": "done"}), \
             mock.patch.object(db, "transcript", return_value=None), \
             mock.patch.object(db, "judge", return_value=(True, "did B\nCONTINUE: C")):
            db.reconcile(self.pool)
        self.assertEqual(self.worker_finishes(), [])
        self.assertTrue(self.messages()[0].startswith("[auto-turn 4/24] Step: B"))
        self.assertEqual(db.ledger(), {})
        self.assertEqual(bc.pending_turns()[0]["auto"]["prompt"], "C")


if __name__ == "__main__":
    unittest.main()
