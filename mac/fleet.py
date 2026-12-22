#!/usr/bin/env python3
"""Duet Bridge fleet view and cost meter: one local process that only READS what the runner and Claude Code write.

  python3 fleet.py serve            meter every 60 s + the page on http://127.0.0.1:8791 (loopback only)
  python3 fleet.py scan --once      one meter pass (the first one backfills every transcript)
  python3 fleet.py install          write ~/Library/LaunchAgents/<label>.plist and load it
                                    (label: $DUET_BRIDGE_FLEET_LABEL, default com.example.duet-bridge.fleet)
  python3 fleet.py uninstall        unload and remove it
  python3 fleet.py status           is it loaded, is the page up, how fresh is the meter

Meter. Every assistant row of every transcript (~/.claude/projects/<slug>/<sid>.jsonl, and the subagent transcripts
<sid>/subagents/agent-*.jsonl, which count toward the parent sid) becomes one `usage` row per (message.id, session):
Claude Code writes a message's usage on each of its content rows, so a repeat is the same call, counted once. A
message.id that also sits in another session (a resumed copy) is kept but marked dup and left out of totals.
Cost is the API list price (PRICES, per million tokens; fitted exactly to Claude Code's own costUSD on 2,000+ real
sessions). On a subscription plan, every dollar here is an "API list-price equivalent", never a bill.

Cost-state. Claude Code writes a {"type": "cost-state"} row at each turn end: the session's running totals, which
include its subagents AND side calls that never reach the transcript (titles, the auto-mode classifier, ...), 0-2 % of
spend. A session's true cost is therefore max(cost-state total, sum of its usage rows); the difference ("overhead") is
spread over the session's usage rows in proportion, so days and repos still add up to it. Observed so far: one
startTime per file, never a decrease. Should startTime change, a group whose first total is below the previous group's
last starts at 0 and is added; one that starts at or above it carried the old cost, and only its growth is added.

Attribution. bridge id: the Worker's session table (claude_id -> id, kind headless|live) through the runner's
duet-bg-sessions.json (claude_id -> transcript sid), remembered in meter.db because the Worker lists only its newest
50. workspace: the bridge session's own, else the longest [workspaces] path holding the row's cwd. repo: the in-flight
ledger's repo for a bridge work turn, else the main repo of the cwd's git checkout (a worktree counts as its repo).
Sessions with no bridge link are the user's own ("other"), shown and labelled.

Writes only meter.db (~/Library/Application Support/duet-bridge/) and ~/Library/Logs/duet-bridge-fleet.log. Never the
runner's config, ledger or log. Removable by unloading one launchd job (uninstall).
"""
import hmac
import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
# The runner's folder: its config.toml, duet-inflight.json and duet-bg-sessions.json. DUET_BRIDGE_CONFIG (set by
# the launchd plist) wins; else DUET_BRIDGE_LIVE_DIR (point it at the checkout the runner actually runs from, so a
# stale config.toml copy in another worktree never stands in for the live state); else this checkout's own mac/.
LIVE_DIR = Path(os.environ.get("DUET_BRIDGE_LIVE_DIR") or HERE).expanduser()
LIVE_CONFIG = LIVE_DIR / "config.toml"
if not os.environ.get("DUET_BRIDGE_CONFIG"):
    os.environ["DUET_BRIDGE_CONFIG"] = str(LIVE_CONFIG if LIVE_CONFIG.exists() else HERE / "config.toml")
sys.path.insert(0, str(HERE))

import bridge_common as bc  # noqa: E402  (config, Worker call(), in-flight ledger and bg-map paths)
import bridge_lanes  # noqa: E402
from bridge_turns import git_root  # noqa: E402

PYTHON = sys.executable  # the interpreter `fleet.py install` ran with goes into the plist
HOST, PORT = "127.0.0.1", 8791
LABEL = os.environ.get("DUET_BRIDGE_FLEET_LABEL") or "com.example.duet-bridge.fleet"
PLIST = Path(f"~/Library/LaunchAgents/{LABEL}.plist").expanduser()
TEMPLATE = HERE / "launchd" / "com.example.duet-bridge.fleet.plist.template"
DB_PATH = Path(os.environ.get("DUET_FLEET_DB") or "~/Library/Application Support/duet-bridge/meter.db").expanduser()
FLOG = Path("~/Library/Logs/duet-bridge-fleet.log").expanduser()
PROJECTS = bc.PROJECTS
SCAN_SECS = 60
STALE_SECS = 5 * 60
DOLLAR_LABEL = "API list-price equivalent"

# $ per million tokens: input, output, cache write 5m, cache write 1h, cache read. Fitted by least squares to
# Claude Code's own modelUsage.costUSD over a set of real sessions (max error < 1e-11 $); sonnet-5-5's
# 5m write never occurred in that data and is taken as 1.25x input, the rule every other model follows.
PRICES = {
    "claude-opus-5-5": (4, 20, 5, 8, 0.2),
    "claude-sonnet-5-5": (2, 10, 2.5, 4, 0.1),
    "claude-haiku-5-5": (0.1, 0.5, 0.125, 0.2, 0.01),
    "claude-opus-4-8": (5, 25, 6.25, 10, 0.5),
    "claude-sonnet-4-6": (3, 15, 3.75, 6, 0.3),
}
WEB_SEARCH_USD = 0.01
FREE_MODELS = {"<synthetic>"}  # Claude Code's own placeholder rows: no API call


def flog(msg: str) -> None:
    try:
        FLOG.parent.mkdir(parents=True, exist_ok=True)
        with FLOG.open("a", encoding="utf-8") as f:
            f.write(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}\n")
    except OSError:
        pass


def cost_of(model: str | None, u: dict) -> float | None:
    """List-price dollars of one API call, None for a model without a known price."""
    if model in FREE_MODELS:
        return 0.0
    p = PRICES.get(model or "")
    if p is None:
        return None
    w1h, w5m = split_writes(u)
    web = (u.get("server_tool_use") or {}).get("web_search_requests") or 0
    return ((u.get("input_tokens") or 0) * p[0] + (u.get("output_tokens") or 0) * p[1] + w5m * p[2] + w1h * p[3]
            + (u.get("cache_read_input_tokens") or 0) * p[4]) / 1e6 + web * WEB_SEARCH_USD


def split_writes(u: dict) -> tuple[int, int]:
    """(1h cache writes, 5m cache writes). Rows without the breakdown count as 5m, the API's default."""
    total = u.get("cache_creation_input_tokens") or 0
    cc = u.get("cache_creation") or {}
    h1 = cc.get("ephemeral_1h_input_tokens") or 0
    return h1, cc.get("ephemeral_5m_input_tokens", max(0, total - h1)) or 0


# ---- database ----

SCHEMA = """
CREATE TABLE IF NOT EXISTS usage(
  msg_id TEXT NOT NULL, claude_sid TEXT NOT NULL, sub TEXT NOT NULL DEFAULT '', dup INTEGER NOT NULL DEFAULT 0,
  cwd TEXT, workspace TEXT, repo TEXT, model TEXT, ts REAL, day TEXT,
  input INTEGER, output INTEGER, cache_write INTEGER, cache_write_1h INTEGER, cache_read INTEGER, web_search INTEGER,
  cost REAL, PRIMARY KEY(msg_id, claude_sid));
CREATE INDEX IF NOT EXISTS usage_msg ON usage(msg_id);
CREATE INDEX IF NOT EXISTS usage_day ON usage(day);
CREATE TABLE IF NOT EXISTS cost_state(
  claude_sid TEXT NOT NULL, start_time INTEGER NOT NULL, ts REAL, first_total REAL, total_cost_usd REAL,
  model_usage_json TEXT, unknown_model INTEGER, PRIMARY KEY(claude_sid, start_time));
CREATE TABLE IF NOT EXISTS scan_pos(path TEXT PRIMARY KEY, inode INTEGER, offset INTEGER, mtime REAL, size INTEGER);
CREATE TABLE IF NOT EXISTS sessions(
  claude_sid TEXT PRIMARY KEY, name TEXT, first_cwd TEXT, first_ts REAL, last_ts REAL, duet INTEGER DEFAULT 0,
  bridge_id TEXT, kind TEXT, b_workspace TEXT, b_repo TEXT, b_checkout TEXT);
CREATE TABLE IF NOT EXISTS repo_cache(cwd TEXT PRIMARY KEY, repo TEXT);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
"""


def connect(path: Path | None = None, autocommit: bool = False) -> sqlite3.Connection:
    """autocommit: the server's reader, which must never sit in an implicit write transaction (that held the write
    lock and failed the meter's scan with "database is locked")."""
    path = Path(path or DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=30, check_same_thread=False, isolation_level=None if autocommit else "")
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.executescript(SCHEMA)
    return con


def meta_get(con, k: str, default=None):
    r = con.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return json.loads(r[0]) if r else default


def meta_set(con, k: str, v) -> None:
    con.execute("INSERT INTO meta(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, json.dumps(v)))


# ---- attribution ----

def workspaces() -> dict[str, str]:
    return {name: str(Path(p).expanduser()) for name, p in bc.CFG.get("workspaces", {}).items()}


def slashed(path: str) -> str:
    """path with / between folders, so prefixes compare: Windows paths come with either slash. Unchanged elsewhere."""
    return path.replace("\\", "/") if bc.IS_WINDOWS else path


def workspace_of(cwd: str | None, spaces: dict[str, str] | None = None, repo: str | None = None) -> str | None:
    """The workspace whose folder holds cwd, the longest match winning (case-insensitive, as macOS paths are:
    ~/code/My-App and ~/code/my-app are one); else the workspace whose folder is the main checkout of
    repo (a worktree elsewhere, e.g. ~/duet-worktrees/my-app/...); None outside every one."""
    if not cwd:
        return None
    spaces = workspaces() if spaces is None else spaces
    low, best = slashed(cwd).lower(), None
    for name, root in spaces.items():
        root = slashed(root).rstrip("/").lower()
        if (low == root or low.startswith(root + "/")) and (best is None or len(root) > len(best[1])):
            best = (name, root)
    if best:
        return best[0]
    if repo:
        for name, root in spaces.items():
            if Path(root).name.lower() == repo.lower():
                return name
    return None


LANES = bridge_lanes.LANES  # config.toml lanes_dir
_repo_mem: dict[str, str | None] = {}


def repo_of(cwd: str | None, con=None) -> str | None:
    """The name of the main repo whose checkout (main or worktree) holds cwd; remembered, so a worktree removed later
    keeps its repo. Gone folders under the lanes folder (lanes_dir)/<repo>/ still map to <repo>."""
    if not cwd:
        return None
    if cwd in _repo_mem:
        return _repo_mem[cwd]
    if con is not None:
        r = con.execute("SELECT repo FROM repo_cache WHERE cwd=?", (cwd,)).fetchone()
        if r:
            _repo_mem[cwd] = r[0]
            return r[0]
    repo = None
    here = Path(cwd)
    while not here.is_dir() and here.parent != here and here.parent != Path.home():
        here = here.parent  # a removed worktree inside its repo (my-app/.claude/worktrees/x) still finds the repo
    if here.is_dir():
        root = git_root(here)
        repo = Path(root).name if root else None
    if repo is None:
        lanes, at = slashed(str(LANES)) + "/", slashed(cwd)
        if at.startswith(lanes):
            repo = at[len(lanes):].split("/")[0] or None
    _repo_mem[cwd] = repo
    if con is not None and (repo is not None or Path(cwd).is_dir() is False):
        con.execute("INSERT OR REPLACE INTO repo_cache(cwd, repo) VALUES(?, ?)", (cwd, repo))
    return repo


# ---- the scanner ----

TS_RE = re.compile(rb'"timestamp":"([^"]+)"')
DUET_NAME = re.compile(r"^Session from Duet: (.+)$", re.M)


def parse_ts(s: str | None) -> float | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def local_day(ts: float) -> str:
    return datetime.fromtimestamp(ts).date().isoformat()


def transcripts(root: Path = None) -> list[tuple[Path, str, str]]:
    """(path, claude sid, subagent name) for every main and subagent transcript."""
    root = Path(root or PROJECTS)
    out = [(p, p.stem, "") for p in root.glob("*/*.jsonl")]
    out += [(p, p.parent.parent.name, p.stem) for p in root.glob("*/*/subagents/*.jsonl")]
    return out


def scan_file(con, path: Path, sid: str, sub: str, spaces: dict) -> int:
    """Read what is new in one transcript since its saved position. A file that shrank or was replaced (another inode)
    is read again from 0; rows are keyed, so a re-read never counts twice. Only whole lines are read."""
    try:
        st = path.stat()
    except OSError:
        return 0
    pos = con.execute("SELECT inode, offset, mtime, size FROM scan_pos WHERE path=?", (str(path),)).fetchone()
    offset = 0
    if pos and pos[0] == st.st_ino and st.st_size >= pos[1]:
        if st.st_size == pos[3] and st.st_mtime == pos[2]:
            return 0
        offset = pos[1]
    with path.open("rb") as f:
        f.seek(offset)
        data = f.read()
    end = data.rfind(b"\n") + 1
    rows, last_ts = 0, None
    for line in data[:end].split(b"\n"):
        m = TS_RE.search(line)
        if m:
            last_ts = parse_ts(m.group(1).decode())
        if b'"assistant"' in line and b'"usage"' in line:
            rows += _usage_row(con, line, sid, sub, spaces)
        elif b'"cost-state"' in line and not sub:
            rows += _cost_row(con, line, sid, last_ts or st.st_mtime)
        elif offset == 0 and not sub and b"Session from Duet: " in line:
            _duet_name(con, line, sid)
    con.execute("INSERT OR REPLACE INTO scan_pos(path, inode, offset, mtime, size) VALUES(?,?,?,?,?)",
                (str(path), st.st_ino, offset + end, st.st_mtime if end == len(data) else 0, st.st_size))
    return rows


def _usage_row(con, line: bytes, sid: str, sub: str, spaces: dict) -> int:
    try:
        r = json.loads(line)
    except ValueError:
        return 0
    m = r.get("message")
    if r.get("type") != "assistant" or not isinstance(m, dict) or not m.get("id") or not m.get("usage"):
        return 0
    u, cwd = m["usage"], r.get("cwd")
    ts = parse_ts(r.get("timestamp")) or time.time()
    h1, _ = split_writes(u)
    # The first session seen with a message owns it; a re-read of the owner keeps it (the copy is the dup).
    dup = con.execute("SELECT 1 FROM usage WHERE msg_id=? AND claude_sid<>? AND dup=0 LIMIT 1", (m["id"], sid)).fetchone()
    con.execute("""INSERT OR REPLACE INTO usage(msg_id, claude_sid, sub, dup, cwd, workspace, repo, model, ts, day,
                   input, output, cache_write, cache_write_1h, cache_read, web_search, cost)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (m["id"], sid, sub, 1 if dup else 0, cwd, workspace_of(cwd, spaces, repo_of(cwd, con)), repo_of(cwd, con),
                 m.get("model"),
                 ts, local_day(ts), u.get("input_tokens") or 0, u.get("output_tokens") or 0,
                 u.get("cache_creation_input_tokens") or 0, h1, u.get("cache_read_input_tokens") or 0,
                 (u.get("server_tool_use") or {}).get("web_search_requests") or 0, cost_of(m.get("model"), u)))
    con.execute("""INSERT INTO sessions(claude_sid, first_cwd, first_ts, last_ts) VALUES(?,?,?,?)
                   ON CONFLICT(claude_sid) DO UPDATE SET last_ts=max(coalesce(last_ts, 0), excluded.last_ts),
                   first_cwd=coalesce(first_cwd, excluded.first_cwd), first_ts=min(coalesce(first_ts, 9e18), excluded.first_ts)""",
                (sid, cwd, ts, ts))
    return 1


def _cost_row(con, line: bytes, sid: str, ts: float) -> int:
    try:
        r = json.loads(line)
    except ValueError:
        return 0
    if r.get("type") != "cost-state" or r.get("totalCostUSD") is None:
        return 0
    total = float(r["totalCostUSD"])
    # One row per (sid, startTime): its first total and its largest (totals only grow inside one startTime).
    con.execute("""INSERT INTO cost_state(claude_sid, start_time, ts, first_total, total_cost_usd, model_usage_json,
                   unknown_model) VALUES(?,?,?,?,?,?,?)
                   ON CONFLICT(claude_sid, start_time) DO UPDATE SET
                     first_total=min(first_total, excluded.first_total),
                     ts=CASE WHEN excluded.total_cost_usd >= total_cost_usd THEN excluded.ts ELSE ts END,
                     model_usage_json=CASE WHEN excluded.total_cost_usd >= total_cost_usd THEN excluded.model_usage_json
                                           ELSE model_usage_json END,
                     unknown_model=max(unknown_model, excluded.unknown_model),
                     total_cost_usd=max(total_cost_usd, excluded.total_cost_usd)""",
                (r.get("sessionId") or sid, int(r.get("startTime") or 0), ts, total, total,
                 json.dumps(r.get("modelUsage") or {}), 1 if r.get("hasUnknownModelCost") else 0))
    return 1


def _duet_name(con, line: bytes, sid: str) -> None:
    try:
        r = json.loads(line)
    except ValueError:
        return
    if r.get("type") != "user":
        return
    c = (r.get("message") or {}).get("content")
    text = c if isinstance(c, str) else " ".join(b.get("text", "") for b in c or [] if isinstance(b, dict))
    m = DUET_NAME.search(text)
    if m:
        con.execute("""INSERT INTO sessions(claude_sid, name, duet) VALUES(?,?,1)
                       ON CONFLICT(claude_sid) DO UPDATE SET name=coalesce(name, excluded.name), duet=1""",
                    (sid, m.group(1).strip()[:200]))


def session_total(groups: list[tuple[int, float, float]]) -> float:
    """A session's cost-state total over its startTime groups [(start_time, first_total, last_total)], in order.
    A group that starts at or above the previous one's last total carried it (add only its growth); one that starts
    below it began at 0 (add all of it)."""
    total, prev = 0.0, None
    for _, first, last in sorted(groups):
        total += (last - prev) if prev is not None and first >= prev else last
        prev = last
    return total


def scan(con, root: Path = None, budget_files: int = 200) -> dict:
    """One meter pass: every transcript, committing every budget_files files so the DB lock is held only briefly."""
    t0 = time.time()
    spaces = workspaces()
    files = transcripts(root)
    first = meta_get(con, "first_pass") is None
    if first and meta_get(con, "gen") is not None:  # a database a version without this mark filled completely
        meta_set(con, "first_pass", time.time())
        first = False
    rows = changed = 0
    for i, (path, sid, sub) in enumerate(files, 1):
        n = scan_file(con, path, sid, sub, spaces)
        rows += n
        changed += bool(n)
        if i % budget_files == 0:
            if first:
                meta_set(con, "backfill_progress", [i, len(files)])
            con.commit()
    refresh_links(con)
    if first:
        meta_set(con, "first_pass", time.time())  # same commit as the data: totals are whole from here on
    secs = time.time() - t0
    meta_set(con, "last_scan", time.time())
    meta_set(con, "last_scan_secs", round(secs, 2))
    meta_set(con, "files", len(files))
    meta_set(con, "gen", (meta_get(con, "gen", 0) or 0) + 1)
    con.commit()
    return {"files": len(files), "changed": changed, "rows": rows, "secs": round(secs, 2)}


# ---- live state: the runner's files, the Worker and Claude Code ----

def read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8") or "{}")
    except (OSError, ValueError):
        return {}


def worker_sessions() -> list[dict] | None:
    """The Worker's session table, None when out of reach. Never logs the token or the URL."""
    try:
        return bc.call("GET", "sessions?all=1").get("sessions", [])
    except SystemExit:
        return None
    except Exception:
        return None


def worker_runners() -> list[dict]:
    """The Worker's runner registry (multi-machine routing): [] when routing is off or the Worker is out of reach."""
    try:
        return bc.call("GET", "status").get("runners") or []
    except SystemExit:
        return []
    except Exception:
        return []


def agents() -> list[dict]:
    try:
        r = subprocess.run([bc.CLAUDE, "agents", "--json", "--all"], capture_output=True, encoding="utf-8", errors="replace", timeout=30)
        return [a for a in json.loads(r.stdout or "[]") if isinstance(a, dict)]
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return []


class Cache:
    """A value refreshed at most every ttl seconds (the page polls every 5 s; the Worker need not see that)."""

    def __init__(self, fn, ttl: float):
        self.fn, self.ttl, self.at, self.val, self.lock = fn, ttl, 0.0, None, threading.Lock()

    def get(self, fresh: bool = False):
        with self.lock:
            if fresh or time.time() - self.at > self.ttl:
                self.val, self.at = self.fn(), time.time()
            return self.val


WORKER = Cache(worker_sessions, 15)
AGENTS = Cache(agents, 5)
RUNNERS = Cache(worker_runners, 15)


def refresh_links(con, sessions: list[dict] | None = None) -> None:
    """Remember which transcript belongs to which bridge session (the Worker lists only its newest 50)."""
    sessions = WORKER.get() if sessions is None else sessions
    bg = read_json(bc.BG_MAP)
    for s in sessions or []:
        cid = s.get("claude_id")
        if not cid:
            continue
        sid = bg.get(cid, cid)
        kind = "bridge-live" if s.get("kind") == "live" else "bridge-headless"
        con.execute("""INSERT INTO sessions(claude_sid, name, bridge_id, kind, b_workspace) VALUES(?,?,?,?,?)
                       ON CONFLICT(claude_sid) DO UPDATE SET bridge_id=excluded.bridge_id, kind=excluded.kind,
                       b_workspace=excluded.b_workspace, name=coalesce(excluded.name, name)""",
                    (sid, s.get("name"), s["id"], kind, s.get("workspace")))
    for sid in set(bg.values()):
        con.execute("""INSERT INTO sessions(claude_sid, kind) VALUES(?, 'bridge-headless')
                       ON CONFLICT(claude_sid) DO UPDATE SET kind=coalesce(kind, 'bridge-headless')""", (sid,))
    for e in read_json(bc.INFLIGHT).values():
        if e.get("sid") and e.get("repo"):
            con.execute("""INSERT INTO sessions(claude_sid, b_repo, b_checkout) VALUES(?,?,?)
                           ON CONFLICT(claude_sid) DO UPDATE SET b_repo=excluded.b_repo, b_checkout=excluded.b_checkout""",
                        (e["sid"], Path(e["repo"]).name, e.get("checkout")))
    con.commit()


def free_pct() -> int | None:
    return bridge_lanes.free_pct()


def swap() -> tuple[float, float] | None:
    """(used MB, total MB) of swap."""
    try:
        out = subprocess.run(["/usr/sbin/sysctl", "-n", "vm.swapusage"], capture_output=True, encoding="utf-8", errors="replace", timeout=10).stdout
        t = re.search(r"total = ([\d.]+)M", out)
        u = re.search(r"used = ([\d.]+)M", out)
        return (float(u.group(1)), float(t.group(1))) if t and u else None
    except (OSError, subprocess.TimeoutExpired):
        return None


# ---- costs ----

class Costs:
    """Every (session, day, workspace, repo) cost bucket with cost-state overhead spread in; rebuilt after a scan."""

    def __init__(self, con):
        self.con, self.gen, self.rows, self.lock = con, None, [], threading.Lock()

    def buckets(self) -> list[dict]:
        """Built inside one read transaction, so a scan committing meanwhile is either all in or all out (WAL
        snapshot). Until the first full pass has committed there are no totals to show: an empty list."""
        with self.lock:
            self.con.execute("BEGIN")
            try:
                gen = meta_get(self.con, "gen")
                if meta_get(self.con, "first_pass") is None:
                    self.rows, self.gen = [], None
                elif gen != self.gen:
                    self.rows, self.gen = build_buckets(self.con), gen
            finally:
                self.con.execute("COMMIT")
            return self.rows


def build_buckets(con) -> list[dict]:
    info = {r[0]: r[1:] for r in con.execute(
        "SELECT claude_sid, name, kind, bridge_id, b_workspace, b_repo, first_cwd, duet FROM sessions")}
    groups: dict[str, list] = {}
    cs_ts: dict[str, float] = {}
    for sid, st, ts, first, last in con.execute(
            "SELECT claude_sid, start_time, ts, first_total, total_cost_usd FROM cost_state"):
        groups.setdefault(sid, []).append((st, first, last))
        cs_ts[sid] = max(cs_ts.get(sid, 0), ts or 0)
    raw = con.execute("""SELECT claude_sid, day, workspace, repo,
        sum(CASE WHEN dup=0 THEN coalesce(cost,0) END), sum(coalesce(cost,0)),
        sum(CASE WHEN dup=0 THEN input+output+cache_write+cache_read END), sum(CASE WHEN dup=0 THEN output END),
        sum(CASE WHEN dup=0 AND cost IS NULL THEN 1 ELSE 0 END), max(ts), min(ts), count(*),
        sum(CASE WHEN dup=0 THEN input END), sum(CASE WHEN dup=0 THEN cache_read END),
        sum(CASE WHEN dup=0 THEN cache_write END)
        FROM usage GROUP BY claude_sid, day, workspace, repo""").fetchall()
    per_sid: dict[str, float] = {}
    for r in raw:
        per_sid[r[0]] = per_sid.get(r[0], 0) + (r[5] or 0)
    out = []

    def label(sid, ws, repo):
        name, kind, bid, bws, brepo, first_cwd, duet = info.get(sid, (None,) * 7)
        kind = kind or ("bridge-headless" if duet else "other")
        return {"name": name, "kind": kind, "bridge_id": bid, "workspace": bws or ws or "(none)",
                "repo": brepo or repo or "(no repo)"}

    for sid, day, ws, repo, cost, cost_all, tokens, output, unknown, last, first, n, inp, cread, cwrite in raw:
        cs = session_total(groups[sid]) if sid in groups else 0.0
        used = per_sid.get(sid, 0)
        share = max(0.0, cs - used) / used if used > 0 else 0.0
        out.append({"sid": sid, "day": day, "cost": (cost or 0) + (cost_all or 0) * share, "tokens": tokens or 0,
                    "output": output or 0, "input": inp or 0, "cache_read": cread or 0, "cache_write": cwrite or 0,
                    "share": share, "unknown": unknown or 0, "last": last, "first": first, **label(sid, ws, repo)})
    for sid, gs in groups.items():  # cost-state with no transcript usage (side calls only)
        if per_sid.get(sid, 0) <= 0 and session_total(gs) > 0:
            first_cwd = (info.get(sid) or (None,) * 7)[5]
            ts = cs_ts.get(sid) or time.time()
            out.append({"sid": sid, "day": local_day(ts), "cost": session_total(gs), "tokens": 0, "output": 0,
                        "input": 0, "cache_read": 0, "cache_write": 0, "share": 0.0, "unknown": 0, "last": ts, "first": ts, **label(sid, workspace_of(first_cwd, None, repo_of(first_cwd)), repo_of(first_cwd))})
    return out


def group_costs(buckets: list[dict], group: str, days: int | None, today: date | None = None) -> list[dict]:
    today = today or date.today()
    since = (today - timedelta(days=days - 1)).isoformat() if days else ""
    agg: dict[str, dict] = {}
    for b in buckets:
        if b["day"] < since:
            continue
        key = b["sid"] if group == "session" else b[{"workspace": "workspace", "repo": "repo", "day": "day"}[group]]
        a = agg.setdefault(key, {"key": key, "cost": 0.0, "tokens": 0, "output": 0, "sessions": set(), "unknown": 0})
        a["cost"] += b["cost"]
        a["tokens"] += b["tokens"]
        a["output"] += b["output"]
        a["unknown"] += b["unknown"]
        a["sessions"].add(b["sid"])
        if group == "session":
            a.update({k: b[k] for k in ("name", "kind", "bridge_id", "workspace", "repo")})
            a["last"] = max(a.get("last") or 0, b["last"] or 0)
    rows = []
    for a in agg.values():
        a["sessions"] = len(a["sessions"])
        a["cost"] = round(a["cost"], 4)
        rows.append(a)
    if group == "day":
        have = {r["key"] for r in rows}
        for i in range(days or 0):  # empty days still get a bar slot
            d = (today - timedelta(days=i)).isoformat()
            if d not in have:
                rows.append({"key": d, "cost": 0.0, "tokens": 0, "output": 0, "sessions": 0, "unknown": 0})
        return sorted(rows, key=lambda r: r["key"])
    return sorted(rows, key=lambda r: -r["cost"])


def hourly(con, buckets: list[dict], day: str | None = None) -> list[dict]:
    """Spend per local hour of one day (today), each call priced and its session's cost-state share spread in."""
    day = day or date.today().isoformat()
    share = {b["sid"]: b["share"] for b in buckets}
    hours = [{"hour": h, "cost": 0.0, "calls": 0} for h in range(24)]
    for sid, ts, cost in con.execute("SELECT claude_sid, ts, cost FROM usage WHERE day=? AND dup=0", (day,)):
        h = hours[datetime.fromtimestamp(ts).hour]
        h["cost"] += (cost or 0) * (1 + share.get(sid, 0))
        h["calls"] += 1
    for h in hours:
        h["cost"] = round(h["cost"], 4)
    return hours


def cache_ratio(buckets: list[dict], since: str = "") -> float | None:
    """Cache reads over all input tokens (fresh input + cache writes + cache reads), for days >= since."""
    read = sum(b["cache_read"] for b in buckets if b["day"] >= since)
    total = read + sum(b["input"] + b["cache_write"] for b in buckets if b["day"] >= since)
    return round(read / total, 4) if total else None


# ---- the fleet ----

def queue_reasons(ledger: dict, cfg: dict, free: int | None) -> dict[str, str]:
    """Why each queued turn waits, by the runner's own rules (duet-bridge.py take_turn, start_ready, memory_hold)."""
    running = [e for k, e in ledger.items() if not e.get("queued")]
    work = [e for e in running if e.get("mode") == "work"]
    width = int(cfg.get("max_parallel", 3))
    wmax = min(int(cfg.get("max_work_parallel", 2)), width)
    floor = int(cfg.get("work_min_free_pct", 15))
    taken = {e.get("checkout") for e in work if e.get("checkout")}
    out = {}
    for key, e in sorted(((k, e) for k, e in ledger.items() if e.get("queued")), key=lambda kv: kv[1].get("claimed", 0)):
        s = (e.get("turn") or {}).get("session") or {}
        bid = s.get("id") or key
        checkout, repo = s.get("checkout"), s.get("repo")
        if any(k == f"{bid}#auto" for k in ledger):
            why = "its session is running an auto-turn"
        elif checkout and checkout in taken:
            why = f"same checkout busy ({Path(checkout).name})"
        elif repo and sum(1 for w in work if w.get("repo") == repo) >= bc.repo_work_max(s.get("workspace")):
            why = f"repo_work_max reached ({Path(repo).name} {bc.repo_work_max(s.get('workspace'))}/{bc.repo_work_max(s.get('workspace'))})"
        elif e.get("mode") == "work" and work and free is not None and free < floor:
            why = f"memory hold (free {free}% < {floor}%)"
        elif len(running) >= width or (e.get("mode") == "work" and len(work) >= wmax):
            why = "slots full"
        else:
            why = "waiting for the runner's next pass"
        if checkout:
            taken.add(checkout)  # a later turn on the same checkout waits behind this one
        out[key] = why
    return out


def iso(ts: float | None) -> str | None:
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds") if ts else None


FETCH = object()  # fleet()'s default: read the live value


def fleet(con, costs: Costs, sessions=FETCH, agent_rows=FETCH, ledger=FETCH, free=FETCH, swap_mb=FETCH,
          runners=FETCH) -> dict:
    """The /api/fleet document. Each argument defaults to the live value (tests pass fixtures; sessions None means
    the Worker is out of reach)."""
    cfg = bc.CFG
    sessions = WORKER.get() if sessions is FETCH else sessions
    agent_rows = AGENTS.get() if agent_rows is FETCH else agent_rows
    ledger = read_json(bc.INFLIGHT) if ledger is FETCH else ledger
    free = free_pct() if free is FETCH else free
    swap_mb = swap() if swap_mb is FETCH else swap_mb
    runners = RUNNERS.get() if runners is FETCH else runners
    bg = read_json(bc.BG_MAP)
    buckets = costs.buckets()
    today = date.today().isoformat()
    by_sid: dict[str, dict] = {}
    for b in buckets:
        s = by_sid.setdefault(b["sid"], {"total": 0.0, "today": 0.0, "tokens": 0, "last": 0, "repos": {},
                                         "detail": {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}})
        for k in s["detail"]:
            s["detail"][k] += b[k]
        s["repos"][b["repo"]] = s["repos"].get(b["repo"], 0) + b["cost"]
        s["total"] += b["cost"]
        s["tokens"] += b["tokens"]
        s["last"] = max(s["last"], b["last"] or 0)
        if b["day"] == today:
            s["today"] += b["cost"]
    reasons = queue_reasons(ledger, cfg, free)
    agents_by_sid = {a.get("sessionId"): a for a in agent_rows if a.get("sessionId")}
    rows, seen = [], set()

    def money(sid):
        c = by_sid.get(sid) or {}
        repos = c.get("repos") or {}
        return {"cost_today": round(c.get("today", 0), 4), "cost_total": round(c.get("total", 0), 4),
                "metered_repo": max(repos, key=repos.get) if repos else None,
                "tokens": c.get("tokens", 0), "transcript_last": c.get("last") or None,
                "token_detail": c.get("detail") or {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}}

    for s in sessions or []:
        bid = s["id"]
        sid = bg.get(s.get("claude_id"), s.get("claude_id")) if s.get("claude_id") else None
        run = ledger.get(bid) if not (ledger.get(bid) or {}).get("queued") else None
        run = run or ledger.get(f"{bid}#auto")
        queued = (ledger.get(bid) or {}).get("queued")
        a = agents_by_sid.get(sid) or {}
        if s.get("status") == "ended":
            if not (run or a.get("status") == "busy"):
                continue
            state, why = "ended", "stopping" if run else ""
        elif queued:
            state, why = "queued", reasons.get(bid, "")
        elif run or s.get("status") == "busy" or a.get("status") == "busy":
            state, why = "running", ("auto-turn" if run and run.get("auto") else "")
        else:
            state, why = "idle", ""
        e = run or (ledger.get(bid) or {}).get("turn", {}).get("session") or {}
        m = money(sid)
        last = m["transcript_last"] or parse_ts(s.get("last_seen"))  # last_seen is a live window's heartbeat
        rows.append({"bridge_id": bid, "claude_sid": sid, "name": s.get("name"), "workspace": s.get("workspace"),
                     "repo": Path(e["repo"]).name if e.get("repo") else m["metered_repo"], "checkout": e.get("checkout"),
                     "kind": "bridge-live" if s.get("kind") == "live" else "bridge-headless",
                     "mode": s.get("mode"), "state": state, "why": why,
                     "started": iso(run.get("started")) if run else s.get("created_at"),
                     "deadline": iso(run.get("deadline")) if run else None, "last_activity": iso(last),
                     "stoppable": s.get("status") != "ended", **m})
        if sid:
            seen.add(sid)
    for a in agent_rows:
        sid = a.get("sessionId")
        if not sid or sid in seen:
            continue
        if a.get("kind") == "background" and a.get("status") != "busy" and a.get("state") not in ("working", "blocked"):
            continue  # finished background sessions are history, not fleet
        seen.add(sid)
        m = money(sid)
        kind = "bridge-headless" if sid in bg.values() else "other"
        rows.append({"bridge_id": None, "claude_sid": sid, "name": a.get("name"), "workspace": workspace_of(a.get("cwd"), None, repo_of(a.get("cwd"))),
                     "repo": repo_of(a.get("cwd")), "checkout": a.get("cwd"), "kind": kind,
                     "mode": a.get("kind"), "state": "running" if a.get("status") == "busy" or a.get("state") == "working"
                     else ("blocked" if a.get("state") == "blocked" else "idle"), "why": "",
                     "started": iso(a["startedAt"] / 1000) if a.get("startedAt") else None, "deadline": None,
                     "last_activity": iso(m["transcript_last"]), "stoppable": False, **m})
    order = {"running": 0, "queued": 1, "blocked": 2, "ended": 3, "idle": 4}
    rows.sort(key=lambda r: (order.get(r["state"], 9), -(parse_ts(r["last_activity"]) or 0)))
    running = [e for e in ledger.values() if not e.get("queued")]
    work = [e for e in running if e.get("mode") == "work"]
    width = int(cfg.get("max_parallel", 3))
    repos: dict[str, dict] = {}
    for e in work:
        if e.get("repo"):
            ws = ((e.get("session") or {}).get("workspace"))
            r = repos.setdefault(e["repo"], {"repo": Path(e["repo"]).name, "path": e["repo"], "work": 0,
                                              "max": bc.repo_work_max(ws)})
            r["work"] += 1
    floor = int(cfg.get("work_min_free_pct", 15))
    last_scan = meta_get(con, "last_scan")
    age = time.time() - last_scan if last_scan else None
    spend = {"today": 0.0, "d7": 0.0, "d30": 0.0, "all": 0.0}
    d7 = (date.today() - timedelta(days=6)).isoformat()
    d30 = (date.today() - timedelta(days=29)).isoformat()
    for b in buckets:
        spend["all"] += b["cost"]
        spend["today"] += b["cost"] if b["day"] == today else 0
        spend["d7"] += b["cost"] if b["day"] >= d7 else 0
        spend["d30"] += b["cost"] if b["day"] >= d30 else 0
    return {
        "now": iso(time.time()), "dollar_label": DOLLAR_LABEL, "worker": "ok" if sessions is not None else "unreachable",
        "slots": {"used": len(running), "max": width, "work_used": len(work),
                  "work_max": min(int(cfg.get("max_work_parallel", 2)), width),
                  "queued": sum(1 for e in ledger.values() if e.get("queued"))},
        "repos": sorted(repos.values(), key=lambda r: r["repo"]),
        "memory": {"free_pct": free, "hold_pct": floor, "hold": free is not None and free < floor and bool(work),
                   "swap_used_mb": swap_mb[0] if swap_mb else None, "swap_total_mb": swap_mb[1] if swap_mb else None},
        "meter": {"last_scan": iso(last_scan), "age_s": round(age) if age is not None else None,
                  "backfilling": meta_get(con, "first_pass") is None,
                  "progress": meta_get(con, "backfill_progress") if meta_get(con, "first_pass") is None else None,
                  "stale": meta_get(con, "first_pass") is not None and (age is None or age > STALE_SECS),
                  "files": meta_get(con, "files"),
                  "scan_secs": meta_get(con, "last_scan_secs")},
        "spend": {k: round(v, 2) for k, v in spend.items()},
        "cache_hit": {"today": cache_ratio(buckets, today), "d7": cache_ratio(buckets, d7)},
        "active": sum(1 for r in rows if r["state"] in ("running", "queued", "blocked")),
        "sessions": rows,
        # Multi-machine routing: every runner the Worker knows ([] with routing off). Shown only when there are any.
        "runners": [{k: r.get(k) for k in ("id", "host", "last_seen", "slots", "free_pct", "live", "down", "sessions", "duplicate")}
                    for r in runners or []],
    }


# ---- HTTP ----

class App:
    def __init__(self, con, port: int = PORT):
        self.con, self.port = con, port
        self.costs = Costs(con)
        self.csrf = secrets.token_urlsafe(32)
        self.nonce = secrets.token_urlsafe(16)
        self.hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        self.lock = threading.Lock()  # one sqlite connection, one reader at a time

    def stop(self, bridge_id: str) -> tuple[int, dict]:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", bridge_id):
            return 400, {"error": "bad session id"}
        sessions = WORKER.get(fresh=True)
        if sessions is None:
            return 503, {"error": "the Worker is out of reach"}
        s = next((s for s in sessions if s.get("id") == bridge_id), None)
        if s is None:
            return 404, {"error": "no such session in the Worker's table"}
        if s.get("status") == "ended":
            return 409, {"error": "already ended"}
        try:
            bc.call("POST", f"sessions/{bridge_id}/end")
        except SystemExit:
            return 503, {"error": "the bridge is not set up on this Mac"}
        except Exception as e:
            flog(f"stop {bridge_id}: the Worker refused: {type(e).__name__}")
            return 502, {"error": "the Worker did not end it"}
        flog(f"stop {bridge_id} ({s.get('name')}): ended at the Worker; the runner stops its turn within ~60 s")
        WORKER.get(fresh=True)
        return 200, {"ok": True, "ended": bridge_id}


def make_handler(app: App):
    class H(BaseHTTPRequestHandler):
        server_version = "duet-fleet"
        sys_version = ""

        def log_message(self, fmt, *args):
            pass

        def send(self, code: int, body: bytes, ctype: str, extra: dict | None = None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def json(self, code: int, obj):
            self.send(code, json.dumps(obj).encode(), "application/json")

        def host_ok(self) -> bool:
            if self.headers.get("Host") not in app.hosts:
                self.json(421, {"error": "wrong host"})  # DNS rebinding: only our own loopback names
                return False
            return True

        def do_GET(self):
            if not self.host_ok():
                return
            path, _, query = self.path.partition("?")
            q = dict(p.split("=", 1) for p in query.split("&") if "=" in p)
            try:
                if path == "/":
                    csp = (f"default-src 'none'; script-src 'nonce-{app.nonce}'; style-src 'unsafe-inline'; "
                           "connect-src 'self'; img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
                    page = PAGE.replace("__CSRF__", app.csrf).replace("__NONCE__", app.nonce)
                    self.send(200, page.encode(), "text/html; charset=utf-8", {"Content-Security-Policy": csp})
                elif path == "/api/fleet":
                    with app.lock:
                        self.json(200, fleet(app.con, app.costs))
                elif path == "/api/costs":
                    group = q.get("group", "workspace")
                    if group == "hour":
                        with app.lock:
                            rows = hourly(app.con, app.costs.buckets())
                        return self.json(200, {"group": "hour", "day": date.today().isoformat(),
                                               "dollar_label": DOLLAR_LABEL, "rows": rows})
                    if group not in ("workspace", "repo", "day", "session"):
                        return self.json(400, {"error": "group is workspace, repo, day, session or hour"})
                    days = int(q["days"]) if q.get("days", "").isdigit() else (14 if group == "day" else None)
                    with app.lock:
                        rows = group_costs(app.costs.buckets(), group, days)
                    self.json(200, {"group": group, "days": days, "dollar_label": DOLLAR_LABEL,
                                    "rows": rows[:200] if group == "session" else rows})
                else:
                    self.json(404, {"error": "not found"})
            except Exception as e:
                flog(f"GET {path} failed: {type(e).__name__}: {e}")
                self.json(500, {"error": "internal error"})

        def do_POST(self):
            if not self.host_ok():
                return
            if self.headers.get("Origin") != f"http://{self.headers.get('Host')}":
                return self.json(403, {"error": "cross-origin request"})
            if not hmac.compare_digest(self.headers.get("X-Fleet-Token", ""), app.csrf):
                return self.json(403, {"error": "bad or missing token"})
            m = re.fullmatch(r"/api/sessions/([^/]+)/stop", self.path)
            if not m:
                return self.json(404, {"error": "not found"})
            code, body = app.stop(m.group(1))
            self.json(code, body)

        def do_PUT(self):
            self.json(405, {"error": "method not allowed"})

        do_DELETE = do_PATCH = do_PUT

    return H


def make_server(con, host: str = HOST, port: int = PORT) -> ThreadingHTTPServer:
    if host != "127.0.0.1":
        raise ValueError(f"fleet view binds 127.0.0.1 only, not {host!r}")
    app = App(con, port)
    srv = ThreadingHTTPServer((host, port), make_handler(app))
    srv.app = app
    return srv


def meter_loop(stop: threading.Event) -> None:
    con = connect()
    while not stop.is_set():
        try:
            r = scan(con)
            if r["rows"] or r["secs"] > 20:
                flog(f"meter: {r['files']} transcripts, {r['changed']} changed, {r['rows']} rows in {r['secs']}s")
        except Exception as e:
            flog(f"meter: scan failed: {type(e).__name__}: {e}")
        stop.wait(SCAN_SECS)


def cmd_serve(port: int = PORT) -> int:
    # No os.nice here: launchd's plist gives Nice 10 (with both it stacked to 19). `scan --once` by hand still nices.
    stop = threading.Event()
    srv = make_server(connect(autocommit=True), HOST, port)  # before the meter: its first backfill would hold the new DB's lock
    threading.Thread(target=meter_loop, args=(stop,), daemon=True).start()
    flog(f"serve: fleet view on http://{HOST}:{port} (meter every {SCAN_SECS}s into {DB_PATH})")
    try:
        srv.serve_forever()
    finally:
        stop.set()
    return 0


def cmd_scan() -> int:
    if hasattr(os, "nice"):  # not on Windows
        try:
            os.nice(10)
        except OSError:
            pass
    con = connect()
    r = scan(con)
    print(json.dumps(r))
    return 0


def plist_text() -> str:
    return (TEMPLATE.read_text(encoding="utf-8").replace("__LABEL__", LABEL).replace("__PYTHON__", PYTHON).replace("__FLEET__", str(HERE / "fleet.py"))
            .replace("__CONFIG__", str(bc.CONFIG_FILE)).replace("__LOG__", str(FLOG))
            .replace("__PATH__", f"{Path('~/.local/bin').expanduser()}:{Path(PYTHON).parent}:/usr/bin:/bin:/usr/sbin:/sbin"))


def cmd_install() -> int:
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    PLIST.write_text(plist_text(), encoding="utf-8")
    r = subprocess.run(["launchctl", "load", "-w", str(PLIST)], capture_output=True, encoding="utf-8", errors="replace")
    print(f"installed {PLIST}; {'loaded' if r.returncode == 0 else 'load failed: ' + r.stderr.strip()}")
    print(f"page: http://{HOST}:{PORT}  log: {FLOG}")
    return r.returncode


def cmd_uninstall() -> int:
    if PLIST.exists():
        subprocess.run(["launchctl", "unload", "-w", str(PLIST)], capture_output=True, encoding="utf-8", errors="replace")
        PLIST.unlink()
        print(f"unloaded and removed {PLIST}")
    else:
        print("not installed")
    print(f"meter.db kept at {DB_PATH} (delete it by hand if you want it gone)")
    return 0


def cmd_status() -> int:
    r = subprocess.run(["launchctl", "list", LABEL], capture_output=True, encoding="utf-8", errors="replace")
    print(f"launchd: {'loaded' if r.returncode == 0 else 'not loaded'} ({PLIST} {'exists' if PLIST.exists() else 'absent'})")
    if DB_PATH.exists():
        con = connect()
        last = meta_get(con, "last_scan")
        print(f"meter: {DB_PATH}, last scan {iso(last) or 'never'}, {meta_get(con, 'files')} transcripts")
    else:
        print("meter: no database yet")
    return 0


def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else "serve"
    if cmd == "serve":
        port = int(argv[argv.index("--port") + 1]) if "--port" in argv else PORT
        return cmd_serve(port)
    if cmd == "scan":
        return cmd_scan()
    if cmd in ("install", "uninstall", "status"):
        if sys.platform != "darwin":
            print(f"fleet {cmd}: macOS only (it uses launchd)", file=sys.stderr)
            return 2
        return {"install": cmd_install, "uninstall": cmd_uninstall, "status": cmd_status}[cmd]()
    print(__doc__)
    return 2


PAGE = (HERE / "fleet.html").read_text(encoding="utf-8") if (HERE / "fleet.html").exists() else "<!doctype html><title>fleet</title>"

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
