"""Duet Bridge runner: several work turns on one repo, each in its own checkout. The scheduling rule is in
bridge_turns.py; this module makes and cleans up automatic worktrees, writes the checkout note in the prompt and reads
the Mac's free memory.

Automatic worktrees (config.toml auto_worktree_repos): Duet's briefs usually name the repo's main checkout first ("Repo:
~/code/my-project") and the worktree to work in further down, often one that does not exist yet, so the first path
alone would still queue every session on the main checkout. When a session names the main checkout of a listed repo and
another session holds it, the session gets LANES/<repo name>/<session id> on branch duet/<session id>, made from the main
checkout's HEAD, and keeps it for its later turns. The note in its prompt says so; a worktree named in the task still
wins over it. In any other repo the session queues, because its task may need the main checkout itself.

Clean-up, when the session has ended: the worktree and its branch go only if nothing in it is uncommitted (ignored files
count, except the rebuildable ones in REBUILDABLE) and every commit is in the main checkout's HEAD or main/master,
and no process runs there. Otherwise both stay, and the log says why, once.
"""
import os
import subprocess
import sys
from pathlib import Path

import bridge_windows
from bridge_common import CFG, on_disk
from bridge_turns import git_root

# Where automatic worktrees go (config.toml lanes_dir).
LANES = Path(CFG.get("lanes_dir", "~/duet-worktrees")).expanduser()
REBUILDABLE = {".venv", "node_modules", "__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache", ".DS_Store"}
NOTE_MARK = "\n\n[Duet Bridge: your checkout]\n"
PROC = Path("/proc")  # tests point this at a stand-in
_kept: dict[str, str] = {}  # worktrees of ended sessions left in place -> why, so each is logged once


def _git(repo: str | Path, *args: str) -> tuple[int, str]:
    try:
        r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, encoding="utf-8", errors="replace", timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        return -1, str(e)
    return r.returncode, (r.stdout if r.returncode == 0 else r.stderr).strip()


def path_for(repo: str, sid: str) -> Path:
    return LANES / Path(repo).name / sid


def existing(repo: str, sid: str, log) -> str | None:
    """The automatic worktree this session already has in repo, or None. Logged when there may be one that cannot be used:
    the turn then runs where its task says, without the work in that worktree."""
    d = path_for(repo, sid)
    root = git_root(d) if on_disk(d, "is_dir") else None
    if root == repo:
        return str(d)
    try:
        os.stat(d / ".git")  # not Path.exists: that hides the reason
        why = f"git finds {root or 'no repository'} there, not {repo}"
    except (FileNotFoundError, NotADirectoryError):
        return None  # it has none
    except OSError as e:
        why = e.strerror or str(e)
    log(f"turn {sid}: cannot use its worktree {d} ({why}); falling back to the checkout its task names")
    return None


def allowed(repo: str, repos: list[str]) -> bool:
    """True when repo (a main checkout) is one of auto_worktree_repos."""
    for r in repos:
        p = os.path.expanduser(r)
        if os.path.exists(p) and os.path.exists(repo) and os.path.samefile(p, repo):
            return True
    return False


def make(repo: str, sid: str, log) -> str | None:
    """Make the session's worktree; None (logged) when git refuses, and the session then queues as before."""
    d, branch = path_for(repo, sid), f"duet/{sid}"
    try:
        d.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        log(f"worktree {d}: not made: {e}")
        return None
    has_branch = _git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{branch}")[0] == 0
    rc, out = _git(repo, "worktree", "add", str(d), *([branch] if has_branch else ["-b", branch]))
    log(f"worktree {d}: " + (f"made for {sid} on {branch}" if rc == 0 else f"not made: {out}"))
    return str(d) if rc == 0 else None


def note(session: dict) -> str:
    """The checkout note at the end of every work prompt in a git repository ('' elsewhere). Per turn, not in the system
    prompt, because a resumed background session keeps its first flags and the held checkouts change between turns."""
    co, repo = session.get("checkout"), session.get("repo")
    if not co or (co == repo and not git_root(Path(co))):
        return ""
    lines = [f"Your checkout: {co}"]
    if co == str(path_for(repo, session["id"])):
        lines.append(
            f"Another session holds {repo}, so the bridge made this worktree for you, on branch duet/{session['id']} from "
            f"the HEAD of {repo}. If your task names its own worktree, or asks for a new one, use that one; otherwise work "
            f"only here (switch to the base your task names first). Treat {repo} as read-only: no edits, branch switches, "
            "commits or resets there. If the task cannot be done without changing that checkout, stop and say so.")
    if session.get("peers"):
        lines.append(f"Held by other running sessions now: {', '.join(session['peers'])}. Stay out of these.")
    lines.append(
        "Other sessions may be working in this repository at the same time, each in its own worktree. Stay inside your own "
        "checkout (or the worktree your task names or you create); never edit, reset or switch branches in another "
        "session's, and leave its processes alone. Do not run git commands that reach across the whole repository: git gc, "
        "git prune, git worktree prune, git stash drop/clear, or git worktree remove / git branch -D on anything you did "
        "not create.")
    return NOTE_MARK + "\n".join(lines)


# ---- clean-up ----

def _in_use_linux(root: str) -> str:
    """_in_use from /proc: lsof may be missing or elsewhere on Linux."""
    try:
        found = [p for p in os.listdir(PROC) if p.isdigit()]
    except OSError as e:
        return f"unknown: {e}"
    if str(os.getpid()) not in found:
        return f"unknown: {PROC} does not list this process"
    pids = []
    for pid in found:
        try:
            cwd = os.readlink(PROC / pid / "cwd")
        except OSError:  # it ended meanwhile, or belongs to another user (lsof cannot tell either)
            continue
        if cwd == root or cwd.startswith(root + os.sep):
            pids.append(pid)
    return ", ".join(pids)


def _in_use(d: Path) -> str:
    """Pids of processes whose working folder is inside d (a detached job outlives its session), '' when none."""
    if sys.platform.startswith("linux"):
        return _in_use_linux(os.path.realpath(d))
    if sys.platform == "win32":
        return bridge_windows.in_use(d)
    try:
        r = subprocess.run(["/usr/sbin/lsof", "-w", "-a", "-d", "cwd", "-Fpn"], capture_output=True, encoding="utf-8", errors="replace", timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"unknown: {e}"
    pids, pid, root = [], "", os.path.realpath(d)
    for line in r.stdout.splitlines():
        if line.startswith("p"):
            pid = line[1:]
        elif line.startswith("n") and (line[1:] == root or line[1:].startswith(root + "/")):
            pids.append(pid)
    return ", ".join(pids)


def _keep_reason(d: Path, repo: str) -> str:
    """Why this worktree must stay, or '' when nothing in it would be lost."""
    rc, out = _git(d, "status", "--porcelain", "-uall", "--ignored=matching")
    if rc:
        return f"git status failed: {out}"
    for line in out.splitlines():
        name = line.split(maxsplit=1)[1].strip('"').rstrip("/")
        if not (line.startswith("!!") and Path(name).name in REBUILDABLE):
            return f"uncommitted or ignored files ({name})"
    bases = [c for rc, c in (_git(repo, "rev-parse", "--verify", "-q", r) for r in ("HEAD", "refs/heads/main", "refs/heads/master")) if rc == 0]
    for ref in ("HEAD", f"refs/heads/duet/{d.name}"):
        rc, tip = _git(d, "rev-parse", "--verify", "-q", ref)
        if rc == 0 and not any(_git(repo, "merge-base", "--is-ancestor", tip, b)[0] == 0 for b in bases):
            return f"unmerged commits ({ref} {tip[:8]})"
    pids = _in_use(d)
    return f"processes still running there ({pids})" if pids else ""


def sweep(ended: set[str], active: set[str], log) -> None:
    """Remove the automatic worktrees of ended sessions that hold nothing; leave and log the rest."""
    for d in LANES.glob("*/*"):
        sid = d.name
        if sid not in ended or sid in active or not on_disk(d, "is_dir"):
            continue
        repo = git_root(d)
        why = _keep_reason(d, repo) if repo and Path(repo) != d else "not a git worktree"
        if not why:
            rc, out = _git(repo, "worktree", "remove", str(d))  # no --force: git itself refuses a dirty or locked one
            why = out if rc else ""
        if why:
            if _kept.get(str(d)) != why:
                _kept[str(d)] = why
                log(f"worktree {d}: kept after its session ended: {why}")
            continue
        _git(repo, "branch", "-D", f"duet/{sid}")  # checked above: its tip is in HEAD or main/master
        log(f"worktree {d}: removed with branch duet/{sid} (session ended, nothing unmerged)")


# ---- memory ----

def free_pct() -> int | None:
    """macOS's own free-memory percentage, or None where it cannot be read. Not swap use: macOS grows and keeps swap, so
    a healthy Mac often shows it nearly full while plenty of memory is free."""
    if sys.platform.startswith("linux"):  # a Linux runner (multi-machine routing): MemAvailable of MemTotal
        try:
            m = dict(line.split(":", 1) for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines() if ":" in line)
            return int(int(m["MemAvailable"].split()[0]) * 100 / int(m["MemTotal"].split()[0]))
        except (OSError, KeyError, ValueError, ZeroDivisionError):
            return None
    try:
        r = subprocess.run(["/usr/sbin/sysctl", "-n", "kern.memorystatus_level"], capture_output=True, encoding="utf-8", errors="replace", timeout=10)
        return int(r.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
