DUET BRIDGE: ADD A SECOND MAC AS A RUNNER
=========================================

What it does: lets the bridge run some sessions on another Mac instead of only on your first one.
Read docs/MULTI-MACHINE.md first: the Worker must run with MULTI_RUNNER on before a second runner may start.

On your first Mac (the one that already runs the bridge), in your checkout:
  kit/second-machine/make-kit.sh --runner-id <name>     e.g. --runner-id second
  It writes payload/ (the code at HEAD, settings.json from your config.toml without the token, and your
  policy.toml if you use one). Read payload/settings.json, then zip this folder and copy it to the new Mac.
  To write the settings by hand instead, start from settings.example.json and save it as payload/settings.json.

On the new Mac:
  1. Unpack the zip.
  2. Double-click "Install.command".
     If macOS says it can't verify the developer: right-click "Install.command", choose Open, then Open again.
     It checks the Mac, sets everything up, starts nothing, and ends with one line like
         >>>  RUNNER-FINGERPRINT <name> sha256:...  <<<
     If you installed Python from python.org, run "Install Certificates.command" in /Applications/Python 3.x/
     once first; Install checks for it. Without it the runner fails on Start with a URLError / SSL certificate error.
  3. Give that line to whoever runs the bridge's Worker. (It is a fingerprint, not a password: safe to share.)
     They add it to the Worker's RUNNER_TOKENS secret (docs/MULTI-MACHINE.md, "Enrol a runner").
  4. When the bridge is ready, double-click "Start.command". It refuses to start until the Worker routes
     between runners and knows this Mac's key.

Other buttons:
  Status.command     is it running, what the bridge sees
  Update.command     bring an installed Mac up to this kit's version (keeps settings and key; waits until no
                     Duet session runs here, then restarts the service)
  Uninstall.command  stops it and removes it (keeps a dated backup of the code folder)

Nothing here installs software, needs your password, or contains a key from your first Mac.
The new Mac makes its own key during Install and keeps it in ~/.duet-bridge-runner-token.

Names you can change with environment variables before running a script:
  DUET_KIT_DEST       where the code goes (default ~/duet-bridge)
  DUET_BRIDGE_LABEL   the launchd label (default com.example.duet-bridge, as mac/install.sh)
