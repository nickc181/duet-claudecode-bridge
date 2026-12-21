#!/bin/bash
set -uo pipefail
. "$(dirname "$0")/common.sh"
echo "Duet Bridge runner \"$(kit_runner_id)\" on this Mac"
echo "=========================================="
[ -f "$DEST/mac/config.toml" ] || { bad "Not installed."; exit 0; }
PY="$(kit_python)"; [ -n "$PY" ] || PY=python3
if loaded; then ok "The background service is running."; else bad "The background service is not running (double-click Start)."; fi
certs_ok "$PY" || bad "This Python has no CA certificates. $CERT_HINT"
"$PY" - "$(ask_worker "$PY" status 2>/dev/null)" <<'PYEOF'
import json, sys
try:
    d = json.loads(sys.argv[1])
except ValueError:
    print("  ✖ The bridge could not be reached, or does not know this Mac's key yet."); sys.exit(0)
rs = d.get("runners")
if rs is None:
    print("  • The bridge is not in multi-machine mode yet."); sys.exit(0)
for r in rs:
    s = r.get("slots", {})
    state = "online" if r.get("live") else "DOWN" if r.get("down") else "not seen recently"
    print(f"  • {r['id']}: {state}, busy {s.get('busy', '?')} of {s.get('max', '?')}, free memory {r.get('free_pct', '?')}%, "
          f"{r.get('sessions', 0)} session(s) live here, last seen {r.get('last_seen', '?')}"
          + ("  (two copies are using this name!)" if r.get("duplicate") else ""))
PYEOF
echo ""
echo "Last lines of the log ($LOGF):"
tail -n 5 "$LOGF" 2>/dev/null | cut -c1-160 | sed 's/^/    /' || echo "    (no log yet)"
