# Reference

What the bridge is made of and how its parts fit, moved here from the earlier README. Install steps are in
[SETUP.md](SETUP.md); design details and the threat model are in [ARCHITECTURE.md](ARCHITECTURE.md).

## How it connects

Duet runs in Anthropic's cloud and cannot reach your computer, and your computer should not open a port to the internet. This bridge is a switchboard in the middle. Both sides call out to it:

```
 Claude Duet / claude.ai ──(custom MCP connector, OAuth)──▶ ┌───────────────────────────┐
                                                            │  the bridge Worker         │  Cloudflare Workers
 live Claude Code windows ──(WebSocket, channel)──────────▶ │  sessions · messages ·     │  (free plan is enough)
 (duet-code)                                                │  jobs · reports (mailbox)  │
 the Mac runner ──(bearer token, outbound polling)────────▶ │  one SQLite Durable Object │
 (mac/duet-bridge.py serve, under launchd)                  └───────────────────────────┘
```

Your Mac only makes outbound calls. Nothing on the internet can call it.

## Runtime names stay `duet-bridge`

The project is called duet-claudecode-bridge, but the names an install already uses are unchanged for compatibility: the Cloudflare Worker name (`duet-bridge` in `wrangler.example.jsonc`, so the URL stays `https://duet-bridge.<your-subdomain>.workers.dev`), the token and passphrase files (`~/.duet-bridge-token`, `~/.duet-bridge-passphrase`), the runner `mac/duet-bridge.py`, the `DUET_BRIDGE_*` variables, the log names (`~/Library/Logs/duet-bridge*`), the `duet-code` launcher, the launchd label, the connector and sign-in page name (`Duet Bridge`), and Lite's `duet-bridge-lite` names. An existing install keeps working after a pull.

## What it does

- **Mailbox.** The Worker (`worker/`) is a remote MCP server with its own OAuth sign-in. It stores sessions, messages, one-shot jobs and reports in one SQLite Durable Object. Duet gets thirteen tools: `list_sessions`, `start_session`, `send_message`, `read_messages`, `end_session`, `open_on_mac`, `bridge_status`, `send_job`, `get_job`, `list_jobs`, `cancel_job`, `post_report` and `read_reports`.
- **Background sessions.** `start_session` starts a Claude Code background session (`claude --bg`) on the Mac. Each Duet message is one turn. The session shows in `claude agents` as `duet: <name>`, and `open_on_mac` opens it in a terminal window so you can take over.
- **Live windows.** Start Claude Code with `duet-code` instead of `claude`, and the window gets a channel to Duet (`channel/`). Duet can message it, and it answers with `send_to_duet`.
- **Per-workspace rules.** Every session runs in a named **workspace** (a folder on the Mac). `read` mode (the default) is read-only: `--permission-mode dontAsk`, an allow list, a deny list and only the MCP servers you name. `work` mode (edits and commands) is opt-in per workspace, on both the Worker (`WORK_WORKSPACES`) and the Mac (`work_workspaces` / `[work_default]`).
- **Deny lists and override profiles.** A `[work_default]` profile (deny rules, allow rules, env, rules text) applies to every work workspace. `[workspace_work_overrides.<name>]` makes a special case: replace keys, drop named default denies, or add more. See `mac/tests/work_overrides.toml` for a tested example with a loosened (`trusted`) and a tightened (`sandboxed`) workspace.
- **Slots.** `max_parallel` sessions and jobs run at once, and `max_work_parallel` of them may be work turns. Each git checkout runs one work turn at a time, and each repo runs at most `repo_work_max` across its worktrees. A turn that cannot start is parked and starts later, oldest first. On macOS, no new work turn starts below `work_min_free_pct` free memory.
- **Worktrees.** In the repos listed in `auto_worktree_repos`, a session that finds the main checkout busy gets its own worktree (`lanes_dir/<repo>/<session>` on branch `duet/<session>`). The worktree is cleaned up when the session ends, unless it holds anything unmerged.
- **Relayed approvals.** Where a profile sets `relayed_approval = true`, Duet may forward the owner's approval of one action as an `OWNER-APPROVAL` block. Each block is logged to a local JSONL audit file, and the turn is told exactly which blocks count. Deny rules still win. `relayed_approval_channels` limits approvals to named channels.
- **State reports.** A turn that ends done, blocked, or waiting for money, a secret, an approval or an install says so in one `BRIDGE-STATE:` line. The runner turns that line into a durable report.
- **Continue mode, recovery, backups.** A session can run itself step by step (`CONTINUE:` lines), with a daily cap, quiet hours and a kill switch. If the runner restarts mid-turn, it re-attaches to the turns that were in flight. `mac/backup-mailbox.py` saves a verified copy of the mailbox.

## The policy file lock

Every session the runner starts may read the runner's rule files but not change them: `config.toml`, the policy file (`policy_file`, or `policy.toml` next to the config when unset) and `mac/policy_lock.py`, the lock itself. The runner takes the real paths from its own setup, so there is nothing to fill in. It adds two things to each session's `--settings`: `Edit(...)` deny rules for those paths, and a `PreToolUse` hook (`mac/policy_lock.py`) that checks each file edit and shell command. `lock_policy_files = false` in `config.toml` turns both off.

**This is a guard against accidental edits by a session, not a sandbox against a determined one.** It reads the text of a command, not what the command does. A session that wants to get past it can.

### What it refuses

- Claude Code's file tools (Edit, Write, NotebookEdit) on a locked file.
- Shell commands that name a locked file and write, replace, move or delete it: redirects, `tee`, `cp`, `mv`, `rm`, `ln`, `install`, `rsync`, `sed -i`, `perl -i`, `dd`, `truncate`, `patch`, `curl -o`, `wget -O`; in PowerShell `Set-Content`, `Add-Content`, `Out-File`, `Copy-Item`, `Move-Item`, `Remove-Item`, `Rename-Item`, `New-Item`, `Invoke-WebRequest -OutFile` and their aliases; in cmd `copy`, `move`, `del`, `ren`.
- The same inside another shell: `bash -c`, `eval`, `trap`, `$(...)`, a here-document, here-string or `echo ... |` that feeds a shell, `powershell -Command` and `-EncodedCommand`, `cmd /c`.
- One-line or here-document code (Python, Node and others, `[IO.File]::WriteAllText`) that has the whole path as a string and a common call that writes.
- Deleting or moving a folder that holds a locked file, and copying a folder over one inside the runner's checkout.
- git commands that rewrite the runner's own checkout: checkout, switch, reset, restore, stash, clean, apply, am, merge, pull, rebase, cherry-pick, revert, rm, mv, read-tree, checkout-index; also through `GIT_DIR`, `GIT_WORK_TREE`, `--git-dir` and `--work-tree`. Other worktrees of the repository are not affected, nor are `status`, `log`, `diff`, `fetch`, `commit` or `worktree add`.
- Any command it cannot read (a quote, bracket or here-document that does not end), whatever it names.

Paths count relative to the session's current folder, with `~`, `$HOME` or `..`, with `*` and `?`, or through a link. On Windows also with either slash, `C:\`, `C:file`, `/c/`, `/cygdrive/c/` or `\\?\C:\`, `%USERPROFILE%` and `$env:USERPROFILE`. Letter case is ignored on macOS and Windows, not on Linux.

### What it doesn't stop

In work mode Claude Code's auto-mode classifier still judges what the lock lets through. The examples are not complete; the categories are meant to be.

- **Programs that do the writing themselves.** Scripts (`python3 edit.py`, `bash x.sh`, `make`, an installer), MCP tools that write files, and any program the lock does not know as a writer: `tar -C`, `unzip`, `find -delete`, editors, `gh pr checkout`, `Start-Process`. Also a known program's less common ways to write: `sed`'s `w`, `awk`'s `>`, `curl -O`.
- **Commands and code inside another program's code.** Python's `os.system` and `subprocess`, Node's `execSync`, Perl's `unlink` and `system`, `osascript`, `ssh localhost`. The lock looks for a few common write calls in inline code, no more; the same goes for .NET calls such as `[IO.File]::Open`.
- **Paths put together at runtime.** Variables and loops (`P=...; rm $P`, `for f in ...`), `{a,b}` braces, `~user`, string joins, `Join-Path`, `(Get-Item ...)`, and names that arrive through a pipe (`Get-Item ... | Remove-Item`, `xargs`). Also a path used through a method call in PowerShell: `Remove-Item ('<locked file>').Trim()`.
- **Commands started in an indirect way.** `find -exec`, `xargs bash -c`, `env -C`, aliases (the shell's and git's), and wrappers it does not know. Known ones (`sudo`, `timeout`, `nohup`, `env` and the like) are looked through, but not every option of theirs. In PowerShell also a command whose result goes to a target with an expression or a quoted `=` in its index: `$x[$i + 1] = Remove-Item ...`, `$x['a=b'] = Remove-Item ...`.
- **Other names for the same place.** macOS `/System/Volumes/Data/...`; on Windows a network path to the same disk (`\\localhost\C$\...`), a `subst` drive, and paths inside WSL. Windows short names (`POLICY~1.TOM`) and junctions should be followed, but that is untested. A hard link made before the lock is another name too.
- **Replacing a folder by other means.** `ln -sf` over a folder, a mount, or git commands not listed above, such as `git worktree` and `git submodule`.
- **The restart tool.** `mac/restart-runner.py --restore-config` and `--restore-file` replace these files on purpose, and a session may run it.
- **What the rules hang on, other than these files.** The rest of the runner's code (`mac/*.py`), which takes effect at the next restart, and the launchd plist or scheduled task that starts the runner, which could name another config.
- **Sessions and people outside the runner.** `duet-code` windows, `claude` in your own terminal, other users and programs. A session from before the lock keeps the settings it was launched with, so end it and start a new one.
- **The lock not running.** `"disableAllHooks": true` in your own or a project's Claude Code settings turns the hook off. The `Edit` rules still hold then, and Claude Code applies them to the redirects, `tee`, `sed`, `cp`, `mv` and `rm` it can parse in Bash; nothing covers the rest. If the hook cannot run (Python has moved, for example), Claude Code refuses the call, but only from 2.1.295 on. An older one lets it through, and the runner logs a warning at start. A command with thousands of repeated parts can outlast the hook's 30-second limit. By Claude Code's documentation that also refuses the call from 2.1.295 on and lets it through before; it has not been tried here.

### What it refuses that you may not expect

- In the runner's own checkout, git commands that look harmless: `git reset`, `git restore --staged`, `git checkout -b`, `git pull`. Update that checkout yourself, or let the session work in a worktree.
- `cp config.toml backup.toml`: Claude Code applies an `Edit` rule to both ends of a `cp`. Use `cat config.toml > backup.toml`.
- `ln -s <locked file> elsewhere`, and any other `ln` that names one.
- Code that reads a locked file and writes another one in the same command.
- Reading behind a wrapper such as `sudo`, `xargs` or `nohup`, if the arguments hold both the name of a command the lock knows and the locked path: `sudo grep rm <locked file>`, `xargs grep -l rm <locked file>`, `nohup rg link <locked file>`. The lock does not know every wrapper's options, so there any such name counts as the program. Leave the wrapper out.
- A lone apostrophe or bracket in text that is printed inside, or piped into, a `bash -c "..."` with a `$(...)` in it, though harmless: `bash -c "echo $(echo "it's")"`.
- Copying from a locked file in a PowerShell list, unless it comes first: `Copy-Item @('C:\a', '<locked file>') C:\tmp`. Copy it on its own.

So a session cannot edit your workspaces or rules for you: it can write the new version somewhere else, and you put it in place. The Windows rules are tested on every system and the hook has a test for CI on Windows; it has not been tried in a Claude Code session there. `duet-policy` does not know the lock and does not show it.

## Layout

| Path | What it is |
|---|---|
| `worker/` | The Cloudflare Worker: OAuth sign-in (`src/authorize.ts`), MCP tools (`src/mcp.ts`, `src/catalog.ts`), the Mac's private API (`src/bridge.ts`), the mailbox Durable Object (`src/mailbox.ts`, `src/readers.ts`). Config template: `wrangler.example.jsonc`. |
| `mac/` | The runner (`duet-bridge.py` and `bridge_*.py`), the `duet-code` launcher, `install.sh` (launchd), `config.example.toml`, `launchd/` (plist template), `tools/duet-delete-branch` (a Bash script for Claude Code's own shell; on Windows that must be Git Bash), `tests/`. |
| `channel/` | The Claude Code channel for live windows, and its Stop hook. |
| `windows/` | Windows launchers and config template (the runner itself is shared). |
| `scripts/` | `check-no-personal-data.sh`, an optional pre-commit guard. |
| `lite/` | Duet Bridge Lite (from upstream): a read-only Worker and Mac runner. No edits, no shell, no work mode. See [`lite/README.md`](../lite/README.md). |

## Tests

```
python3 -m pytest -q mac/tests                       # runner (no network, temp config, no launchd)
cd worker && node --test test/*.test.mjs            # mailbox read state, signed approvals (Node 22.18+ / 24, no install)
node test/stop-hook.mjs                              # Stop hook (no Worker needed)
```

`python3 -m unittest discover -s mac/tests` (and `-s lite/mac/tests`) runs the same runner tests without pytest. CI (`.github/workflows/`) runs them on macOS, Linux and Windows, plus the Worker checks, on each pull request.

The Worker end-to-end tests, `npm run check` and `npm run test:reads` (each poll query must use an index) need `npm install` in `worker/` (and in `channel/` for `test/channel.mjs`) and, for e2e, a local `wrangler dev`. See [docs/SETUP.md](SETUP.md#tests).

## Stricter setups

- `allow_work_mode = false` (refuse every work turn) and `allow_open_on_mac = false` (never open a terminal window) at the top of `mac/config.toml`: kill switches that apply on top of the per-workspace rules. Recommended when Duet reads email.
- `DUET_BRIDGE_TOKEN`: the runner reads its bearer token from this variable when set (else the token file), so it can come from a secret manager wrapper such as `op run`. The runner removes it from its own environment before it starts any child process.
- Want read-only only? Use Duet Bridge Lite in `lite/`.

## Other docs

- [docs/SETUP.md](SETUP.md): deploy the Worker, configure and install the Mac runner, connect claude.ai.
- [docs/ARCHITECTURE.md](ARCHITECTURE.md): components, data flow, safety model, threat model and known gaps.
- [docs/POLICY.md](POLICY.md): optional policy file for every session rule, and the `duet-policy` checker.
- [docs/SIGNED-APPROVALS.md](SIGNED-APPROVALS.md): optional Worker-signed approvals for work turns.
- [docs/EVENTS.md](EVENTS.md): optional event triggers (CI, merged PRs, repeated failures) as reports or wakes.
- [docs/FLEET.md](FLEET.md): the local fleet page and cost meter.
- [docs/MULTI-MACHINE.md](MULTI-MACHINE.md): optional routing between several runners (a second Mac, Linux),
  per-runner tokens, and the double-click kit in `kit/second-machine/`.
- [SECURITY.md](../SECURITY.md) and [CONTRIBUTING.md](../CONTRIBUTING.md).

## License

MIT (see [LICENSE](../LICENSE)), the same license as upstream. Copyright Caleb Grimes and the fork's author.
