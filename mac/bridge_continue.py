"""Duet Bridge runner: continue mode. A session switched on here continues itself, with no new message from Duet.

Switch a session on or off in continue.toml next to config.toml (re-read on every poll; no restart, no Worker deploy):
    [sessions."ses-abc123"]
    cap = 24          # optional: auto-turns per local day (config.toml timezone) (default 24)
    quiet = "22:00-08:00"   # TEST ONLY: this session's quiet window, in the configured timezone ("00:00-00:00" = none)
`cap` and `quiet` are per-session overrides meant for live tests; leave them out in normal use. Remove the entry, or set `enabled = false`, to switch it off.

When a turn in such a session ends with a final non-empty line `CONTINUE: <next step>`, the runner queues the next turn
of that same session locally, with the step as its prompt (an "auto-turn"). `STOP: <reason>`, or no such line, ends the
loop. Every auto-turn ends like any other turn: its answer goes to Duet as a session message and a report
"<name> — auto-turn n/cap — <state>" goes to the report outbox (bridge_state.py).

Auto-turns take the same road as parked turns (ready_parked in bridge_turns.py): a free slot and, for work turns, a
free work slot, a free checkout and a place in the repo, and never two turns of one session at once. Duet's own turns go first; a message from Duet
replaces a pending or held auto-turn of its session (the Duet turn's own last line decides whether the loop goes on).

Guards, each one reported when it stops or holds the loop:
  - cap: at most `cap` auto-turns a day per session.
  - failures: two failed or timed-out turns in a row stop the loop. A failed auto-turn is retried once with the same step.
  - quiet hours: no auto-turn starts 22:00-08:00 in the configured timezone; a CONTINUE in that window is held, released at 08:00.
  - kill switch: the file duet-continue.OFF next to config.toml drops every auto-turn, checked right before each starts.
    (The bridge-wide duet-bridge.OFF also stops them, like every other turn, but keeps them queued.)
Loop state (daily counts, failures in a row, the pending and held step) lives in duet-continue-state.json, so it
survives a runner restart. A running auto-turn is in the in-flight ledger under "<session id>#auto".
"""
import json
import os
import re
import tempfile
import threading
import time
import tomllib
import urllib.error
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import bridge_state
from bridge_common import CFG, CONFIG_FILE, REPORTS_FILE, STATE_DIR, log

# The clock for quiet hours and the daily cap: timezone in config.toml (an IANA name), else DUET_BRIDGE_TZ, else UTC.
TZ_NAME = CFG.get("timezone") or os.environ.get("DUET_BRIDGE_TZ") or "UTC"
try:
    CT = ZoneInfo(TZ_NAME)
except ZoneInfoNotFoundError:
    why = (f"duet-bridge: no time zone data for {TZ_NAME!r}. Check timezone in config.toml (an IANA name). "
           "Windows has no time zone data of its own: run python -m pip install tzdata")
    log(why)  # the Windows scheduled task has no console
    raise SystemExit(why) from None
CONFIG = CONFIG_FILE.parent / "continue.toml"
STATE = STATE_DIR / "duet-continue-state.json"
OFF = CONFIG_FILE.parent / "duet-continue.OFF"
DEFAULT_CAP = 24
MAX_FAILS = 2
QUIET = (22, 8)  # quiet from 22:00 to 08:00, configured timezone. Tests replace it and now().
QUIET_RE = re.compile(r"(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})")
LINE = re.compile(r"(CONTINUE|STOP):[ \t]*(.*)")
_lock = threading.RLock()


def now() -> datetime:
    return datetime.now(CT)


def window(sid: str | None = None) -> tuple[int, int]:
    """The quiet window in minutes after midnight: the session's `quiet` override, else QUIET."""
    c = settings(sid) if sid else None
    return (c or {}).get("quiet") or (QUIET[0] * 60, QUIET[1] * 60)


def quiet(t: datetime, sid: str | None = None) -> bool:
    start, end = window(sid)
    t = t.astimezone(CT)
    m = t.hour * 60 + t.minute
    return m >= start or m < end if start > end else start <= m < end


def until(sid: str) -> str:
    return f"{window(sid)[1] // 60:02d}:{window(sid)[1] % 60:02d}"


def settings(sid: str) -> dict | None:
    """The session's continue settings, or None when continue mode is off for it. Read fresh every call."""
    try:
        cfg = tomllib.loads(CONFIG.read_text(encoding="utf-8")).get("sessions", {}).get(sid)
    except (OSError, tomllib.TOMLDecodeError) as e:
        if not isinstance(e, FileNotFoundError):
            log(f"continue: cannot read {CONFIG}: {e}; continue mode off for all")
        return None
    if not isinstance(cfg, dict) or cfg.get("enabled", True) is False:
        return None
    out = {"cap": int(cfg.get("cap", DEFAULT_CAP)), "quiet": None}
    if "quiet" in cfg:  # test-only override, "HH:MM-HH:MM" in the configured timezone
        m = QUIET_RE.fullmatch(str(cfg["quiet"]).strip())
        if m and int(m[1]) < 24 and int(m[3]) < 24 and int(m[2]) < 60 and int(m[4]) < 60:
            out["quiet"] = (int(m[1]) * 60 + int(m[2]), int(m[3]) * 60 + int(m[4]))
        else:
            log(f"continue: {sid}: quiet = {cfg['quiet']!r} is not HH:MM-HH:MM; the default window applies")
    return out


def parse_next(reply: str) -> tuple[str, str] | None:
    """("continue", step) or ("stop", reason) from the last non-empty line only; None when that line is neither."""
    lines = [x.strip() for x in reply.splitlines() if x.strip()]
    m = LINE.fullmatch(lines[-1]) if lines else None
    if not m or (m.group(1) == "CONTINUE" and not m.group(2).strip()):
        return None
    return m.group(1).lower(), m.group(2).strip()


def rules(sid: str) -> str:
    """The protocol note added to every prompt of a continue session ('' when off)."""
    c = settings(sid)
    if not c:
        return ""
    return (f"\n\nCONTINUE MODE is on for this session: the bridge starts your next turn itself, up to {c['cap']} a day.\n"
            "To go on, make the very last line of your final message `CONTINUE: <the next step, as an instruction to "
            "yourself>` (after any BRIDGE-STATE line). To end the loop, make it `STOP: <reason>`. With neither, the loop "
            "ends. No auto-turn starts 10 PM-8 AM Central (it waits until 8 AM); two failed turns in a row stop the loop.")


# ---- state ----

def _load() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save(st: dict) -> None:
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=STATE.parent, suffix=".json", delete=False) as f:
        json.dump(st, f, indent=1)
    os.replace(f.name, STATE)


def _entry(st: dict, sid: str) -> dict:
    e = st.setdefault(sid, {})
    today = now().date().isoformat()
    if e.get("day") != today:
        e.update(day=today, count=0)
    e.setdefault("fails", 0)
    return e


def state(sid: str) -> dict:
    with _lock:
        return _load().get(sid, {})


def _report(sid: str, name: str, what: str, body: str) -> None:
    key = f"{sid}:continue:{what}:{time.time():.3f}"
    bridge_state.queue(REPORTS_FILE, key, f"{name or sid} — continue mode: {what}", body)
    log(f"continue {sid}: {what}. {body.splitlines()[0] if body else ''}")


def _stop(st: dict, sid: str, name: str, guard: str, why: str) -> None:
    e = st[sid]
    step = (e.get("pending") or e.get("held") or {}).get("prompt", "")
    e["pending"] = e["held"] = None
    _report(sid, name, f"stopped by the {guard} guard", f"{why}\nStep not run: {step or '-'}\n"
            "Duet can send it as a normal message to go on.")


# ---- hooks called by the runner ----

def after_turn(session: dict, kind: str, ok: bool, reply: str, auto: dict | None) -> None:
    """After any finished turn of a session: count a failure, and queue (or hold) the next step on a CONTINUE."""
    sid, name = session["id"], session.get("name", "")
    c = settings(sid)
    with _lock:
        st = _load()
        if auto and auto.get("wake") and not ok and not auto.get("retry") and not (st.get(sid) or {}).get("wake"):
            _entry(st, sid)["wake"] = {"session": {k: v for k, v in session.items() if k != "messages"}, "kind": kind,
                                       "prompt": auto["prompt"], "wake": True, "retry": True,
                                       "queued_at": now().isoformat()}
            _save(st)
            log(f"continue {sid}: event wake failed; retrying it once")
            return
        if auto and auto.get("wake") and c is None:
            return  # a wake in a session without continue mode: nothing more to do
        if c is None:
            if sid in st and (st[sid].get("pending") or st[sid].get("held")):
                _stop(st, sid, name, "switch", "Continue mode was switched off for this session.")
                _save(st)
            return
        e = _entry(st, sid)
        base = {"session": {k: v for k, v in session.items() if k != "messages"}, "kind": kind}
        if not ok:
            e["fails"] += 1
            if e["fails"] >= MAX_FAILS:
                e["pending"] = {**base, "prompt": (auto or {}).get("prompt", "")}
                _stop(st, sid, name, "failures", f"{e['fails']} failed or timed-out turns in a row. Last: {reply[:500]}")
            elif auto:  # retry the same step once
                _queue(e, sid, name, {**base, "prompt": auto["prompt"], "retry": True})
            _save(st)
            return
        e["fails"] = 0
        nxt = parse_next(reply)
        if nxt and nxt[0] == "continue":
            _queue(e, sid, name, {**base, "prompt": nxt[1]})
        else:
            e["pending"] = e["held"] = None
            if auto or nxt:
                log(f"continue {sid}: loop ended ({'STOP: ' + nxt[1] if nxt else 'no CONTINUE line'})")
        _save(st)


def _queue(e: dict, sid: str, name: str, step: dict) -> None:
    step["queued_at"] = now().isoformat()
    if quiet(now(), sid):
        e["pending"], e["held"] = None, step
        _report(sid, name, "held for quiet hours", f"Held until {until(sid)} {TZ_NAME}: {step['prompt']}")
    else:
        e["pending"], e["held"] = step, None
        log(f"continue {sid}: auto-turn queued: {step['prompt'][:200]}")


def release_held() -> None:
    """Every poll: held steps of sessions now outside their quiet window become pending."""
    with _lock:
        st = _load()
        changed = False
        for sid, e in st.items():
            if e.get("held") and not quiet(now(), sid):
                e["pending"], e["held"] = e["held"], None
                changed = True
                log(f"continue {sid}: quiet hours over, held step released: {e['pending']['prompt'][:200]}")
        if changed:
            _save(st)


def pending_turns() -> list[dict]:
    """Pending auto-turns as runner turns (oldest first), for ready_parked. Nothing is claimed yet."""
    with _lock:
        st = _load()
    out = [(e["pending"].get("queued_at", ""), sid, e["pending"]) for sid, e in st.items() if e.get("pending")]
    out += [(e["wake"].get("queued_at", ""), sid, e["wake"]) for sid, e in st.items() if e.get("wake")]
    return [{"session": dict(p["session"]), "messages": [], "kind": p["kind"],
             "auto": {"prompt": p["prompt"], "retry": p.get("retry", False), **({"wake": True} if p.get("wake") else {})}}
            for _, sid, p in sorted(out, key=lambda x: (x[0], x[1]))]


def claim(turn: dict) -> bool:
    """Right before an auto-turn starts: run the guards. True means start it now (counted); False means it was held,
    stopped or is gone (each reported)."""
    sid, name = turn["session"]["id"], turn["session"].get("name", "")
    if turn["auto"].get("wake"):
        return _claim_wake(turn, sid, name)
    c = settings(sid)
    with _lock:
        st = _load()
        if not (st.get(sid) or {}).get("pending"):
            return False
        e = _entry(st, sid)
        if c is None:
            _stop(st, sid, name, "switch", "Continue mode was switched off for this session.")
        elif OFF.exists():
            _stop(st, sid, name, "kill switch", f"The kill switch {OFF} is on: no auto-turn starts.")
        elif quiet(now(), sid):
            e["held"], e["pending"] = e["pending"], None
            _report(sid, name, "held for quiet hours", f"Held until {until(sid)} {TZ_NAME}: {e['held']['prompt']}")
        elif e["count"] >= c["cap"]:
            _stop(st, sid, name, "daily cap", f"{e['count']} of {c['cap']} auto-turns used today ({TZ_NAME}).")
        else:
            e["count"] += 1
            step, e["pending"] = e["pending"], None
            turn["auto"].update(prompt=step["prompt"], retry=step.get("retry", False), n=e["count"], cap=c["cap"])
            _save(st)
            return True
        _save(st)
        return False


def drop(sid: str, name: str, why: str, wake: bool = False) -> None:
    """A Duet turn of this session starts, or the session ended: its pending or held step goes, with a report. An
    event wake stays (it runs after the Duet turn) unless wake=True (the session ended)."""
    with _lock:
        st = _load()
        e = st.get(sid)
        if not e or not (e.get("pending") or e.get("held") or (wake and e.get("wake"))):
            return
        step = (e.get("pending") or e.get("held") or e.get("wake"))["prompt"]
        e["pending"] = e["held"] = None
        if wake:
            e["wake"] = None
        _save(st)
    _report(sid, name, "auto-turn replaced", f"{why}\nStep not run: {step}")


def waiting() -> set[str]:
    """Sessions with a pending or held step."""
    with _lock:
        return {sid for sid, e in _load().items() if e.get("pending") or e.get("held") or e.get("wake")}


def switched_off(sid: str) -> bool:
    """True when continue.toml names this session with enabled = false: no event wakes for it either."""
    try:
        cfg = tomllib.loads(CONFIG.read_text(encoding="utf-8")).get("sessions", {}).get(sid)
    except (OSError, tomllib.TOMLDecodeError):
        return False
    return isinstance(cfg, dict) and cfg.get("enabled", True) is False


def queue_wake(session: dict, kind: str, step_prompt: str) -> bool:
    """bridge_events.py: queue an event wake for this session. It waits in its own slot ("wake"), apart from continue
    mode's pending/held step, so a turn that is running now, its CONTINUE/STOP line or a Duet message never replaces
    it: it runs once the session is free (ready_parked runs one turn per session at a time). Quiet hours hold it, the
    daily cap and duet-continue.OFF apply at claim. False (nothing queued) when the session already has a wake
    waiting, or continue.toml switches the session off (enabled = false)."""
    sid = session["id"]
    if switched_off(sid):
        return False
    with _lock:
        st = _load()
        e = _entry(st, sid)
        if e.get("wake"):
            return False
        e["wake"] = {"session": {k: v for k, v in session.items() if k != "messages"}, "kind": kind,
                     "prompt": step_prompt, "wake": True, "queued_at": now().isoformat()}
        _save(st)
    log(f"continue {sid}: event wake queued")
    return True


def _claim_wake(turn: dict, sid: str, name: str) -> bool:
    c = settings(sid) or {"cap": DEFAULT_CAP, "quiet": None}
    with _lock:
        st = _load()
        e = _entry(st, sid)
        if not e.get("wake"):
            return False
        if OFF.exists() or switched_off(sid):
            why = f"The kill switch {OFF} is on." if OFF.exists() else "continue.toml switches this session off."
            step, e["wake"] = e["wake"], None
            _save(st)
            _report(sid, name, "event wake dropped", f"{why}\nNot run: {step['prompt'][:2000]}")
            return False
        if quiet(now(), sid):
            return False  # stays queued; runs after quiet hours
        if e["count"] >= c["cap"]:
            step, e["wake"] = e["wake"], None
            _save(st)
            _report(sid, name, "event wake dropped", f"Daily cap: {e['count']} of {c['cap']} auto-turns used today."
                                                      f"\nNot run: {step['prompt'][:2000]}")
            return False
        e["count"] += 1
        step, e["wake"] = e["wake"], None
        turn["auto"].update(prompt=step["prompt"], retry=step.get("retry", False), wake=True, n=e["count"], cap=c["cap"])
        _save(st)
        return True


def prompt(a: dict) -> str:
    if a.get("wake"):
        return f"Event wake {a['n']}/{a['cap']} (bridge event triggers, not a message from Duet):\n\n{a['prompt']}"
    head = f"Auto-turn {a['n']}/{a['cap']} (continue mode{', retry after a failed turn' if a.get('retry') else ''})."
    return f"{head} The bridge continues this session with the next step you named:\n\n{a['prompt']}"


def title(name: str, auto: dict, ok: bool, reply: str) -> str:
    """The per-auto-turn report title: '<name> — auto-turn n/cap — <state>'."""
    nxt = parse_next(reply) if ok else None
    what = bridge_state.parse_state(reply) if ok else "failed"
    what = what or (nxt[0] if nxt else "end")
    return f"{name} — auto-turn {auto.get('n', '?')}/{auto.get('cap', '?')} — {what}"


def finish(rt, bridge_id: str, ok: bool, reply: str, name: str, auto: dict) -> None:
    """The Worker never handed out an auto-turn, so it has no turn to finish: the answer goes to Duet as a session
    message, and always as a report "<name> — auto-turn n/cap — <state>" (the outbox retries it)."""
    key, tag = bridge_id + "#auto", f"auto-turn {auto.get('n', '?')}/{auto.get('cap', '?')}"
    body = f"[{tag}] Step: {auto['prompt']}\n\n" + (reply if ok else f"Claude Code could not finish this turn. {reply}")
    bridge_state.queue(REPORTS_FILE, bridge_state.turn_key(key, rt.ledger().get(key), reply),
                       title(name or bridge_id, auto, ok, reply), body)
    try:
        rt.call("POST", f"sessions/{bridge_id}/messages", {"body": body})
    except (urllib.error.URLError, TimeoutError, OSError) as e:  # the report above still carries it
        rt.log(f"turn {bridge_id} {tag}: answer not posted as a message ({e}); the report has it")
    rt.ledger_drop(key)
    rt.log(f"turn {bridge_id} {tag} {'done' if ok else 'failed'}")
