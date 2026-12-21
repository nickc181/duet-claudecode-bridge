#!/bin/bash
# Start this runner, but only once the bridge is in multi-machine mode and knows this machine's key.
set -uo pipefail
. "$(dirname "$0")/common.sh"
RUNNER_ID="$(kit_runner_id)"
echo "Starting the Duet Bridge runner \"$RUNNER_ID\" on this Mac"
echo "================================================"
[ -f "$DEST/mac/config.toml" ] && [ -f "$PLIST" ] || { bad "The bridge is not installed here. Double-click Install first."; exit 1; }
PY="$(kit_python)"
if loaded; then ok "It is already running."; exec bash "$(dirname "$0")/status.sh"; fi
certs_ok "$PY" || { bad "This Python has no CA certificates, so the runner would fail with an SSL certificate error. $CERT_HINT"; exit 1; }
echo "1. Asking the bridge whether this Mac may join"
answer="$(ask_worker "$PY" checkin)"; rc=$?
if [ $rc -ne 0 ]; then
  bad "$answer"
  echo ""
  echo "Not started, on purpose: until the bridge is in multi-machine mode and knows this Mac's fingerprint, a"
  echo "second runner would take turns meant for your first Mac. Nothing was changed. Try again once it is ready."
  exit 1
fi
ok "The bridge is in multi-machine mode and knows this Mac"
if label_taken_elsewhere; then bad "Another bridge service ($LABEL) from a different folder is already running here. Not started."; exit 1; fi
echo "2. Starting the background service"
launchctl bootstrap "gui/$(id -u)" "$PLIST" 2>/dev/null || launchctl load -w "$PLIST" || { bad "macOS refused to start it."; exit 1; }
ok "Service started (it also starts by itself after a restart of this Mac)"
echo "3. Waiting for this Mac to check in (up to 90 seconds)"
for i in $(seq 1 45); do
  sleep 2
  row="$(ask_worker "$PY" status 2>/dev/null | "$PY" -c 'import json,sys; d=json.load(sys.stdin); r=[x for x in d.get("runners",[]) if x["id"]==sys.argv[2]]; print("live" if r and r[0]["live"] and r[0].get("slots",{}).get("max",0)>0 and "routes turns" in open(sys.argv[1]).read() else "")' "$LOGF" "$RUNNER_ID" 2>/dev/null)"
  if [ "$row" = "live" ]; then ok "This Mac checked in. The bridge can now send it sessions."; exit 0; fi
done
bad "It started, but has not checked in yet. Double-click Status in a minute; if it still says so, check the log ($LOGF)."
exit 1
