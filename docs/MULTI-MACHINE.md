# Multi-machine routing

More than one runner (a second Mac, a Linux box, or a second runner process on one machine) can serve one Worker.
Each new session goes to the least busy runner that can serve it, so one machine's memory is not the ceiling.

**Off by default.** Nothing changes unless the Worker has `MULTI_RUNNER=1`. With the flag off the Worker creates no
new tables, adds no fields to any answer, and ignores what runners send about themselves (a parity test replays a
day of calls against the pre-routing Mailbox, byte for byte).

## How it works

- The runner pulls: `POST /bridge/work` is a check-in plus one claim (command, then turn, then job). The Worker
  never pushes to a runner, so routing is a filter on the claim. One Durable Object holds everything and a claim is
  one synchronous step, so two runners can never take the same turn and routing needs no locks.
- **Sticky sessions.** A headless session's conversation is a file under `~/.claude/projects` on the runner that ran
  it. Once a runner has run a session's first turn, every later turn goes to that runner. A conversation never moves;
  a dead runner's sessions wait or are orphaned, never silently replayed elsewhere.
- **Routing by workspace name**, not repo: the Worker cannot see repos, and every repo a session names lives under a
  workspace the runner has. A runner reports the configured workspace names whose folder exists on that machine.
- The runner still decides for itself whether it can take a turn (slots, `max_work_parallel`, memory hold, queue)
  and says so with `turns` / `work_turns`. The Worker only asks "is another runner better?". Local rules
  (policy, `repo_work_max`, `work_min_free_pct`) stay local.

### Runner side (mac/)

- `runner_id` in config.toml (default: the short hostname), sent as header `X-Bridge-Runner` and as a `runner` object
  in the `POST /bridge/work` body: `{id, instance, host, sha, free_pct, min_free_pct, workspaces}`.
- `state_dir` in config.toml (default: the config file's folder, as before) moves every file one runner writes: session
  map, in-flight ledger, read-only MCP file, report outbox, continue-mode state, event state and turn log, and (when
  set) the default log file. Two runners on one machine each get their own config file (`DUET_BRIDGE_CONFIG`) with
  their own `runner_id` and `state_dir`. The signed-approval nonce store and approvals log stay at their shared paths.
- `serve` holds a file lock per runner_id (`$TMPDIR/duet-bridge-runners/<id>.lock`, on Windows under `%TEMP%`): a second process with the same id
  refuses to start. Each process also sends a random `instance` nonce, so the Worker flags two live processes that
  share one id (`duplicate: true`).
- On Linux, free memory comes from `/proc/meminfo` (MemAvailable of MemTotal).
- Kill switch: while `duet-bridge.OFF` exists the runner still sends `POST /bridge/checkin` (registry only, claims
  nothing), so the Worker does not declare it offline. An older Worker answers 404; ignored.
- Release instead of park: when the Worker routes (`routed: true`) and the session has no history yet, a turn this
  runner cannot start now (no folder for the workspace, or its repo is full) goes back with
  `POST /bridge/turns/<sid>/release` for another runner. A session with history is parked locally, as before.
- Finishes and releases name their `turn_id` (the Worker's claim id), so an answer always lands on its own turn.
- An install unpacked from `git archive` (the second-machine kit) reports the commit written to a `VERSION` file.

### Worker side (worker/src/routing.ts, mailbox.ts, bridge.ts)

Tables (flag on only): `runners (id, info, last_seen, down_at)`, `routes (key, runner, bound_at, orphaned_at, avoid,
avoid_until)` (key: a session id or `job:<id>`) and `claims (id, key, runner, at, lost_at)`, one row per routed turn
in flight.

Identity: with the `RUNNER_TOKENS` secret set (JSON `{"<runner_id>": "<sha256 hex of its token>"}`), a runner's token
names it and the body and header cannot. The shared `BRIDGE_TOKEN` still works (CLI tools, older runners) as runner
`default`. Without `RUNNER_TOKENS`, the id comes from `body.runner.id`, else `X-Bridge-Runner`, else `default`.

A claim by runner R (every `POST /bridge/work`):

1. **Check-in**: store R's slots, its own `turns` / `work_turns` answer, memory and workspaces. `POST checkin` (a
   runner behind its kill switch) is stored as able to take nothing. `POST claim` (one-shot `poll`) only refreshes
   `last_seen`. A runner that was down and checks in again is cleared, its sessions un-orphaned, one "back" report.
2. **Sweep**: a runner silent for more than 180 s is marked down once. Silence is not failure (a network outage looks
   the same), so nothing it ran is failed: a running turn's claim is kept as *lost* and its answer is delivered if R
   comes back (only the 2-hour turn limit fails it); sessions with no turn run lose their binding; sessions with
   history are orphaned and wait for R; one report lists all of it.
3. **Commands**: an `open_on_mac` for a bound session goes only to its runner.
4. **Turns**: candidates are sessions with a pending message, oldest first, never ones bound to another runner. R
   takes the first it is allowed: bound to R, yes. Unbound with history (from before routing): only
   `MULTI_RUNNER_HOME` when set, else anyone. Unbound and new: no if R released it in the last 2 minutes; yes if no
   live runner serves the workspace; otherwise R must serve it and be the best eligible live runner (seen in the last
   90 s, serves the workspace, said yes, memory at or above its floor): lowest busy/max, then most free memory, then
   runner id. **Anti-starvation**: once the oldest pending message is older than 45 s, any eligible runner may take it
   (idle runners poll every 30 s, so a shorter wait would hand turns to whoever polled first).
5. **Jobs**: the oldest queued job of each workspace, same choice, no stickiness.
6. **Finishes** land on the claim named by `turn_id`; without one, only an unambiguous claim matches. A lost claim's
   late finish is delivered ("this is the answer to the turn it ran while it was offline") and never answers a later
   turn.
7. `bridge_status` gains `runners: [{id, host, sha, live, down, last_seen, slots, free_pct, workspaces, sessions,
   duplicate}]`. The fleet page shows them in a Runners card.

With one runner every rule reduces to the single-runner behaviour: it is always the best, always bound, never stolen
from.

## Turn it on

1. **Worker, flag off first.** Deploy this version with `MULTI_RUNNER` unset (`npm run deploy` in worker/). Same
   answers as before. Rollback: redeploy the previous version (`npx wrangler rollback`).
2. **Your first runner.** Add `runner_id = "mac-1"` (any name) to its `mac/config.toml`, leave `state_dir` unset (no
   file moves), update its checkout, restart it (`launchctl kickstart -k gui/$(id -u)/<your label>`).
3. **Flag on.** In `worker/wrangler.jsonc` vars: `"MULTI_RUNNER": "1"` and `"MULTI_RUNNER_HOME": "mac-1"`, then
   deploy. With one runner enrolled nothing changes. `MULTI_RUNNER_HOME` keeps sessions that already have history
   on the runner that has their conversations.
4. **Optional, per-runner tokens** (recommended once there are two machines): see "Enrol a runner" below.

Rollback of the flag: stop every runner but the first one (unrouted, any runner takes any session), then remove the
vars and deploy. The tables stay, unused.

## Enrol a runner

Placeholders: `<id>` is the new runner's name (letters, digits, `.`, `_`, `-`; e.g. `linux-1`), `<url>` the Worker URL.

### Before you start

- The Worker runs with `MULTI_RUNNER=1` and `MULTI_RUNNER_HOME=<your first runner's id>`. Without the flag, a second
  runner takes any session, including ones whose conversation lives on another machine.
- The new machine needs Python 3.11+, git, and the Claude Code CLI signed in once in a terminal (`claude`).
  macOS: launchd (built in). Linux: systemd with user units (`systemctl --user`).
- **python.org Python on macOS**: run `Install Certificates.command` (in `/Applications/Python 3.x/`) once after
  installing. Without it Python has no CA certificates and the runner fails on start with a `URLError` /
  `SSL: CERTIFICATE_VERIFY_FAILED` error. Homebrew's Python does not need this.

### The easy way on a Mac: the second-machine kit

`kit/second-machine/` holds double-click scripts (Install, Start, Status, Update, Uninstall). On your first Mac run
`kit/second-machine/make-kit.sh --runner-id <id>`, read the `payload/settings.json` it writes, zip the folder and
copy it over. Install checks the Mac (including the certificates above), unpacks the code to `~/duet-bridge`, makes
the new Mac's own token, writes its config and a launchd plist (not loaded), and prints a fingerprint line. Add that
fingerprint to `RUNNER_TOKENS` (step 1 below), deploy, then double-click Start. See `kit/second-machine/README.txt`.

### 1. Per-runner token

The runner's token file is a secret: create it on the new machine, never paste it into chat, a repo or a log.

    umask 077; openssl rand -hex 32 > ~/.duet-bridge-runner-token           # on the new machine
    tr -d '\n' < ~/.duet-bridge-runner-token | shasum -a 256 | cut -c1-64     # Linux: sha256sum

(The runner sends the token without its trailing newline, so hash it without one.) Add the hash to the Worker's
`RUNNER_TOKENS` secret, keeping the entries already there, then deploy:

    cd worker && npx wrangler secret put RUNNER_TOKENS    # paste {"mac-1": "<hash>", "<id>": "<hash>"}

Without `RUNNER_TOKENS` every runner uses the shared bridge token (copied over a private channel) and is named by its
`runner_id`.

### 2. Code and config

    git clone <your fork> ~/duet-bridge && cd ~/duet-bridge && git checkout <the commit your first runner runs>
    cp mac/config.example.toml mac/config.toml

Edit `mac/config.toml`:

    url = "<url>"
    token_file = "~/.duet-bridge-runner-token"
    runner_id = "<id>"
    max_parallel = 2                       # what this machine's memory can carry
    # state_dir: leave unset on its own machine; set it only for a second runner on one machine
    [workspaces]
    example = "~/code/example"             # only folders this machine really has: the Worker routes by these names

Copy the same `policy.toml` (and `policy_file = "policy.toml"`) as your first runner, so the same rules apply. Check
that it starts and reaches the Worker:

    python3 mac/duet-bridge.py status      # counts and the last check-in; an error means url, token or certificates

### 3a. macOS: launchd

    mac/install.sh                         # writes and loads the launchd plist (label from DUET_BRIDGE_LABEL)
    tail -f ~/Library/Logs/duet-bridge.log # "serve: started at <sha>", then "the Worker routes turns between runners"

A second runner on the same Mac: its own config file (own `runner_id`, own `state_dir`), and a copy of the plist with
its own Label and `DUET_BRIDGE_CONFIG=<that file>` under EnvironmentVariables.

### 3b. Linux: systemd user unit

`~/.config/systemd/user/duet-bridge.service`:

    [Unit]
    Description=Duet Bridge runner
    After=network-online.target

    [Service]
    ExecStart=/usr/bin/python3 %h/duet-bridge/mac/duet-bridge.py serve
    Environment=DUET_BRIDGE_CONFIG=%h/duet-bridge/mac/config.toml
    Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
    Restart=always
    RestartSec=30

    [Install]
    WantedBy=default.target

Then:

    systemctl --user daemon-reload && systemctl --user enable --now duet-bridge
    loginctl enable-linger "$USER"         # keep it running when nobody is logged in
    journalctl --user -u duet-bridge -f

PATH must hold the folder with `claude`. Set `log_file = "~/.local/state/duet-bridge.log"` in config.toml on Linux
(the default is a macOS path).

### 4. Smoke test

1. `bridge_status` (from Duet, or `python3 mac/duet-bridge.py status`) lists `runners` with `<id>`: `live: true`, its
   workspaces, `duplicate: false`.
2. Pause your first runner (`touch mac/duet-bridge.OFF` there) so only `<id>` can take new work. From Duet,
   start_session in a workspace `<id>` serves, read mode, message "Say which machine you are on: run nothing, just
   answer." The answer comes back and the new machine's log shows the turn.
3. Send a follow-up in that session: it runs on `<id>` again (same conversation).
4. Remove the OFF file on your first runner.

### 5. Remove a runner

1. On it: `touch mac/duet-bridge.OFF` and wait until its log shows no running turn.
2. Stop it: macOS `mac/install.sh uninstall` (or the kit's Uninstall); Linux `systemctl --user disable --now duet-bridge`.
3. Its sessions with history stay bound to it: after 180 s the Worker marks it down and posts one report listing them.
   End those in Duet or start new sessions; sessions with no turn run move on their own.
4. Drop its entry from `RUNNER_TOKENS` and deploy, then delete its token file. Its registry row stays as `down` in
   `bridge_status` (harmless).

## Tests

- `node --test test/*.test.mjs` (worker/): `routing.test.mjs` (the pure choice, plus the real Mailbox on
  `node:sqlite` through `test/do-harness.mjs`: spread, sticky, anti-starvation, stale runners, failover, jobs, release,
  open_on_mac, home runner, one-runner parity), `routing-parity.test.mjs` (flag off answers exactly as the commit
  before routing, read with `git show`; set `PARITY_BASE` to compare against another commit),
  `runner-tokens.test.mjs`, `review-findings.test.mjs` and `review2.test.mjs` (lost claims, finishes without a
  turn_id, one-shot claims).
- `python3 -m pytest -q mac/tests`: `test_multi.py` (runner_id, state_dir, payload, Linux memory, release, the
  runner lock, the VERSION fallback).
- End to end, local only: start `npx wrangler dev -c wrangler.example.jsonc --ip 127.0.0.1 --port 18787 --var
  MULTI_RUNNER:1 --var WORKSPACES:example,docs --var PUBLIC_URL:http://127.0.0.1:18787` in worker/ with a dev-only
  `.dev.vars` (`OWNER_PASSPHRASE=dev-only-passphrase`, `BRIDGE_TOKEN=dev-only-bridge-token`), then
  `BRIDGE_URL=http://127.0.0.1:18787 node test/e2e-multi.mjs on <scratch dir>` (or `off` without the flag). It runs
  two real runners with `mac/tests/e2e/claude-stub.py` in place of `claude`, so no model turn runs.
- Each checkout installs its own `node_modules` (`npm ci`); wrangler runs from it (`npx wrangler`). A `node_modules`
  symlink to a shared install is gitignored.
