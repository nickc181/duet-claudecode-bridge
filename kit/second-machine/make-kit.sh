#!/bin/bash
# Build this kit's payload on your FIRST Mac (the one that already runs the bridge), from this checkout:
#   kit/second-machine/make-kit.sh [--runner-id NAME] [--config PATH]
# Writes payload/code-<commit>.tar.gz (git archive of HEAD), payload/settings.json (url, a few settings and your
# workspaces with their git remotes, read from config.toml; never the token) and, if you use one, payload/policy.toml.
# Then zip the whole kit/second-machine folder and copy it to the new Mac. payload/ is gitignored.
set -euo pipefail
KIT="$(cd "$(dirname "$0")" && pwd)"
REPO="$(git -C "$KIT" rev-parse --show-toplevel)"
RID="second"; CONFIG="${DUET_BRIDGE_CONFIG:-$REPO/mac/config.toml}"
while [ $# -gt 0 ]; do
  case "$1" in
    --runner-id) RID="$2"; shift 2 ;;
    --config) CONFIG="$2"; shift 2 ;;
    *) echo "usage: $0 [--runner-id NAME] [--config PATH]" >&2; exit 2 ;;
  esac
done
[[ "$RID" =~ ^[A-Za-z0-9._-]{1,60}$ ]] || { echo "runner id: letters, digits, '.', '_' and '-' only" >&2; exit 2; }
[ -f "$CONFIG" ] || { echo "no config at $CONFIG" >&2; exit 1; }
[ -z "$(git -C "$REPO" status --porcelain --untracked-files=no)" ] || echo "note: uncommitted changes are not in the kit (it packs HEAD)"
SHA="$(git -C "$REPO" rev-parse --short=7 HEAD)"
rm -rf "$KIT/payload"; mkdir -p "$KIT/payload"
git -C "$REPO" archive --prefix=duet-bridge/ HEAD | gzip > "$KIT/payload/code-$SHA.tar.gz"
python3 - "$CONFIG" "$RID" "$KIT/payload/settings.json" <<'PYEOF'
import json, subprocess, sys, tomllib
from pathlib import Path
cfg = tomllib.load(open(sys.argv[1], "rb"))
keys = ("url", "model", "timeout_secs", "work_timeout_secs", "repo_work_max", "work_min_free_pct", "poll_secs",
        "max_jobs_per_run", "bg_idle_hours", "policy_file", "timezone")
def remote(p):
    r = subprocess.run(["git", "-C", str(Path(p).expanduser()), "remote", "get-url", "origin"], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else ""
out = {"runner_id": sys.argv[2], "settings": {k: cfg[k] for k in keys if k in cfg},
       "workspaces": {n: {"path": p, "remote": remote(p)} for n, p in cfg.get("workspaces", {}).items()},
       "auto_worktree_repos": cfg.get("auto_worktree_repos", [])}
if not out["settings"].get("url"):
    sys.exit("config.toml has no url")
Path(sys.argv[3]).write_text(json.dumps(out, indent=2) + "\n")
PYEOF
POLICY="$(python3 -c 'import sys, tomllib; print(tomllib.load(open(sys.argv[1], "rb")).get("policy_file", ""))' "$CONFIG")"
if [ -n "$POLICY" ]; then
  case "$POLICY" in /*|"~"*) P="${POLICY/#\~/$HOME}" ;; *) P="$(dirname "$CONFIG")/$POLICY" ;; esac
  cp "$P" "$KIT/payload/policy.toml"
fi
echo "Kit payload for runner \"$RID\" at $KIT/payload (code $SHA). Read settings.json before you share the folder."
