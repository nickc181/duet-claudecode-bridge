"""Tests for the end-of-turn BRIDGE-STATE line and its one-per-turn durable report.

Run: python3 -m unittest discover -s mac/tests -v
"""
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TMP = Path(tempfile.mkdtemp(prefix="duet-state-test-"))
(TMP / "config.toml").write_text(f'log_file = "{(TMP / "test.log").as_posix()}"\n')
os.environ["DUET_BRIDGE_CONFIG"] = str(TMP / "config.toml")
_spec = importlib.util.spec_from_file_location("duet_bridge_state_t", Path(__file__).resolve().parents[1] / "duet-bridge.py")
db = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(db)
bs = db.bridge_state


class Parse(unittest.TestCase):
    def test_each_valid_state(self):
        for s in bs.STATES:
            self.assertEqual(bs.parse_state(f"All set.\n\nBRIDGE-STATE: {s}"), s)

    def test_no_line_is_plain_progress(self):
        self.assertIsNone(bs.parse_state("Half way there. Next I run the tests."))
        self.assertIsNone(bs.parse_state(""))

    def test_junk_is_ignored(self):
        for line in ("BRIDGE-STATE: finished", "BRIDGE-STATE: done!", "BRIDGE-STATE: done because tests pass",
                     "BRIDGE-STATE:done", "BRIDGE-STATE:  done", "**BRIDGE-STATE: done**", "`BRIDGE-STATE: done`",
                     "State: BRIDGE-STATE: done", "BRIDGE-STATE: needs money", "BRIDGE STATE: done"):
            self.assertIsNone(bs.parse_state(f"text\n{line}"), line)

    def test_case_matters(self):
        self.assertIsNone(bs.parse_state("bridge-state: done"))
        self.assertIsNone(bs.parse_state("BRIDGE-STATE: Done"))

    def test_surrounding_spaces_and_crlf_are_fine(self):
        self.assertEqual(bs.parse_state("x\r\n   BRIDGE-STATE: blocked  \r\n"), "blocked")

    def test_last_matching_line_wins(self):
        self.assertEqual(bs.parse_state("BRIDGE-STATE: blocked\nthen fixed it\nBRIDGE-STATE: done"), "done")

    def test_line_not_last_still_counts_and_junk_after_it_does_not_override(self):
        self.assertEqual(bs.parse_state("BRIDGE-STATE: needs-approval\n\nThanks!"), "needs-approval")
        self.assertEqual(bs.parse_state("BRIDGE-STATE: needs-secret\nBRIDGE-STATE: bogus"), "needs-secret")

    def test_inline_mention_is_not_a_state(self):
        self.assertIsNone(bs.parse_state("I will end with BRIDGE-STATE: done when finished."))


class Rules(unittest.TestCase):
    def test_every_session_kind_gets_the_rule(self):
        for s in bs.STATES:
            self.assertIn(f"\nBRIDGE-STATE: {s}\n", db.SHARED_RULES + "\n")
        for rules in (db.JOB_RULES, db.WORK_RULES):
            self.assertTrue(rules.startswith(db.SHARED_RULES))
        self.assertIn(db.SHARED_RULES, " ".join(db.read_only_flags(db.JOB_RULES)))
        self.assertIn(db.SHARED_RULES, " ".join(db.work_flags()))
        self.assertIn("plain progress adds no such line", db.SHARED_RULES)


class Reports(unittest.TestCase):
    def setUp(self):
        d = Path(tempfile.mkdtemp(dir=TMP))
        self.reports = d / "reports.json"
        self.p = [mock.patch.object(db, "REPORTS_FILE", self.reports), mock.patch.object(db, "INFLIGHT", d / "inflight.json")]
        for p in self.p:
            p.start()
        db.ledger_put("ses-1", {"session_id": "ses-1", "claude_id": "c1", "mode": "work", "name": "Site A-01",
                                "sid": "bg-1", "offset": 42, "started": 0, "deadline": 9e9, "timeout": 60, "label": "t"})

    def tearDown(self):
        for p in self.p:
            p.stop()

    def posted(self, call):
        return [c.args[2] for c in call.call_args_list if c.args[:2] == ("POST", "reports")]

    def test_finish_posts_one_report_with_name_state_and_body(self):
        reply = "Shipped.\nBRIDGE-STATE: done"
        with mock.patch.object(db, "call") as call:
            db.finish_turn("ses-1", True, reply, True, "Site A-01")
        self.assertEqual(self.posted(call), [{"title": "Site A-01 — done", "body": reply, "sender": "duet-bridge"}])
        finish = [c for c in call.call_args_list if c.args[1] == "turns/ses-1/finish"]
        self.assertEqual(finish[0].args[2]["reply"], reply, "the to_duet end-of-turn message is unchanged")

    def test_no_line_no_report_and_failed_turn_no_report(self):
        with mock.patch.object(db, "call") as call:
            db.finish_turn("ses-1", True, "Still working on it.", True, "x")
            db.ledger_put("ses-1", {"sid": "bg-2", "offset": 1})
            db.finish_turn("ses-1", False, "error text\nBRIDGE-STATE: done", True, "x")
        self.assertEqual(self.posted(call), [])

    def test_resume_after_restart_never_posts_twice(self):
        reply = "Need the key.\nBRIDGE-STATE: needs-secret"
        entry = db.ledger()["ses-1"]
        # Crash after the report went out but before the turn finish reached the Worker: the ledger entry stays.
        with mock.patch.object(db, "call", side_effect=[{}, OSError("crash before finish")]) as call:
            db.queue_state_report("ses-1", True, reply, "Site A-01")
            db.flush_reports()
            with self.assertRaises(OSError):
                db.call("POST", "turns/ses-1/finish", {})
        self.assertEqual(len(self.posted(call)), 1)
        # The restarted runner re-finishes the same turn (reconcile/reattach): same key, no second report.
        with mock.patch.object(db, "call") as call2, \
             mock.patch.object(db, "wait_bg", return_value=(0, reply, "")), \
             mock.patch.object(db, "conversation_exists", return_value=True):
            db.reattach("ses-1", entry)
            db.flush_reports()
        self.assertIn(mock.call("POST", "turns/ses-1/finish", mock.ANY), call2.call_args_list)
        self.assertEqual(self.posted(call2), [])
        self.assertEqual(json.loads(self.reports.read_text(encoding="utf-8"))["pending"], {})

    def test_title_falls_back_to_the_ledger_name_on_resume(self):
        with mock.patch.object(db, "call") as call:
            db.finish_turn("ses-1", True, "BRIDGE-STATE: blocked", True)
        self.assertEqual(self.posted(call)[0]["title"], "Site A-01 — blocked")

    def test_report_failure_never_breaks_the_turn_and_retries_next_poll(self):
        def flaky(method, path, body=None):
            if path == "reports":
                raise OSError("worker down")
            return {}
        with mock.patch.object(db, "call", side_effect=flaky) as call:
            db.finish_turn("ses-1", True, "Done.\nBRIDGE-STATE: done", True, "Site A-01")
        self.assertIn(mock.call("POST", "turns/ses-1/finish", mock.ANY), call.call_args_list)
        self.assertNotIn("ses-1", db.ledger(), "the turn finished normally")
        self.assertEqual(len(json.loads(self.reports.read_text(encoding="utf-8"))["pending"]), 1)
        with mock.patch.object(db, "call") as call:
            db.flush_reports()  # the next poll
            db.flush_reports()
        self.assertEqual(len(self.posted(call)), 1)

    def test_a_broken_outbox_file_never_breaks_the_turn(self):
        self.reports.write_text("{not json")
        with mock.patch.object(db, "call") as call, mock.patch.object(db.bridge_state, "_save", side_effect=OSError("disk")):
            db.finish_turn("ses-1", True, "BRIDGE-STATE: done", True, "x")
        self.assertIn(mock.call("POST", "turns/ses-1/finish", mock.ANY), call.call_args_list)

    def test_two_turns_of_one_session_each_get_a_report(self):
        with mock.patch.object(db, "call") as call:
            db.finish_turn("ses-1", True, "BRIDGE-STATE: done", True, "S")
            db.ledger_put("ses-1", {"sid": "bg-1", "offset": 99})  # the next turn, same reply text
            db.finish_turn("ses-1", True, "BRIDGE-STATE: done", True, "S")
        self.assertEqual(len(self.posted(call)), 2)


if __name__ == "__main__":
    unittest.main()
