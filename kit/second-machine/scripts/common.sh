# Shared by the kit's scripts. Every name here can be changed before you build the kit (see ../README.txt).
KIT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEST="${DUET_KIT_DEST:-$HOME/duet-bridge}"
LABEL="${DUET_BRIDGE_LABEL:-com.example.duet-bridge}"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOGF="$HOME/Library/Logs/duet-bridge.log"
TOKEN="$HOME/.duet-bridge-runner-token"
ok()  { printf '  ✔ %s\n' "$*"; }
bad() { printf '  ✖ %s\n' "$*"; }
# This runner's name, from payload/settings.json (default "second"). Letters, digits, '.', '_' and '-' only.
kit_runner_id() {
  local id
  id="$(/usr/bin/plutil -extract runner_id raw -o - "$KIT/payload/settings.json" 2>/dev/null | tr -cd 'A-Za-z0-9._-' | cut -c1-60)"
  echo "${id:-second}"
}
# The python the installer chose is the first program in the service file.
kit_python() { /usr/libexec/PlistBuddy -c 'Print :ProgramArguments:0' "$PLIST" 2>/dev/null; }
# Loaded from THIS plist. A job with the same label from another plist (another bridge install) is never touched.
loaded() { launchctl print "gui/$(id -u)/$LABEL" 2>/dev/null | grep -qF "path = $PLIST"; }
label_taken_elsewhere() { launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1 && ! loaded; }
# python.org's Python for macOS has no CA certificates until "Install Certificates.command" (in /Applications/Python 3.x/)
# has run once; until then every HTTPS call fails with an SSL certificate error (URLError CERTIFICATE_VERIFY_FAILED).
certs_ok() {
  "$1" -c 'import os, ssl, sys
p = ssl.get_default_verify_paths()
sys.exit(0 if (p.cafile and os.path.exists(p.cafile)) or (p.capath and os.path.isdir(p.capath) and os.listdir(p.capath)) else 1)' 2>/dev/null
}
CERT_HINT='Open /Applications/Python 3.x (your version) in Finder and double-click "Install Certificates.command" once.'
# Ask the bridge Worker, with this machine's own key, for: checkin (is routing on and is this machine's key known?) or
# status (the runner list). Prints a plain-English line for checkin; JSON for status. The key is read, never shown.
ask_worker() {
  "$1" - "$DEST/mac/config.toml" "$2" "$CERT_HINT" <<'PYEOF'
import json, sys, tomllib, urllib.error, urllib.request
from pathlib import Path
cfg = tomllib.load(open(sys.argv[1], "rb"))
what = sys.argv[2]
token = Path(cfg["token_file"]).expanduser().read_text().strip()
body = {"turns": False, "jobs": False, "work_turns": False, "runner": {"id": cfg.get("runner_id", "second")}}
req = urllib.request.Request(cfg["url"].rstrip("/") + ("/bridge/checkin" if what == "checkin" else "/bridge/status"),
    data=json.dumps(body).encode() if what == "checkin" else None, method="POST" if what == "checkin" else "GET",
    headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json", "User-Agent": "duet-bridge-kit/1"})
try:
    with urllib.request.urlopen(req, timeout=20) as r:
        out = json.loads(r.read() or b"{}")
    if what == "status":
        print(json.dumps(out)); sys.exit(0)
    if out.get("routed"):
        print("READY"); sys.exit(0)
    print("The bridge answered, but not in multi-machine mode."); sys.exit(3)
except urllib.error.HTTPError as e:
    if e.code == 404:
        print("The bridge is not in multi-machine mode yet."); sys.exit(3)
    if e.code == 401:
        print("The bridge does not know this machine's key yet (its fingerprint has not been added)."); sys.exit(4)
    print(f"The bridge answered with an error ({e.code})."); sys.exit(5)
except Exception as e:
    if "CERTIFICATE_VERIFY_FAILED" in str(e):
        print(f"This Python has no CA certificates, so it cannot check the bridge's HTTPS certificate. {sys.argv[3]}")
        sys.exit(7)
    print(f"The bridge could not be reached ({type(e).__name__}). Is this Mac online?"); sys.exit(6)
PYEOF
}
