#!/usr/bin/env python3
"""A stand-in for the `claude` binary, for the multi-machine end-to-end run (tests/e2e/multi.mjs). No model runs.

Covers what the runner calls: `--bg [--resume SID] ... -- PROMPT`, `agents --json --all`, `stop ID`, `rm ID`, `logs ID`.
A background turn is a detached child that sleeps (STUB_DELAY seconds, or `sleep=N` in the prompt), then writes an
answer naming STUB_NAME into the transcript under DUET_BRIDGE_PROJECTS. Agent rows live in STUB_STATE.
"""
import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

STATE = Path(os.environ["STUB_STATE"])
PROJECTS = Path(os.environ["DUET_BRIDGE_PROJECTS"])
NAME = os.environ.get("STUB_NAME", "stub")
STATE.mkdir(parents=True, exist_ok=True)


def row_path(sid: str) -> Path:
    return STATE / f"{sid}.json"


def alive(pid) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, TypeError):
        return False


def rows() -> list[dict]:
    """Agent rows; a working one whose process died shows as failed, as the real daemon reports a crashed session."""
    out = []
    for p in STATE.glob("*.json"):
        try:
            r = json.loads(p.read_text())
        except ValueError:
            continue
        if r.get("state") == "working" and r.get("pid") and not alive(r["pid"]):
            r = {**r, "pid": None, "status": "idle", "state": "failed"}
        out.append(r)
    return out


def save(r: dict) -> None:
    tmp = row_path(r["sessionId"]).with_suffix(".tmp")
    tmp.write_text(json.dumps(r))
    os.replace(tmp, row_path(r["sessionId"]))


def transcript(sid: str) -> Path:
    d = PROJECTS / "stub-project"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{sid}.jsonl"


def finish(sid: str, delay: float, n: int) -> None:
    time.sleep(delay)
    with transcript(sid).open("a") as f:
        f.write(json.dumps({"type": "assistant", "message": {"content": [
            {"type": "text", "text": f"stub answer from {NAME}, turn {n} of conversation {sid[:8]}\nBRIDGE-STATE: done"}]}}) + "\n")
    r = json.loads(row_path(sid).read_text())
    save({**r, "status": "idle", "state": "done", "pid": None})


def bg(args: list[str]) -> int:
    prompt = args[args.index("--") + 1] if "--" in args else ""
    sid = args[args.index("--resume") + 1] if "--resume" in args else str(uuid.uuid4())
    n = 1 + sum(1 for line in transcript(sid).open() if '"type": "user"' in line) if transcript(sid).exists() else 1
    with transcript(sid).open("a") as f:
        f.write(json.dumps({"type": "user", "message": {"content": prompt}}) + "\n")
    m = re.search(r"sleep=(\d+)", prompt)
    delay = float(m.group(1)) if m else float(os.environ.get("STUB_DELAY", "8"))
    child = subprocess.Popen([sys.executable, __file__, "_finish", sid, str(delay), str(n)], start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    short = sid[:8]
    save({"id": short, "sessionId": sid, "pid": child.pid, "status": "busy", "state": "working",
          "kind": "background", "name": args[args.index("--name") + 1] if "--name" in args else "stub"})
    print(f"backgrounded · {short}")
    return 0


def main() -> int:
    a = sys.argv[1:]
    if a[:1] == ["_finish"]:
        finish(a[1], float(a[2]), int(a[3]))
        return 0
    if "--bg" in a:
        return bg(a)
    if a[:1] == ["agents"]:
        print(json.dumps(rows()))
        return 0
    if a[:1] in (["stop"], ["rm"]):
        for r in rows():
            if r["id"] == a[1]:
                if r.get("pid"):
                    try:
                        os.kill(r["pid"], 9)
                    except ProcessLookupError:
                        pass
                if a[0] == "rm":
                    row_path(r["sessionId"]).unlink(missing_ok=True)
                else:
                    save({**r, "pid": None, "status": "idle", "state": "done"})
        return 0
    if a[:1] == ["--help"]:
        print("  --system-prompt-snapshot <on|off>")
        return 0
    if a[:1] == ["logs"]:
        return 0
    print(f"claude-stub: unsupported {a}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
