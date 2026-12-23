"""Duet Bridge runner: turn helpers with no runner state. Transcript reading, process liveness, and the checkout
and repo keys that decide which work turns may run at the same time.

The per-repo rule (serve loop in duet-bridge.py): one work turn per CHECKOUT, and at most repo_work_max (config.toml,
default 3) per REPO. A work turn that cannot start is claimed, then parked (kept in the in-flight ledger as `queued`)
and started, oldest first, when its checkout and a place in its repo free up.
The checkout is the top level of the git checkout holding the first absolute or ~ path in the session's first message
that lies inside a git repository: a worktree is its own checkout. The repo is that checkout's main checkout, the same
for every worktree of one repo. With no such path, the workspace folder decides; a folder outside git is both.
When the main checkout is held, bridge_lanes.py may give the session a worktree of its own.
"""
import json
import ntpath
import os
import re
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

from bridge_common import BG_APPROVALS, BG_MAP, _log_lock

IS_WINDOWS = sys.platform == "win32"
# An absolute or ~ path: starts after whitespace, a quote, a bracket or the line start, ends at whitespace or a quote.
POSIX_PATH_RE = re.compile(r"(?:^|(?<=[\s`'\"(\[<=:]))(~/[^\s`'\"<>]*|/[^\s`'\"<>]+)", re.M)
# Windows also has C:\code and C:/code, and ~\code. Not //host/... (also the rest of a URL) or /\host: Windows would look
# for that server.
WINDOWS_PATH_RE = re.compile(r"(?:^|(?<=[\s`'\"(\[<=:]))((?:~|[A-Za-z]:)[\\/][^\s`'\"<>]*|/(?![\\/])[^\s`'\"<>]+)", re.M)
PATH_RE = WINDOWS_PATH_RE if IS_WINDOWS else POSIX_PATH_RE
AFTER_A_PATH = ".,;:!?)]}*"  # a sentence's or a list's, not the path's
MAX_LOOKS = 2000  # looks at the disk for paths with spaces, per message; windows_path


def final_text(path: Path, offset: int) -> str:
    """The last answer written after offset: the text after the last tool call, like `claude -p` prints."""
    parts: list[str] = []
    with path.open(encoding="utf-8", errors="replace") as f:
        f.seek(offset)
        for line in f:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("type") == "user" and isinstance(r.get("message", {}).get("content"), str):
                parts = []  # a new prompt: only the answer to the last one counts
            if r.get("type") != "assistant" or r.get("isSidechain"):
                continue
            for b in r["message"].get("content") or []:
                if b.get("type") == "tool_use":
                    parts = []
                elif b.get("type") == "text" and b.get("text", "").strip():
                    parts.append(b["text"])
    return "\n\n".join(parts).strip()


def alive(pid: int) -> bool:
    """True while the process runs. On Windows, os.kill(pid, 0) sends Ctrl+C, so ask tasklist instead."""
    if IS_WINDOWS:
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"],
                             capture_output=True, encoding="utf-8", errors="replace", timeout=30).stdout
        return f'"{pid}"' in out
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def looks_dead(a: dict | None, grace_until: float) -> bool:
    """A failed or missing session is dead. One listed as not done with no pid is dead only after the grace:
    just after boot the daemon lists a new session as working before it has a pid (seen in practice)."""
    if a is None or a.get("state") == "failed":
        return True
    if not a.get("pid") and a.get("state") != "done":
        return time.time() >= grace_until
    return False


def bg_map() -> dict:
    try:
        return json.loads(BG_MAP.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def conv_id(claude_id: str) -> str:
    """The conversation a bridge session runs in: its background session, else the id it was made with."""
    return bg_map().get(claude_id, claude_id)


def remember_bg(claude_id: str, sid: str) -> None:
    with _log_lock:
        m = bg_map()
        m[claude_id] = sid
        BG_MAP.write_text(json.dumps(m, indent=1), encoding="utf-8")


def bg_approvals() -> dict:
    """{claude_id: {"key": approval key of the last launch (None: unknown), "old": [sessions its copies replaced]}}"""
    try:
        return json.loads(BG_APPROVALS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def remember_approvals(claude_id: str, key: str | None, old: str | None = None) -> None:
    with _log_lock:
        m = bg_approvals()
        e = m.setdefault(claude_id, {"key": None, "old": []})
        e["key"] = key
        if old:
            e["old"].append(old)
        BG_APPROVALS.write_text(json.dumps(m, indent=1), encoding="utf-8")


def forget_approvals(claude_id: str) -> None:
    with _log_lock:
        m = bg_approvals()
        if m.pop(claude_id, None) is not None:
            BG_APPROVALS.write_text(json.dumps(m, indent=1), encoding="utf-8")


def first_prompt(path: Path) -> str:
    """The first prompt of a conversation transcript (Claude Code's jsonl), or '' when there is none."""
    try:
        with path.open(encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                c = r.get("message", {}).get("content") if r.get("type") == "user" else None
                if isinstance(c, str):
                    return c
    except OSError:
        pass
    return ""


def git_root(path: Path) -> str | None:
    """The main checkout of the git repository holding path (a worktree maps to its main repo), or None."""
    try:
        r = subprocess.run(["git", "-C", str(path), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                           capture_output=True, encoding="utf-8", errors="replace", timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode or not r.stdout.strip():
        return None
    common = Path(r.stdout.strip()).resolve()
    return str(common.parent if common.name == ".git" else common)


def checkout_root(path: Path) -> str | None:
    """The top level of the git checkout (main or worktree) holding path, in git's own spelling and case (so
    ~/code/MyRepo and ~/code/myrepo are one); None outside a work tree."""
    try:
        r = subprocess.run(["git", "-C", str(path), "rev-parse", "--show-toplevel"],
                           capture_output=True, encoding="utf-8", errors="replace", timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    top = r.stdout.strip() if r.returncode == 0 else ""
    if top and IS_WINDOWS:  # git writes C:/code/x; git_root gives C:\code\x, and one folder must have one key
        top = str(Path(top).resolve())
    return top or None


def locate(path: Path) -> tuple[str, str] | None:
    """(repo, checkout) of a folder, or None outside git."""
    repo = git_root(path)
    return (repo, checkout_root(path) or repo) if repo else None


def on_a_drive(raw: str, drive: str) -> str | None:
    """A Windows path from a task, on a drive letter (/x is on drive, the current one); None for anything else. A network
    or device path must never be looked up: Windows would contact the server the text names and offer it the user's
    sign-in. The drive also keeps /??/UNC/host from being read as one."""
    full = drive + raw if raw[:1] == "/" else raw
    return full if re.fullmatch("[A-Za-z]:", ntpath.splitdrive(full)[0]) else None


def on_disk(path: Path | str, check: str = "exists") -> bool:
    """Path.exists, or is_file or is_dir, where a path that cannot be looked at counts as missing. Python 3.11 to 3.13 raise
    for one in a folder this user may not enter, and for a name that is too long."""
    try:
        return getattr(Path(path), check)()
    except OSError:
        return False


def windows_path(text: str, m: re.Match, looks: list[int]) -> str | None:
    """The path that starts at match m of WINDOWS_PATH_RE, or None for one that must not be looked up. The match ends at a
    space, but many Windows folders have one (C:\\Users\\Ann Lee). A path in quotes is all that is in them. Without quotes,
    read on in the line and take the longest part that exists on the disk; when no longer part does, the match itself.
    Never read on past a "..": Windows drops the folder before it unseen, so any words there would do.
    looks[0] is how many more times this message may look at the disk for that."""
    def full(raw: str) -> str | None:  # ~ is the user's own folder, wherever that is
        return os.path.expanduser(raw) if raw.startswith("~") else on_a_drive(raw, ntpath.splitdrive(os.getcwd())[0])

    def found(part: str) -> str | None:
        for raw in dict.fromkeys((part.rstrip(AFTER_A_PATH + " "), part)):  # C:\Program Files (x86) needs its bracket
            path = full(raw)
            looks[0] -= 1
            if path and on_disk(path):
                return path
        return None
    first = full(m.group(1).rstrip(AFTER_A_PATH))
    drive = ntpath.splitdrive(first or "")[0]
    if first is None or drive and not on_disk(drive + "\\"):  # one look, not many, at a drive that is not there
        return first
    rest = text[m.start(1):m.start(1) + 300]
    quote = text[m.start(1) - 1:m.start(1)]
    closing = re.search(quote + r"(?!\w)", rest) if quote and quote in "\"'`" else None
    if closing:
        rest = rest[:closing.start()]
    name = rest[:2] + re.split(r'[\r\n<>"|?*:]', rest[2:], maxsplit=1)[0]  # no name on Windows has one of these
    plain = re.split(r"[\\/]\s*\.\.[\s.]*(?:[\\/]|$)", name, maxsplit=1)[0]
    if closing and plain == rest and looks[0] > 0:
        return found(rest) or full(rest)
    ends = [i.start() for i in re.finditer(r"[\s\\/'`]|$", plain) if i.start() > len(m.group(1))]
    for end in reversed(ends):
        if looks[0] <= 0:
            break
        path = found(plain[:end])
        if path:
            return path
    return first


def place(text: str, fallback: str) -> tuple[str, str, bool]:
    """Where a session works: (repo, checkout, named). named is True when the first path in text that lies in a git
    repository decided; otherwise it is the fallback folder, unchanged when that is not in a repository."""
    seen, looks = set(), [MAX_LOOKS]
    for m in PATH_RE.finditer(text):
        raw = windows_path(text, m, looks) if IS_WINDOWS else m.group(1).rstrip(AFTER_A_PATH)
        if raw is None:
            continue
        p = Path(os.path.expanduser(raw))
        while not on_disk(p) and p != p.parent:  # a file the turn will create still names its repo
            p = p.parent
        if on_disk(p, "is_file"):
            p = p.parent
        if p in seen or p == p.parent:
            continue
        seen.add(p)
        found = locate(p)
        if found:
            return (*found, True)
    p = Path(os.path.realpath(os.path.expanduser(fallback)))
    return (*((locate(p) if on_disk(p, "is_dir") else None) or (fallback, fallback)), False)


def checkout_of(session: dict) -> str | None:
    """A claimed session's checkout; one claimed by a runner from before checkouts were tracked holds its whole repo key."""
    return session.get("checkout") or session.get("repo")


def ready_parked(parked: list[dict], running: dict, repo_of: dict, width: int, wmax: int,
                 checkouts: dict | None = None, cap=lambda workspace: 3) -> list[dict]:
    """Queued turns to start now, oldest first: each needs a free slot and its session not running; a work turn
    (kind "work", the default) also needs a free work slot, a free checkout and fewer than cap(workspace) work turns in
    its repo. Read turns are queued only behind a running auto-turn of their session, and auto-turns
    (bridge_continue.py) come through here too.
    running is {future: (kind, bridge id)}; repo_of and checkouts map a running work turn's bridge id to its repo and
    checkout."""
    busy = len(running)
    work = sum(1 for kind, _ in running.values() if kind == "work")
    ids = [bid for kind, bid in running.values() if kind == "work" and bid in repo_of]
    per_repo = Counter(repo_of[bid] for bid in ids)
    held = {(checkouts or {}).get(bid, repo_of[bid]) for bid in ids}
    sessions = {bid for _, bid in running.values()}
    out = []
    for turn in parked:
        if busy >= width:
            break
        s = turn["session"]
        sid, repo, checkout = s["id"], s.get("repo"), checkout_of(s)
        if sid in sessions:
            continue
        if turn.get("kind", "work") == "work":
            if work >= wmax or checkout in held or per_repo[repo] >= cap(s.get("workspace")):
                continue
            work += 1
            per_repo[repo] += 1
            held.add(checkout)
        out.append(turn)
        busy += 1
        sessions.add(sid)
    return out
