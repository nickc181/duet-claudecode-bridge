"""An approval counts for the turn whose message carries it, first or follow-up, and for no other turn.

Runs the real run_turn, launch_bg and wait_bg against a stand-in `claude` that keeps launch options the way Claude Code
2.1.354 does: a session keeps its saved flags, flags on --resume start a copy, and the recorded system prompt is reused
whatever a later launch passes, unless --system-prompt-snapshot is off.

Run: python3 -m unittest discover -s mac/tests -v
"""
import json
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

from test_bridge import db
from test_signed_approval import CASES, NOW, Base, cfg, session
from test_work_workspaces import flag_values

import bridge_signed_approval as sa

COUNTS, NONE = "Counting this turn", "No approval counts this turn"
REAL_RUN = subprocess.run     # the tests replace it
SCOPE = "Bash(gh release create v1.0.0)"
TEXT = 'OWNER-APPROVAL\nsource: cmsg_0123456789\naction: push feat/y\nquote: "yes push feat/y"'


class FakeClaude:
    """The parts of the CLI launch_bg and wait_bg use. turns: what each turn's model really got."""

    def __init__(self, projects: Path):
        self.dir, self.rows, self.turns = projects / "p", {}, []
        self.dir.mkdir()

    def file(self, sid):
        return self.dir / f"{sid}.jsonl"

    def run(self, cmd, **kw):
        out = ""
        if "--bg" in cmd:
            out = self.bg(cmd[2:cmd.index("--")], cmd[-1])
        elif cmd[1] == "agents":
            out = json.dumps(list(self.rows.values()))
        elif cmd[1] == "stop":
            self.row(cmd[2])["pid"] = None
        elif cmd[1] == "rm":
            del self.rows[self.row(cmd[2])["sessionId"]]
        return subprocess.CompletedProcess(cmd, 0, out, "")

    def row(self, short):
        return next(r for r in self.rows.values() if r["id"] == short)

    def bg(self, args, prompt):
        old, flags = (args[1], args[2:]) if args[0] == "--resume" else (None, args)
        history = self.file(old).read_text(encoding="utf-8") if old else ""
        sid = old
        if not old or (flags and old in self.rows):
            sid = str(uuid.uuid4())
        flags = flags or self.rows[old]["flags"]
        given = flags[flags.index("--append-system-prompt") + 1]
        recorded = [json.loads(x)["prompt"] for x in history.splitlines() if '"snapshot"' in x]
        off = "--system-prompt-snapshot" in flags and flags[flags.index("--system-prompt-snapshot") + 1] == "off"
        system = given if off or not recorded else recorded[-1]
        if not off and not recorded:
            history += json.dumps({"type": "snapshot", "prompt": system}) + "\n"
        n = len(self.turns) + 1
        self.turns.append({"sid": sid, "system": system, "allowed": flag_values(flags, "--allowedTools"), "prompt": prompt})
        self.file(sid).write_text(history + json.dumps({"type": "user", "message": {"content": prompt}}) + "\n" + json.dumps(
            {"type": "assistant", "message": {"content": [{"type": "text", "text": f"answer {n}"}]}}) + "\n")
        self.rows[sid] = {"id": sid[:8], "sessionId": sid, "kind": "background", "status": "idle", "state": "done",
                          "pid": 4242, "flags": flags, "name": "n"}
        return f"backgrounded · {sid[:8]}"


class FollowUp(Base):
    def setUp(self):
        super().setUp()
        projects = Path(tempfile.mkdtemp(prefix="approval-followup-test-"))
        self.claude = FakeClaude(projects)
        for f in (db.BG_MAP, db.BG_APPROVALS, db.INFLIGHT):
            f.unlink(missing_ok=True)
            self.addCleanup(f.unlink, missing_ok=True)
        self.clock = NOW
        for p in (mock.patch.object(db.subprocess, "run", side_effect=self.claude.run),
                  mock.patch.object(db, "PROJECTS", projects), mock.patch.object(db, "BG_POLL_SECS", 0),
                  mock.patch.object(db, "alive", return_value=False),
                  mock.patch.object(db, "workspace_dir", return_value=Path("/tmp")),
                  mock.patch.object(db.bridge_continue, "rules", return_value=""),
                  mock.patch.object(db.bridge_continue, "prompt", return_value="auto"),
                  mock.patch.object(db.bridge_lanes, "note", return_value=""),
                  mock.patch.object(sa.time, "time", side_effect=lambda: self.clock)):
            p.start()
            self.addCleanup(p.stop)

    def go(self, *msgs, n=1, sid=None, claude_id="c1", mode="work", auto=None, approval_mode="both"):
        """One turn; returns what the model got, after checking the runner delivered this turn's own answer."""
        s = {**session("example", sid, mode), "claude_id": claude_id, "turns": n}
        with mock.patch.dict(db.CFG, cfg(approval_mode), clear=True):
            ok, reply, _ = db.run_turn(s, list(msgs), auto)
        self.assertEqual((ok, reply), (True, f"answer {len(self.claude.turns)}"))
        return self.claude.turns[-1]

    def plain(self, mid="msg-plain", body="next step"):
        return {"id": mid, "body": body}

    def signed(self, name="ok_scope", **over):
        ctx = CASES[name]["ctx"]
        return {"id": ctx["mid"], "body": "go", "approval_token": CASES[name]["token"], "approval_quote": ctx["quote"], **over}

    def assertCounts(self, got):
        self.assertIn(COUNTS, got["system"])
        self.assertNotIn(NONE, got["system"])

    def assertNothingCounts(self, got):
        self.assertNotIn(COUNTS, got["system"])
        self.assertNotIn(SCOPE, got["allowed"])

    def test_signed_on_the_first_turn(self):
        got = self.go(self.signed(), n=0)
        self.assertCounts(got)
        self.assertIn(SCOPE, got["allowed"])

    def test_signed_on_a_follow_up_turn(self):
        self.assertNothingCounts(self.go(self.plain(), n=0))
        got = self.go(self.signed())
        self.assertCounts(got)
        self.assertIn("- signed approval cmsg_0123456789abcdefXYZ: action: push feat/x and open a PR", got["system"])
        self.assertIn(SCOPE, got["allowed"])

    def test_text_block_on_the_first_turn(self):
        self.assertCounts(self.go(self.plain(body=TEXT), n=0))

    def test_text_block_on_a_follow_up_turn(self):
        for mode in ("both", None):
            with self.subTest(mode=mode):
                self.go(self.plain(), n=0, claude_id=f"c-{mode}", approval_mode=mode)
                got = self.go(self.plain(body=TEXT), claude_id=f"c-{mode}", approval_mode=mode)
                self.assertIn('action: push feat/y | quote: "yes push feat/y"', got["system"])
                self.assertNotIn("No OWNER-APPROVAL block was logged", got["system"])

    def test_first_turn_approval_does_not_carry_over(self):
        self.go(self.signed(), n=0)
        for _ in range(2):
            self.assertNothingCounts(self.go(self.plain()))

    def test_follow_up_approval_does_not_carry_over(self):
        self.go(self.plain(), n=0)
        self.go(self.signed())
        for _ in range(2):
            self.assertNothingCounts(self.go(self.plain()))

    def test_does_not_carry_into_an_auto_turn(self):
        self.go(self.signed(), n=0)
        self.assertNothingCounts(self.go(auto={"n": 1, "cap": 3}))

    def test_does_not_carry_over_when_the_row_was_closed(self):
        """close_done_sessions removes a quiet session's row; the next resume passes flags, and the recorded prompt of an
        approval turn must not come back."""
        self.go(self.signed(), n=0)
        self.go(self.plain())
        self.claude.rows.clear()
        self.assertNothingCounts(self.go(self.plain()))

    def test_does_not_carry_over_when_the_runner_died_after_the_launch(self):
        self.go(self.plain(), n=0)
        real = db.remember_approvals

        def die(claude_id, key, **kw):
            if key:
                raise SystemExit
            real(claude_id, key, **kw)
        with mock.patch.object(db, "remember_approvals", side_effect=die), self.assertRaises(SystemExit):
            self.go(self.signed())
        self.assertNothingCounts(self.go(self.plain()))

    def test_session_from_before_the_fix_is_refreshed_once(self):
        self.go(self.signed(), n=0)
        db.BG_APPROVALS.unlink()
        self.assertNothingCounts(self.go(self.plain()))
        sid = self.claude.turns[-1]["sid"]
        self.assertEqual(self.go(self.plain())["sid"], sid)

    def test_not_in_another_session(self):
        self.go(self.plain(), n=0, sid="ses-other", claude_id="c2")
        got = self.go(self.signed(), sid="ses-other", claude_id="c2")
        self.assertNothingCounts(got)
        self.assertIn("session mismatch", got["system"])

    def test_not_on_another_message(self):
        self.go(self.plain(), n=0)
        got = self.go(self.signed(id="msg-test-other"))
        self.assertNothingCounts(got)
        self.assertIn("message mismatch", got["system"])

    def test_replayed_token_is_rejected(self):
        self.go(self.plain(), n=0)
        self.assertCounts(self.go(self.signed()))
        got = self.go(self.signed())
        self.assertNothingCounts(got)
        self.assertIn("nonce reused", got["system"])

    def test_expired_token_is_rejected(self):
        self.go(self.plain(), n=0)
        self.clock = NOW + 7200
        got = self.go(self.signed())
        self.assertNothingCounts(got)
        self.assertIn("): expired", got["system"])

    def test_plain_turns_never_make_a_copy(self):
        sids = {self.go(self.plain(), n=n)["sid"] for n in range(4)}
        self.assertEqual(len(sids), 1)
        self.assertEqual(len(self.claude.rows), 1)

    def test_read_turns_are_left_alone(self):
        self.go(self.plain(), n=0, mode="read")
        self.go(self.signed(), mode="read")
        self.assertEqual(len(self.claude.rows), 1)
        self.assertFalse(db.BG_APPROVALS.exists())

    def without_the_option(self, help_text="  --resume"):
        real = self.claude.run

        def run(cmd, **kw):
            return subprocess.CompletedProcess(cmd, 0, help_text, "") if cmd[1:] == ["--help"] else real(cmd, **kw)
        return mock.patch.object(db.subprocess, "run", side_effect=run)

    def test_the_option_is_found_in_the_help(self):
        for rc, text, want in ((0, "  --system-prompt-snapshot <on|off>  Record", True), (0, "  --resume", False), (1, "", True)):
            with mock.patch.object(db.subprocess, "run", return_value=subprocess.CompletedProcess([], rc, text, "")):
                self.assertEqual(db.snapshot_supported(), want)
        # Nothing readable is "cannot tell", not "missing".
        for text in (None, "", "\ufffd\ufffd\ufffd", "\x00-\x00-\x00r\x00e\x00s\x00u\x00m\x00e"):
            with mock.patch.object(db.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, text, "")):
                self.assertTrue(db.snapshot_supported(), repr(text))
        for e in (FileNotFoundError(), subprocess.TimeoutExpired("claude", 30),
                  UnicodeDecodeError("cp932", b"\x94", 0, 1, "illegal multibyte sequence")):
            with mock.patch.object(db.subprocess, "run", side_effect=e):
                self.assertTrue(db.snapshot_supported())

    def test_the_help_is_read_as_utf_8_whatever_the_computer_uses(self):
        """A stand-in claude prints UTF-8 that cp932 cannot decode, and the runner's own code page is cp932."""
        for option, want in (("--system-prompt-snapshot", True), ("", False)):
            code = f"import sys; sys.stdout.buffer.write('--resume \u2014 \u201cx\u201d {option}'.encode())"

            def run(cmd, **kw):
                return REAL_RUN([sys.executable, "-c", code], **{"encoding": "cp932", **kw})
            with mock.patch.object(db.subprocess, "run", side_effect=run):
                self.assertEqual(db.snapshot_supported(), want)

    def test_serve_checks_at_start_and_logs_one_clear_error(self):
        class Stop(Exception):
            pass
        for ok, n in ((False, 1), (True, 0)):
            with mock.patch.object(db, "URL", "http://localhost"), mock.patch.object(db, "hold_runner_lock", return_value=True), \
                    mock.patch.object(db, "snapshot_supported", return_value=ok), mock.patch.object(db, "SNAPSHOT_OK", [True]) as state, \
                    mock.patch.object(db.threading, "Thread"), mock.patch.object(db, "reconcile", side_effect=Stop), \
                    mock.patch.object(db, "log") as log, self.assertRaises(Stop):
                db.cmd_serve(None)
            self.assertEqual(state, [ok])
            self.assertEqual(sum("ERROR" in c.args[0] and "--system-prompt-snapshot" in c.args[0] for c in log.call_args_list), n)

    def test_without_the_option_a_follow_up_that_needs_it_is_refused(self):
        s = {**session("example"), "claude_id": "c1", "turns": 1}
        with mock.patch.object(db, "SNAPSHOT_OK", [False]), mock.patch.dict(db.CFG, cfg("both"), clear=True):
            with self.without_the_option():
                self.go(self.plain(), n=0)
                self.go(self.plain())                               # no approval before or now: nothing to change
                ok, reply, _ = db.run_turn(s, [self.signed()])
                self.assertFalse(ok)
                self.assertIn("has no --system-prompt-snapshot option", reply)
                self.assertEqual(len(self.claude.turns), 2, "nothing was launched")
                self.assertEqual({r["pid"] for r in self.claude.rows.values()}, {4242}, "the session was not stopped")
                self.go(self.plain())                               # and the session still works
            with self.without_the_option("  --system-prompt-snapshot <on|off>"):       # updated, no restart
                self.assertCounts(self.go(self.plain(body=TEXT)))

    def test_without_the_option_a_closed_session_is_refused_with_a_reason_that_fits(self):
        s = {**session("example"), "claude_id": "c1", "turns": 1}
        with mock.patch.object(db, "SNAPSHOT_OK", [False]), mock.patch.dict(db.CFG, cfg("both"), clear=True), \
                self.without_the_option():
            self.go(self.plain(), n=0)
            self.claude.rows.clear()
            ok, reply, _ = db.run_turn(s, [self.plain()])
            self.assertFalse(ok)
            self.assertIn("was closed", reply)

    def test_without_the_option_a_first_turn_approval_does_not_carry_over(self):
        s = {**session("example"), "claude_id": "c1", "turns": 1}
        with mock.patch.object(db, "SNAPSHOT_OK", [False]), mock.patch.dict(db.CFG, cfg("both"), clear=True), \
                self.without_the_option():
            self.assertCounts(self.go(self.signed(), n=0))
            self.assertFalse(db.run_turn(s, [self.plain()])[0])
            self.assertEqual(len(self.claude.turns), 1)

    def test_replaced_sessions_close_with_the_live_one(self):
        self.go(self.plain(), n=0)
        self.go(self.signed())
        self.go(self.plain())
        self.assertEqual(len(self.claude.rows), 3)
        ended = {"sessions": []}
        with mock.patch.object(db, "call", side_effect=lambda *a: ended), mock.patch.dict(db.CFG, {"bg_idle_hours": 8}):
            with mock.patch.object(db.time, "time", side_effect=__import__("time").time):
                db.close_done_sessions()
                self.assertEqual(len(self.claude.rows), 3)      # the live one is not quiet yet
                ended["sessions"] = [{"claude_id": "c1", "status": "ended"}]
                db.close_done_sessions()
        self.assertEqual(self.claude.rows, {})
        self.assertNotIn("c1", db.bg_approvals())

    def test_checkout_still_comes_from_the_first_message(self):
        """A copy of a compacted conversation may not hold the first prompt, so the original's is read."""
        self.go(self.plain(body="work in ~/first"), n=0)
        self.go(self.signed())
        self.claude.file(self.claude.turns[-1]["sid"]).write_text("")
        s = {**session("example"), "claude_id": "c1"}
        with mock.patch.object(db, "place", side_effect=lambda text, _: text):
            self.assertIn("work in ~/first", db.turn_place({"session": s, "messages": [self.plain()]}))


if __name__ == "__main__":
    unittest.main()
