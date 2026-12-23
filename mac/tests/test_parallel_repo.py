"""Tests for parallel work turns on one repo: one turn per checkout, repo_work_max per repo, automatic worktrees for a
held main checkout, the checkout note in the prompt, worktree clean-up and the low-memory hold.

Run: python3 -m unittest discover -s mac/tests -v
"""
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from test_bridge import Done, db
from test_concurrency import Base, git_repo, turn

import bridge_lanes
import bridge_turns

ROOT = Path(tempfile.mkdtemp(prefix="duet-bridge-parallel-")).resolve()


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


class Parallel(Base):
    """A fresh repo with worktrees a-d, and a throwaway folder for automatic worktrees."""

    def setUp(self):
        super().setUp()
        tmp = Path(tempfile.mkdtemp(dir=ROOT))
        self.repo = git_repo(tmp / "proj")
        self.wt = {}
        for n in "abcd":
            self.wt[n] = tmp / f"wt-{n}"
            git(self.repo, "worktree", "add", "-q", str(self.wt[n]), "-b", n)
        self.lanes = tmp / "lanes"
        self.logs = []
        for p in (mock.patch.object(bridge_lanes, "LANES", self.lanes), mock.patch.object(bridge_lanes, "_kept", {}),
                  mock.patch.object(db, "log", self.logs.append), mock.patch.dict(db.CFG, clear=False)):
            p.start()
            self.addCleanup(p.stop)
        db.CHECKOUT_OF.clear()

    def auto(self):
        db.CFG["auto_worktree_repos"] = [str(self.repo)]

    def ids(self):
        return sorted(b for _, b in self.running.values())

    def parked(self):
        return [t["session"]["id"] for t in db.PARKED]

    def finish(self, bid):
        """What the serve loop does when a turn's future is done."""
        f = next(f for f, (_, b) in self.running.items() if b == bid)
        db.forget(self.running.pop(f)[1])

    def ready(self):
        db.start_ready(self.pool, self.running, 12, 10)


class Place(Parallel):
    def test_worktree_is_its_own_checkout_of_the_same_repo(self):
        self.assertEqual(bridge_turns.place(f"in {self.wt['a']}/src/new.py", "FB"),
                         (str(self.repo), str(self.wt["a"]), True))

    def test_main_checkout(self):
        self.assertEqual(bridge_turns.place(f"Repo: {self.repo}", "FB"), (str(self.repo), str(self.repo), True))

    def test_fallback_non_git_is_the_folder(self):
        self.assertEqual(bridge_turns.place("no path", "FB"), ("FB", "FB", False))

    def test_fallback_git_folder(self):
        self.assertEqual(bridge_turns.place("no path", str(self.wt["a"])), (str(self.repo), str(self.wt["a"]), False))

    def test_the_bridges_own_note_never_names_the_repo(self):
        note = bridge_lanes.note({"id": "s", "repo": str(self.repo), "checkout": str(self.repo)})
        with mock.patch.object(db, "transcript", return_value=Path("x")), \
             mock.patch.object(db, "first_prompt", return_value="do it" + note):
            ws = str(Path("/ws/trusted"))
            self.assertEqual(db.turn_place(turn("s", "")), (ws, ws, False))


class Guard(Parallel):
    def test_same_worktree_serializes(self):
        self.take(turn("s1", f"in {self.wt['a']}"))
        self.take(turn("s2", f"in {self.wt['a']}/x.py"))
        self.assertEqual((self.ids(), self.parked()), (["s1"], ["s2"]))
        self.ready()
        self.assertEqual(self.ids(), ["s1"])
        self.finish("s1")
        self.ready()
        self.assertEqual((self.ids(), self.parked()), (["s2"], []))

    def test_two_worktrees_and_main_run_together(self):
        self.take(turn("s1", f"in {self.repo}"))
        self.take(turn("s2", f"in {self.wt['a']}"))
        self.take(turn("s3", f"in {self.wt['b']}"))
        self.assertEqual((self.ids(), self.parked()), (["s1", "s2", "s3"], []))

    def test_cap_three_fourth_waits(self):
        for n in "abcd":
            self.take(turn(n, f"in {self.wt[n]}"))
        self.assertEqual((self.ids(), self.parked()), (["a", "b", "c"], ["d"]))
        self.assertTrue(any("3 work turns" in x for x in self.logs), self.logs)
        self.ready()
        self.assertEqual(self.parked(), ["d"])
        self.finish("b")
        self.ready()
        self.assertEqual(self.ids(), ["a", "c", "d"])

    def test_cap_holds_when_several_leave_the_queue_at_once(self):
        db.CFG["repo_work_max"] = 1
        for n in "abcd":
            self.take(turn(n, f"in {self.wt[n]}"))
        db.CFG["repo_work_max"] = 3
        self.ready()
        self.assertEqual((self.ids(), self.parked()), (["a", "b", "c"], ["d"]))

    def test_cap_from_config_and_per_workspace_override(self):
        self.assertEqual(db.repo_work_max("trusted"), 3)
        db.CFG["repo_work_max"] = 2
        db.CFG["workspace_work_overrides"] = {"trusted": {"repo_work_max": 4}}
        self.assertEqual((db.repo_work_max("trusted"), db.repo_work_max("sandboxed")), (4, 2))
        for n in "abcd":
            self.take(turn(n, f"in {self.wt[n]}"))
        self.assertEqual((self.ids(), self.parked()), (["a", "b", "c", "d"], []))

    def test_cap_does_not_touch_other_repos(self):
        db.CFG["repo_work_max"] = 1
        other = git_repo(self.repo.parent / "other")
        self.take(turn("s1", f"in {self.wt['a']}"))
        self.take(turn("s2", f"in {other}"))
        self.assertEqual(self.ids(), ["s1", "s2"])

    def test_non_git_fallback_serializes(self):
        self.take(turn("s1", "no repo named"))
        self.take(turn("s2", "none here either"))
        self.assertEqual((self.ids(), self.parked()), (["s1"], ["s2"]))

    def test_restart_keeps_the_checkout(self):
        e = {"sid": "x", "claude_id": "c", "offset": 0, "deadline": time.time() + 600, "timeout": 3600, "label": "t",
             "mode": "work", "repo": str(self.repo)}
        db.ledger_put("s1", {**e, "checkout": str(self.wt["a"])})
        db.ledger_put("old", e)  # written by the runner before this change: no checkout, so it holds the main one
        with mock.patch.object(db, "call", return_value={"sessions": []}), \
             mock.patch.object(db, "find_agent", return_value={"state": "working", "status": "busy", "pid": 2}):
            self.running = db.reconcile(self.pool)
        self.take(turn("s2", f"in {self.wt['a']}"))
        self.take(turn("s3", f"in {self.repo}"))
        self.take(turn("s4", f"in {self.wt['b']}"))
        self.assertEqual((self.ids(), self.parked()), (["old", "s1", "s4"], ["s2", "s3"]))

    def test_ledger_entry_records_the_checkout(self):
        s = {**turn("s1", "")["session"], "repo": str(self.repo), "checkout": str(self.wt["a"])}
        with mock.patch.object(db, "run_bg_turn", return_value=(0, "ok", "")) as run, \
             mock.patch.object(db, "conversation_exists", return_value=True), \
             mock.patch.object(db, "workspace_dir", return_value=ROOT):
            db.run_turn(s, [{"body": "hi"}])
        self.assertEqual(run.call_args.args[7]["checkout"], str(self.wt["a"]))
        self.assertIn(f"Your checkout: {self.wt['a']}", run.call_args.args[3])


class AutoWorktree(Parallel):
    def test_off_by_default_main_checkout_queues(self):
        self.take(turn("s1", f"fix {self.repo}"))
        self.take(turn("s2", f"fix {self.repo}"))
        self.assertEqual((self.ids(), self.parked()), (["s1"], ["s2"]))
        self.assertFalse(self.lanes.exists())

    def test_second_session_on_main_gets_its_own_worktree(self):
        self.auto()
        self.take(turn("s1", f"fix {self.repo}"))
        self.take(turn("s2", f"fix {self.repo}"))
        self.assertEqual((self.ids(), self.parked()), (["s1", "s2"], []))
        lane = self.lanes / "proj" / "s2"
        self.assertEqual(db.CHECKOUT_OF, {"s1": str(self.repo), "s2": str(lane)})
        self.assertEqual(git(lane, "branch", "--show-current"), "duet/s2")
        self.assertEqual(git(self.repo, "branch", "--show-current"), git(self.repo, "rev-parse", "--abbrev-ref", "HEAD"))

    def test_worktree_made_at_the_cap_still_waits(self):
        self.auto()
        for n in ("s1", "s2", "s3", "s4"):
            self.take(turn(n, f"fix {self.repo}"))
        self.assertEqual((self.ids(), self.parked()), (["s1", "s2", "s3"], ["s4"]))
        self.finish("s2")
        self.ready()
        self.assertEqual(self.ids(), ["s1", "s3", "s4"])

    def test_next_turn_stays_in_its_worktree(self):
        self.auto()
        self.take(turn("s1", f"fix {self.repo}"))
        self.take(turn("s2", f"fix {self.repo}"))
        self.finish("s1")
        self.finish("s2")
        self.take(turn("s2", f"more {self.repo}", turns=1))
        self.assertEqual(db.CHECKOUT_OF, {"s2": str(self.lanes / "proj" / "s2")})

    def test_a_worktree_that_cannot_be_used_is_logged(self):
        self.auto()
        self.take(turn("s1", f"fix {self.repo}"))
        self.take(turn("s2", f"fix {self.repo}"))
        self.finish("s1")
        self.finish("s2")
        lane, real = self.lanes / "proj" / "s2", os.stat

        def denied(path, *a, **kw):
            if str(path).startswith(str(self.lanes)):
                raise PermissionError(13, "Permission denied", str(path))
            return real(path, *a, **kw)
        root = bridge_lanes.git_root
        for why, broken in (
                ("Permission denied", (mock.patch.object(bridge_lanes.os, "stat", denied),
                                       mock.patch.object(bridge_lanes, "on_disk", return_value=False))),
                (f"git finds no repository there, not {self.repo}",
                 (mock.patch.object(bridge_lanes, "git_root", lambda p: None if p == lane else root(p)),))):
            with self.subTest(why):
                self.logs.clear()
                for p in broken:
                    p.start()
                try:
                    self.take(turn("s2", f"more {self.repo}", turns=1))
                finally:
                    for p in broken:
                        p.stop()
                self.assertEqual((db.CHECKOUT_OF, self.parked()), ({"s2": str(self.repo)}, []))
                self.assertEqual(self.logs, [f"turn s2: cannot use its worktree {lane} ({why}); falling back to the checkout "
                                             "its task names"])
                self.finish("s2")
        self.logs.clear()
        self.take(turn("s2", f"more {self.repo}", turns=1))
        self.take(turn("s5", f"more {self.repo}", turns=1))  # never had one
        self.assertEqual(db.CHECKOUT_OF, {"s2": str(lane), "s5": str(self.repo)})
        self.assertEqual(self.logs, [])

    def test_named_worktree_already_held_queues(self):
        self.auto()
        self.take(turn("s1", f"in {self.wt['a']}"))
        self.take(turn("s2", f"in {self.wt['a']}"))
        self.assertEqual(self.parked(), ["s2"])

    def test_workspace_fallback_queues(self):
        self.auto()
        with mock.patch.object(db, "workspace_dir", return_value=self.repo):
            self.take(turn("s1", "no repo named"))
            self.take(turn("s2", "no repo named"))
        self.assertEqual((self.ids(), self.parked()), (["s1"], ["s2"]))

    def test_failed_worktree_queues_on_main(self):
        self.auto()
        self.lanes.write_text("a file where the folder should go")
        self.take(turn("s1", f"fix {self.repo}"))
        self.take(turn("s2", f"fix {self.repo}"))
        self.assertEqual((self.ids(), self.parked()), (["s1"], ["s2"]))
        self.assertEqual(db.PARKED[0]["session"]["checkout"], str(self.repo))

    def test_message_behind_the_sessions_own_auto_turn_gets_no_worktree(self):
        self.auto()
        self.take(turn("s1", f"fix {self.repo}"))
        self.take(turn("s1", f"fix {self.repo}", turns=1))
        self.assertEqual(self.parked(), ["s1"])
        self.assertFalse(self.lanes.exists())


class Note(Parallel):
    def test_note_names_checkout_peers_and_limits(self):
        n = bridge_lanes.note({"id": "s2", "repo": "/r", "checkout": "/r-wt", "peers": ["/r", "/r-b"]})
        for part in ("Your checkout: /r-wt", "/r, /r-b", "at the same time", "git gc", "git worktree prune", "branch -D"):
            self.assertIn(part, n)

    def test_automatic_worktree_note(self):
        lane = str(self.lanes / "proj" / "s2")
        n = bridge_lanes.note({"id": "s2", "repo": str(self.repo), "checkout": lane, "peers": [str(self.repo)]})
        self.assertIn(f"Another session holds {self.repo}", n)
        self.assertIn("duet/s2", n)
        self.assertIn("names its own worktree", n)

    def test_no_note_outside_git(self):
        self.assertEqual(bridge_lanes.note({"id": "s", "repo": "/ws", "checkout": "/ws"}), "")
        self.assertEqual(bridge_lanes.note({"id": "s"}), "")

    def test_start_tells_a_turn_which_checkouts_are_held(self):
        self.take(turn("s1", f"in {self.wt['a']}"))
        t = turn("s2", f"in {self.wt['b']}")
        self.take(t)
        self.assertEqual(t["session"]["peers"], [str(self.wt["a"])])


class Sweep(Parallel):
    def lane(self, sid="s2"):
        return Path(bridge_lanes.make(str(self.repo), sid, self.logs.append))

    def sweep(self, ended=("s2",), active=()):
        bridge_lanes.sweep(set(ended), set(active), self.logs.append)

    def test_clean_worktree_of_an_ended_session_goes(self):
        d = self.lane()
        self.sweep()
        self.assertFalse(d.exists())
        self.assertEqual(git(self.repo, "branch", "--list", "duet/*"), "")

    def test_open_or_running_session_keeps_it(self):
        d = self.lane()
        self.sweep(ended=())
        self.sweep(active=("s2",))
        self.assertTrue(d.exists())

    def test_uncommitted_untracked_and_ignored_files_keep_it(self):
        for name, setup in (("untracked", lambda d: (d / "new.txt").write_text("x")),
                            ("ignored", lambda d: ((d / ".gitignore").write_text("out/\n"), git(d, "add", ".gitignore"),
                                                   git(d, "commit", "-qm", "i"), git(self.repo, "merge", "-q", "duet/ignored"),
                                                   (d / "out").mkdir(), (d / "out" / "log").write_text("x")))):
            with self.subTest(name):
                d = self.lane(name)
                setup(d)
                self.sweep(ended=(name,))
                self.assertTrue(d.exists())

    def test_rebuildable_ignored_files_do_not_keep_it(self):
        (self.repo / ".gitignore").write_text(".venv/\n__pycache__/\n")
        git(self.repo, "add", ".gitignore")
        git(self.repo, "commit", "-qm", "ignore")
        d = self.lane()
        for sub in (".venv", "pkg/__pycache__"):
            (d / sub).mkdir(parents=True)
            (d / sub / "f").write_text("x")
        self.sweep()
        self.assertFalse(d.exists())

    def test_unmerged_commit_keeps_it_and_is_logged_once(self):
        d = self.lane()
        git(d, "commit", "-q", "--allow-empty", "-m", "work")
        self.sweep()
        self.sweep()
        self.assertTrue(d.exists())
        self.assertEqual(len([x for x in self.logs if "kept" in x]), 1, self.logs)

    def test_unmerged_commit_left_on_the_duet_branch_keeps_it(self):
        d = self.lane()
        git(d, "commit", "-q", "--allow-empty", "-m", "work")
        git(d, "checkout", "-q", "--detach", "HEAD~1")  # HEAD is merged, the branch is not
        self.sweep()
        self.assertTrue(d.exists())

    def test_merged_commit_goes(self):
        d = self.lane()
        git(d, "commit", "-q", "--allow-empty", "-m", "work")
        git(self.repo, "merge", "-q", "duet/s2")
        self.sweep()
        self.assertFalse(d.exists())

    def test_detached_job_still_running_there_keeps_it(self):
        d = self.lane()
        job = subprocess.Popen(["sleep", "60"], cwd=d)
        try:
            self.sweep()
            self.assertTrue(d.exists())
        finally:
            job.kill()
            job.wait()
        self.sweep()
        self.assertFalse(d.exists())

    def test_job_in_a_subfolder_keeps_it_and_the_log_names_it(self):
        d = self.lane()
        (d / "sub").mkdir()  # empty, so git does not see it
        job = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], cwd=d / "sub")
        try:
            self.sweep()
            self.assertTrue(d.exists())
            self.assertRegex(self.logs[-1], rf"processes still running there \(.*\b{job.pid}\b")
        finally:
            job.kill()
            job.wait()
        self.sweep()
        self.assertFalse(d.exists())

    def test_linux_reads_proc_and_keeps_it_when_it_cannot(self):
        proc = Path(tempfile.mkdtemp(dir=ROOT))
        for pid in (os.getpid(), 4242):
            (proc / str(pid)).mkdir()
        (proc / str(os.getpid()) / "cwd").symlink_to("/")
        d = self.lane()
        cwd = proc / "4242" / "cwd"
        readlink = os.readlink  # Windows, where this test runs too, answers \\\\?\\C:\\...
        with mock.patch.object(bridge_lanes, "sys", SimpleNamespace(platform="linux")), \
                mock.patch.object(bridge_lanes, "PROC", proc), \
                mock.patch.object(bridge_lanes.os, "readlink", lambda p: readlink(p).removeprefix("\\\\?\\")):
            cwd.symlink_to(d / "sub")
            self.assertEqual(bridge_lanes._in_use(d), "4242")
            self.sweep()
            self.assertTrue(d.exists())
            for bad in (proc / "missing", ROOT):  # no /proc, or one that does not even list this process
                with mock.patch.object(bridge_lanes, "PROC", bad):
                    self.assertIn("unknown", bridge_lanes._in_use(d))
            cwd.unlink()
            cwd.symlink_to(f"{d}-other")
            self.sweep()
            self.assertFalse(d.exists())

    def test_settle_ended_sweeps(self):
        d = self.lane()
        with mock.patch.object(db, "ended_sessions", return_value={"s2"}):
            db.settle_ended({})
        self.assertFalse(d.exists())


class Memory(Parallel):
    def test_hold_only_when_low_and_work_runs(self):
        work = {Done(): ("work", "w")}
        with mock.patch.object(bridge_lanes, "free_pct", return_value=8):
            self.assertTrue(db.memory_hold(work))
            self.assertFalse(db.memory_hold({Done(): ("read", "r")}))  # never holds the only work turn back
        for v in (40, None):  # plenty, or unknown (not macOS)
            with mock.patch.object(bridge_lanes, "free_pct", return_value=v):
                self.assertFalse(db.memory_hold(work))

    def test_hold_is_logged_on_change_only(self):
        work = {Done(): ("work", "w")}
        with mock.patch.object(bridge_lanes, "free_pct", side_effect=[8, 7, 40, 41]):
            for _ in range(4):
                db.memory_hold(work)
        self.assertEqual(len([x for x in self.logs if "memory" in x]), 2, self.logs)

    def test_hold_stops_work_claims_not_reads(self):
        b = db.work_body({Done(): ("work", "w")}, 12, 10, hold=True)
        self.assertEqual((b["turns"], b["jobs"], b["work_turns"]), (True, True, False))
        self.assertEqual(b["slots"]["work_max"], 10)

    def test_free_pct_reads_this_mac(self):
        v = bridge_lanes.free_pct()
        self.assertTrue(v is None or 0 <= v <= 100)


if __name__ == "__main__":
    import unittest
    unittest.main()
