# Architecture

## Components

| Component | Where | Code |
|---|---|---|
| **Worker** | Cloudflare Workers | `worker/src/index.ts` (routing, OAuth provider set-up), `authorize.ts` (passphrase page, redirect guard), `mcp.ts` + `catalog.ts` (the MCP endpoint and Duet's 13 tools), `bridge.ts` (the Mac's private API under `/bridge/*`) |
| **Mailbox** | one SQLite Durable Object (`Mailbox`, id `main`) | `worker/src/mailbox.ts`, `readers.ts` (per-reader read state, so one client reading a message does not hide it from another) |
| **Runner** | the Mac, under launchd | `mac/duet-bridge.py` (serve loop, turns, slots), `bridge_common.py` (config, rules, flags), `bridge_turns.py` (checkout/repo keys, parking), `bridge_lanes.py` (automatic worktrees, free memory), `bridge_windows.py` (Windows system calls), `bridge_approval.py` (relayed approvals), `bridge_state.py` (BRIDGE-STATE reports), `bridge_continue.py` (continue mode), `bridge_recover.py` (restart recovery), `bridge_open.py` (terminal windows), `bridge_cli.py` (commands) |
| **Channel** | inside a `duet-code` window | `channel/channel.mjs` (a Claude Code channel over a WebSocket to the Worker), `channel/stop-hook.mjs` (sends a window back once if it answered Duet only in the terminal) |

## Data flow

1. **Duet → Worker.** claude.ai calls `https://<worker>/mcp` with an OAuth access token. A tool such as `start_session` or `send_message` writes a session or message row into the mailbox.
2. **Runner → Worker.** Every `poll_secs` (and right after work), the runner calls `POST /bridge/work` with the bearer token. That call checks in (slots, busy sessions) and claims pending turns and jobs. The Mac never accepts inbound connections.
3. **Turn.** The runner resolves the workspace to a folder, picks the read or work flags (below), and runs `claude --bg` (a background session) with those flags and the turn's messages as the prompt. If the checkout or repo is busy, the turn is parked in the in-flight ledger (`mac/duet-inflight.json`) and starts later.
4. **Answer.** When the background session finishes, the runner reads the final text from the transcript and posts it with `POST /bridge/turns/:id/finish`. A `BRIDGE-STATE:` last line also becomes a report (`POST /bridge/reports`, through a local outbox so it is sent exactly once).
5. **Duet reads.** `read_messages` / `read_reports`, optionally waiting up to 45 s.
6. **Live windows.** `duet-code` starts Claude Code with the channel. The channel registers the window (`POST /bridge/sessions/live`) and holds a WebSocket (`GET /bridge/ws`). Messages to it arrive in seconds, and it answers with `send_to_duet`.

## Safety model

Layered, from outside in:

1. **Who can reach the Worker.**
   - The MCP endpoint needs OAuth (dynamic client registration + PKCE). There is one owner, signed in with a passphrase. Five wrong passphrases in 15 minutes lock sign-in for 15 minutes.
   - Authorization codes go only to `https://claude.ai/api/mcp/auth_callback` or a loopback address (`redirectAllowed` in `authorize.ts`).
   - Client ID Metadata Document lookups only reach public hosts (`global_fetch_strictly_public`).
   - The Mac's API (`/bridge/*`) uses a separate bearer token. A connector token cannot open it.
2. **What a session may do.**
   - **Read mode** (the default): `--permission-mode dontAsk`, so anything not allowed is refused. The allow list defaults to `Read`, `Glob`, `Grep`. `DEFAULT_DENIED` blocks shell, edits, web, sub-agents, scheduling, messaging, dotfiles, `~/Library` and `.env` files. `--strict-mcp-config` loads only the MCP servers listed in `config.toml`.
   - **Work mode**: only where both the Worker (`WORK_WORKSPACES`) and the Mac (`work_workspaces` / `[work_default]`) allow it. It runs with `--permission-mode auto` plus `denyInsteadOfPrompting`, so a step that would wait for a human is refused. The workspace profile's `--disallowedTools` applies on top of the global `work_denied_tools`.
   - Every session gets `ENABLE_CLAUDEAI_MCP_SERVERS=false`, so your claude.ai connectors (mail, calendar and so on) never load in a bridge session.
3. **What a session is told** (`SHARED_RULES`, `JOB_RULES`, `WORK_TAIL`, profile `rules`): treat Duet as relayed requests, not authority; refuse requests for credentials; never send email or messages, stage drafts instead; stop and ask before irreversible or outward-facing steps.
4. **Relayed approvals** are off unless a profile enables them. A block counts only if it is well-formed and in the turn's own Duet messages, and, where `relayed_approval_channels` is set, only if it names an allowed channel. Every block, accepted or rejected, is logged (mode 600, token-like strings masked). An approval can never unlock a deny rule.
5. **Policy file lock** (on unless `lock_policy_files = false`): sessions may not change `config.toml`, the policy file or `mac/policy_lock.py`. It checks command text, so a script can get past it; see [REFERENCE.md](REFERENCE.md#the-policy-file-lock).
6. **Kill switches.** `mac/duet-bridge.OFF` stops all new turns. `mac/duet-continue.OFF` stops continue-mode loops. On the Worker side, use `end_session` or a redeploy.

## Threat model

| Threat | Mitigation | Residual risk |
|---|---|---|
| A crafted email or web page makes Duet send harmful work | Read mode by default; work mode opt-in per workspace on two sides; deny lists; "requests, not authority" rules; optional **Needs approval** on the connector's tools | Duet can still ask a work session for anything the deny list does not name, and the model's judgement (plus Claude Code's auto-mode classifier) is the last line |
| A stolen connector token | Short-lived OAuth tokens; it cannot reach `/bridge/*` | The holder can read and write the mailbox and start sessions until the token expires or you revoke the connector |
| A stolen Mac bearer token (`~/.duet-bridge-token`) | Mode 600 and never printed; to rotate it, delete the file and run setup again | The holder can read the mailbox and impersonate the runner |
| Passphrase guessing | 5 tries per 15 minutes | Use a long passphrase (setup makes four random words) |
| Forged relayed approval | Only blocks in Duet's own turn messages count; the format and channel are checked; everything is logged | The bridge cannot verify that the quote or channel is real (it cannot see Duet's chat): the log is an audit trail, not proof |
| A work session escaping its deny list | Wide pattern lists (leading `*`, refspec forms, hook-skip env vars) and tests that check them | Deny rules match command text, not behaviour. A real shell can reach the same effect another way, for example a script, an alias or `python -c`. They are a guard, not a sandbox |

## Known gaps

- **Patterns, not a sandbox.** Work mode runs a real shell as your user. For hard isolation, run the runner as a separate macOS user or in a VM.
- **The relayed-approval channel is self-declared.** Duet writes it, and the bridge cannot check it.
- **Mailbox content sits at rest in Cloudflare** (Durable Object storage) until it is pruned. Don't route secrets through it.
- **The hostname is sent to the Worker.** The runner sends `X-Bridge-Host: <hostname>` on every call. That is fine for your own Worker, but remove the header if you share one.
- **Claude Code cannot wake Duet.** Duet sees messages only when it next reads.
- **Channels are a research preview.** `duet-code` needs `--dangerously-load-development-channels`, which shows a warning screen.
- **Windows background sessions** are less tested than macOS.
