"""Duet Bridge runner: the end-of-turn state line and its durable report.

A session turn that ends done, blocked, or needing money, a secret, an approval or an install ends its final message
with one line `BRIDGE-STATE: <state>` (the rule is in bridge_common.STATE_RULE). The runner turns that line into a
report "<session name> — <state>" whose body is the whole reply, so the state survives even if a to_duet message is
drained by the wrong reader. The to_duet end-of-turn message itself is unchanged.

One report per turn, never twice:
  - A turn has a key: bridge session id + background session id + transcript offset from the in-flight ledger (the
    same values after a restart re-attaches or re-finishes the turn), or a hash of the reply when there is no entry.
  - queue() writes the report to an outbox file BEFORE the turn's finish is posted, and skips a key it has seen.
  - flush() posts what is queued and moves each key to `sent` (the last 500 kept). A failed post stays queued and is
    retried on the next poll; it never fails the turn.
The one gap: a crash between a report's successful POST and the outbox write re-posts it once (POST /bridge/reports
has no request id).
"""
import hashlib
import json
import os
import re
import tempfile
import threading
from pathlib import Path
from typing import Callable

STATES = ("done", "blocked", "needs-money", "needs-secret", "needs-approval", "needs-install")
STATE_LINE = re.compile(r"BRIDGE-STATE: (" + "|".join(STATES) + r")")
KEEP_SENT = 500
_lock = threading.Lock()


def parse_state(reply: str) -> str | None:
    """The state from the last line that is exactly `BRIDGE-STATE: <state>` (surrounding spaces allowed). Case,
    extra words, Markdown or an unknown state make a line not count; with no counting line there is no state."""
    for line in reversed(reply.splitlines()):
        m = STATE_LINE.fullmatch(line.strip())
        if m:
            return m.group(1)
    return None


def turn_key(bridge_id: str, entry: dict | None, reply: str) -> str:
    if entry and entry.get("sid") is not None:
        return f"{bridge_id}:{entry['sid']}:{entry.get('offset', '')}"
    return f"{bridge_id}:reply:{hashlib.sha256(reply.encode()).hexdigest()[:16]}"


def _load(path: Path) -> dict:
    try:
        box = json.loads(path.read_text(encoding="utf-8"))
        return {"pending": dict(box.get("pending", {})), "sent": list(box.get("sent", []))}
    except (OSError, ValueError, AttributeError):
        return {"pending": {}, "sent": []}


def _save(path: Path, box: dict) -> None:
    box["sent"] = box["sent"][-KEEP_SENT:]
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, suffix=".json", delete=False) as f:
        json.dump(box, f, indent=1)
    os.replace(f.name, path)


def queue(path: Path, key: str, title: str, body: str, sender: str = "duet-bridge") -> bool:
    """Put one report in the outbox. False when this turn's report is already queued or sent."""
    with _lock:
        box = _load(path)
        if key in box["pending"] or key in box["sent"]:
            return False
        box["pending"][key] = {"title": title[:200], "body": body, "sender": sender}
        _save(path, box)
        return True


def flush(path: Path, post: Callable[[dict], object], log: Callable[[str], None]) -> int:
    """Post every queued report. Returns how many went out; a failure is logged and left for the next poll."""
    with _lock:
        if not path.exists():
            return 0
        box = _load(path)
        sent = 0
        for key, report in list(box["pending"].items()):
            try:
                post(report)
            except Exception as e:  # the Worker or the network is down: keep it, try again next poll
                log(f"report {key}: post failed, will retry: {e}")
                continue
            del box["pending"][key]
            box["sent"].append(key)
            sent += 1
            _save(path, box)
            log(f"report {key}: posted '{report['title']}'")
        return sent
