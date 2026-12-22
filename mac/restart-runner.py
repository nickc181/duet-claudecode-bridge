#!/usr/bin/env python3
"""Switch the live runner checkout to new code and restart the runner's launchd job, only when the bridge is idle.

  restart-runner.py arm --target REF [--until HH:MM] [--now]   install + start a one-shot launchd job that runs `go`
  restart-runner.py go  --target REF [--until HH:MM] [--now]   (what the launchd job runs; do not run by hand)
  restart-runner.py disarm                                     remove the one-shot job if it is still there
  restart-runner.py rollback --target REF [--now] [--restore-config FILE]   arm, to go back to an older commit
  --drain: put the kill switch on at once (the runner stops claiming, running turns finish), then restart as soon as the
           in-flight ledger is empty and no job runs. A drain that reaches --until removes the switch and changes nothing.
  --restore-config FILE: copy FILE over the runner's config file just before the kickstart (rollback of a config change).
  --restore-file SRC:DEST (repeatable): copy SRC to DEST just before the kickstart, next to --restore-config. DEST is
           relative to the live checkout (e.g. mac/policy.toml) and must be inside its mac/ folder; SRC must exist.
           Checked when arming and again before anything changes.

Paths and names:
  live checkout   the checkout this script lives in, or DUET_BRIDGE_LIVE_DIR
  config file     DUET_BRIDGE_CONFIG, else mac/config.toml of the live checkout (state_dir, log_file as the runner reads them)
  runner label    DUET_BRIDGE_LABEL, default com.example.duet-bridge (as mac/install.sh); the one-shot job is
                  <label>.restart-once
  timezone        `timezone` in the config file, else DUET_BRIDGE_TZ, else UTC (for --until)

Why a launchd job: `launchctl kickstart -k` kills the runner's whole process tree, and anything started from a bridge
session descends from the runner. A job of its own is launched by launchd itself, so the kickstart cannot touch it.
It boots itself out as its very last step.

An in-flight entry whose background session is no longer busy and whose answer is already written counts as idle
(turn_finished): its finish POST failed, and the restart's re-attach is what delivers it. A busy one still blocks.

`go`, in order, everything logged to ~/Library/Logs/duet-bridge-restart.log:
 1. Wait (every 30 s, until --until, default 21:30 in the configured timezone) for: last check-in slots.busy == 0, no
    queued job, no session with waiting_for_code > 0, an empty in-flight ledger. At the deadline: give up, change nothing.
 2. Create the kill switch duet-bridge.OFF next to the config file so the runner stops claiming, wait 35 s, check idle
    again (a turn claimed meanwhile aborts the restart; the switch is removed).
 3. Move the live checkout's current branch to --target: `git merge --ff-only` when the target is ahead of HEAD,
    otherwise `git reset --keep` (a rollback). A detached HEAD is refused.
 4. kickstart -k the runner, remove the kill switch, then verify: a check-in newer than the restart, a
    "serve: started at <target sha>" log line, and every open headless session seen before still listed and not ended.
--now skips the idle wait in step 1 (step 2's check still applies).
"""
import argparse
import importlib.util
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import time
import tomllib
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

# The same paths the runner uses (mac/bridge_common.py), worked out here so nothing of the runner is imported early.
LIVE = Path(os.environ.get("DUET_BRIDGE_LIVE_DIR") or Path(__file__).resolve().parents[1]).expanduser()
CONFIG = Path(os.environ.get("DUET_BRIDGE_CONFIG") or LIVE / "mac" / "config.toml").expanduser()
CFG = tomllib.loads(CONFIG.read_text(encoding="utf-8")) if CONFIG.exists() else {}
OFF = CONFIG.parent / "duet-bridge.OFF"
STATE_DIR = Path(CFG["state_dir"]).expanduser() if CFG.get("state_dir") else CONFIG.parent
INFLIGHT = STATE_DIR / "duet-inflight.json"
RUNNER_LOG = Path(CFG.get("log_file") or (STATE_DIR / "duet-bridge.log" if CFG.get("state_dir")
                                          else "~/Library/Logs/duet-bridge.log")).expanduser()
LOG = Path("~/Library/Logs/duet-bridge-restart.log").expanduser()
RUNNER_LABEL = os.environ.get("DUET_BRIDGE_LABEL") or "com.example.duet-bridge"
LABEL = f"{RUNNER_LABEL}.restart-once"
PLIST = Path(f"~/Library/LaunchAgents/{LABEL}.plist").expanduser()
UID = os.getuid() if hasattr(os, "getuid") else 0  # Windows has no uid (and no launchctl)
SERVE = f"gui/{UID}/{RUNNER_LABEL}"
TZ_NAME = CFG.get("timezone") or os.environ.get("DUET_BRIDGE_TZ") or "UTC"
TZ = ZoneInfo(TZ_NAME)
SESSIONS_CAP = 50  # the Worker's GET /bridge/sessions page size (worker/src/bridge.ts), with or without ?all=1


def log(msg: str) -> None:
    line = f"[{datetime.now(TZ):%Y-%m-%d %H:%M:%S %Z}] {msg}"
    print(line, flush=True)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def git(*args: str) -> str:
    r = subprocess.run(["git", "-C", str(LIVE), *args], capture_output=True, encoding="utf-8", errors="replace")
    if r.returncode:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr.strip()}")
    return r.stdout.strip()


def current_branch() -> str:
    """The live checkout's branch, read now. A detached HEAD has no branch to move, so it is refused."""
    b = git("rev-parse", "--abbrev-ref", "HEAD")
    if b == "HEAD":
        raise RuntimeError(f"live checkout {LIVE} has a detached HEAD; check out a branch first")
    return b


def bridge():
    """The runner's own call(), token and URL from the live config. Loaded once, before the code changes."""
    os.environ["DUET_BRIDGE_CONFIG"] = str(CONFIG)
    # launchd starts this job with a bare PATH, so give the runner module claude's full path.
    os.environ.setdefault("DUET_BRIDGE_CLAUDE", shutil.which("claude") or str(Path("~/.local/bin/claude").expanduser()))
    spec = importlib.util.spec_from_file_location("duet_bridge_live", LIVE / "mac" / "duet-bridge.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    RUNNER[0] = m
    return m.call


RUNNER = [None]  # the live runner module, loaded by bridge(): its find_agent, transcript and final_text


def turn_finished(e: dict, rt=None) -> bool:
    """An in-flight entry whose turn is no longer running: its background session is not busy (idle between turns, or
    its process gone) AND its answer is written in the transcript. Its finish POST failed (e.g. the Worker was down),
    so only a restart's re-attach can deliver it. Parked (queued) entries and busy sessions are never finished."""
    rt = rt or RUNNER[0]
    if e.get("queued") or not e.get("sid") or rt is None:
        return False
    try:
        a = rt.find_agent(e["sid"])
        if a and a.get("status") == "busy":
            return False
        path = rt.transcript(e["sid"])
        return bool(path and rt.final_text(path, e.get("offset", 0)))
    except Exception as ex:  # cannot tell (claude not found, unreadable transcript): treat it as running
        log(f"turn_finished {e.get('sid')}: {ex!r}; counted as running")
        return False


def idle(call) -> tuple[bool, str]:
    st = call("GET", "status")
    slots = (st.get("last_mac_checkin") or {}).get("slots") or {}
    sessions = call("GET", "sessions")["sessions"]
    waiting = [s["id"] for s in sessions if s.get("waiting_for_code")]
    busy_s = [s["id"] for s in sessions if s.get("status") == "busy"]
    ledger = json.loads(INFLIGHT.read_text(encoding="utf-8") or "{}") if INFLIGHT.exists() else {}
    # A finished turn whose answer was never delivered is not running: the restart's re-attach delivers it.
    done = {bid for bid, e in ledger.items() if turn_finished(e)}
    done_ids = {ledger[bid].get("session_id", bid) for bid in done}
    running = [bid for bid in ledger if bid not in done]
    busy_s = [i for i in busy_s if i not in done_ids]
    why = (f"slots.busy={slots.get('busy')} sessions={slots.get('sessions')} queued_jobs={st['jobs'].get('queued', 0)} "
           f"waiting_for_code={waiting} busy_sessions={busy_s} inflight={running} finished_undelivered={sorted(done)}")
    ok = slots.get("busy") == 0 and not st["jobs"].get("queued") and not waiting and not busy_s and not running
    return ok, why


def drained(call) -> tuple[bool, str]:
    """Under the kill switch the runner does not check in, so judge by its own files: the in-flight ledger (running and
    queued turns) and the jobs its log shows started but not finished since it last started."""
    ledger = json.loads(INFLIGHT.read_text(encoding="utf-8") or "{}") if INFLIGHT.exists() else {}
    tail = RUNNER_LOG.read_text(encoding="utf-8", errors="ignore")[-400000:] if RUNNER_LOG.exists() else ""
    tail = tail[tail.rfind("serve: started at"):]
    started = re.findall(r"\] job (\S+) started", tail)
    jobs = [j for j in started if not re.search(rf"\] job {re.escape(j)} (done|failed)", tail)]
    try:
        busy_s = [x["id"] for x in call("GET", "sessions")["sessions"] if x.get("status") == "busy"]
    except Exception as e:
        busy_s = [f"? {e}"]
    return not ledger and not jobs, f"inflight={list(ledger)} running_jobs={jobs} (worker busy sessions, info only: {busy_s})"


def report(call, title: str, body: str) -> None:
    try:
        call("POST", "reports", {"title": title, "body": body, "sender": "duet-bridge-restart"})
        log(f"report posted: {title}")
    except Exception as e:
        log(f"report not posted: {e!r}")


def deadline_of(until: str) -> datetime:
    h, m = map(int, until.split(":"))
    return datetime.now(TZ).replace(hour=h, minute=m, second=0, microsecond=0)


def restore_pairs(specs: list[str]) -> list[tuple[Path, Path]]:
    """--restore-file SRC:DEST values -> [(src, dest)], or SystemExit naming the bad one."""
    out = []
    for spec in specs:
        src, sep, dest = spec.rpartition(":")
        if not sep or not src or not dest:
            sys.exit(f"--restore-file {spec!r}: expected SRC:DEST")
        s = Path(src).expanduser()
        d = Path(dest).expanduser()
        d = (d if d.is_absolute() else LIVE / d).resolve()
        if not s.is_file():
            sys.exit(f"--restore-file {spec!r}: {s} is not a file")
        if not d.is_relative_to((LIVE / "mac").resolve()):
            sys.exit(f"--restore-file {spec!r}: {d} is outside {LIVE / 'mac'}")
        out.append((s.resolve(), d))
    return out


def go(target: str, until: str, now: bool, dry: bool = False, drain: bool = False, restore: str = "",
       restore_files: list[str] = ()) -> int:
    files = restore_pairs(list(restore_files))
    log(f"go: target {target}, give up at {until} {TZ_NAME}, idle wait {'skipped (--now)' if now else 'on'}"
        f"{', DRAIN' if drain else ''}{', DRY RUN' if dry else ''}")
    branch = current_branch()
    call = bridge()
    end = deadline_of(until)
    plan = "fast-forward" if _is_ancestor("HEAD", target) else "reset --keep"
    log(f"plan: {LIVE} {branch} at {git('rev-parse', '--short', 'HEAD')} -> {plan} {target} "
        f"({git('rev-parse', '--short', target)}), then kickstart -k {SERVE}")
    if drain and not dry:
        OFF.touch()
        log(f"kill switch on ({OFF}): the runner stops claiming; running turns finish. Waiting 35 s")
        time.sleep(35)
    while drain:
        ok, why = drained(call)
        log(f"drain check: {'DRAINED' if ok else 'waiting'}: {why}")
        if dry:
            return 0
        if ok:
            break
        if datetime.now(TZ) >= end:
            OFF.unlink(missing_ok=True)
            log("deadline reached while draining: gave up, kill switch off, old runner left running")
            report(call, "Bridge restart gave up",
                   f"Drain did not finish by {until} {TZ_NAME}; old runner still serving. {why}")
            return 2
        time.sleep(30)
    while not drain:
        ok, why = idle(call)
        log(f"idle check: {'IDLE' if ok else 'busy'}: {why}")
        if dry:
            return 0
        if ok or now:
            OFF.touch()
            log(f"kill switch on ({OFF}); waiting 35 s for the runner to stop claiming")
            time.sleep(35)
            ok, why = idle(call)
            log(f"idle re-check under the kill switch: {'IDLE' if ok else 'busy'}: {why}")
            if ok:
                break
            OFF.unlink(missing_ok=True)
            log("kill switch off: not idle after all, back to waiting")
        if datetime.now(TZ) >= end:
            OFF.unlink(missing_ok=True)
            log("deadline reached without an idle window: gave up, nothing changed")
            return 2
        time.sleep(30)
    try:
        listed = call("GET", "sessions")["sessions"]
        before_capped = len(listed) >= SESSIONS_CAP
        before = {s["id"]: s["status"] for s in listed if s["kind"] == "headless" and s["status"] != "ended"}
        if current_branch() != branch:
            raise RuntimeError(f"live checkout is no longer on {branch}")
        old = git("rev-parse", "--short", "HEAD")
        git("merge", "--ff-only", target) if plan == "fast-forward" else git("reset", "--keep", target)
        new = git("rev-parse", "--short", "HEAD")
        if restore:
            shutil.copy2(restore, CONFIG)
            log(f"config restored from {restore}")
        for src, dest in files:
            shutil.copy2(src, dest)
            log(f"restored {dest} from {src}")
        log(f"checkout {LIVE} on {branch}: {old} -> {new}; open headless sessions before: {before}")
        t0 = time.time()
        r = subprocess.run(["launchctl", "kickstart", "-k", SERVE], capture_output=True, encoding="utf-8", errors="replace")
        log(f"kickstart -k {SERVE}: rc={r.returncode} {r.stdout.strip()} {r.stderr.strip()}")
    finally:
        OFF.unlink(missing_ok=True)
        log("kill switch off")
    rc = verify(call, t0, new, before, before_capped)
    report(call, f"Bridge restart {'OK' if rc == 0 else 'CHECKS FAILED'} at {new}", LOG.read_text(encoding="utf-8")[-3000:])
    return rc


def _is_ancestor(a: str, b: str) -> bool:
    return subprocess.run(["git", "-C", str(LIVE), "merge-base", "--is-ancestor", a, b]).returncode == 0


def session_check(before: dict, before_capped: bool, after_open: list, after_all: list) -> tuple[dict, list]:
    """Compares like with like: open sessions before against open sessions after (both GET sessions, newest first,
    capped at SESSIONS_CAP). A session is LOST if it is listed as ended, or if it is missing from an uncapped open
    list. Missing while either open list was at the cap is only 'unverified': it may just have been pushed past the
    page by newer sessions. Returns (lost {id: status}, unverified [ids])."""
    open_now = {s["id"]: s["status"] for s in after_open if s.get("status") != "ended"}
    ended = {s["id"] for s in after_open + after_all if s.get("status") == "ended"}
    capped = before_capped or len(after_open) >= SESSIONS_CAP
    lost, unverified = {}, []
    for i in before:
        if i in ended:
            lost[i] = "ended"
        elif i not in open_now:
            if capped:
                unverified.append(i)
            else:
                lost[i] = "missing"
    return lost, unverified


def verify(call, t0: float, sha: str, before: dict, before_capped: bool = False) -> int:
    started = checked = False
    ats, slots = set(), {}
    while time.time() - t0 < 150:
        time.sleep(10)
        ci = call("GET", "status").get("last_mac_checkin") or {}
        at = ci.get("at", "")
        checked = bool(at) and datetime.fromisoformat(at.replace("Z", "+00:00")).timestamp() > t0
        if checked:
            ats.add(at)
            slots = ci.get("slots") or {}
        started = f"serve: started at {sha}" in RUNNER_LOG.read_text(encoding="utf-8", errors="ignore")[-20000:]
        if checked and started and len(ats) >= 3:
            break
    tail = RUNNER_LOG.read_text(encoding="utf-8", errors="ignore")[-200000:]
    tail = tail[tail.rfind(f"serve: started at {sha}"):]
    ended = {s["id"] for s in call("GET", "sessions?all=1")["sessions"] if s.get("status") == "ended"}
    reattached = re.findall(r"in-flight turn (\S+) \(.*after restart: reattach", tail)
    bad = [i for i in reattached if i in ended]
    log(f"verify: {len(ats)} check-ins since restart (every ~30 s expected), slots max {slots.get('max')} "
        f"work_max {slots.get('work_max')}, re-attached {reattached or '-'}, ended among them {bad or 'none'}")
    checked = checked and len(ats) >= 2 and slots.get("max") is not None and not bad
    after_open = call("GET", "sessions")["sessions"]
    lost, unverified = session_check(before, before_capped, after_open, call("GET", "sessions?all=1")["sessions"])
    after = {s["id"]: s["status"] for s in after_open}
    log(f"verify: fresh check-in {'OK' if checked else 'MISSING'}, 'serve: started at {sha}' {'OK' if started else 'MISSING'}, "
        f"sessions {'OK' if not lost else f'LOST {lost}'}"
        f"{f', unverified (past the {SESSIONS_CAP}-session page) {unverified}' if unverified else ''} "
        f"(after: { {i: after.get(i) for i in before} })")
    ok = checked and started and not lost
    log("RESTART OK" if ok else "RESTART CHECKS FAILED: consider `restart-runner.py rollback --target <old sha> --now`")
    return 0 if ok else 4


def arm(args) -> int:
    if PLIST.exists():
        sys.exit(f"{PLIST} exists: already armed (disarm first)")
    prog = [sys.executable, str(Path(__file__).resolve()), "go", "--target", args.target, "--until", args.until]
    prog += (["--drain"] if args.drain else []) + (["--restore-config", args.restore_config] if args.restore_config else [])
    restore_pairs(args.restore_file)  # refuse to arm with a bad one
    prog += [x for spec in args.restore_file for x in ("--restore-file", spec)]
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    PLIST.write_bytes(plistlib.dumps({
        "Label": LABEL, "ProgramArguments": prog + (["--now"] if args.now else []) + ["--then-bootout"],
        "RunAtLoad": True, "KeepAlive": False, "StandardOutPath": str(LOG), "StandardErrorPath": str(LOG),
        # Same live checkout, config and runner label as the shell that armed it.
        "EnvironmentVariables": {"DUET_BRIDGE_LIVE_DIR": str(LIVE), "DUET_BRIDGE_CONFIG": str(CONFIG),
                                 "DUET_BRIDGE_LABEL": RUNNER_LABEL, "DUET_BRIDGE_TZ": TZ_NAME},
    }))
    r = subprocess.run(["launchctl", "bootstrap", f"gui/{UID}", str(PLIST)], capture_output=True, encoding="utf-8", errors="replace")
    log(f"armed {LABEL} (target {args.target}, until {args.until} {TZ_NAME}): rc={r.returncode} {r.stderr.strip()}")
    return r.returncode


def disarm(_args=None) -> int:
    PLIST.unlink(missing_ok=True)
    log(f"disarming {LABEL} (plist removed; bootout ends this job if it is the one running)")
    r = subprocess.run(["launchctl", "bootout", f"gui/{UID}/{LABEL}"], capture_output=True, encoding="utf-8", errors="replace")
    log(f"disarmed {LABEL}: rc={r.returncode}")
    return 0


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("arm", "go", "rollback"):
        s = sub.add_parser(name)
        s.add_argument("--target", required=True, help="commit or ref to move the live branch to")
        s.add_argument("--until", default="21:30")
        s.add_argument("--now", action="store_true")
        s.add_argument("--then-bootout", action="store_true")
        s.add_argument("--dry-run", action="store_true")
        s.add_argument("--drain", action="store_true")
        s.add_argument("--restore-config", default="")
        s.add_argument("--restore-file", action="append", default=[], metavar="SRC:DEST")
    sub.add_parser("disarm")
    return p


def main() -> int:
    a = parser().parse_args()
    dry = getattr(a, "dry_run", False) and not a.then_bootout  # a dry run never reaches launchctl
    if sys.platform != "darwin" and not dry:
        print("restart-runner: macOS only (it restarts the runner through launchd)", file=sys.stderr)
        return 2
    if a.cmd == "disarm":
        return disarm()
    if a.cmd in ("arm", "rollback") and not a.dry_run:
        return arm(a)
    try:
        rc = go(a.target, a.until, a.now, a.dry_run, a.drain, a.restore_config, a.restore_file)
    except Exception as e:
        OFF.unlink(missing_ok=True)  # a failed drain must not leave the runner switched off
        log(f"go failed: {e!r}; kill switch off, nothing further done")
        rc = 1
    if a.then_bootout:
        disarm()
    return rc


if __name__ == "__main__":
    sys.exit(main())
