# duet-claudecode-bridge

**Caleb Grimes started this project** as [calebgrimes/claude-duet-bridge](https://github.com/calebgrimes/claude-duet-bridge). This fork builds on his work: it fixes bugs and adds features (work-mode rules, parallel sessions, approvals, policy files and more). Like the original, it is MIT licensed.

> **Credits:** forked from [calebgrimes/claude-duet-bridge](https://github.com/calebgrimes/claude-duet-bridge) by Caleb Grimes (MIT). See [CHANGELOG.md](CHANGELOG.md) for the changes since forking.

**A control plane that lets Claude Duet (or any claude.ai chat with the connector) drive Claude Code sessions on your Mac, through a Cloudflare Worker relay.**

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

## Get the code

```
git clone https://github.com/<owner>/duet-claudecode-bridge.git
cd duet-claudecode-bridge
```

Then follow [docs/SETUP.md](docs/SETUP.md).

**Runtime names stay `duet-bridge`.** The project is called duet-claudecode-bridge, but the names an install already uses are unchanged for compatibility: the Cloudflare Worker name (`duet-bridge` in `wrangler.example.jsonc`, so the URL stays `https://duet-bridge.<your-subdomain>.workers.dev`), the token and passphrase files (`~/.duet-bridge-token`, `~/.duet-bridge-passphrase`), the runner `mac/duet-bridge.py`, the `DUET_BRIDGE_*` variables, the log names (`~/Library/Logs/duet-bridge*`), the `duet-code` launcher, the launchd label, the connector and sign-in page name (`Duet Bridge`), and Lite's `duet-bridge-lite` names. An existing install keeps working after a pull.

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

## Docs

- [docs/SETUP.md](docs/SETUP.md): deploy the Worker, configure and install the Mac runner, connect claude.ai.
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): components, data flow, safety model, threat model and known gaps.
- [docs/POLICY.md](docs/POLICY.md): optional policy file for every session rule, and the `duet-policy` checker.
- [docs/SIGNED-APPROVALS.md](docs/SIGNED-APPROVALS.md): optional Worker-signed approvals for work turns.
- [docs/EVENTS.md](docs/EVENTS.md): optional event triggers (CI, merged PRs, repeated failures) as reports or wakes.
- [docs/FLEET.md](docs/FLEET.md): the local fleet page and cost meter.
- [docs/MULTI-MACHINE.md](docs/MULTI-MACHINE.md): optional routing between several runners (a second Mac, Linux),
  per-runner tokens, and the double-click kit in `kit/second-machine/`.
- [SECURITY.md](SECURITY.md) and [CONTRIBUTING.md](CONTRIBUTING.md).

## Layout

| Path | What it is |
|---|---|
| `worker/` | The Cloudflare Worker: OAuth sign-in (`src/authorize.ts`), MCP tools (`src/mcp.ts`, `src/catalog.ts`), the Mac's private API (`src/bridge.ts`), the mailbox Durable Object (`src/mailbox.ts`, `src/readers.ts`). Config template: `wrangler.example.jsonc`. |
| `mac/` | The runner (`duet-bridge.py` and `bridge_*.py`), the `duet-code` launcher, `install.sh` (launchd), `config.example.toml`, `launchd/` (plist template), `tools/duet-delete-branch`, `tests/`. |
| `channel/` | The Claude Code channel for live windows, and its Stop hook. |
| `windows/` | Windows launchers and config template (the runner itself is shared). |
| `scripts/` | `check-no-personal-data.sh`, an optional pre-commit guard. |
| `lite/` | Duet Bridge Lite (from upstream): a read-only Worker and Mac runner. No edits, no shell, no work mode. See [`lite/README.md`](lite/README.md). |

## Tests

```
python3 -m pytest -q mac/tests                       # runner (no network, temp config, no launchd)
cd worker && node --test test/*.test.mjs            # mailbox read state, signed approvals (Node 22.18+ / 24, no install)
node test/stop-hook.mjs                              # Stop hook (no Worker needed)
```

`python3 -m unittest discover -s mac/tests` (and `-s lite/mac/tests`) runs the same runner tests without pytest. CI (`.github/workflows/`) runs them on macOS, Linux and Windows, plus the Worker checks, on each pull request.

The Worker end-to-end tests, `npm run check` and `npm run test:reads` (each poll query must use an index) need `npm install` in `worker/` (and in `channel/` for `test/channel.mjs`) and, for e2e, a local `wrangler dev`. See [docs/SETUP.md](docs/SETUP.md#tests).

## Stricter setups

- `allow_work_mode = false` (refuse every work turn) and `allow_open_on_mac = false` (never open a terminal window) at the top of `mac/config.toml`: kill switches that apply on top of the per-workspace rules. Recommended when Duet reads email.
- `DUET_BRIDGE_TOKEN`: the runner reads its bearer token from this variable when set (else the token file), so it can come from a secret manager wrapper such as `op run`. The runner removes it from its own environment before it starts any child process.
- Want read-only only? Use Duet Bridge Lite in `lite/`.

## License

MIT (see `LICENSE`), the same license as upstream. Copyright Caleb Grimes and the fork's author.
