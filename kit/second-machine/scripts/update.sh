#!/bin/bash
# Update an installed runner in place to the code in this kit. Keeps settings (config.toml), the key, the state folder
# and any local file in mac/. Refuses while a Duet turn runs here. The old code is kept as a backup.
set -uo pipefail
. "$(dirname "$0")/common.sh"
RUNNER_ID="$(kit_runner_id)"
NEW="$(ls "$KIT"/payload/code-*.tar.gz 2>/dev/null | head -1)"; NEWV="$(basename "$NEW" .tar.gz)"; NEWV="${NEWV#code-}"
echo "Updating the Duet Bridge runner \"$RUNNER_ID\" on this Mac"
echo "================================================"
[ -n "$NEW" ] || { bad "This kit has no code payload. Build it with make-kit.sh first."; exit 1; }
[ -f "$DEST/mac/config.toml" ] || { bad "The bridge is not installed here. Double-click Install instead."; exit 1; }
OLDV="$(cat "$DEST/VERSION" 2>/dev/null || echo unknown)"
echo "  Installed version: $OLDV    This kit: $NEWV"
[ "$OLDV" = "$NEWV" ] && { ok "Already up to date. Nothing changed."; exit 0; }
PY="$(kit_python)"; [ -x "$PY" ] || { bad "Could not find the Python the installer chose (service file missing?)."; exit 1; }
STATE="$("$PY" -c 'import sys,tomllib,os; c=tomllib.load(open(sys.argv[1],"rb")); print(os.path.expanduser(c.get("state_dir","")) or sys.argv[2])' "$DEST/mac/config.toml" "$DEST/mac")"
running_turns() { "$PY" -c 'import json,sys; d=json.load(open(sys.argv[1])); print(len(d))' "$STATE/duet-inflight.json" 2>/dev/null || echo 0; }
OFF="$DEST/mac/duet-bridge.OFF"

was_running=0
if loaded; then
  was_running=1
  n="$(running_turns)"; [ "$n" = 0 ] || { bad "A Duet session is working on this Mac right now ($n turn(s)). Nothing changed; try again later."; exit 1; }
  touch "$OFF"; echo "  Pausing new work and checking once more (35 seconds)..."; sleep 35
  n="$(running_turns)"
  if [ "$n" != 0 ]; then rm -f "$OFF"; bad "A Duet session started meanwhile. Nothing changed; try again later."; exit 1; fi
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || launchctl unload "$PLIST" 2>/dev/null
  ok "Service stopped (no session was running)"
else
  n="$(running_turns)"; [ "$n" = 0 ] || { bad "The runner's records show $n unfinished turn(s); start it once to settle them, then update."; exit 1; }
  label_taken_elsewhere && ok "A bridge service from another folder is running; it is left alone and this one is not started."
fi

TMP="$(mktemp -d "$(dirname "$DEST")/.duet-bridge-update.XXXXXX")" || { bad "Could not make a work folder."; exit 1; }
tar -xzf "$NEW" -C "$TMP" || { rm -rf "$TMP"; bad "Could not unpack the new code."; exit 1; }
N="$TMP/duet-bridge"
# Keep every local file in mac/ that the new code does not have (config.toml, policy.toml, continue.toml, ...), never
# the OFF switch.
for f in "$DEST"/mac/* "$DEST"/mac/.[!.]*; do
  [ -e "$f" ] || continue; b="$(basename "$f")"
  [ "$b" = "duet-bridge.OFF" ] || [ -e "$N/mac/$b" ] || cp -Rp "$f" "$N/mac/$b"
done
echo "$NEWV" > "$N/VERSION"
BK="$DEST.previous-$(date +%Y%m%d-%H%M%S)"
mv "$DEST" "$BK" && mv "$N" "$DEST" && rmdir "$TMP" || { bad "Could not swap the folders; the old code is at $BK"; exit 1; }
ok "Code updated to $NEWV (the old version is kept at $BK)"
CHECK="$(mktemp)"
if DUET_BRIDGE_CONFIG="$DEST/mac/config.toml" "$PY" - "$DEST/mac/duet-bridge.py" "$RUNNER_ID" "$NEWV" 2>"$CHECK" <<'PYEOF'
import importlib.util, sys
path, rid, ver = sys.argv[1:]
sys.argv = ["x"]
spec = importlib.util.spec_from_file_location("db", path); db = importlib.util.module_from_spec(spec)
spec.loader.exec_module(db)
assert db.RUNNER_ID == rid and db.git_sha() == ver, (db.RUNNER_ID, db.git_sha())
PYEOF
then ok "The runner loads its settings, calls itself '$RUNNER_ID' and reports version $NEWV"
else
  bad "The new code did not load; putting the old one back:"; sed 's/^/      /' "$CHECK"
  rm -rf "$DEST" && mv "$BK" "$DEST" && rm -f "$DEST/mac/duet-bridge.OFF"
  [ $was_running = 1 ] && launchctl bootstrap "gui/$(id -u)" "$PLIST" 2>/dev/null
  rm -f "$CHECK"; exit 1
fi
rm -f "$CHECK"
if [ $was_running = 1 ]; then
  launchctl bootstrap "gui/$(id -u)" "$PLIST" 2>/dev/null || launchctl load -w "$PLIST" || { bad "macOS refused to start it again; double-click Start."; exit 1; }
  ok "Service started again"
  for i in $(seq 1 45); do sleep 2; grep -q "serve: started at $NEWV" "$LOGF" 2>/dev/null && { ok "The runner is back on $NEWV."; exit 0; }; done
  bad "Started, but its log does not show the new version yet. Double-click Status in a minute."
else
  echo "  The service was not running before, so it was not started. Double-click Start when you want it on."
fi
