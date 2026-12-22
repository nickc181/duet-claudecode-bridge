#!/usr/bin/env python3
"""Back up the bridge mailbox (one SQLite Durable Object) without writing to it, then verify the copy.

  backup-mailbox.py backup [--out DIR]    save GET /bridge/export to DIR/<UTC stamp>/ and verify it
  backup-mailbox.py legacy [--out DIR]    for a Worker without /bridge/export (before fix/per-reader-mailbox):
                                          saves status, sessions, jobs and unread reports (messages are not
                                          readable without marking them, so they are not in a legacy copy)
  backup-mailbox.py verify DIR            re-hash a saved copy and check its row counts

Uses the runner's own URL and token (config.toml / token_file), so the token is never printed.
Each copy holds export.json, SHA256 (of export.json) and COUNTS (rows per table).
The export also carries a point-in-time-recovery bookmark: Cloudflare can restore the mailbox to it for 30 days.
"""
import argparse
import hashlib
import importlib.util
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_OUT = Path(os.environ.get("DUET_BRIDGE_BACKUP_DIR", "~/duet-bridge-backups")).expanduser()


def runner():
    spec = importlib.util.spec_from_file_location("duet_bridge", HERE / "duet-bridge.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def counts_of(data: dict) -> dict:
    if "tables" in data:
        return {k: len(v) for k, v in data["tables"].items()}
    return {k: len(v) for k, v in data.items() if isinstance(v, list)}


def save(data: dict, out: Path) -> Path:
    d = out / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    d.mkdir(parents=True, exist_ok=False)
    raw = json.dumps(data, sort_keys=True, indent=1).encode()
    (d / "export.json").write_bytes(raw)
    (d / "SHA256").write_text(hashlib.sha256(raw).hexdigest() + "\n", encoding="utf-8")
    (d / "COUNTS").write_text(json.dumps(counts_of(data), sort_keys=True) + "\n", encoding="utf-8")
    return d


def verify(d: Path) -> bool:
    raw = (d / "export.json").read_bytes()
    sha_ok = hashlib.sha256(raw).hexdigest() == (d / "SHA256").read_text(encoding="utf-8").strip()
    data = json.loads(raw)
    counts = counts_of(data)
    counts_ok = counts == json.loads((d / "COUNTS").read_text(encoding="utf-8"))
    # The Worker's own counts, taken in the same call, must match the rows it sent.
    worker_ok = data.get("counts", counts) == counts
    print(f"{d}\n  sha256 {'OK' if sha_ok else 'MISMATCH'}  counts {'OK' if counts_ok else 'MISMATCH'}"
          f"  worker counts {'OK' if worker_ok else 'MISMATCH'}\n  rows {json.dumps(counts, sort_keys=True)}"
          + (f"\n  pitr bookmark {data['bookmark']}" if data.get("bookmark") else ""))
    return sha_ok and counts_ok and worker_ok


def main() -> int:
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("backup", "legacy"):
        sub.add_parser(name).add_argument("--out", type=Path, default=DEFAULT_OUT)
    sub.add_parser("verify").add_argument("dir", type=Path)
    a = p.parse_args()
    if a.cmd == "verify":
        return 0 if verify(a.dir) else 1
    r = runner()
    if a.cmd == "backup":
        data = r.call("GET", "export")
    else:
        data = {
            "at": datetime.now(timezone.utc).isoformat(), "kind": "legacy",
            "status": r.call("GET", "status"),
            "sessions": r.call("GET", "sessions?all=1")["sessions"],
            "jobs": r.call("GET", "jobs?status=all")["jobs"],
            "unread_reports": r.call("GET", "reports")["reports"],
        }
    return 0 if verify(save(data, a.out)) else 1


if __name__ == "__main__":
    sys.exit(main())
