# Setup

Every value below is a placeholder: `<your-subdomain>`, `~/code/my-project`, `com.example.duet-bridge` and so on. Replace them with your own values in your local, gitignored copies (`worker/wrangler.jsonc`, `mac/config.toml`). Never put them in the templates.

Get the code first: `git clone https://github.com/nickc181/duet-claudecode-bridge.git && cd duet-claudecode-bridge`. The commands below run from that folder. The Worker, token files and logs keep the name `duet-bridge` (see [REFERENCE.md](REFERENCE.md#runtime-names-stay-duet-bridge)). How the parts fit, the repo layout, the test commands and stricter setups are in [REFERENCE.md](REFERENCE.md).

## What you need

- [Claude Code](https://claude.com/claude-code), installed and signed in (`claude` on your PATH).
- Python 3.11 or later (the runner uses `tomllib`). If you install it from python.org on macOS, run
  `Install Certificates.command` once (in `/Applications/Python 3.x/`, double-click it in Finder). That installer ships
  Python without CA certificates, and until the command has run the runner fails on start with a `URLError`
  (`SSL: CERTIFICATE_VERIFY_FAILED`) on its first call to the Worker. Homebrew's Python does not need this. Check:
  `python3 -c "import urllib.request; urllib.request.urlopen('https://cloudflare.com')"` prints nothing when it works.
- Node.js 20 or later for the Worker tooling. Node 22.18+ or 24 also runs the unit tests without installing anything.
- A Cloudflare account (the free plan is enough) and a claude.ai plan with Claude Duet and custom connectors.
- A Claude Code that has the `--system-prompt-snapshot` option (`claude --help` lists it; checked with 2.1.354). Follow-up
  work turns that change a session's approvals, or whose background session was closed, need it; without it the runner
  logs an error at start and refuses them.
- macOS. Windows 10/11 also works with the scripts in `windows/`. Background sessions there are less tested.

## 1. Deploy the Worker

```
cd worker
npm install
npx wrangler login              # opens a browser to sign in to Cloudflare
./setup.sh
```

`setup.sh` does the following, and it is safe to run again:

1. Copies `wrangler.example.jsonc` to `wrangler.jsonc` (gitignored) and `mac/config.example.toml` to `mac/config.toml` (gitignored), if they don't exist yet.
2. Makes two secrets in your home folder, mode 600, and never prints them: `~/.duet-bridge-token` (the Mac's bearer token) and `~/.duet-bridge-passphrase` (the sign-in passphrase).
3. Deploys the Worker, reads its `https://duet-bridge.<your-subdomain>.workers.dev` URL from the output, and writes it into `PUBLIC_URL` in `wrangler.jsonc`.
4. Stores `BRIDGE_TOKEN` and `OWNER_PASSPHRASE` with `wrangler secret put`, reading them from the files on stdin.
5. Redeploys, writes `url = "..."` into `mac/config.toml`, and checks that both the Worker and the Mac can reach it.

Then edit `worker/wrangler.jsonc`:

```jsonc
"vars": {
  "PUBLIC_URL": "https://duet-bridge.<your-subdomain>.workers.dev",
  "WORKSPACES": "example",          // names Duet may use; the Mac maps each one to a folder
  "WORK_WORKSPACES": ""             // where start_session may use mode "work": "a,b", "*" for all, "" for none
}
```

Run `npx wrangler deploy` after every change.

## 2. Configure the Mac runner

Edit `mac/config.toml`. Every key is explained in the comments of `mac/config.example.toml`. The usual ones:

```toml
url = "https://duet-bridge.<your-subdomain>.workers.dev"
token_file = "~/.duet-bridge-token"
max_parallel = 2

[workspaces]
example = "~/code/my-project"      # must match WORKSPACES in wrangler.jsonc
```

Work mode is off everywhere until you turn it on, on both sides:

- **Worker:** `WORK_WORKSPACES` in `wrangler.jsonc`.
- **Mac:** add a `[work_default]` profile, which gives every workspace work mode, or set `work_workspaces = ["example"]` to name them. Start your profile from `[work_default]` in `mac/tests/work_overrides.toml`. That file holds a reviewed deny list (force pushes, pushes to main, hook skips, keychains, dotfiles, `sudo` and more) and is covered by the tests.
- **Special cases:** `[workspace_work_overrides.<name>]`. The `trusted` and `sandboxed` blocks in the same file show how to loosen or tighten one workspace.
- **Relayed approvals:** `relayed_approval = true` in a profile. Approvals are logged to `~/Library/Logs/duet-bridge/relayed-approvals.jsonl`, or to `DUET_BRIDGE_APPROVALS_LOG` if you set it (on Windows too, under your user folder). The file is made so that only your user may read it. On Windows no other account is on its access list, not even SYSTEM or Administrators (an administrator can still take the file over, as root can on macOS). The runner checks the list at every write and corrects it, also for files made before this version; it logs each correction. If that fails for the approvals log, it logs why, others may have the access the folder gives them, and the next write tries again; the store of used signed approvals (`approval-nonces.jsonl`) is then not used at all. A correction does not close the file for a program that already has it open: that program keeps the access it had until it closes the file. The runner also checks that you own the file (or Administrators, when the runner is elevated). It takes over an approvals log that another account owns, with a warning in its own log. It never takes over the store of used signed approvals: the other account could have removed an entry, so that an approval would work twice. A file it cannot take over or check is not used, and approvals that need it do not count until you remove the file or fix the cause named in the log: its owner cannot be read, it cannot be made, or the disk has no owners and access lists (FAT, exFAT).

Sessions cannot change `config.toml`, the policy file or the lock itself, on any system; edit them yourself. `lock_policy_files = false` turns this off. It guards against accidental edits by a session; it is not a sandbox against a determined one. Scripts a session runs, paths built at runtime, `mac/restart-runner.py` and windows you open yourself, among others, are not covered. What it refuses and what it doesn't stop is in [REFERENCE.md](REFERENCE.md#the-policy-file-lock).

Optional keys: `auto_worktree_repos`, `lanes_dir` (default `~/duet-worktrees`), `repo_work_max`, `max_work_parallel`, `work_min_free_pct`, `timezone` (an IANA name for continue mode, default UTC), and `[mcp_servers.*]` (the only MCP servers a read-mode session loads). Kill switches (upstream): `allow_work_mode = false` refuses every work turn, `allow_open_on_mac = false` never opens a terminal window. Environment overrides: `DUET_BRIDGE_TOKEN` (the token itself, e.g. from a secret-manager wrapper; removed from child processes), `DUET_BRIDGE_CONFIG`, `DUET_BRIDGE_URL`, `DUET_BRIDGE_TOKEN_FILE`, `DUET_BRIDGE_TZ` and `DUET_BRIDGE_BACKUP_DIR`.

More than one machine (a second Mac or a Linux box serving the same Worker): see
[MULTI-MACHINE.md](MULTI-MACHINE.md). It is off unless the Worker sets `MULTI_RUNNER`; `runner_id` and `state_dir`
in `config.toml` only matter then.

## 3. Connect claude.ai

1. In claude.ai, open **Settings > Connectors > Add custom connector**. Name it `Duet Bridge` and paste `https://duet-bridge.<your-subdomain>.workers.dev/mcp`.
2. Click **Connect**. On the sign-in page, paste the passphrase (`pbcopy < ~/.duet-bridge-passphrase` copies it without showing it).
3. Recommended: set `start_session`, `send_message` and `open_on_mac` to **Needs approval** in the connector's settings.

## 4. Keep the runner running (launchd)

```
DUET_BRIDGE_LABEL=com.example.duet-bridge mac/install.sh     # install and start
mac/install.sh uninstall                                      # stop and remove
```

`install.sh` writes `~/Library/LaunchAgents/<label>.plist`: run at login, KeepAlive, a 30-second throttle, and logs in `~/Library/Logs/duet-bridge.{out,err}`. The runner's own log is `~/Library/Logs/duet-bridge.log`. The script also links `duet-code` into `~/.local/bin`. To write the plist by hand, fill in `mac/launchd/com.example.duet-bridge.plist.template`.

| Task | Command |
|---|---|
| Is it up? | `launchctl list \| grep duet` |
| Status / sessions | `mac/duet-bridge.py status` · `mac/duet-bridge.py sessions` |
| Leave Duet a message | `mac/duet-bridge.py tell --text "..."` |
| Stop all new work | `touch mac/duet-bridge.OFF` (remove it to resume) |
| Stop continue-mode loops | `touch mac/duet-continue.OFF` |
| Back up the mailbox | `mac/backup-mailbox.py backup --out ~/duet-bridge-backups` |

## 5. Live windows

Open a window with `duet-code` instead of `claude`. On the warning screen about development channels, choose **I am using this for local development**. Then ask Duet: *"List my Claude Code sessions and say hello to the live one."*

## Windows

Run `windows\setup.ps1` (after `npm install` and `npx wrangler login` in `worker\`), edit `windows\config.toml`, then run `windows\install.ps1`. It registers a scheduled task and a `duet-code.cmd` shim. The OFF switch lives in `windows\`.

The runner needs Python's `tzdata` package on Windows, which has no time zone data of its own. `setup.ps1` installs it; if you set the PC up before that, or use another Python, run `python -m pip install tzdata`.

## Tests

Runner and unit tests need no install and no network:

```
python3 -m pytest -q mac/tests
cd worker && node --test test/*.test.mjs && node test/stop-hook.mjs
```

The Worker end-to-end tests run against a local `wrangler dev`. Pick a free port:

```
cd worker
npm install
printf 'OWNER_PASSPHRASE=dev-only-passphrase\nBRIDGE_TOKEN=dev-only-bridge-token\nPUBLIC_URL=https://localhost:18787\n' > .dev.vars
PORT=18787 npm run dev                                   # terminal 1: fresh local store, WORKSPACES=default,example
BRIDGE_URL=https://localhost:18787 npm test              # terminal 2
(cd ../channel && npm ci)                                # once: test/channel.mjs loads the channel's MCP SDK
BRIDGE_URL=https://localhost:18787 node test/channel.mjs
BRIDGE_URL=https://localhost:18787 node test/e2e-readers.mjs
npm run check                                            # type-check
npm run approval:testkey                                 # optional: a THROWAWAY signing key into .dev.vars, then restart dev and
APPROVAL_PUBKEY=<printed key> BRIDGE_URL=https://localhost:18787 node test/e2e-approvals.mjs   # (see the file for the off run)
```

Multi-machine routing end to end (two real runners with a stub `claude`, plain http on 127.0.0.1): see the Tests
section of [MULTI-MACHINE.md](MULTI-MACHINE.md).

Each `npm test` run ends with a 15-minute sign-in lock, so restart `npm run dev` before the next end-to-end script (`channel.mjs`, `e2e-readers.mjs` and `e2e-approvals.mjs` all sign in first).
