"""Tests for re-attach after a restart when the turn's deadline has already passed (bridge_recover.reattach).

Run: python3 -m unittest discover -s mac/tests -v
"""
import json
import time
import unittest
from pathlib import Path
from unittest import mock

from test_bridge import TMP, db

import bridge_continue as bc


def entry(deadline_offset: float, auto=None) -> dict:
    s = {"id": "ses-r", "claude_id": "c-r", "name": "R", "workspace": "sandboxed", "mode": "read", "turns": 4}
    return {"session_id": "ses-r", "claude_id": "c-r", "mode": "read", "name": "R", "sid": "bg-r", "offset": 7,
            "started": time.time() - 4000, "deadline": time.time() + deadline_offset, "timeout": 3600,
            "label": "turn ses-r #5", "session": s, "auto": auto}


class Reattach(unittest.TestCase):
    def setUp(self):
        for f in (db.INFLIGHT, bc.CONFIG, bc.STATE, db.REPORTS_FILE):
            f.unlink(missing_ok=True)
        self.posts = []
        self.agent = {"status": "idle", "state": "working", "pid": 1}
        self.answer = "Here is the answer.\nBRIDGE-STATE: done"
        self.waited = []

        def call(method, path, body=None):
            self.posts.append((path, body))
            return {}

        def wait_bg(*a):
            self.waited.append(a)
            return -1, "", "stopped after 3600 seconds"  # what wait_bg returns once the deadline is past

        for p in (mock.patch.object(db, "call", side_effect=call),
                  mock.patch.object(db, "wait_bg", side_effect=wait_bg),
                  mock.patch.object(db, "find_agent", side_effect=lambda sid: self.agent),
                  mock.patch.object(db, "transcript", side_effect=lambda sid: TMP / "t.jsonl"),
                  mock.patch.object(db, "final_text", side_effect=lambda path, off: self.answer),
                  mock.patch.object(db, "conversation_exists", return_value=True)):
            p.start()
            self.addCleanup(p.stop)

    def finishes(self):
        return [b for p, b in self.posts if p == "turns/ses-r/finish"]

    def reports(self):
        return [b["title"] for p, b in self.posts if p == "reports"]

    def test_answer_written_past_deadline_is_delivered(self):
        e = entry(-3000)  # docs #5: deadline 17:53, re-attached 18:44
        db.ledger_put("ses-r", e)
        db.reattach("ses-r", e)
        self.assertEqual(self.waited, [])  # no wait, no stop, no timeout
        self.assertEqual(self.finishes(), [{"ok": True, "reply": self.answer, "started": True}])
        self.assertEqual(self.reports(), ["R — done"])  # the usual BRIDGE-STATE report
        self.assertEqual(db.ledger(), {})

    def test_no_answer_past_deadline_is_a_timeout_as_before(self):
        self.answer = ""
        db.reattach("ses-r", entry(-3000))
        self.assertEqual(len(self.waited), 1)
        self.assertEqual(self.finishes(), [{"ok": False, "started": True,
                                            "reply": "The run went longer than 3600 seconds and was stopped."}])

    def test_busy_past_deadline_is_a_timeout_as_before(self):
        self.agent = {"status": "busy", "state": "working", "pid": 1}  # still running past its deadline
        db.reattach("ses-r", entry(-10))
        self.assertEqual(len(self.waited), 1)
        self.assertFalse(self.finishes()[0]["ok"])

    def test_within_deadline_path_unchanged(self):
        with mock.patch.object(db, "wait_bg", return_value=(0, "fresh answer", "")) as wb:
            db.reattach("ses-r", entry(+600))
        wb.assert_called_once()
        self.assertEqual(wb.call_args.args[:2], ("bg-r", 7))  # the normal wait, from the turn's offset
        self.assertEqual(self.finishes(), [{"ok": True, "reply": "fresh answer", "started": True}])

    def test_recovered_continue_line_is_honored(self):
        bc.CONFIG.write_text('[sessions."ses-r"]\n')
        self.answer = "Did step A.\nCONTINUE: do step B"
        with mock.patch.object(bc, "now", lambda: bc.datetime(2026, 12, 7, 9, 0, tzinfo=bc.CT)):
            db.reattach("ses-r", entry(-3000))
            self.assertEqual(bc.pending_turns()[0]["auto"]["prompt"], "do step B")

    def test_recovered_auto_turn_finishes_as_auto(self):
        e = entry(-3000, auto={"prompt": "step B", "n": 3, "cap": 24})
        db.ledger_put("ses-r#auto", e)
        db.reattach("ses-r#auto", e)
        self.assertEqual(self.finishes(), [])  # never a Worker turn
        msgs = [b["body"] for p, b in self.posts if p == "sessions/ses-r/messages"]
        self.assertTrue(msgs[0].startswith("[auto-turn 3/24] Step: step B\n\nHere is the answer."))
        self.assertEqual(db.ledger(), {})
        self.assertIn("R — auto-turn 3/24 — done", self.reports() + [
            r["title"] for r in json.loads(Path(db.REPORTS_FILE).read_text(encoding="utf-8")).get("pending", {}).values()])


if __name__ == "__main__":
    unittest.main()
