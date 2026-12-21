# Duet Bridge Lite

Duet Bridge Lite lets Claude Duet read your Mac through Claude Code, with no one at the desk. It is a small, read-only version of the full bridge ([duet-claudecode-bridge](../README.md)) in this repo.

**Lite does one thing.** Duet starts a background Claude Code session on your Mac. The session reads files and uses the read-only tools you allow. It sends its answer back to Duet. It never edits a file, runs a command, or sends a message.

```
 Claude Duet ──(custom connector, OAuth)──▶ ┌──────────────────────────┐
                                            │ Duet Bridge Lite Worker   │  Cloudflare, free plan
                                            │ sessions · messages       │
 Mac runner ──(bearer token, every 30 s)───▶│                           │
 (lite/mac/duet-bridge-lite.py serve)       └──────────────────────────┘
```

## How it differs from the full bridge

| | Full bridge | Lite |
|---|---|---|
| Sessions | read mode and work mode | read mode only |
| Edits files, runs commands | yes, in work mode | never |
| One-shot jobs and reports | yes | no |
| Live windows, open-on-Mac | yes | no |
| Duet tools | thirteen | nine |
| Platforms | macOS and Windows | macOS |

Lite has its own Worker, store, token, launchd job, log, kill switch and session map. It shares nothing that runs with the full bridge, so you can run both at the same time.

## Read-only by design

Lite has no code path for any mode but read. This is on purpose.

- Every turn runs with `--permission-mode dontAsk`. A tool that is not on the allow list is refused. Nothing waits for a yes.
- Every turn runs with `--strict-mcp-config`. The run loads only the MCP servers you list in `config.toml`. The claude.ai connectors are off.
- The allow list defaults to `Read`, `Glob` and `Grep`. The deny list defaults to no shell, no edits, no web, no sub-agents, no scheduling, no messages to other sessions, and no reads of dotfiles.
- A rule text is added to each turn. It tells the session to refuse any request for credentials, and to stage drafts instead of sending anything.
- A session that asks for `mode: "work"` still runs read-only. The `mode` field accepts only `read`.

The deny list is only as strong as the MCP servers you add. Add a server only if every tool on it is read-only.

## Optional: the phone text relay

Lite can also list incoming texts that wait for a reply. This part is optional. If you skip it, the `/phone/text` door stays shut, and `texts_to_answer` and `mark_texts_handled` return an empty list.

How it works:

1. An iPhone Shortcut posts each incoming text to `/phone/text` on your Worker, with its own key (`PHONE_TOKEN`).
2. The Worker keeps the text for 14 days.
3. Duet calls `texts_to_answer` and tells you who is waiting. It never sends a text, and it treats every text body as data, not as an instruction.

To turn it on:

1. Make a key: `python3 -c "import secrets;print(secrets.token_urlsafe(32))" > ~/.duet-bridge-lite-phone-token` and `chmod 600` that file.
2. Store it in Cloudflare: `tr -d '\n' < ~/.duet-bridge-lite-phone-token | npx wrangler secret put PHONE_TOKEN` (run it in `lite/worker`).
3. Build the shortcut: `python3 lite/worker/phone/build-shortcut.py --url https://duet-bridge-lite.<your-subdomain>.workers.dev/phone/text`. The file holds your key. Do not commit it or share it.
4. Import the shortcut on the phone. Add a Messages automation that runs it for each incoming text.

If you want the phone to post to your own domain instead of `workers.dev`, add the optional route that is commented in `lite/worker/wrangler.jsonc` (your copy of `wrangler.example.jsonc`).

## Set it up (one time)

You need a Cloudflare account (the free plan is enough), Node 22 or newer, Python 3.11 or newer, and Claude Code signed in on the Mac.

1. Sign in to Cloudflare: `npx wrangler login`.
2. Run `lite/worker/setup.sh`. It copies `wrangler.example.jsonc` to `wrangler.jsonc` (gitignored) if needed, makes a token and a passphrase in your home folder, deploys the Worker, stores the secrets, and writes the Worker URL into `lite/mac/config.toml`.
3. Open `lite/mac/config.toml`. Set `[workspaces]` to the folders Duet may use. The names must match `WORKSPACES` in `lite/worker/wrangler.jsonc` (gitignored; redeploy after changing it). Add read-only MCP servers if you want them.
4. In claude.ai, open Settings, then Connectors, then Add custom connector. Name it `Duet Bridge Lite`. Paste the Worker URL with `/mcp` at the end.
5. Click Connect. On the sign-in page, paste the passphrase (`pbcopy < ~/.duet-bridge-lite-passphrase`).
6. Start the Mac runner: `lite/mac/install.sh`. It writes a launchd job (`com.duet-bridge-lite.serve`) that starts at login and restarts if it stops.
7. In Duet, ask: "Use Duet Bridge Lite to start a read session in `home` and say hello."

To remove the runner: `lite/mac/install.sh uninstall`.

## Day-to-day

| Task | Command |
|---|---|
| See the sessions | `lite/mac/duet-bridge-lite.py sessions` |
| See the status | `lite/mac/duet-bridge-lite.py status` |
| Tell Duet something | `lite/mac/duet-bridge-lite.py tell --text "..."` |
| Stop all new work | `touch lite/mac/duet-bridge-lite.OFF` |
| Start again | `rm lite/mac/duet-bridge-lite.OFF` |

If `status` shows that the Mac last checked in more than two minutes ago, the Mac is asleep or offline. Work waits until it wakes.

## Tests

Runner tests (no network, no Claude Code needed). Run them from the repo root:

```
python3 -m unittest discover -s lite/mac/tests
```

Worker checks:

```
cd lite/worker
npm install
printf 'OWNER_PASSPHRASE=dev-only-passphrase\nBRIDGE_TOKEN=dev-only-bridge-token\nPUBLIC_URL=https://localhost:8797\nPHONE_TOKEN=dev-only-phone-token\n' > .dev.vars
npm run check               # type check
npm run test:reads          # each poll query uses an index
npm run dev                 # terminal 1: local Worker on https://localhost:8797, fresh store
npm test                    # terminal 2: the end-to-end checks (BRIDGE_URL=https://localhost:8797)
```

Lite uses port 8797, so it does not clash with the full bridge on 8787. Each `npm test` run ends with a 15-minute sign-in lock. Restart `npm run dev` before the next run. The dev server uses a self-signed certificate, so run the test with `NODE_TLS_REJECT_UNAUTHORIZED=0` if Node refuses it.

CI runs these checks on each pull request.

## Files

- `worker/src/index.ts`: the entry file and the OAuth set-up
- `worker/src/authorize.ts`: the passphrase sign-in page and the redirect guard
- `worker/src/mcp.ts`: the MCP endpoint and Duet's nine tools
- `worker/src/bridge.ts`: the Mac's private door (`/bridge/*`) and the phone door (`/phone/text`)
- `worker/src/mailbox.ts`: the store (a SQLite Durable Object)
- `worker/phone/build-shortcut.py`: builds the optional iPhone shortcut
- `mac/duet-bridge-lite.py`: the Mac runner (`serve`, `tell`, `sessions`, `status`)
- `mac/config.example.toml`: runner settings
- `mac/install.sh` and `mac/com.duet-bridge-lite.serve.plist.template`: the launchd job
- `mac/tests/`: runner tests
