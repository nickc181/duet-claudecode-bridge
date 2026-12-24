#!/usr/bin/env python3
"""Duet Bridge runner: the computer's side of the line between Claude Duet and Claude Code.

Runs on macOS and on Windows. The platform only changes how a window is opened and where
the log and config live; everything else is the same on both.

  duet-bridge.py serve                    stay on: run Duet's sessions, jobs and open-window requests
  duet-bridge.py poll                     one pass over the queue, then exit (the old 5-minute mode)
  duet-bridge.py tell --text T (or --file F)
                                          send Duet a message outside any session
  duet-bridge.py report --title T --body B (or --body-file F)
                                          leave a report for Duet to read
  duet-bridge.py sessions [--all]         list sessions
  duet-bridge.py status                   counts, open live windows, last check-in
  duet-bridge.py jobs [--status queued]   list jobs

`serve` is kept running by launchd on macOS (mac/install.sh) and by a scheduled task on
Windows (windows/install.ps1).
Kill switch: create a file named duet-bridge.OFF next to config.toml and nothing new starts until it is removed.
Live windows: mac/duet-code, or windows/duet-code.ps1. Settings: config.toml beside this script on macOS,
windows/config.toml on Windows, or the file named in DUET_BRIDGE_CONFIG. The Worker: ../worker/.
"""
import hashlib
import sys
from pathlib import Path

# The runner's own modules sit beside this file; launchd and the tests load it by path, so put that folder first.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bridge_common import *  # noqa: E402,F401,F403 (config, rules, log, call; tests patch these names here)
from bridge_cli import cli_main, cmd_jobs, cmd_report, cmd_sessions, cmd_status, cmd_tell  # noqa: E402,F401
from bridge_open import ghostty_installed, open_in_ghostty, open_in_terminal, open_in_windows_terminal  # noqa: E402
from bridge_common import _log_lock  # noqa: E402,F401
import bridge_approval  # noqa: E402
import bridge_signed_approval  # noqa: E402
import bridge_continue  # noqa: E402
import bridge_events  # noqa: E402
import bridge_lanes  # noqa: E402
import bridge_recover  # noqa: E402
import bridge_state  # noqa: E402
import bridge_windows  # noqa: E402
from bridge_common import git_sha, reconcile_action  # noqa: E402,F401
from bridge_turns import bg_approvals, bg_map, conv_id, forget_approvals, remember_approvals, remember_bg  # noqa: E402,F401
from bridge_turns import alive, checkout_of, final_text, first_prompt, looks_dead, place, ready_parked  # noqa: E402,F401


# ---- running claude ----

def run_claude(args: list[str], prompt: str, cwd: Path, timeout: int, label: str) -> tuple[int, str, str]:
    """Run `claude -p` with the read-only server set when asked. Returns (rc, stdout, stderr); rc -1 is a timeout."""
    prompt.encode("utf-8")  # a prompt that is not valid text stops here; errors="replace" below is for the output only
    # claude.ai connectors stay out of runs; [job_env] can add variables your own hooks read.
    # Own process group, so a timeout kills everything the run started, not just `claude` (its tools can outlive it).
    proc = subprocess.Popen([CLAUDE, "-p", "--output-format", "text", *with_mcp(args)], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", errors="replace", cwd=cwd,
                            env={**os.environ, **RUN_ENV}, start_new_session=True,
                            creationflags=bridge_windows.CREATE_SUSPENDED if IS_WINDOWS else 0)
    job = bridge_windows.start_in_job(proc) if IS_WINDOWS else None  # Windows has no process groups to kill
    try:
        stdout, stderr = proc.communicate(prompt, timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_group(proc, job)
        return -1, "", f"stopped after {timeout} seconds"
    finally:
        bridge_windows.close(job)
    out = stdout.strip()
    # Full output goes to the log, never a truncated head.
    log(f"{label} rc={proc.returncode} bytes={len(out)}\n----- output -----\n{out}\n----- stderr -----\n{stderr.strip()}\n----- end -----")
    return proc.returncode, out, stderr.strip()


def kill_group(proc: subprocess.Popen, job: int | None = None) -> None:
    try:
        if IS_WINDOWS:
            bridge_windows.kill_tree(proc, job)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        proc.communicate(timeout=30)
    except subprocess.TimeoutExpired:
        pass


# ---- one-shot jobs ----

def run_job(job: dict) -> tuple[bool, str]:
    cwd = workspace_dir(job["workspace"])
    if cwd is None:
        return False, f"The Mac has no folder for workspace '{job['workspace']}'."
    prompt = f"Job title: {job['title']}\n\nInstructions from Duet:\n{job['instructions']}\n"
    timeout = int(CFG.get("timeout_secs", 1800))
    rc, out, err = run_claude(["--no-session-persistence", *read_only_flags(JOB_RULES, job["workspace"])], prompt, cwd, timeout, f"job {job['id']}")
    return judge(rc, out, err, timeout)


def do_job(job: dict) -> None:
    log(f"job {job['id']} started: {job['title']} [{job['workspace']}]")
    ok, result = run_job(job)
    call("POST", f"jobs/{job['id']}/finish", {"ok": ok, "result": result})
    log(f"job {job['id']} {'done' if ok else 'failed'}")


# ---- session turns ----

def transcript(sid: str) -> Path | None:
    return next(PROJECTS.glob(f"*/{sid}.jsonl"), None)


def conversation_exists(claude_id: str) -> bool:
    return transcript(conv_id(claude_id)) is not None


def find_agent(sid: str, key: str = "sessionId") -> dict | None:
    """A row of `claude agents`, stopped sessions included. A running one has a pid."""
    r = subprocess.run([CLAUDE, "agents", "--json", "--all"], capture_output=True, encoding="utf-8", errors="replace", timeout=60)
    try:
        rows = json.loads(r.stdout or "[]")
    except ValueError:
        return None
    return next((a for a in rows if a.get(key) == sid), None)


def stop_bg(a: dict | None) -> None:
    """Stop a running background session and wait until it is gone. `claude stop` returns before it exits."""
    if not (a and a.get("pid") and a.get("kind") == "background"):  # never one of your own windows
        return
    subprocess.run([CLAUDE, "stop", a["id"]], capture_output=True, encoding="utf-8", errors="replace", timeout=60)
    for _ in range(30):
        b = find_agent(a["sessionId"])
        if not alive(a["pid"]) and not (b and b.get("pid")):  # the row can lose its pid before the process exits
            return
        time.sleep(1)
    log(f"stop_bg: session {a['id']} still runs 30 s after stop")


def close_done_sessions() -> None:
    """Close Duet background sessions that are done, so the agent view stays short. No model call, no tokens.
    Done means Duet ended it, or it was quiet for bg_idle_hours. `claude rm` keeps the conversation,
    so a quiet one still continues on Duet's next message. An ended one also leaves the map: it takes no more turns."""
    cutoff = time.time() - float(CFG.get("bg_idle_hours", 8)) * 3600
    try:
        ended = {s.get("claude_id") for s in call("GET", "sessions?all=1")["sessions"] if s.get("status") == "ended"}
    except (urllib.error.URLError, TimeoutError, OSError, KeyError):
        ended = set()  # bridge out of reach: the quiet rule still runs
    r = subprocess.run([CLAUDE, "agents", "--json", "--all"], capture_output=True, encoding="utf-8", errors="replace", timeout=60)
    try:
        rows = {a["sessionId"]: a for a in json.loads(r.stdout or "[]") if a.get("sessionId")}
    except ValueError:
        return
    for claude_id, sid in bg_map().items():
        path = transcript(sid)
        if claude_id not in ended and path and path.stat().st_mtime >= cutoff:
            continue
        a = rows.get(sid)
        if a and a.get("status") == "busy" and claude_id not in ended:  # an ended session's turn is stopped too
            continue
        if a and a.get("kind") == "background":  # never one of your own windows
            stop_bg(a)
            subprocess.run([CLAUDE, "rm", a["id"]], capture_output=True, encoding="utf-8", errors="replace", timeout=60)
            log(f"closed {'ended' if claude_id in ended else 'quiet'} background session {a['id']} ({a.get('name')})")
        for old in bg_approvals().get(claude_id, {}).get("old", []):  # sessions its approval turns replaced
            b = rows.get(old)
            if b and b.get("kind") == "background" and not b.get("pid"):  # one with a pid was woken by someone
                subprocess.run([CLAUDE, "rm", b["id"]], capture_output=True, encoding="utf-8", errors="replace", timeout=60)
                log(f"closed replaced background session {b['id']} ({b.get('name')})")
        if claude_id in ended:
            forget_approvals(claude_id)
            with _log_lock:
                m = bg_map()
                m.pop(claude_id, None)
                BG_MAP.write_text(json.dumps(m, indent=1), encoding="utf-8")


def ledger() -> dict:
    try:
        return json.loads(INFLIGHT.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _ledger_write(m: dict) -> None:
    tmp = INFLIGHT.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(m, indent=1), encoding="utf-8")
    os.replace(tmp, INFLIGHT)  # atomic: a crash mid-write never leaves a half file


def ledger_put(bridge_id: str, entry: dict) -> None:
    with _log_lock:
        m = ledger()
        m[bridge_id] = entry
        _ledger_write(m)


def ledger_drop(bridge_id: str) -> None:
    with _log_lock:
        m = ledger()
        if m.pop(bridge_id, None) is not None:
            _ledger_write(m)


SNAPSHOT = "--system-prompt-snapshot"
SNAPSHOT_OK = [True]    # set at start (cmd_serve) and looked at again before a turn is refused, so an update needs no restart
NO_SNAPSHOT = (f"The Claude Code on this computer has no {SNAPSHOT} option, so this work session cannot take this follow-up "
               "turn: its approvals differ from the last turn's, or its background session was closed (it was quiet for a "
               "while). The turn was not run. Update Claude Code there (`claude update`), then send the message again, with a "
               "new approval if it had one. Or start a new session.")


def snapshot_supported() -> bool:
    """Whether the installed Claude Code has the option. If that cannot be told, yes: the launch then says what is wrong.
    The help is UTF-8 whatever the computer's own code page is; without --resume in it, it is not a help text we can read."""
    try:
        r = subprocess.run([CLAUDE, "--help"], capture_output=True, encoding="utf-8", errors="replace", timeout=30)
    except (OSError, ValueError, subprocess.SubprocessError):
        return True
    text = r.stdout or ""
    return r.returncode != 0 or "--resume" not in text or SNAPSHOT in text


def lock_warning() -> str | None:
    """What to log at start when the policy file lock (policy_lock.py) may not hold: a Claude Code before 2.1.295 lets a tool
    call through when the hook cannot run."""
    if not LOCK_SETTINGS:
        return None
    try:
        r = subprocess.run([CLAUDE, "--version"], capture_output=True, encoding="utf-8", errors="replace", timeout=30)
        m = re.match(r"\s*(\d+)\.(\d+)\.(\d+)", r.stdout or "") if r.returncode == 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        m = None
    if m and tuple(map(int, m.groups())) >= (2, 1, 295):
        return None
    return ((f"this Claude Code is {m[0].strip()}" if m else "could not read Claude Code's version") + ". Before 2.1.295 a tool call "
            "goes through when the policy file lock cannot run (docs/REFERENCE.md). Update it with `claude update`.")


def launch_bg(claude_id: str, name: str, flags: list[str], prompt: str, cwd: Path,
              label: str, approvals: str | None = None) -> tuple[int, str | None, int, str]:
    """Start one turn as a background session. Returns (rc, sid, transcript offset, what claude said); sid None on failure.
    approvals (work turns): the turn's approval key, "" when no approval is listed. A session keeps the flags and the
    system prompt it was launched with, so when the key differs from the last launch's, the turn is resumed with its own
    flags: that is how a follow-up turn gets its approvals, and how the turn after it loses them."""
    known = claude_id in bg_map()
    sid = conv_id(claude_id) if known or transcript(claude_id) else None
    cmd = [CLAUDE, "--bg"]
    if sid:
        a = find_agent(sid)
        if a and a.get("status") == "busy":
            return 1, None, 0, "This session is busy on the Mac right now (the user may be working in it). Try again later."
        refresh = approvals is not None and (a is None or bg_approvals().get(claude_id, {}).get("key") != approvals)
        if refresh and not SNAPSHOT_OK[0]:
            SNAPSHOT_OK[0] = snapshot_supported()
            if not SNAPSHOT_OK[0]:
                log(f"{label} refused: Claude Code has no {SNAPSHOT} option")
                return 1, None, 0, NO_SNAPSHOT
        stop_bg(a)  # a running session would answer --resume with a copy
        cmd += ["--resume", sid]
        if refresh:
            # Claude Code answers with a copy (followed below) and, unless the snapshot is off, would send the first
            # turn's recorded system prompt instead of this one.
            cmd += ["--name", name, SNAPSHOT, "off", *with_mcp(flags)]
        elif a is None:
            # A conversation from before background sessions takes the flags once. After that it keeps its own,
            # and any flag on --resume makes a copy instead.
            cmd += ["--name", name, *with_mcp(flags)]
    else:
        cmd += ["--name", name, *with_mcp(flags)]
    path = transcript(sid) if sid else None
    offset = path.stat().st_size if path else 0
    if approvals is not None:
        remember_approvals(claude_id, None)  # unknown until the launch is known: a crash here means a refresh, not a carry-over
    r = subprocess.run([*cmd, "--", prompt], capture_output=True, encoding="utf-8", errors="replace", cwd=cwd, timeout=120)
    said = (r.stdout + r.stderr).strip()
    m = re.search(r"backgrounded · (\w+)", said)
    if r.returncode or not m:
        log(f"{label} could not start a background session rc={r.returncode}\n{said}")
        return r.returncode or 1, None, 0, said
    a = find_agent(m.group(1), key="id")
    if a is None:
        return 1, None, 0, f"Claude Code started session {m.group(1)} but does not list it. {said}"
    if a["sessionId"] != sid:  # new, or Claude Code made a copy: follow the session that really runs
        if sid:
            log(f"{label} note: Claude Code made a copy {a['id']} of {sid}; following the copy. {said}")
            offset = 0
            if approvals is not None:
                remember_approvals(claude_id, None, old=sid)
        sid = a["sessionId"]
        remember_bg(claude_id, sid)
    if approvals is not None:
        remember_approvals(claude_id, approvals)
    log(f"{label} running as background session {a['id']} ({sid}). {said.splitlines()[0] if said else ''}")
    return 0, sid, offset, said


def wait_bg(sid: str, offset: int, deadline: float, timeout: int, label: str,
            bridge_id: str | None = None) -> tuple[int, str, str]:
    """Wait for a running background turn until its answer or the deadline. Used for new turns and re-attached ones.
    A turn whose session its owner ended (settle_ended puts it in CANCELLED) is stopped, which frees its slot."""
    grace_until, empty_idle = time.time() + NO_PID_GRACE_SECS, 0
    while time.time() < deadline:
        time.sleep(BG_POLL_SECS)
        if bridge_id is not None and bridge_id in CANCELLED:
            CANCELLED.discard(bridge_id)
            stop_bg(find_agent(sid))
            log(f"{label} stopped: its session was ended")
            return 1, "", ENDED_REPLY
        a = find_agent(sid) or (time.sleep(BG_POLL_SECS) or find_agent(sid))  # one bad read is not a dead session
        if looks_dead(a, grace_until):
            logs = subprocess.run([CLAUDE, "logs", sid[:8]], capture_output=True, encoding="utf-8", errors="replace", timeout=60)
            err = ANSI.sub("", logs.stdout + logs.stderr)[-1500:]
            log(f"{label} background session ended badly: {a}\n{err}")
            return 1, "", f"The background session stopped ({(a or {}).get('state', 'gone')}). {err}"
        if a.get("status") == "busy" or (not a.get("pid") and a.get("state") != "done"):  # busy, or no pid inside the grace
            empty_idle = 0
            continue
        path = transcript(sid)
        out = final_text(path, offset) if path else ""
        if out or empty_idle >= 3:  # idle three times with no answer: it ended without one
            log(f"{label} rc=0 bytes={len(out)}\n----- output -----\n{out}\n----- end -----")
            return 0, out, ""
        empty_idle += 1
    stop_bg(find_agent(sid))
    return -1, "", f"stopped after {timeout} seconds"


def run_bg_turn(claude_id: str, name: str, flags: list[str], prompt: str, cwd: Path, timeout: int,
                label: str, entry: dict | None = None, approvals: str | None = None) -> tuple[int, str, str]:
    """One turn as a background session, which stays in the agent view, idle, after it answers.
    With entry (bridge session id, claude id, mode) the turn is kept in the in-flight ledger while it runs."""
    rc, sid, offset, said = launch_bg(claude_id, name, flags, prompt, cwd, label, approvals)
    if sid is None:
        return rc, "", said
    started = time.time()
    deadline = started + timeout
    if entry:
        ledger_put(entry.get("key", entry["session_id"]), {**entry, "sid": sid, "offset": offset, "started": started,
                                         "deadline": deadline, "timeout": timeout, "label": label})
    return wait_bg(sid, offset, deadline, timeout, label, entry["session_id"] if entry else None)


def is_work(session: dict) -> bool:
    # Work mode only where work_workspaces() allows it (every workspace with a [work_default] profile, unless
    # work_workspaces narrows it; none with neither); every other workspace stays read-only.
    return session["mode"] == "work" and session["workspace"] in work_workspaces()


def run_turn(session: dict, messages: list[dict], auto: dict | None = None) -> tuple[bool, str, bool]:
    """One turn of a headless session (auto: an auto-turn, bridge_continue.py). Returns (ok, reply, started)."""
    if session["mode"] == "work" and not CFG.get("allow_work_mode", True):
        return False, "Work mode is disabled (allow_work_mode = false in config.toml).", conversation_exists(session["claude_id"])
    cwd = workspace_dir(session["workspace"])
    if cwd is None:
        return False, f"The Mac has no folder for workspace '{session['workspace']}'.", False
    claude_id = session["claude_id"]
    if auto:
        prompt = bridge_continue.prompt(auto)
    elif len(messages) == 1:
        # The label also keeps a message that starts with "!" or "/" from running as a shell line or a command.
        prompt = "Message from Duet:\n\n" + messages[0]["body"]
    else:
        prompt = "Duet sent these messages since your last answer:\n\n" + "\n\n".join(
            f"[{i}] {m['body']}" for i, m in enumerate(messages, 1))
    if session["turns"] == 0:
        prompt = f"Session from Duet: {session['name']}\n\n{prompt}"
    prompt += bridge_continue.rules(session["id"])
    work = is_work(session)
    prompt += bridge_lanes.note(session) if work else ""
    # Relayed approval reads only Duet's own messages, so an auto-turn (no Duet message) never has one. Text blocks and
    # signed tokens (the claimed message's approval_token / approval_quote fields): bridge_signed_approval.turn;
    # scope = rules a verified token allows for this turn only.
    o = work_profile(session["workspace"])
    approvals, scope = bridge_signed_approval.turn(session, messages, o, work) if not auto else ("", [])
    # The key says whether this turn lists an approval (accepted or rejected); only then does it need its own flags.
    listed = approvals and approvals != bridge_signed_approval.turn(session, [], o, work)[0]
    key = (hashlib.sha256(json.dumps([approvals, scope]).encode()).hexdigest() if listed else "") if work else None
    flags = (work_flags(session["workspace"], approvals, scope, bridge_signed_approval.exception(o)) if work
             else read_only_flags(JOB_RULES, session["workspace"]))
    timeout = int(CFG.get("work_timeout_secs" if work else "timeout_secs", 3600 if work else 1800))
    rc, out, err = run_bg_turn(claude_id, f"duet: {session['name']}", flags, prompt, cwd, timeout,
                               f"turn {session['id']} " + (f"auto-turn {auto['n']}/{auto['cap']}" if auto else f"#{session['turns'] + 1}"),
                               {"session_id": session["id"], "claude_id": claude_id, "mode": "work" if work else "read",
                                "name": session["name"], "repo": session.get("repo"), "checkout": session.get("checkout"),
                                "session": session, "auto": auto,
                                "key": session["id"] + ("#auto" if auto else "")}, approvals=key)
    ok, reply = judge(rc, out, err, timeout)
    return ok, reply, conversation_exists(claude_id)


def do_turn(turn: dict) -> None:
    s, msgs, auto = turn["session"], turn["messages"], turn.get("auto")
    what = f"auto-turn {auto['n']}/{auto['cap']}" if auto else f"{len(msgs)} message(s)"
    log(f"turn {s['id']} started: {s['name']} [{s['workspace']}, {s['mode']}] {what}")
    try:
        ok, reply, started = run_turn(s, msgs, auto) if auto else run_turn(s, msgs)
    except Exception as e:  # never leave a session stuck in busy
        ok, reply, started = False, f"The Mac runner hit an error: {e}", conversation_exists(s["claude_id"])
    finish_turn(s["id"], ok, reply, started, s["name"], s, auto)


def finish_turn(bridge_id: str, ok: bool, reply: str, started: bool, name: str = "",
                session: dict | None = None, auto: dict | None = None, turn_id: str = "") -> None:
    """Send the answer back. With session, continue mode then decides on a next turn (bridge_continue.after_turn)."""
    if auto:
        bridge_continue.finish(RT, bridge_id, ok, reply, name, auto)
    else:
        queue_state_report(bridge_id, ok, reply, name)
        # turn_id (a routed Worker's claim id, multi-machine routing) makes the answer land on its own turn.
        tid = turn_id or (session or {}).get("turn_id") or ""
        call("POST", f"turns/{bridge_id}/finish", {"ok": ok, "reply": reply, "started": started, **({"turn_id": tid} if tid else {})})
        # Only after the Worker has the answer: if the POST fails, a restart finds the entry and finishes the turn.
        ledger_drop(bridge_id)
        log(f"turn {bridge_id} {'done' if ok else 'failed'}")
    bridge_events.record_turn(bridge_id, ok, reply, name, session)  # never raises
    if session:
        try:
            bridge_continue.after_turn(session, "work" if is_work(session) else "read", ok, reply, auto)
        except Exception as e:  # continue mode must never break a turn's finish
            log(f"turn {bridge_id}: continue mode failed: {e}")
    flush_reports()


def queue_state_report(bridge_id: str, ok: bool, reply: str, name: str = "") -> None:
    """A BRIDGE-STATE line becomes one report per turn (bridge_state.py). Never lets a report problem fail the turn."""
    try:
        state = bridge_state.parse_state(reply) if ok else None
        if state:
            entry = ledger().get(bridge_id)
            title = f"{name or (entry or {}).get('name') or bridge_id} — {state}"
            if bridge_state.queue(REPORTS_FILE, bridge_state.turn_key(bridge_id, entry, reply), title, reply):
                log(f"turn {bridge_id}: state {state}, report queued")
    except Exception as e:
        log(f"turn {bridge_id}: could not queue the state report: {e}")


def flush_reports() -> None:
    try:
        bridge_state.flush(REPORTS_FILE, lambda r: call("POST", "reports", r), log)
    except Exception as e:  # the outbox must never stop a turn or the serve loop
        log(f"reports: flush failed: {e}")


# ---- restart recovery (bridge_recover.py) ----

class _Runner:
    """This module's names, looked up at call time (so tests that patch them here still apply), for helper modules."""
    __getattr__ = staticmethod(lambda name: globals()[name])


RT = _Runner()


def reattach(bridge_id: str, e: dict) -> None:
    bridge_recover.reattach(RT, bridge_id, e)


def reconcile(pool: ThreadPoolExecutor) -> dict:
    return bridge_recover.reconcile(RT, pool)


# ---- commands ----

def open_on_mac(session: dict) -> None:
    if not CFG.get("allow_open_on_mac", True):
        log(f"open_on_mac {session['id']}: disabled by allow_open_on_mac; skipped")
        return
    cwd = workspace_dir(session["workspace"])
    if cwd is None or not session.get("claude_id"):
        log(f"open_on_mac {session['id']}: no folder or no conversation; skipped")
        return
    sid = conv_id(session["claude_id"])
    stop_bg(find_agent(sid))  # the window takes over the background session, so only one copy writes to it
    # --dir, because a terminal may start the command in another folder, and --resume finds a conversation by folder.
    # --name keeps the session's name; without it the window renames the session after its folder.
    launcher = REPO / "windows" / "duet-code.ps1" if IS_WINDOWS else HERE / "duet-code"
    code = [str(launcher), "--dir", str(cwd), "--session", session["id"],
            "--name", session.get("name") or "Duet session", "--resume", sid]
    if OPENER:
        subprocess.run([OPENER, str(cwd), *code], check=False, timeout=30)
        log(f"open_on_mac {session['id']}: opened in {cwd}")
        return
    if IS_WINDOWS:
        open_in_windows_terminal(session, cwd, code)
    elif ghostty_installed():
        open_in_ghostty(session, cwd, code)
    else:
        open_in_terminal(session, cwd, code)


# ---- per-checkout guard, per-repo cap and ended sessions (the rule: bridge_turns.py) ----

PARKED: list[dict] = []  # claimed work turns waiting for their checkout or repo, oldest first (also in the ledger as queued)
REPO_OF: dict[str, str] = {}  # bridge session id -> repo key, for running work turns
CHECKOUT_OF: dict[str, str] = {}  # bridge session id -> checkout, for running work turns
CANCELLED: set[str] = set()  # running turns whose session was ended; wait_bg stops them
ENDED_CHECK_SECS = 60
ENDED_REPLY = "The session was ended, so this turn was stopped (or never started)."


def ended_sessions() -> set[str]:
    """Bridge ids of ended sessions; empty when the bridge is out of reach."""
    try:
        return {s["id"] for s in call("GET", "sessions?all=1")["sessions"] if s.get("status") == "ended"}
    except (urllib.error.URLError, TimeoutError, OSError, KeyError, ValueError):
        return set()


def turn_place(turn: dict) -> tuple[str, str, bool]:
    """(repo, checkout, named) from the session's first message (bridge_turns.place), without the bridge's own note."""
    s = turn["session"]
    old = bg_approvals().get(s.get("claude_id"), {}).get("old")  # a copy may lack the first message; the original has it
    path = transcript(old[0] if old else conv_id(s["claude_id"])) if s.get("claude_id") else None
    first = (first_prompt(path) if path else "") or "\n".join(m["body"] for m in turn["messages"])
    return place(first.split(bridge_lanes.NOTE_MARK)[0], str(workspace_dir(s["workspace"]) or s["workspace"]))


def forget(bridge_id: str) -> None:
    """A finished turn gives back its checkout and its place in the repo."""
    REPO_OF.pop(bridge_id, None)
    CHECKOUT_OF.pop(bridge_id, None)


def start(pool: ThreadPoolExecutor, running: dict, turn: dict, kind: str) -> None:
    s = turn["session"]
    if kind == "work":
        s["peers"] = sorted(CHECKOUT_OF.get(bid, repo) for bid, repo in REPO_OF.items() if repo == s["repo"] and bid != s["id"])
        REPO_OF[s["id"]], CHECKOUT_OF[s["id"]] = s["repo"], checkout_of(s)
    if not turn.get("auto"):  # Duet's own message replaces a pending or held auto-turn of the session
        bridge_continue.drop(s["id"], s.get("name", ""), "Duet sent a new message, so its turn runs instead.")
    running[pool.submit(do_turn, turn)] = (kind, s["id"])


def take_turn(pool: ThreadPoolExecutor, running: dict, turn: dict) -> None:
    """Start a claimed turn, or park it, never fail it: a work turn whose checkout has one running or waiting (unless it
    can have a worktree of its own) or whose repo is at its cap; any turn whose session is running an auto-turn."""
    s = turn["session"]
    if turn.get("turn_id"):  # kept with the session (ledger, parked queue), so the finish names its own turn
        s["turn_id"] = turn["turn_id"]
    if ROUTED[0] and s["turns"] == 0 and workspace_dir(s["workspace"]) is None \
            and release(turn, f"no folder for workspace {s['workspace']} here"):
        return
    kind = "work" if is_work(s) else "read"
    same = s["id"] in {bid for _, bid in running.values()}
    why = "its session runs an auto-turn" if same else ""
    if kind == "work":
        s["repo"], s["checkout"], named = turn_place(turn)
        s["checkout"] = bridge_lanes.existing(s["repo"], s["id"], log) or s["checkout"]
        taken = set(CHECKOUT_OF.values()) | {checkout_of(t["session"]) for t in PARKED}
        if not why and s["checkout"] in taken:
            lane = None
            if named and s["checkout"] == s["repo"] and bridge_lanes.allowed(s["repo"], CFG.get("auto_worktree_repos", [])):
                lane = bridge_lanes.make(s["repo"], s["id"], log)
            s["checkout"] = lane or s["checkout"]
            why = "" if lane else f"checkout {s['checkout']} already has a work turn"
        cap = repo_work_max(s["workspace"])
        if not why and list(REPO_OF.values()).count(s["repo"]) >= cap:
            why = f"repo {s['repo']} already has {cap} work turns (repo_work_max)"
    if why and ROUTED[0] and s["turns"] == 0 and not turn.get("auto") and release(turn, why):
        return
    if why:
        turn["kind"] = kind
        PARKED.append(turn)
        ledger_put(s["id"], {"queued": True, "turn": turn, "mode": kind, "name": s["name"],
                             "claude_id": s["claude_id"], "claimed": time.time()})
        log(f"turn {s['id']} queued: {why}")
        return
    start(pool, running, turn, kind)


# Multi-machine routing (docs/MULTI-MACHINE.md): True once the Worker answers a poll with routed: true.
ROUTED = [False]


def release(turn: dict, why: str) -> bool:
    """Give a claimed turn of a session with no history back to the Worker, for another runner. False if that failed
    (the caller then parks it, as without routing)."""
    s = turn["session"]
    try:
        call("POST", f"turns/{s['id']}/release", {"messages": [m["id"] for m in turn["messages"]],
                                                  **({"turn_id": turn["turn_id"]} if turn.get("turn_id") else {})})
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        log(f"turn {s['id']}: could not release it ({e}); keeping it")
        return False
    log(f"turn {s['id']} released for another runner: {why}")
    return True


def settle_ended(running: dict) -> None:
    """Sessions their owner ended: finish their parked turns unrun, and stop their running turns (frees the slot)."""
    ended = ended_sessions()
    for bid in bridge_continue.waiting() & ended:
        bridge_continue.drop(bid, "", "The session was ended.", wake=True)
    for turn in [t for t in PARKED if t["session"]["id"] in ended]:
        PARKED.remove(turn)
        s = turn["session"]
        log(f"turn {s['id']} dropped from the queue: session ended")
        finish_turn(s["id"], False, ENDED_REPLY, conversation_exists(s["claude_id"]), s["name"], turn_id=s.get("turn_id", ""))
    for _, bid in running.values():
        if bid in ended and bid not in CANCELLED:
            CANCELLED.add(bid)
            log(f"turn {bid}: session ended, stopping it")
    try:
        bridge_lanes.sweep(ended, {bid for _, bid in running.values()}, log)
    except Exception as e:  # clean-up must never stop the serve loop
        log(f"worktrees: clean-up failed: {e}")


# ---- loops ----

def start_ready(pool: ThreadPoolExecutor, running: dict, width: int, wmax: int) -> None:
    """Start queued turns that can run now: parked Duet turns first, then auto-turns that pass their guards."""
    bridge_continue.release_held()
    for turn in ready_parked(PARKED + bridge_continue.pending_turns(), running, REPO_OF, width, wmax,
                             CHECKOUT_OF, repo_work_max):
        if turn.get("auto"):
            if not bridge_continue.claim(turn):  # guards: switch, kill switch, quiet hours, daily cap
                continue
        else:
            PARKED.remove(turn)
            log(f"turn {turn['session']['id']} leaves the queue: its checkout, repo and session are free")
        start(pool, running, turn, turn.get("kind", "work"))


_holding = [False]


def memory_hold(running: dict) -> bool:
    """True while no NEW work turn should start because the Mac is short of memory (free below work_min_free_pct, default
    15). Running turns go on, and with no work turn running the next one always may start. Logged when it changes."""
    free = bridge_lanes.free_pct() if any(kind == "work" for kind, _ in running.values()) else None
    floor = int(CFG.get("work_min_free_pct", 15))
    hold = free is not None and free < floor
    if hold != _holding[0]:
        _holding[0] = hold
        log(f"serve: memory {'low' if hold else 'hold over'} (free {'?' if free is None else free}%, floor {floor}%): "
            f"{'no new work turns until it recovers; running ones go on' if hold else 'work turns start again'}")
    return hold


def work_body(running: dict, width: int, wmax: int, hold: bool = False) -> dict:
    """The POST work body. Work turns get at most wmax of the width slots, so long work turns cannot take every slot
    and starve read turns and jobs. `slots` lets the Worker see the Mac is alive and busy (it records a check-in
    from every poll); an older Worker ignores work_turns and slots."""
    busy = len(running)
    w = sum(1 for kind, _ in running.values() if kind == "work")
    free = busy < width
    return {"turns": free, "jobs": free, "work_turns": free and w < wmax and not hold and len(PARKED) < width,
            "slots": {"busy": busy, "max": width, "work_busy": w, "work_max": wmax,
                      "sessions": [bid for _, bid in running.values()]},
            "runner": runner_info(bridge_lanes.free_pct())}


def off_body(running: dict, width: int, wmax: int, hold: bool = False) -> dict:
    """The check-in under the kill switch: alive, slots as they are, but able to take nothing, so a routed Worker
    neither declares this runner down nor waits for it to claim."""
    return {**work_body(running, width, wmax, hold), "turns": False, "jobs": False, "work_turns": False}


_last_tick = [time.time()]


def stalled_for(now: float, last: float) -> float | None:
    """Seconds the serve loop has been stuck, or None while it is healthy."""
    return now - last if now - last > STALL_SECS else None


def watchdog() -> None:
    """A stuck main loop looks alive to launchd. Exit instead, so KeepAlive starts a fresh runner and the ledger
    hands it the turns in flight."""
    while True:
        time.sleep(60)
        s = stalled_for(time.time(), _last_tick[0])
        if s is not None:
            log(f"watchdog: main loop stalled {s:.0f}s, exiting so launchd restarts")
            os._exit(3)


def cmd_serve(_args) -> int:
    if not URL:
        log("serve: url is empty in config.toml; idling")
        while True:
            time.sleep(300)
    if not hold_runner_lock():
        log(f"serve: another runner with id '{RUNNER_ID}' is already running on this machine; not starting. Give each "
            "runner its own runner_id and state_dir in its config.toml.")
        return 4
    width = int(CFG.get("max_parallel", 3))
    wmax = min(int(CFG.get("max_work_parallel", 2)), width)
    pause = float(CFG.get("poll_secs", 30))
    pool = ThreadPoolExecutor(max_workers=width)
    log(f"serve: started at {git_sha()} (up to {width} at a time, {wmax} of them work turns, every {pause:g}s; "
        f"timeouts read {CFG.get('timeout_secs', 1800)}s, work {CFG.get('work_timeout_secs', 3600)}s)")
    SNAPSHOT_OK[0] = snapshot_supported()
    if not SNAPSHOT_OK[0]:
        log(f"serve: ERROR: this Claude Code has no {SNAPSHOT} option. Work follow-up turns that change a session's approvals, "
            "or whose background session was closed, will be refused until it is updated (`claude update`).")
    if warning := lock_warning():
        log(f"serve: WARNING: {warning}")
    _last_tick[0] = time.time()
    threading.Thread(target=watchdog, daemon=True).start()
    running = reconcile(pool)  # {future: (kind, id)}; kind is work, read or job
    next_sweep, next_alive, next_ended = 0.0, time.time() + ALIVE_LOG_SECS, 0.0
    next_events = time.time() + 60  # first event tick a minute after start
    while True:
        _last_tick[0] = time.time()
        for f in [f for f in running if f.done()]:
            forget(running.pop(f)[1])
        if time.time() > next_ended:
            next_ended = time.time() + ENDED_CHECK_SECS
            settle_ended(running)
        hold = memory_hold(running)
        if not OFF_FILE.exists():  # a hold caps work turns at those already running
            start_ready(pool, running, width, sum(kind == "work" for kind, _ in running.values()) if hold else wmax)
        if time.time() > next_alive:  # so the log is never silent for an hour while turns run
            next_alive = time.time() + ALIVE_LOG_SECS
            b = work_body(running, width, wmax)["slots"]
            log(f"serve: alive, slots {b['busy']}/{width} (work {b['work_busy']}/{wmax}): {', '.join(b['sessions']) or '-'}; "
                f"queued {', '.join(t['session']['id'] for t in PARKED) or '-'}")
        if time.time() > next_sweep:
            next_sweep = time.time() + 600
            try:
                close_done_sessions()
            except Exception as e:  # the sweep must never stop the bridge
                log(f"serve: close-out sweep failed: {e}")
        if time.time() > next_events:  # event triggers (bridge_events.py): one tick on its own thread, never raises
            next_events = time.time() + bridge_events.interval()
            bridge_events.tick_async()
        if OFF_FILE.exists():
            # Still check in (registry only), so a routed Worker does not declare this runner down and fail its turns.
            try:
                call("POST", "checkin", off_body(running, width, wmax, hold))
            except (urllib.error.URLError, TimeoutError, OSError):
                pass  # an older Worker (404) or no network: as before
            time.sleep(30)
            continue
        try:
            flush_reports()  # state reports a failed post left behind
            got = call("POST", "work", work_body(running, width, wmax, hold))
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            log(f"serve: could not reach the bridge: {e}")
            time.sleep(30)
            continue
        if got.get("routed") != ROUTED[0]:
            ROUTED[0] = bool(got.get("routed"))
            log(f"serve: the Worker {'routes' if ROUTED[0] else 'does not route'} turns between runners (runner {RUNNER_ID})")
        if "command" in got:
            c = got["command"]
            if c["kind"] == "open_on_mac" and c.get("session"):
                open_on_mac(c["session"])
            continue
        if "turn" in got:
            take_turn(pool, running, got["turn"])
            continue
        if "job" in got:
            running[pool.submit(do_job, got["job"])] = ("job", got["job"]["id"])
            continue
        time.sleep(pause)


def cmd_poll(_args) -> int:
    if OFF_FILE.exists():
        log(f"poll skipped: kill switch {OFF_FILE} is present")
        return 0
    if not URL:
        return 0  # not set up yet; stay quiet
    for _ in range(int(CFG.get("max_jobs_per_run", 3))):
        try:
            got = call("POST", "work", {"turns": True, "jobs": True})
        except (urllib.error.URLError, TimeoutError) as e:
            log(f"poll: could not reach the bridge: {e}")
            return 1
        if "command" in got:
            if got["command"].get("session"):
                open_on_mac(got["command"]["session"])
        elif "turn" in got:
            do_turn(got["turn"])
        elif "job" in got:
            do_job(got["job"])
        else:
            break
    return 0


def main() -> int:
    if IS_WINDOWS:  # output sent to a pipe or file uses the code page there, which lacks some of our characters
        for s in (sys.stdout, sys.stderr):
            if hasattr(s, "reconfigure"):  # None under pythonw
                s.reconfigure(encoding="utf-8", errors="replace")
    return cli_main(__doc__, cmd_serve, cmd_poll)

if __name__ == "__main__":
    sys.exit(main())
