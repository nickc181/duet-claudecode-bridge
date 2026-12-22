"""Tests for the fleet view and cost meter (fleet.py): metering, cost-state, attribution, the scan position, the
loopback-only server's Host/Origin/CSRF checks, Stop, and the /api/fleet shape.

Run: python3 -m pytest -q mac/tests/test_fleet.py
Nothing here reads the live config, transcripts or Worker: every path is a temp dir and call() is mocked.
"""
import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

TMP = Path(tempfile.mkdtemp(prefix="duet-fleet-test-")).resolve()
if not os.environ.get("DUET_BRIDGE_CONFIG"):
    (TMP / "config.toml").write_text(f'log_file = "{(TMP / "test.log").as_posix()}"\n')
    os.environ["DUET_BRIDGE_CONFIG"] = str(TMP / "config.toml")

import fleet  # noqa: E402

REAL_WORKER_SESSIONS = fleet.worker_sessions

OPUS = "claude-opus-5-5"


def assistant(mid, cwd="/w/a", ts="2026-12-20T15:00:00.000Z", model=OPUS, inp=10, out=100, cw=0, cw1h=0, cr=0):
    return {"type": "assistant", "cwd": cwd, "timestamp": ts, "sessionId": "x",
            "message": {"id": mid, "model": model, "role": "assistant",
                        "usage": {"input_tokens": inp, "output_tokens": out, "cache_creation_input_tokens": cw,
                                  "cache_read_input_tokens": cr,
                                  "cache_creation": {"ephemeral_1h_input_tokens": cw1h, "ephemeral_5m_input_tokens": cw - cw1h},
                                  "service_tier": "standard", "speed": "standard"}}}


def cost_state(sid, total, start=1000):
    return {"type": "cost-state", "sessionId": sid, "totalCostUSD": total, "startTime": start,
            "modelUsage": {OPUS: {"costUSD": total}}, "hasUnknownModelCost": False}


def write(path: Path, rows, mode="w"):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open(mode) as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        self.projects = self.dir / "projects"
        self.con = fleet.connect(self.dir / "meter.db")
        self.cfg = {"workspaces": {"alpha": str(self.dir / "Alpha")}, "max_parallel": 4, "max_work_parallel": 3,
                    "repo_work_max": 2, "work_min_free_pct": 15}
        self.bg = self.dir / "bg.json"
        self.inflight = self.dir / "inflight.json"
        for p in (mock.patch.dict(fleet.bc.CFG, self.cfg, clear=True),
                  mock.patch.object(fleet.bc, "BG_MAP", self.bg), mock.patch.object(fleet.bc, "INFLIGHT", self.inflight),
                  mock.patch.object(fleet, "worker_sessions", lambda: []),
                  mock.patch.object(fleet, "WORKER", fleet.Cache(lambda: [], 0)),
                  mock.patch.object(fleet, "RUNNERS", fleet.Cache(lambda: [], 0)),
                  mock.patch.object(fleet, "_repo_mem", {}), mock.patch.object(fleet, "FLOG", self.dir / "fleet.log")):
            p.start()
            self.addCleanup(p.stop)

    def scan(self):
        return fleet.scan(self.con, self.projects)

    def usage(self, sid=None):
        q = "SELECT msg_id, claude_sid, sub, cost, dup FROM usage" + (" WHERE claude_sid=?" if sid else "")
        return self.con.execute(q, (sid,) if sid else ()).fetchall()


class Pricing(unittest.TestCase):
    def test_list_price(self):
        u = assistant("m", inp=1_000_000, out=1_000_000, cw=2_000_000, cw1h=1_000_000, cr=1_000_000)["message"]["usage"]
        self.assertAlmostEqual(fleet.cost_of(OPUS, u), 4 + 20 + 5 + 8 + 0.2)

    def test_unknown_model_is_none_and_synthetic_free(self):
        self.assertIsNone(fleet.cost_of("claude-future-9", {"input_tokens": 5}))
        self.assertEqual(fleet.cost_of("<synthetic>", {"input_tokens": 5}), 0.0)


class Meter(Base):
    def test_duplicate_message_id_counted_once(self):
        f = self.projects / "slug" / "s1.jsonl"
        write(f, [assistant("m1", out=100), assistant("m1", out=100), assistant("m2", out=50)])
        self.scan()
        rows = self.usage("s1")
        self.assertEqual(sorted(r[0] for r in rows), ["m1", "m2"])
        self.assertAlmostEqual(sum(r[3] for r in rows), (20 * 150 + 4 * 20) / 1e6)

    def test_same_message_in_a_copy_is_marked_dup_and_not_totalled(self):
        write(self.projects / "slug" / "s1.jsonl", [assistant("m1")])
        write(self.projects / "slug" / "s2.jsonl", [assistant("m1"), assistant("m9")])
        self.scan()
        dups = {(r[1], r[0]): r[4] for r in self.usage()}
        self.assertEqual((dups[("s1", "m1")] + dups[("s2", "m1")], dups[("s2", "m9")]), (1, 0))  # one owner
        owner = self.projects / "slug" / (("s1" if dups[("s1", "m1")] == 0 else "s2") + ".jsonl")
        write(owner, [assistant("m1")], mode="a")
        os.utime(owner, (1, 1))
        self.con.execute("DELETE FROM scan_pos")  # force a full re-read of both
        self.scan()
        self.assertEqual({(r[1], r[0]): r[4] for r in self.usage()}, dups)  # a re-read keeps the owner
        total = sum(b["cost"] for b in fleet.build_buckets(self.con))
        self.assertAlmostEqual(total, 2 * fleet.cost_of(OPUS, assistant("m")["message"]["usage"]))

    def test_session_total_over_two_start_time_groups(self):
        # A group that starts below the previous one's last began at 0: add it whole.
        self.assertAlmostEqual(fleet.session_total([(1, 0.5, 2.0), (2, 0.1, 1.0)]), 3.0)
        # One that starts at or above it carried the old cost: add only its growth.
        self.assertAlmostEqual(fleet.session_total([(1, 0.5, 2.0), (2, 2.0, 2.7)]), 2.7)
        self.assertAlmostEqual(fleet.session_total([(2, 2.0, 2.7), (1, 0.5, 2.0)]), 2.7)  # order by startTime

    def test_cost_state_rows_keep_first_and_largest_per_start_time(self):
        f = self.projects / "slug" / "s1.jsonl"
        write(f, [assistant("m1"), cost_state("s1", 0.4, 1000), cost_state("s1", 0.9, 1000),
                  cost_state("s1", 0.2, 2000), cost_state("s1", 0.6, 2000)])
        self.scan()
        rows = self.con.execute("SELECT start_time, first_total, total_cost_usd FROM cost_state ORDER BY 1").fetchall()
        self.assertEqual(rows, [(1000, 0.4, 0.9), (2000, 0.2, 0.6)])
        total = sum(b["cost"] for b in fleet.build_buckets(self.con))
        self.assertAlmostEqual(total, 1.5)  # second group started from 0

    def test_subagents_count_toward_the_parent_and_cost_state_wins(self):
        write(self.projects / "slug" / "p1.jsonl", [assistant("m1", out=1000), cost_state("p1", 0.05)])
        write(self.projects / "slug" / "p1" / "subagents" / "agent-a1.jsonl", [assistant("s1", out=1000)])
        self.scan()
        rows = {r[0]: r for r in self.usage()}
        self.assertEqual((rows["s1"][1], rows["s1"][2]), ("p1", "agent-a1"))
        self.assertEqual((rows["m1"][1], rows["m1"][2]), ("p1", ""))
        b = fleet.build_buckets(self.con)
        self.assertEqual({x["sid"] for x in b}, {"p1"})
        self.assertAlmostEqual(sum(x["cost"] for x in b), 0.05)  # side calls in cost-state are spread in
        # Mid-turn, usage past the last cost-state is above it: usage wins.
        write(self.projects / "slug" / "p1.jsonl", [assistant("m2", out=10_000)], mode="a")
        self.scan()
        self.assertAlmostEqual(sum(x["cost"] for x in fleet.build_buckets(self.con)), (20 * 12_000 + 4 * 30) / 1e6)

    def test_duet_session_name_is_read(self):
        write(self.projects / "slug" / "s1.jsonl", [
            {"type": "user", "message": {"role": "user", "content": "Session from Duet: Fix the thing\n\nMessage..."}},
            assistant("m1")])
        self.scan()
        self.assertEqual(self.con.execute("SELECT name, duet FROM sessions WHERE claude_sid='s1'").fetchone(),
                         ("Fix the thing", 1))


class ScanPos(Base):
    def setUp(self):
        super().setUp()
        self.f = self.projects / "slug" / "s1.jsonl"

    def test_append_reads_only_the_new_lines_and_waits_for_a_whole_line(self):
        write(self.f, [assistant("m1")])
        self.assertEqual(self.scan()["rows"], 1)
        self.assertEqual(self.scan()["rows"], 0)
        with self.f.open("a") as fh:
            fh.write(json.dumps(assistant("m2")) + "\n" + json.dumps(assistant("m3"))[:40])  # m3 half written
        self.assertEqual(self.scan()["rows"], 1)
        with self.f.open("a") as fh:
            fh.write(json.dumps(assistant("m3"))[40:] + "\n")
        self.assertEqual(self.scan()["rows"], 1)
        self.assertEqual(sorted(r[0] for r in self.usage()), ["m1", "m2", "m3"])

    def test_truncated_file_is_read_again_without_double_counting(self):
        write(self.f, [assistant("m1"), assistant("m2"), assistant("m3")])
        self.scan()
        write(self.f, [assistant("m1")])  # shrank
        self.scan()
        self.assertEqual(len(self.usage()), 3)
        pos = self.con.execute("SELECT offset FROM scan_pos").fetchone()[0]
        self.assertEqual(pos, self.f.stat().st_size)

    def test_rotated_file_new_inode_is_read_from_the_start(self):
        write(self.f, [assistant("m1"), assistant("m2")])
        self.scan()
        new = self.f.with_suffix(".new")
        write(new, [assistant("m1"), assistant("m2"), assistant("m4"), assistant("m5")])
        os.replace(new, self.f)
        self.scan()
        self.assertEqual(sorted(r[0] for r in self.usage()), ["m1", "m2", "m4", "m5"])
        self.assertEqual(self.con.execute("SELECT inode FROM scan_pos").fetchone()[0], self.f.stat().st_ino)


def git(*args, cwd=None):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@t"})


class Attribution(Base):
    def setUp(self):
        super().setUp()
        self.repo = self.dir / "Alpha"
        self.repo.mkdir()
        git("init", "-q", "-b", "main", cwd=self.repo)
        git("commit", "-q", "--allow-empty", "-m", "x", cwd=self.repo)
        self.wt = self.dir / "elsewhere" / "alpha-feature"
        git("worktree", "add", "-q", str(self.wt), "-b", "feat", cwd=self.repo)

    def test_workspace_longest_prefix_case_insensitive(self):
        spaces = {"alpha": str(self.repo), "inner": str(self.repo / "sub")}
        self.assertEqual(fleet.workspace_of(str(self.repo / "x"), spaces), "alpha")
        self.assertEqual(fleet.workspace_of(str(self.repo / "sub" / "y"), spaces), "inner")
        self.assertEqual(fleet.workspace_of(str(self.repo).replace("Alpha", "alpha") + "/z", spaces), "alpha")
        self.assertIsNone(fleet.workspace_of(str(self.dir / "AlphaBeta"), spaces))
        self.assertIsNone(fleet.workspace_of("/nowhere", spaces))

    def test_worktree_maps_to_its_main_repo_and_workspace(self):
        self.assertEqual(fleet.repo_of(str(self.wt), self.con), "Alpha")
        self.assertEqual(fleet.workspace_of(str(self.wt), None, "Alpha"), "alpha")
        write(self.projects / "slug" / "s1.jsonl", [assistant("m1", cwd=str(self.wt))])
        self.scan()
        self.assertEqual(self.con.execute("SELECT workspace, repo FROM usage").fetchone(), ("alpha", "Alpha"))

    def test_removed_worktree_inside_the_repo_and_lanes(self):
        gone = self.repo / ".claude" / "worktrees" / "gone-lane"
        self.assertEqual(fleet.repo_of(str(gone)), "Alpha")
        with mock.patch.object(fleet, "LANES", self.dir / "lanes"):
            self.assertEqual(fleet.repo_of(str(self.dir / "lanes" / "my-app" / "ses-1")), "my-app")
        self.assertIsNone(fleet.repo_of("/private/tmp/other-tool/x"))

    def test_windows_paths_with_either_slash(self):
        spaces = {"alpha": "C:\\code\\Alpha", "inner": "C:/code/Alpha/sub", "drive": "D:\\"}
        with mock.patch.object(fleet.bc, "IS_WINDOWS", True), mock.patch.object(fleet, "LANES", "C:\\lanes"), \
                mock.patch.object(fleet, "_repo_mem", {}):
            for cwd, want in (("C:\\code\\alpha\\x", "alpha"), ("c:/code/Alpha", "alpha"), ("C:\\code\\Alpha\\sub\\y", "inner"),
                              ("C:\\code\\AlphaBeta", None), ("D:\\x", "drive")):
                self.assertEqual(fleet.workspace_of(cwd, spaces), want, cwd)
            with mock.patch.object(fleet, "git_root", return_value=None):
                self.assertEqual(fleet.repo_of("C:\\lanes\\my-app\\ses-1"), "my-app")
        with mock.patch.object(fleet.bc, "IS_WINDOWS", False):  # a backslash is part of a name there
            self.assertIsNone(fleet.workspace_of("C:\\code\\Alpha\\x", {"alpha": "C:/code/Alpha"}))

    def test_bridge_session_workspace_and_ledger_repo_win(self):
        write(self.projects / "slug" / "real-sid.jsonl", [assistant("m1", cwd=str(self.repo))])
        self.bg.write_text(json.dumps({"cid-1": "real-sid"}))
        self.inflight.write_text(json.dumps({"ses-1": {"session_id": "ses-1", "sid": "real-sid", "mode": "work",
                                                       "repo": "/x/other-repo", "checkout": "/x/other-repo-wt"}}))
        with mock.patch.object(fleet, "WORKER", fleet.Cache(lambda: [
                {"id": "ses-1", "claude_id": "cid-1", "kind": "headless", "workspace": "beta", "name": "N"}], 0)):
            self.scan()
        b = fleet.build_buckets(self.con)[0]
        self.assertEqual((b["bridge_id"], b["kind"], b["workspace"], b["repo"], b["name"]),
                         ("ses-1", "bridge-headless", "beta", "other-repo", "N"))


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Server(Base):
    def setUp(self):
        super().setUp()
        self.port = free_port()
        self.srv = fleet.make_server(self.con, "127.0.0.1", self.port)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.call = mock.MagicMock()
        for p in (mock.patch.object(fleet.bc, "call", self.call),
                  mock.patch.object(fleet, "WORKER", fleet.Cache(REAL_WORKER_SESSIONS, 60))):
            p.start()
            self.addCleanup(p.stop)

    def req(self, method, path, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Host": f"127.0.0.1:{self.port}", **(headers or {})}
        c.putrequest(method, path, skip_host=True)
        for k, v in h.items():
            c.putheader(k, v)
        c.endheaders()
        r = c.getresponse()
        body = r.read()
        c.close()
        return r.status, body

    def post_ok(self):
        return {"Origin": f"http://127.0.0.1:{self.port}", "X-Fleet-Token": self.srv.app.csrf}

    def test_refuses_non_loopback_bind(self):
        for host in ("0.0.0.0", "localhost", "192.168.1.5", "::"):
            with self.assertRaises(ValueError):
                fleet.make_server(self.con, host, free_port())

    def test_host_header_must_be_our_loopback_name(self):
        self.assertEqual(self.req("GET", "/")[0], 200)
        self.assertEqual(self.req("GET", "/", {"Host": f"localhost:{self.port}"})[0], 200)
        for bad in ("evil.com", f"evil.com:{self.port}", "127.0.0.1", f"127.0.0.1:{self.port + 1}"):
            self.assertEqual(self.req("GET", "/api/fleet", {"Host": bad})[0], 421, bad)
        self.assertEqual(self.req("POST", "/api/sessions/ses-1/stop", {**self.post_ok(), "Host": "evil.com"})[0], 421)

    def test_page_embeds_the_token_and_a_strict_policy(self):
        status, body = self.req("GET", "/")
        self.assertIn(self.srv.app.csrf.encode(), body)
        self.assertNotIn(b"http://", body.replace(b"http://www.w3.org", b""))  # no external URLs
        self.assertNotIn(b"https://", body)

    def test_post_needs_same_origin_and_token(self):
        self.call.return_value = {"sessions": [{"id": "ses-1", "status": "open"}]}
        for h in ({}, {"Origin": "http://evil.com", "X-Fleet-Token": self.srv.app.csrf},
                  {"Origin": "null", "X-Fleet-Token": self.srv.app.csrf},
                  {"Origin": f"http://127.0.0.1:{self.port}"},
                  {"Origin": f"http://127.0.0.1:{self.port}", "X-Fleet-Token": "wrong"}):
            self.assertEqual(self.req("POST", "/api/sessions/ses-1/stop", h)[0], 403, h)
        self.call.assert_not_called()

    def test_stop_ends_only_known_open_sessions(self):
        self.call.side_effect = lambda m, p, b=None: (
            {"sessions": [{"id": "ses-1", "status": "busy"}, {"id": "ses-2", "status": "ended"}]} if m == "GET" else {})
        self.assertEqual(self.req("POST", "/api/sessions/ses-9/stop", self.post_ok())[0], 404)
        self.assertEqual(self.req("POST", "/api/sessions/ses-2/stop", self.post_ok())[0], 409)
        self.assertEqual(self.req("POST", "/api/sessions/..%2Fx/stop", self.post_ok())[0], 400)
        self.assertNotIn(mock.call("POST", "sessions/ses-9/end"), self.call.call_args_list)
        status, body = self.req("POST", "/api/sessions/ses-1/stop", self.post_ok())
        self.assertEqual((status, json.loads(body)), (200, {"ok": True, "ended": "ses-1"}))
        posts = [c for c in self.call.call_args_list if c.args[0] == "POST"]
        self.assertEqual(posts, [mock.call("POST", "sessions/ses-1/end")])

    def test_stop_when_worker_unreachable(self):
        self.call.side_effect = OSError("down")
        self.assertEqual(self.req("POST", "/api/sessions/ses-1/stop", self.post_ok())[0], 503)

    def test_costs_endpoint(self):
        write(self.projects / "slug" / "s1.jsonl", [assistant("m1", ts=time.strftime("%Y-%m-%dT12:00:00Z"))])
        self.scan()
        status, body = self.req("GET", "/api/costs?group=day&days=14")
        j = json.loads(body)
        self.assertEqual((status, len(j["rows"]), j["dollar_label"]), (200, 14, "API list-price equivalent"))
        self.assertEqual(self.req("GET", "/api/costs?group=bogus")[0], 400)
        for g in ("workspace", "repo", "session"):
            self.assertEqual(self.req("GET", f"/api/costs?group={g}&days=7")[0], 200)


class Runners(Base):
    def test_runners_from_the_worker_registry(self):
        reg = [{"id": "mac-1", "host": "mac-1.local", "sha": "abc", "live": True, "down": False, "last_seen": "2026-12-21T00:00:00Z",
                "slots": {"busy": 1, "max": 3, "work_busy": 0, "work_max": 2}, "free_pct": 44, "workspaces": ["a"],
                "sessions": 2, "duplicate": False}]
        f = fleet.fleet(self.con, fleet.Costs(self.con), [], [], {}, free=40, swap_mb=None, runners=reg)
        self.assertEqual(f["runners"], [{"id": "mac-1", "host": "mac-1.local", "last_seen": "2026-12-21T00:00:00Z",
                                         "slots": {"busy": 1, "max": 3, "work_busy": 0, "work_max": 2}, "free_pct": 44,
                                         "live": True, "down": False, "sessions": 2, "duplicate": False}])

    def test_unreachable_or_unrouted_worker_gives_no_runners(self):
        with mock.patch.object(fleet.bc, "call", side_effect=OSError("down")):
            self.assertEqual(fleet.worker_runners(), [])
        with mock.patch.object(fleet.bc, "call", return_value={"jobs": {}}):
            self.assertEqual(fleet.worker_runners(), [])


class Hourly(Base):
    def test_spend_per_hour_and_cache_ratio(self):
        day = time.strftime("%Y-%m-%d")
        t9 = time.mktime(time.strptime(day + " 09:15", "%Y-%m-%d %H:%M"))
        t14 = t9 + 5 * 3600
        z = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
        write(self.projects / "slug" / "s1.jsonl", [assistant("m1", ts=z(t9), out=1000, cr=3000, inp=500, cw=500),
                                                   assistant("m2", ts=z(t14), out=2000), cost_state("s1", 1.0)])
        self.scan()
        b = fleet.build_buckets(self.con)
        h = fleet.hourly(self.con, b, day)
        self.assertEqual(len(h), 24)
        self.assertEqual({x["hour"] for x in h if x["calls"]}, {9, 14})
        self.assertAlmostEqual(sum(x["cost"] for x in h), 1.0, places=3)  # cost-state's side calls spread in
        self.assertAlmostEqual(h[14]["cost"] / h[9]["cost"], fleet.cost_of(OPUS, assistant("m", out=2000)["message"]["usage"])
                               / fleet.cost_of(OPUS, assistant("m", out=1000, cr=3000, inp=500, cw=500)["message"]["usage"]), 3)
        self.assertAlmostEqual(fleet.cache_ratio(b), 3000 / (3000 + 510 + 500), places=4)
        self.assertIsNone(fleet.cache_ratio([]))


class LiveDir(unittest.TestCase):
    def resolve(self, env):
        env = {k: v for k, v in {**os.environ, **env}.items() if v is not None}
        r = subprocess.run([sys.executable, "-c", "import fleet; print(fleet.bc.CONFIG_FILE); print(fleet.bc.INFLIGHT); "
                            "print(fleet.bc.BG_MAP)"], cwd=Path(fleet.__file__).parent, env=env,
                           capture_output=True, text=True, check=True)
        return r.stdout.split()

    def test_live_dir_wins_and_state_files_sit_next_to_its_config(self):
        live = TMP / "live-mac"
        live.mkdir(exist_ok=True)
        (live / "config.toml").write_text("max_parallel = 7\n")
        cfg, inflight, bg = self.resolve({"DUET_BRIDGE_CONFIG": None, "DUET_BRIDGE_LIVE_DIR": str(live)})
        self.assertEqual((cfg, inflight, bg), (str(live / "config.toml"), str(live / "duet-inflight.json"),
                                               str(live / "duet-bg-sessions.json")))

    def test_explicit_config_wins(self):
        cfg = self.resolve({"DUET_BRIDGE_CONFIG": str(TMP / "config.toml"), "DUET_BRIDGE_LIVE_DIR": "/nowhere"})[0]
        self.assertEqual(cfg, str(TMP / "config.toml"))

    def test_default_is_this_checkouts_runner_folder(self):
        self.assertEqual(fleet.LIVE_DIR if "DUET_BRIDGE_LIVE_DIR" not in os.environ else None, fleet.HERE)


class Fleet(Base):
    def test_shape_states_and_queue_reasons(self):
        now = time.time()
        write(self.projects / "slug" / "sid-a.jsonl", [assistant("m1", ts=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))])
        self.scan()
        self.bg.write_text(json.dumps({"cid-a": "sid-a"}))
        ledger = {
            "ses-a": {"session_id": "ses-a", "sid": "sid-a", "mode": "work", "repo": "/r/proj", "checkout": "/r/proj",
                      "started": now - 60, "deadline": now + 3540, "session": {"workspace": "alpha"}},
            "ses-b": {"session_id": "ses-b", "sid": "sid-b", "mode": "work", "repo": "/r/proj", "checkout": "/r/proj-wt",
                      "started": now - 30, "deadline": now + 3570, "session": {"workspace": "alpha"}},
            "ses-q1": {"queued": True, "mode": "work", "claimed": now - 20,
                       "turn": {"session": {"id": "ses-q1", "workspace": "alpha", "repo": "/r/proj", "checkout": "/r/proj"}}},
            "ses-q2": {"queued": True, "mode": "work", "claimed": now - 10,
                       "turn": {"session": {"id": "ses-q2", "workspace": "alpha", "repo": "/r/proj", "checkout": "/r/proj-2"}}},
        }
        sessions = [{"id": "ses-a", "claude_id": "cid-a", "kind": "headless", "status": "busy", "name": "A", "workspace": "alpha",
                     "mode": "work", "created_at": "2026-12-20T10:00:00Z", "last_seen": "2026-12-20T10:00:00Z"},
                    {"id": "ses-b", "claude_id": "sid-b", "kind": "headless", "status": "busy", "name": "B", "workspace": "alpha"},
                    {"id": "ses-q1", "claude_id": "c1", "kind": "headless", "status": "open", "name": "Q1", "workspace": "alpha"},
                    {"id": "ses-q2", "claude_id": "c2", "kind": "headless", "status": "open", "name": "Q2", "workspace": "alpha"},
                    {"id": "ses-i", "claude_id": "c3", "kind": "live", "status": "open", "name": "I", "workspace": "alpha"},
                    {"id": "ses-e", "claude_id": "c4", "kind": "headless", "status": "ended", "name": "E", "workspace": "alpha"}]
        agent_rows = [{"sessionId": "own-1", "kind": "interactive", "status": "busy", "cwd": str(self.dir / "Alpha"),
                       "name": "mine", "startedAt": now * 1000},
                      {"sessionId": "old-bg", "kind": "background", "state": "done", "cwd": "/x"}]
        f = fleet.fleet(self.con, fleet.Costs(self.con), sessions, agent_rows, ledger, free=40, swap_mb=(100.0, 4096.0))
        self.assertEqual(set(f), {"now", "dollar_label", "worker", "slots", "repos", "memory", "meter", "spend", "cache_hit", "active",
                                  "sessions", "runners"})
        self.assertEqual(f["runners"], [])  # routing off: no runners section
        self.assertEqual(f["cache_hit"], {"today": 0.0, "d7": 0.0})  # the fixture call read no cache
        self.assertEqual(f["slots"], {"used": 2, "max": 4, "work_used": 2, "work_max": 3, "queued": 2})
        self.assertEqual(f["repos"], [{"repo": "proj", "path": "/r/proj", "work": 2, "max": 2}])
        self.assertEqual(f["memory"], {"free_pct": 40, "hold_pct": 15, "hold": False, "swap_used_mb": 100.0, "swap_total_mb": 4096.0})
        self.assertFalse(f["meter"]["stale"])
        rows = {r["bridge_id"] or r["claude_sid"]: r for r in f["sessions"]}
        self.assertEqual(set(rows), {"ses-a", "ses-b", "ses-q1", "ses-q2", "ses-i", "own-1"})  # ended, done bg left out
        self.assertEqual(rows["ses-a"]["state"], "running")
        self.assertEqual(rows["ses-a"]["claude_sid"], "sid-a")
        self.assertGreater(rows["ses-a"]["cost_total"], 0)
        self.assertEqual(rows["ses-a"]["token_detail"], {"input": 10, "output": 100, "cache_read": 0, "cache_write": 0})
        self.assertEqual(rows["ses-a"]["cost_today"], rows["ses-a"]["cost_total"])
        self.assertIsNotNone(rows["ses-a"]["deadline"])
        self.assertEqual((rows["ses-q1"]["state"], rows["ses-q1"]["why"]), ("queued", "same checkout busy (proj)"))
        self.assertEqual(rows["ses-q2"]["why"], "repo_work_max reached (proj 2/2)")
        self.assertEqual(rows["ses-i"]["state"], "idle")
        self.assertEqual((rows["own-1"]["kind"], rows["own-1"]["state"], rows["own-1"]["stoppable"]), ("other", "running", False))
        self.assertTrue(rows["ses-i"]["stoppable"])
        self.assertEqual(f["dollar_label"], "API list-price equivalent")
        self.assertEqual(f["active"], 5)
        json.dumps(f)

    def test_memory_hold_and_slots_full_reasons(self):
        q = {"queued": True, "mode": "work", "claimed": 1, "turn": {"session": {"id": "q", "workspace": "a", "repo": "/r2", "checkout": "/r2"}}}
        run = {"mode": "work", "repo": "/r1", "checkout": "/r1"}
        self.assertEqual(fleet.queue_reasons({"a": run, "q": q}, self.cfg, 10)["q"], "memory hold (free 10% < 15%)")
        full = {f"r{i}": {"mode": "work", "repo": f"/x{i}", "checkout": f"/x{i}"} for i in range(3)}
        self.assertEqual(fleet.queue_reasons({**full, "q": q}, self.cfg, 50)["q"], "slots full")

    def test_the_page_never_holds_a_write_lock(self):
        reader = fleet.connect(self.dir / "meter.db")  # not autocommit: any write here would open a transaction
        rows = [{"sessionId": "own-2", "kind": "interactive", "status": "idle", "cwd": str(self.dir / "new-cwd")}]
        fleet.fleet(reader, fleet.Costs(reader), [], rows, {}, 50, None)
        self.assertFalse(reader.in_transaction)
        self.assertFalse(self.con.in_transaction)
        self.scan()  # the meter can still write

    def test_worker_unreachable(self):
        f = fleet.fleet(self.con, fleet.Costs(self.con), None, [], {}, free=None, swap_mb=None)
        self.assertEqual((f["worker"], f["sessions"], f["meter"]["backfilling"]), ("unreachable", [], True))


class Backfill(Base):
    def test_no_partial_totals_before_the_first_pass_commits(self):
        for n in range(4):
            write(self.projects / "slug" / f"s{n}.jsonl", [assistant(f"m{n}")])
        reader = fleet.connect(self.dir / "meter.db")  # the server's own connection
        costs, seen = fleet.Costs(reader), []
        real = fleet.scan_file

        def spy(con, path, *a):
            seen.append((len(costs.buckets()), fleet.fleet(reader, costs, [], [], {}, 50, None)["meter"]))
            return real(con, path, *a)

        with mock.patch.object(fleet, "scan_file", spy):
            fleet.scan(self.con, self.projects, budget_files=1)  # commits after every file
        self.assertEqual([n for n, _ in seen], [0, 0, 0, 0])  # rows were committed, totals still hidden
        self.assertTrue(all(m["backfilling"] and not m["stale"] for _, m in seen))
        self.assertEqual(seen[-1][1]["progress"], [3, 4])
        self.assertEqual(len(costs.buckets()), 4)
        m = fleet.fleet(reader, costs, [], [], {}, 50, None)["meter"]
        self.assertEqual((m["backfilling"], m["progress"], m["stale"]), (False, None, False))

    def test_a_database_filled_before_the_mark_counts_as_done(self):
        fleet.meta_set(self.con, "gen", 3)
        self.con.commit()
        self.scan()
        self.assertIsNotNone(fleet.meta_get(self.con, "first_pass"))

    def test_serve_does_not_renice_itself(self):
        with mock.patch.object(fleet.os, "nice", create=True) as nice, mock.patch.object(fleet, "make_server") as ms, \
                mock.patch.object(fleet.threading, "Thread"), mock.patch.object(fleet, "connect"):
            ms.return_value.serve_forever.return_value = None
            fleet.cmd_serve(free_port())
        nice.assert_not_called()

    def test_scan_nices_itself_where_the_system_can(self):
        with mock.patch.object(fleet, "connect"), mock.patch.object(fleet, "scan", return_value={}), \
                mock.patch("builtins.print"):
            with mock.patch.object(fleet.os, "nice", create=True) as nice:
                self.assertEqual(fleet.cmd_scan(), 0)
                nice.assert_called_once_with(10)
            with mock.patch.object(fleet, "os", object()):  # Windows has no os.nice
                self.assertEqual(fleet.cmd_scan(), 0)


if __name__ == "__main__":
    unittest.main()
