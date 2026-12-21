#!/bin/bash
# Second-machine kit: install the runner on this Mac under the runner_id in payload/settings.json. It prepares
# everything and starts nothing. Needs no sudo and installs nothing from the internet. Every step prints what it did.
set -uo pipefail
. "$(dirname "$0")/common.sh"
RUNNER_ID="$(kit_runner_id)"
STATE="$HOME/Library/Application Support/duet-bridge-runner/$RUNNER_ID"

say()  { printf '%s\n' "$*"; }
stop() { say ""; say "Nothing was changed on this Mac. $*"; exit 1; }

say "Duet Bridge: set up this Mac as runner \"$RUNNER_ID\""
say "================================================"
say ""
say "1. Checking what this Mac has"

CODE="$(ls "$KIT"/payload/code-*.tar.gz 2>/dev/null | head -1)"
[ -n "$CODE" ] && [ -f "$KIT/payload/settings.json" ] \
  || stop "This kit has no payload yet. Build it on your first Mac with kit/second-machine/make-kit.sh (see README.txt)."
VERSION="$(basename "$CODE" .tar.gz)"; VERSION="${VERSION#code-}"

# Apple's /usr/bin/git and /usr/bin/python3 are stubs until the Command Line Tools are installed: running one then
# opens an install window instead of answering. So they count only when the tools are there.
clt=0; xcode-select -p >/dev/null 2>&1 && clt=1
usable() { case "$1" in /usr/bin/*) [ "$clt" = 1 ] ;; *) [ -x "$1" ] ;; esac; }

missing=0
PY=""
# DUET_KIT_PYTHONS: only for testing the "Python missing" message.
for c in ${DUET_KIT_PYTHONS:-python3.14 python3.13 python3.12 python3.11 python3 \
         /Library/Frameworks/Python.framework/Versions/3.1[1-9]/bin/python3 /opt/homebrew/bin/python3 /usr/local/bin/python3}; do
  p="$(command -v "$c" 2>/dev/null || true)"; [ -n "$p" ] || continue
  usable "$p" || continue
  if "$p" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then PY="$p"; break; fi
done
if [ -n "$PY" ]; then
  ok "Python $("$PY" -c 'import platform; print(platform.python_version())') ($PY)"
  if certs_ok "$PY"; then ok "Python can check HTTPS certificates"
  else
    bad "This Python has no CA certificates yet (python.org's installer leaves that as a separate step)."
    say "      Without them the runner fails on Start with a URLError / SSL certificate error."
    say "      Fix: $CERT_HINT Then run this again."
    missing=1
  fi
else
  bad "Python 3.11 or newer is missing (the one that comes with macOS is too old)."
  say "      Get it: download the macOS installer from https://www.python.org/downloads/ and run it."
  say "      Then also run \"Install Certificates.command\" in /Applications/Python 3.x/ once, and run this again."
  missing=1
fi

GIT="$(command -v git 2>/dev/null || true)"
if [ -n "$GIT" ] && usable "$GIT"; then ok "git ($("$GIT" --version | awk '{print $3}'))"
else
  bad "git is missing."
  say "      Get it: open Terminal once and type: xcode-select --install   (Apple's free Command Line Tools), then run this again."
  missing=1
fi

CLAUDE="$(command -v claude 2>/dev/null || true)"
for c in "$HOME/.local/bin/claude" "$HOME/.claude/local/claude" /opt/homebrew/bin/claude /usr/local/bin/claude; do
  [ -n "$CLAUDE" ] && break; [ -x "$c" ] && CLAUDE="$c"
done
if [ -n "$CLAUDE" ]; then ok "Claude Code ($CLAUDE)"
else
  bad "Claude Code (the claude command) is missing."
  say "      Get it: follow https://docs.claude.com/en/docs/claude-code/setup , sign in once by running claude, then run this again."
  missing=1
fi
[ "$missing" = 0 ] || stop "Fix what is listed above, then run the installer again."

if [ -e "$DEST" ]; then
  bad "$DEST already exists."
  stop "A bridge is already installed here. To start over, run Uninstall first (it keeps a backup)."
fi
if [ -e "$PLIST" ]; then
  bad "$PLIST already exists (another bridge runner is set up on this Mac)."
  stop "Run Uninstall first if you want to replace it."
fi
ok "No earlier bridge install on this Mac"

say ""
say "2. Unpacking the bridge code to $DEST"
mkdir -p "$(dirname "$DEST")" || stop "Could not create $(dirname "$DEST")."
TMP="$(mktemp -d "$(dirname "$DEST")/.duet-bridge-install.XXXXXX")" || stop "Could not make a work folder."
tar -xzf "$CODE" -C "$TMP" && mv "$TMP/duet-bridge" "$DEST" && rmdir "$TMP" || { rm -rf "$TMP"; stop "Could not unpack the code."; }
echo "$VERSION" > "$DEST/VERSION"
ok "Code unpacked (version $VERSION)"

say ""
say "3. Making this Mac's own bridge key"
mkdir -p "$STATE" || { rm -rf "$DEST"; stop "Could not create $STATE."; }
if [ -s "$TOKEN" ]; then
  ok "Keeping the key made earlier at $TOKEN"
else
  ( umask 077; "$PY" -c 'import secrets, sys; sys.stdout.write(secrets.token_hex(32))' > "$TOKEN" ) \
    || { rm -rf "$DEST"; stop "Could not write the key."; }
  ok "New key saved at $TOKEN (only you can read it; it never leaves this Mac)"
fi
chmod 600 "$TOKEN"

say ""
say "4. Writing the runner settings (from the kit's settings.json, adjusted for this Mac)"
"$PY" - "$KIT/payload/settings.json" "$DEST/mac/config.toml" "$TOKEN" "$STATE" "$LOGF" "$RUNNER_ID" <<'PYEOF' || { rm -rf "$DEST"; stop "Could not write the settings."; }
import json, os, subprocess, sys
from pathlib import Path
src, dest, token, state, logf, rid = sys.argv[1:]
m = json.load(open(src))
s = m.get("settings", {})
mem_gb = int(subprocess.run(["/usr/sbin/sysctl", "-n", "hw.memsize"], capture_output=True, text=True).stdout or 0) // 2**30
width = 1 if mem_gb <= 8 else 2 if mem_gb <= 16 else 3 if mem_gb <= 32 else 4
q = lambda v: json.dumps(v)  # TOML basic strings and JSON strings agree for these values
lines = [f"# Written by the Duet Bridge second-machine kit from settings.json. Runner: {rid}.",
         f"url = {q(s['url'])}", f"token_file = {q(token)}", f"runner_id = {q(rid)}", f"state_dir = {q(state)}",
         f"log_file = {q(logf)}", f"max_parallel = {width}", f"max_work_parallel = {max(1, width - 1)}"]
for k in ("model", "timeout_secs", "work_timeout_secs", "repo_work_max", "work_min_free_pct", "poll_secs",
          "max_jobs_per_run", "bg_idle_hours", "policy_file", "timezone"):
    if k in s:
        lines.append(f"{k} = {q(s[k])}")
found, missing = [], []
for name, w in m.get("workspaces", {}).items():
    (found if Path(w["path"]).expanduser().is_dir() else missing).append((name, w))
auto = [p for p in m.get("auto_worktree_repos", []) if Path(p).expanduser().is_dir()]
lines.append(f"auto_worktree_repos = {q(auto)}")
lines.append("")
lines.append("[workspaces]")
lines += [f"{name} = {q(w['path'])}" for name, w in found]
lines.append("")
Path(dest).write_text("\n".join(lines))
print(f"  ✔ Settings written to {dest}")
print(f"  ✔ This Mac has {mem_gb} GB of memory, so it runs up to {width} Duet session(s) at a time")
if found:
    print("  ✔ Projects found on this Mac (the bridge will send their sessions here too):")
    for name, w in found:
        print(f"      - {name}  ({w['path']})")
else:
    print("  ✖ None of the kit's projects is on this Mac yet, so it will get no sessions until one is.")
if missing:
    print("  • Projects this Mac does not have (their sessions stay on your other runners):")
    for name, w in missing:
        where = os.path.dirname(w["path"])
        if w.get("remote"):
            print(f"      - {name}: to add it, open Terminal and run:  mkdir -p {where} && git clone {w['remote']} {w['path']}")
        else:
            print(f"      - {name}: no git remote is listed for it, so copy the folder over by hand.")
    print("    After adding a project, run Uninstall and Install again so the settings pick it up.")
PYEOF
if [ -f "$KIT/payload/policy.toml" ]; then
  cp "$KIT/payload/policy.toml" "$DEST/mac/policy.toml" && ok "Policy copied (the same rules as your first Mac)"
fi

say ""
say "5. Preparing the background service (it is NOT started now)"
mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
JOB_PATH="$(dirname "$CLAUDE"):$(dirname "$PY"):$(dirname "$GIT"):/usr/bin:/bin:/usr/sbin:/sbin"
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>$LABEL</string>
    <key>ProgramArguments</key>
    <array>
        <string>$PY</string>
        <string>$DEST/mac/duet-bridge.py</string>
        <string>serve</string>
    </array>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>$JOB_PATH</string>
    </dict>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>ThrottleInterval</key>
    <integer>30</integer>
    <key>StandardOutPath</key>
    <string>$HOME/Library/Logs/duet-bridge.out</string>
    <key>StandardErrorPath</key>
    <string>$HOME/Library/Logs/duet-bridge.err</string>
</dict>
</plist>
EOF
if plutil -lint "$PLIST" >/dev/null; then ok "Service file ready: $PLIST (not loaded)"
else bad "The service file did not check out"; rm -f "$PLIST"; rm -rf "$DEST"; stop "Please report this."; fi

say ""
say "6. Quick self-check"
CHECK="$(mktemp)"
if DUET_BRIDGE_CONFIG="$DEST/mac/config.toml" "$PY" - "$DEST/mac/duet-bridge.py" "$RUNNER_ID" 2>"$CHECK" <<'PYEOF'
import importlib.util, sys
path, rid = sys.argv[1:]
sys.argv = ["x"]
spec = importlib.util.spec_from_file_location("db", path); db = importlib.util.module_from_spec(spec)
spec.loader.exec_module(db)
assert db.RUNNER_ID == rid, db.RUNNER_ID
PYEOF
then ok "The runner loads its settings and calls itself '$RUNNER_ID'"
else bad "The runner could not load its settings:"; sed 's/^/      /' "$CHECK"; fi
rm -f "$CHECK"

FP="$("$PY" -c 'import hashlib, sys; print(hashlib.sha256(open(sys.argv[1]).read().strip().encode()).hexdigest())' "$TOKEN")"
say ""
say "All set. Nothing is running yet: the bridge starts using this Mac only after its owner switches it on."
say ""
say "Copy the line between the arrows and send it to whoever runs the bridge (a fingerprint, not the key; safe to share):"
say ""
say "  >>>  RUNNER-FINGERPRINT $RUNNER_ID sha256:$FP  <<<"
say ""
say "When the bridge is ready for this Mac, double-click Start in this folder."
