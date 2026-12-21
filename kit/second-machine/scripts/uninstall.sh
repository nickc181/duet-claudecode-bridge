#!/bin/bash
# Stop and remove this runner. The code folder is kept as a dated backup; the key file stays (see the message).
set -uo pipefail
. "$(dirname "$0")/common.sh"
echo "Removing the Duet Bridge runner from this Mac"
echo "============================================="
if loaded; then
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || launchctl unload -w "$PLIST" 2>/dev/null
  ok "Background service stopped"
elif label_taken_elsewhere; then bad "A bridge service with the same name from a different folder is running; it is left alone."
else ok "Background service was not running"; fi
if [ -f "$PLIST" ]; then rm -f "$PLIST"; ok "Service file removed"; fi
if [ -e "$DEST" ]; then
  B="$DEST.removed-$(date +%Y%m%d-%H%M%S)"
  mv "$DEST" "$B" && ok "Code folder moved to $B (a backup; delete it whenever you like)"
fi
echo ""
echo "Done. The key stays at $TOKEN so a reinstall keeps the same fingerprint."
echo "If this Mac is leaving the bridge for good, have its fingerprint removed from RUNNER_TOKENS; then delete that file."
