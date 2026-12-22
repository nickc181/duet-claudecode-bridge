"""Signed approvals: ed25519_verify.py against RFC 8032 and hostile inputs, token spec v1 checks with
WebCrypto-signed fixture tokens (fixtures/make_signed_tokens.mjs, throwaway key), approval_mode text/signed/both,
single use, scope for one turn only, deny beats scope, the text-mode hashes.

Run: python3 -m unittest discover -s mac/tests -v
"""
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_bridge import db
from test_policy import HASHES, WORKSPACES, cli, compiled
from test_work_workspaces import flag_values

import bridge_approval
import bridge_signed_approval as sa
import ed25519_verify as ed

FIX = Path(__file__).resolve().parent / "fixtures"
RFC = json.loads((FIX / "rfc8032_ed25519.json").read_text(encoding="utf-8"))["vectors"]
TOK = json.loads((FIX / "signed_tokens.json").read_text(encoding="utf-8"))
CASES = {c["name"]: c for c in TOK["cases"]}
NOW = TOK["now"]
KID, PUB = TOK["kid"], TOK["public_key"]


def cfg(mode: str | None = "both", **work_default) -> dict:
    c = {"model": "opus", "workspaces": {w: "/tmp" for w in WORKSPACES}, **json.loads(json.dumps(compiled()))}
    c["work_default"]["approval_public_keys"] = {KID: PUB}
    c["work_default"].pop("approval_mode", None)    # mode=None: text, whatever the live policy says
    if mode:
        c["work_default"]["approval_mode"] = mode
    c["work_default"].update(work_default)
    return c


def session(ws: str, sid: str | None = None, mode: str = "work") -> dict:
    return {"id": sid or f"ses-test-{ws}", "claude_id": "c1", "name": "n", "workspace": ws, "mode": mode, "turns": 1}


class Base(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp(prefix="signed-approval-test-"))
        self.log = tmp / "approvals.jsonl"
        for p in (mock.patch.object(sa, "NONCE_STORE", tmp / "nonces.jsonl"),
                  mock.patch.object(bridge_approval, "APPROVALS_LOG", self.log),
                  mock.patch.dict(os.environ, {"DUET_BRIDGE_TEST": "1"})):
            p.start()
            self.addCleanup(p.stop)

    def lines(self) -> list[dict]:
        return [json.loads(x) for x in self.log.read_text(encoding="utf-8").splitlines()] if self.log.exists() else []

    def profile(self, ws: str, c: dict | None = None) -> dict:
        with mock.patch.dict(db.CFG, c or cfg(), clear=True):
            return db.work_profile(ws)

    def check(self, case: dict, c: dict | None = None, work: bool = True, now: int = NOW, **over):
        ctx = case["ctx"]
        kw = dict(quote=ctx["quote"], session_id=ctx["sid"], workspace=ctx["ws"], message_id=ctx["mid"],
                  profile=self.profile(ctx["ws"], c), work=work, now=now)
        kw.update(over)
        with mock.patch.dict(db.CFG, c or cfg(), clear=True):
            return sa.check(case["token"], **kw)

    def reason(self, case: dict, **kw) -> str:
        try:
            self.check(case, **kw)
        except sa.Reject as r:
            return r.reason
        return "ok"


class Ed25519(unittest.TestCase):
    def test_every_rfc8032_vector(self):
        self.assertEqual([v["name"] for v in RFC], ["TEST 1", "TEST 2", "TEST 3", "TEST 1024", "TEST SHA(abc)"])
        for v in RFC:
            self.assertTrue(ed.verify(bytes.fromhex(v["public"]), bytes.fromhex(v["message"]), bytes.fromhex(v["signature"])),
                            v["name"])

    def flip(self, b: bytes, i: int) -> bytes:
        return b[:i] + bytes([b[i] ^ 1]) + b[i + 1:]

    def test_flipped_bits(self):
        for v in RFC:
            pk, msg, sig = (bytes.fromhex(v[k]) for k in ("public", "message", "signature"))
            for i in (0, 31, 32, 63):
                self.assertFalse(ed.verify(pk, msg, self.flip(sig, i)), f"{v['name']} sig byte {i}")
            if msg:
                self.assertFalse(ed.verify(pk, self.flip(msg, 0), sig), f"{v['name']} msg")
            self.assertFalse(ed.verify(pk, msg + b"x", sig), f"{v['name']} msg + byte")
            self.assertFalse(ed.verify(self.flip(pk, 0), msg, sig), f"{v['name']} key")

    def test_wrong_key(self):
        a, b = RFC[0], RFC[1]
        self.assertFalse(ed.verify(bytes.fromhex(b["public"]), bytes.fromhex(a["message"]), bytes.fromhex(a["signature"])))

    def test_non_canonical_s(self):
        v = RFC[0]
        sig = bytes.fromhex(v["signature"])
        s = int.from_bytes(sig[32:], "little")
        bad = sig[:32] + (s + ed.L).to_bytes(32, "little")   # the same s mod L: plain reference code would accept it
        self.assertFalse(ed.verify(bytes.fromhex(v["public"]), bytes.fromhex(v["message"]), bad))
        self.assertFalse(ed.verify(bytes.fromhex(v["public"]), bytes.fromhex(v["message"]),
                                   sig[:32] + ed.L.to_bytes(32, "little")))

    def test_wrong_lengths_and_types(self):
        v = RFC[0]
        pk, sig = bytes.fromhex(v["public"]), bytes.fromhex(v["signature"])
        self.assertFalse(ed.verify(pk[:31], b"", sig))
        self.assertFalse(ed.verify(pk + b"\0", b"", sig))
        self.assertFalse(ed.verify(pk, b"", sig[:63]))
        self.assertFalse(ed.verify(pk, b"", sig + b"\0"))
        self.assertFalse(ed.verify(pk.hex(), b"", sig))

    def test_small_order_key_forges_nothing(self):
        identity = (1).to_bytes(32, "little")
        # A = identity, R = identity, S = 0 satisfies [S]B = R + [h]A for EVERY message: the reference accepts it.
        for msg in (b"", b"anything"):
            self.assertFalse(ed.verify(identity, msg, identity + bytes(32)))
        order2 = (ed.p - 1).to_bytes(32, "little")             # (0, -1)
        self.assertFalse(ed.verify(order2, b"x", identity + bytes(32)))
        self.assertTrue(ed._small_order(ed._decompress(identity)))
        self.assertTrue(ed._small_order(ed._decompress(order2)))

    def test_non_canonical_key_encodings(self):
        v = RFC[0]
        sig = bytes.fromhex(v["signature"])
        y_ge_p = (ed.p + 1).to_bytes(32, "little")                       # y >= p
        x0_sign = ((1 << 255) | 1).to_bytes(32, "little")               # x = 0 with the sign bit set
        for enc in (y_ge_p, x0_sign):
            self.assertIsNone(ed._decompress(enc))
            self.assertFalse(ed.verify(enc, b"", sig))


class Fixtures(Base):
    def test_webcrypto_tokens_verify_here(self):
        part, sig = CASES["ok"]["token"].split(".")
        self.assertTrue(ed.verify(sa.unb64u(PUB, "key"), (sa.DOMAIN + part).encode(), sa.unb64u(sig, "sig")))

    def test_every_fixture_case(self):
        for name, case in CASES.items():
            got = self.reason(case)
            self.assertEqual(got, case["expect"], name)


class RejectReasons(Base):
    ok = CASES["ok"]

    def test_context(self):
        self.assertEqual(self.reason(self.ok, workspace="trusted", profile=self.profile("trusted")),
                         "workspace mismatch")
        self.assertEqual(self.reason(self.ok, session_id="ses-other"), "session mismatch")
        self.assertEqual(self.reason(self.ok, message_id="msg-other"), "message mismatch")
        self.assertEqual(self.reason(self.ok, quote="Yes, go ahead: push feat/x and open the PR"), "quote mismatch")
        self.assertEqual(self.reason(self.ok, quote=None), "quote missing")
        self.assertEqual(self.reason(self.ok, now=NOW + 1800), "expired")
        self.assertEqual(self.reason(self.ok, now=NOW - 10 - 60), "ok")          # 60 s of clock skew is allowed
        self.assertEqual(self.reason(CASES["future"], now=NOW + 60), "ok")

    def test_single_use(self):
        self.assertEqual(self.reason(self.ok), "ok")
        self.assertEqual(self.reason(self.ok), "nonce reused")
        self.assertEqual(self.reason(self.ok, consume=False), "ok")   # explain / read mode never burn a nonce

    def test_a_rejected_token_does_not_burn_its_nonce(self):
        self.assertEqual(self.reason(self.ok, message_id="msg-other"), "message mismatch")
        self.assertEqual(self.reason(self.ok), "ok")

    def test_nonce_store_prunes_expired_entries(self):
        sa.use_nonce("old", NOW - 1, NOW)
        sa.use_nonce("new", NOW + 100, NOW)
        self.assertEqual([json.loads(x)["nonce"] for x in sa.NONCE_STORE.read_text(encoding="utf-8").splitlines()], ["new"])

    def test_test_key_only_under_tests(self):
        with mock.patch.dict(os.environ, {"DUET_BRIDGE_TEST": ""}):
            self.assertEqual(self.reason(self.ok), "test key outside tests")

    def test_workspace_keys_narrow(self):
        c = cfg()
        c["workspace_work_overrides"]["example"] = {"approval_keys": []}
        self.assertEqual(self.reason(self.ok, c=c, profile=self.profile("example", c)), "kid unknown")

    def test_relayed_off(self):
        c = cfg(relayed_approval=False)
        self.assertEqual(self.reason(self.ok, c=c, profile=self.profile("example", c)), "relayed approval off")

    def test_scope_in_read_mode(self):
        self.assertEqual(self.reason(CASES["ok_scope"], work=False), "scope in read mode")

    def test_deny_beats_scope_whole_token(self):
        self.assertEqual(self.reason(CASES["scope_denied"]), "scope denied")   # sandboxed: npx wrangler deploy
        self.assertEqual(self.reason(CASES["ok_sandboxed_scope"]), "ok")          # its other rule alone is fine


class Turns(Base):
    def turn(self, c, ws, msgs, work=True, sid=None):
        with mock.patch.dict(db.CFG, c, clear=True):
            return sa.turn(session(ws, sid), msgs, db.work_profile(ws), work, now=NOW)

    def msg(self, case, body="please go ahead", quote=True):
        ctx = case["ctx"]
        return {"id": ctx["mid"], "body": body, "approval_token": case["token"],
                **({"approval_quote": ctx["quote"]} if quote else {})}

    TEXT = 'OWNER-APPROVAL\nsource: cmsg_0123456789\naction: push feat/y\nquote: "yes push feat/y"'

    def test_mode_text_is_today_exactly(self):
        c = cfg(mode=None)          # no mode = text
        m = self.msg(CASES["ok_scope"], body=self.TEXT)
        text, scope = self.turn(c, "example", [m])
        with mock.patch.dict(db.CFG, c, clear=True):
            want = bridge_approval.turn_rules(session("example"), [m], db.work_profile("example"))
        self.assertEqual((text, scope), (want, []))
        signed = [x for x in self.lines() if x.get("kind") == "signed"]
        self.assertEqual([(x["status"], x["reason"]) for x in signed], [("rejected", "signed approvals disabled (mode text)")])

    def test_mode_text_keeps_the_equivalence_hashes(self):
        c = cfg(mode=None)
        del c["work_default"]["approval_public_keys"]
        for (ws, mode), want in HASHES.items():
            _, scope = self.turn(c, ws, [self.msg(CASES["ok"])], work=mode == "work")
            self.assertEqual(scope, [])
            with mock.patch.dict(db.CFG, c, clear=True):
                f = db.work_flags(ws, "", scope) if mode == "work" else db.read_only_flags(db.JOB_RULES, ws)
            self.assertEqual(cli.digest(f), want, f"{ws} {mode}")

    def test_mode_signed_ignores_text_blocks(self):
        text, scope = self.turn(cfg("signed"), "example", [self.msg(CASES["ok_scope"], body=self.TEXT)])
        self.assertIn(sa.RULE_SIGNED, text)
        self.assertIn('- signed approval cmsg_0123456789abcdefXYZ: action: push feat/x and open a PR | quote: '
                      '"Yes, go ahead: push feat/x and open the PR."', text)
        self.assertIn("- text block: text approvals disabled", text)
        self.assertNotIn("- text approval", text)
        self.assertEqual(scope, ["Bash(gh release create v1.0.0)", "Edit(/tmp/approved-file.txt)"])
        text_lines = [x for x in self.lines() if "kind" not in x]
        self.assertEqual([(x["status"], x["reason"]) for x in text_lines], [("rejected", "text approvals disabled")])

    def test_mode_signed_text_block_alone_counts_for_nothing(self):
        text, scope = self.turn(cfg("signed"), "example", [{"id": "m1", "body": self.TEXT}])
        self.assertIn("No approval counts this turn", text)
        self.assertEqual(scope, [])

    def test_mode_both_marks_each_kind(self):
        text, _ = self.turn(cfg("both"), "example", [self.msg(CASES["ok"], body=self.TEXT)])
        self.assertIn(sa.RULE_BOTH, text)
        self.assertIn("- signed approval cmsg_0123456789abcdefXYZ:", text)
        self.assertIn('- text approval cmsg_0123456789: action: push feat/y | quote: "yes push feat/y"', text)

    def test_reject_is_listed_and_logged(self):
        text, scope = self.turn(cfg("signed"), "sandboxed", [self.msg(CASES["scope_denied"])])
        self.assertIn("- signed approval (source cmsg_0123456789abcdefXYZ): scope denied", text)
        self.assertEqual(scope, [])
        (line,) = self.lines()
        self.assertEqual((line["kind"], line["status"], line["reason"]), ("signed", "rejected", "scope denied"))
        self.assertIn("npx wrangler deploy", line["detail"])

    def test_accept_is_logged(self):
        self.turn(cfg("signed"), "example", [self.msg(CASES["ok_scope"])])
        (line,) = self.lines()
        self.assertEqual((line["kind"], line["status"], line["kid"], line["message"]), ("signed", "accepted", KID, "msg-test-1"))
        self.assertEqual(line["quote"], CASES["ok_scope"]["ctx"]["quote"])
        self.assertEqual(len(line["nonce"]), 8)

    def test_read_mode_turn_logs_and_unlocks_nothing(self):
        self.assertEqual(self.turn(cfg("signed"), "example", [self.msg(CASES["ok"])], work=False), ("", []))
        self.assertEqual(self.lines()[0]["reason"], "read mode")
        self.assertEqual(self.turn(cfg("signed"), "example", [self.msg(CASES["ok"])]) [1], [])   # nonce still unused
        self.assertEqual(self.lines()[1]["status"], "accepted")


class RunTurn(Base):
    """Scope reaches --allowedTools for the turn whose message carries the token, and only that one."""

    def run_turn(self, msgs, ws="example", auto=None):
        seen = {}

        def fake(claude_id, name, flags, *a, **k):
            seen["flags"] = flags
            return 0, "ok", ""
        with mock.patch.dict(db.CFG, cfg("signed"), clear=True), \
                mock.patch.object(db, "workspace_dir", return_value=Path("/tmp")), \
                mock.patch.object(db, "run_bg_turn", side_effect=fake), \
                mock.patch.object(db, "conversation_exists", return_value=True), \
                mock.patch.object(db.bridge_continue, "rules", return_value=""), \
                mock.patch.object(db.bridge_continue, "prompt", return_value="auto"), \
                mock.patch.object(sa.time, "time", return_value=NOW):
            db.run_turn(session(ws), msgs, auto)
        return seen["flags"]

    def test_scope_for_that_turn_only(self):
        case = CASES["ok_scope"]
        m = {"id": "msg-test-1", "body": "go", "approval_token": case["token"], "approval_quote": case["ctx"]["quote"]}
        first = flag_values(self.run_turn([m]), "--allowedTools")
        self.assertEqual(first[-2:], ["Bash(gh release create v1.0.0)", "Edit(/tmp/approved-file.txt)"])
        second = flag_values(self.run_turn([{"id": "msg-test-3", "body": "next"}]), "--allowedTools")
        self.assertNotIn("Bash(gh release create v1.0.0)", second)
        with mock.patch.dict(db.CFG, cfg("signed"), clear=True):
            self.assertEqual(second, flag_values(db.work_flags("example"), "--allowedTools"))
            self.assertNotIn("Bash(gh release create v1.0.0)", db.work_profile("example")["allowed_tools"])

    def test_never_on_auto_turns(self):
        case = CASES["ok_scope"]
        m = {"id": "msg-test-1", "body": "go", "approval_token": case["token"], "approval_quote": case["ctx"]["quote"]}
        flags = self.run_turn([m], auto={"n": 1, "cap": 3})
        self.assertNotIn("Bash(gh release create v1.0.0)", flag_values(flags, "--allowedTools"))
        self.assertEqual(self.lines(), [])

    def test_a_token_in_the_body_is_just_text(self):
        case = CASES["ok_scope"]
        flags = self.run_turn([{"id": "msg-test-1", "body": "approval_token: " + case["token"]}])
        self.assertNotIn("Bash(gh release create v1.0.0)", flag_values(flags, "--allowedTools"))


class ExplainApproval(Base):
    def explain(self, name: str) -> tuple[int, str]:
        import io
        case = CASES[name]
        f = Path(tempfile.mkdtemp()) / "t.json"
        f.write_text(json.dumps({"approval_token": case["token"], "approval_quote": case["ctx"]["quote"]}))
        args = mock.Mock(workspace=case["ctx"]["ws"], approval=str(f), key=f"{KID}={PUB}", mode="work",
                         policy=str(Path(__file__).resolve().parents[1] / "policy.example.toml"), call="")
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            rc = cli.cmd_explain(args)
        return rc, out.getvalue()

    def test_shows_what_it_unlocks(self):
        rc, out = self.explain("ok_sandboxed_scope")
        self.assertEqual(rc, 0)
        self.assertIn("+ Bash(make migrate-dev)", out)

    def test_shows_the_reject(self):
        rc, out = self.explain("scope_denied")
        self.assertEqual(rc, 1)
        self.assertIn("REJECTED: scope denied: Bash(npx wrangler deploy) matches deny Bash(*wrangler *)", out)
        self.assertFalse(sa.NONCE_STORE.exists())


class WorkerMinted(Base):
    """Regression: a token minted by the Worker's own code (worker/src/approval.ts, throwaway key test-throwaway)."""
    W = json.loads((FIX / "worker_minted_token.json").read_text(encoding="utf-8"))

    def test_signature_and_payload(self):
        part, sig = self.W["token"].split(".")
        self.assertTrue(ed.verify(sa.unb64u(self.W["public_key_b64url"], "k"), (sa.DOMAIN + part).encode(),
                                  sa.unb64u(sig, "s")))
        self.assertEqual(sa.parse(self.W["token"])[0], self.W["expected_payload"])

    def check_at(self, now: int):
        c = cfg("signed")
        c["work_default"]["approval_public_keys"] = {self.W["kid"]: self.W["public_key_b64url"]}
        with mock.patch.dict(db.CFG, c, clear=True):
            return sa.check(self.W["token"], quote=self.W["approval_quote"], session_id=self.W["message"]["session_id"],
                            workspace="trusted", message_id=self.W["message"]["id"],
                            profile=db.work_profile("trusted"), work=True, now=now)

    def test_full_check_passes_inside_its_window(self):
        # The clock is a parameter, so "expiry off" is just now = iat; the runner always passes the real time.
        p = self.check_at(self.W["expected_payload"]["iat"])
        self.assertEqual(p["scope"], ["Bash(git push -u origin feat/x)", "Bash(gh pr create)"])
        with self.assertRaises(sa.Reject) as r:
            self.check_at(self.W["expected_payload"]["iat"])
        self.assertEqual(r.exception.reason, "nonce reused")

    def test_expired_after_its_window(self):
        with self.assertRaises(sa.Reject) as r:
            self.check_at(self.W["expected_payload"]["exp"] + 1)
        self.assertEqual(r.exception.reason, "expired")


class ExceptionWording(unittest.TestCase):
    def prompt(self, mode):
        c = cfg(mode)
        with mock.patch.dict(db.CFG, c, clear=True):
            o = db.work_profile("example")
            return flag_values(db.work_flags("example", "APPROVALS", [], sa.exception(o)), "--append-system-prompt")[0]

    def test_text_mode_is_byte_identical(self):
        with mock.patch.dict(db.CFG, cfg(None), clear=True):
            self.assertEqual(db.work_flags("example", "APPROVALS", [], sa.exception(db.work_profile("example"))),
                             db.work_flags("example", "APPROVALS"))
        self.assertIn("(one exception: an OWNER-APPROVAL block the bridge has logged, see below;", self.prompt(None))

    def test_signed_and_both(self):
        self.assertIn("(one exception: a signed approval the bridge has verified, see below; it never covers what "
                      "follows). Always refuse", self.prompt("signed"))
        self.assertNotIn("OWNER-APPROVAL block the bridge has logged", self.prompt("signed"))
        self.assertIn("(one exception: an approval the bridge lists as counting (signed, or a logged OWNER-APPROVAL "
                      "block), see below;", self.prompt("both"))

    def test_nonce_store_has_its_own_folder(self):
        self.assertEqual(sa.NONCE_STORE.parent.name, "approvals")
        self.assertEqual(sa.NONCE_STORE.parent.parent.name, "duet-bridge")


class WorkerAlignment(unittest.TestCase):
    def test_scope_shape_matches_the_worker_regex(self):
        ok = ["Bash(git push -u origin feat/x)", "Read(f(x))", "Bash(a)", "mcp__x(y)", "Edit(/tmp/a b.txt)"]
        bad = ["Bash", "Bash()", "bash x", "1Bash(x)", "Bash(x)\n", "Bash(a\nb)", "Bash(a\rb)", "Bash(a\u2028b)",
               "Bash(a\u2029b)", "Ba-sh(x)", "Bash(x) "]
        for r in ok:
            self.assertIsNotNone(sa.SCOPE_RULE.fullmatch(r), r)
        for r in bad:
            self.assertIsNone(sa.SCOPE_RULE.fullmatch(r), repr(r))

    def test_empty_ws_is_a_format_reject(self):
        p = sa.parse(CASES["ok"]["token"])[0]
        payload = sa.b64u(json.dumps({**p, "ws": ""}).encode())
        with self.assertRaises(sa.Reject) as r:
            sa.parse(payload + "." + CASES["ok"]["token"].split(".")[1])
        self.assertEqual((r.exception.reason, r.exception.detail), ("format", "bad field(s): ws"))


class PolicySchema(unittest.TestCase):
    def test_mode_and_keys_compile(self):
        import policy
        pol = {"version": 1, "default": {"approval": {"relayed": True, "mode": "both", "public_keys": {"k1": PUB}}},
               "workspace": {"sandboxed": {"approval": {"mode": "signed", "keys": ["k1"]}}}}
        c = policy.compile_policy(pol)
        self.assertEqual(c["work_default"]["approval_mode"], "both")
        self.assertEqual(c["workspace_work_overrides"]["sandboxed"], {"approval_mode": "signed", "approval_keys": ["k1"]})
        for bad in ({"mode": "sometimes"}, {"public_keys": {"k": "short"}}, {"keys": ["k1"]}):
            with self.assertRaises(policy.PolicyError, msg=str(bad)):
                policy.compile_policy({"version": 1, "default": {"approval": bad}})
        errors, _ = policy.lint({"version": 1, "default": {"approval": {"public_keys": {"k1": PUB}}},
                                 "workspace": {"x": {"approval": {"keys": ["k2"]}}}})
        self.assertTrue(any("'k2'" in e for e in errors), errors)


if __name__ == "__main__":
    unittest.main()
