#!/bin/bash
# install.sh: keep the Duet Bridge Lite runner on with launchd (it starts at login and restarts if it stops). Safe to run again.
#   ./install.sh            install and start
#   ./install.sh uninstall  stop and remove
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
LABEL="com.duet-bridge-lite.serve"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

if [ "${1:-}" = "uninstall" ]; then
  launchctl unload -w "$PLIST" 2>/dev/null || true
  rm -f "$PLIST"
  echo "✔ Removed $LABEL"
  exit 0
fi

CLAUDE_BIN="$(command -v claude || true)"
[ -n "$CLAUDE_BIN" ] || { echo "✖ claude is not on PATH. Install Claude Code first."; exit 1; }
PY_BIN="$(command -v python3)"
# launchd starts jobs with a bare PATH, so give it the folders that hold claude and python3.
JOB_PATH="$(dirname "$CLAUDE_BIN"):$(dirname "$PY_BIN"):/usr/bin:/bin:/usr/sbin:/sbin"
mkdir -p "$HOME/Library/Logs" "$HOME/Library/LaunchAgents"

sed -e "s#__PYTHON__#$PY_BIN#" -e "s#__RUNNER__#$HERE/duet-bridge-lite.py#" \
    -e "s#__PATH__#$JOB_PATH#" -e "s#__HOME__#$HOME#g" "$HERE/$LABEL.plist.template" > "$PLIST"
plutil -lint "$PLIST" >/dev/null
launchctl unload "$PLIST" 2>/dev/null || true
launchctl load -w "$PLIST"
echo "✔ $LABEL is running (duet-bridge-lite.py serve). Log: ~/Library/Logs/duet-bridge-lite.log"
echo "  Pause it: touch $HERE/duet-bridge-lite.OFF    Resume: rm $HERE/duet-bridge-lite.OFF"
