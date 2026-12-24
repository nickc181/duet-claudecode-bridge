# Changelog

## Unreleased

### Changes

- No code of conduct at launch: `CODE_OF_CONDUCT.md` (merged from upstream) is removed.
- Security reports go through GitHub's private vulnerability reporting for this repository; no email address.
- The project is renamed duet-claudecode-bridge (README, docs, NOTICE and the npm package names). Runtime
  names stay `duet-bridge` for compatibility with existing installs: the Worker name, token files, logs, the
  `DUET_BRIDGE_*` variables, `duet-code` and the launchd label.

### Fixes

- Windows: the runner stopped at start where Python has no time zone data. `windows/setup.ps1` installs `tzdata`, and the
  runner says what to do when a time zone cannot be loaded.
- Windows: files, pipes and `claude`'s output are read and written as UTF-8, not in the PC's code page. Before, a background
  session's start line was misread and some characters stopped a turn. Policy `path` entries are joined with `;` there.
- Windows: a task that names `C:\code\my-project` (or `C:/...`) runs under that repo's checkout; before, only `/` and `~/`
  paths were seen, so such turns queued behind each other. The fleet view matches Windows folders to their workspaces.
  A path with spaces counts too: in quotes as a whole, except for words after its last name that are not on the disk;
  without quotes as far as it exists on the disk. Both stop before a `..` folder, also when a space,
  a quote or a backtick follows it.
- A task that names a path in a folder the runner may not look into, or a name that is too long, no longer stops the
  runner, nor does a workspace or an automatic worktree in such a folder; the path counts as not
  found. This happened on every system, macOS too, with Python 3.11 to 3.13.
- When a session's automatic worktree cannot be looked at or used, its turn still falls back to the checkout its task names,
  and the log now names the session, the folder and the reason.
- Windows: automatic worktrees of ended sessions are removed, unless a process works in one or holds something in it open;
  when that cannot be told, the worktree stays. A second runner with the same `runner_id` refuses to start.
- Windows: a read-only run that times out takes the programs it started with it (a job object). Where no job can be made,
  `taskkill /T` does it; that follows parent process ids, so the runner uses it only while it still holds the run's own
  process, and a program whose parent has ended can stay.
- Windows: approval files have only your user on their access list, from the moment they are made. The runner checks the
  list at every write, corrects and logs a wrong one (files made before this version too), and tries again next time if
  that fails. It also takes over an approvals log that another account owns, but never the store of used
  approvals, which it also refuses when its list cannot be corrected. A file that may still be another account's is not used, and approvals that need it do not count.
- Windows: the lock around the event state and the store of used approvals waits as long as needed, as on macOS. Before,
  it failed after ten seconds; now the runner logs that it is waiting.
- Windows: `duet-delete-branch` is checked out with the line ends Bash needs. The runner does not start it: Claude Code's
  own shell does, which must be Git Bash for this script.
- `restart-runner.py`, and `fleet.py` install, uninstall and status, say they are macOS only and stop on other systems.
  `restart-runner.py --dry-run` still works there.
- Linux (commit bdee2d7, before the Windows changes above): worktrees of ended sessions (`auto_worktree_repos`) were never
  removed; the check for running processes used the macOS path of `lsof`. It reads `/proc` there now.
- Relayed and signed approvals accept only a Duet chat message id (`cmsg_...`) as the source; any `letters_...` id was
  accepted before. Update the Worker and the runner together.
- An `OWNER-APPROVAL` text block counts only when the header stands alone at the very start of its line, outside a code
  fence, and no line of the block is quoted (`>`). Quoted, indented, fenced and look-alike blocks, and fields with control
  characters or unusual line breaks, are logged as rejected with the reason. A code fence that is never closed runs to the
  end of the message.
- An approval counts for the turn whose message carries it, and only that turn. A follow-up turn of a work session was
  resumed with the first turn's flags and system prompt, so an approval sent later was logged but never reached the
  session, and a first-turn approval, with its scope rules, stayed active. A turn whose approvals differ from the last
  launch is now resumed with its own flags. Claude Code answers that with a copy, so such a turn, and the one after it,
  each get a new row in `claude agents`; replaced rows are removed when the session closes. A session from before this
  change is refreshed once. Needs a Claude Code with `--system-prompt-snapshot` (checked: 2.1.354). The runner looks for
  it at start; without it, it logs one error and refuses only the follow-up turns that need it (changed approvals, or a
  background session that was closed), with the reason.
- A text block is also refused when a field is repeated, when a line of it is over 5,000 characters, right under a quoted
  line with no empty line between, and after a code fence when the fences in the message do not pair up. Reading a message
  takes linear time. The prompt names at most 5 refused text blocks and counts the rest.
- The turn's prompt names only the reason for a rejected text block; what the block says stays in the log.

### Additions

- Policy file lock, on by default: sessions the runner starts may read `config.toml`, the policy file and
  `mac/policy_lock.py`, but not change them with Claude Code's file tools or with Bash, PowerShell or cmd commands, nor run
  git commands that rewrite the runner's own checkout. It works on macOS, Linux and Windows, with the paths of your
  install. It guards against accidental edits, and is not a sandbox against a determined session: scripts and programs that
  write the files, paths built at runtime, `mac/restart-runner.py`, and windows you open yourself are among what it does
  not cover. The runner warns at start when Claude Code is older than 2.1.295, which lets a call through if the lock
  cannot run. If sessions edited these files for you, that now stops; `lock_policy_files = false` in
  `config.toml` turns the lock off. Open sessions keep their old settings until they end. Details:
  [docs/REFERENCE.md](docs/REFERENCE.md#the-policy-file-lock).
- Policy as code (optional): `mac/policy.toml` holds every rule that decides what a session may do and compiles into
  the same flags as the `config.toml` blocks. `policy_file = "policy.toml"` in `config.toml` switches it on; any error
  stops the runner at start. `mac/tools/duet-policy` imports, lints, diffs, explains and tests a policy, and writes the
  staged config. Example: `mac/policy.example.toml`. Guide: [docs/POLICY.md](docs/POLICY.md).
- Signed approvals (off by default): the Worker can sign a structured approval with Ed25519 and pass it to the Mac as
  message fields; the runner verifies it (stdlib Ed25519, single use, bound to the session, message, workspace and
  quote) and allows its scope rules for that turn only. `approval_mode` stays `text` unless you change it. Guide:
  [docs/SIGNED-APPROVALS.md](docs/SIGNED-APPROVALS.md).
- Event triggers (optional, `mac/events.toml`): CI failures and recoveries, merged PRs, repeated failures in a run
  ledger or in a workspace's bridge turns become reports for Duet, or wake the open session that owns the branch.
  Read-only `gh` and local files only; rules, cooldowns, hourly and daily limits, a kill switch and a dry run. Guide:
  [docs/EVENTS.md](docs/EVENTS.md).
- Fleet page and cost meter (`mac/fleet.py`): every session's state and queue reason, API list-price cost per
  session, day, workspace and repo, and a Stop button, on http://127.0.0.1:8791 (loopback only). Reads the runner's and
  Claude Code's files; writes only its own database and log. Optional launchd job from
  `mac/launchd/com.example.duet-bridge.fleet.plist.template`. Guide: [docs/FLEET.md](docs/FLEET.md).
- Multi-machine routing (off unless the Worker sets `MULTI_RUNNER`): several runners (a second Mac, Linux, or two
  runner processes on one machine) serve one Worker. New sessions go to the least busy runner that has the workspace;
  a session stays on the runner that holds its conversation; a silent runner's turn is kept and delivered when it
  returns, not failed. Optional per-runner tokens (`RUNNER_TOKENS`), `MULTI_RUNNER_HOME` for sessions from before
  routing, `runner_id` and `state_dir` in `config.toml`, runners in `bridge_status` and on the fleet page. Guide:
  [docs/MULTI-MACHINE.md](docs/MULTI-MACHINE.md).
- Second-machine kit (`kit/second-machine/`): `make-kit.sh` on your first Mac, then double-click Install, Start,
  Status, Update and Uninstall on the new one. It makes the new Mac's own token and prints only its fingerprint.
- `mac/restart-runner.py`: switch the runner's checkout to new code and restart it only when the bridge is idle (a
  one-shot launchd job, optional drain, then checks that every open session survived). Generic: the checkout, config,
  timezone, branch and launchd label come from your setup.

### Fixes

- Runner: the policy overlay runs after the built-in read-mode deny list exists, so a policy without read-mode
  `denied_tools` loads instead of stopping the runner at start.
- The `trusted` sample profile also denies edits to the signed-approval nonce store.
- `duet-policy stage-config` is idempotent: a config that already sets `policy_file` gets no second line (a different
  file name is refused).
- `duet-policy import` keeps the signed-approval settings: `[default.approval] mode` and `public_keys`, and a
  workspace's `mode` and `keys` (they were dropped, so a config that trusts a signing key did not round-trip).
- Restart check: open sessions before and after a restart are both read from the open list. Past its 50-session
  page, a session missing from either list is logged as unverified instead of LOST; one listed as ended is still LOST.
- Runner: `git_sha` falls back to a `VERSION` file, so an install unpacked from `git archive` reports its commit.
- Setup docs: python.org's Python for macOS needs `Install Certificates.command` run once, or the runner fails on
  start with a `URLError` / SSL certificate error. The kit's Install and Start check for it.
- `.gitignore`: a `node_modules` symlink to a shared install is ignored too, so each checkout runs wrangler from its
  own `npm ci`.

## Changes since forking

Forked from calebgrimes/claude-duet-bridge at upstream commit 77af5af. Upstream is merged in through 78591ad
(Duet Bridge Lite, release 2.1.0, CI, token from `DUET_BRIDGE_TOKEN`, the `allow_work_mode` /
`allow_open_on_mac` switches, stricter session rules, and upstream's message indexes and stored prune time).

Superseded by upstream: the fork's own read-index and prune-timer fixes were never merged here, because upstream's
versions (`messages_to_code` / `messages_to_duet` indexes, prune time kept in `meta`) cover the same problems.

### Fixes

- Worker: a failed runner check-in never blocks turn claims; the error is logged and the poll goes on.
- Worker: stuck turns expire on every poll, and the check-in honours the runner's free work slots.
- Worker: per-reader read state for `read_messages`, so one client reading a message no longer hides it from Duet or other readers. A redelivery report covers messages another reader consumed.
- Runner: restart recovery. Turns in flight are recorded in a ledger; after a restart the runner re-attaches to them, delivers an answer already written past its deadline instead of reporting a timeout, and never re-runs ended sessions.
- Runner: a grace period for background sessions listed as working before they have a process id, and a watchdog for a stalled serve loop.
- Runner: deny rules also catch refspec force pushes (`+ref`) and branch deletes (`--delete`, `-d`, `:ref`), while `HEAD:branch` pushes still work.
- Runner: a session's repo key is normalized (symlinks, case, `~`), so two spellings of one folder share a key.
- Lite: `.env` files inside project folders are denied to read sessions by default (`Read(**/.env)`, `Read(**/.env.*)`).
- Lite: `lite/worker/wrangler.jsonc` is now a gitignored copy of `wrangler.example.jsonc`, so `setup.sh` no longer writes your Worker URL into a tracked file.

### Additions

- Work mode opt-in per workspace, on the Worker (`WORK_WORKSPACES`) and on the Mac (`work_workspaces`).
- Work profiles: a `[work_default]` profile for every workspace, with a reviewed deny/allow list (force pushes, pushes to main, hook skips, keychains, sensitive dotfiles, `sudo`, `gh api` writes) and a push/PR/merge allowlist.
- Workspace overrides: replace profile keys, drop named default denies, add denies or allows, set per-workspace env and rules. Read-mode overrides as well.
- Slots: separate limits for all turns and for work turns, one work turn per checkout, `repo_work_max` per repo across worktrees, parked turns started oldest first, and a free-memory gate on macOS.
- Automatic worktrees for listed repos when the main checkout is busy, with clean-up that keeps anything unmerged.
- Relayed approvals: `OWNER-APPROVAL` blocks, an optional channel allow-list and a JSONL audit log. Deny rules always win.
- `BRIDGE-STATE:` end-of-turn line, turned into exactly one durable report per turn.
- Continue mode: a session can queue its own next step (`CONTINUE:` / `STOP:`), with a daily cap, quiet hours, a failure stop and a kill switch.
- Mailbox backups: a read-only `GET /bridge/export` and `mac/backup-mailbox.py` (backup, verify).
- A tool that deletes only `duet/*` remote branches, for allowlisting.
- The runner is split into modules under 600 lines each, with unit tests throughout.
- Templated config (`config.example.toml`, `wrangler.example.jsonc`, a launchd plist template), the timezone and folders set in config, docs (setup, architecture, threat model) and a personal-data pre-commit guard.
