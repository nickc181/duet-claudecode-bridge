# Signed approvals

Relayed approval lets Duet forward your approval to a work turn. By default (`mode = "text"`) that is an
`OWNER-APPROVAL` text block in Duet's message: the runner logs it and tells the session it counts, but it cannot prove
the block came from Duet rather than from text the session read somewhere. Signed approvals close that gap. They are
off until you set them up on both sides.

## How it works

1. Duet calls `start_session` or `send_message` with an `approval` argument: the id of your message that approved,
   the action, your verbatim words, optionally a channel and up to 10 exact `scope` rules (`Bash(gh pr create)`).
2. The Worker signs a token with its Ed25519 private key (a Worker secret) over this session's id, this message's id,
   the workspace, the action, a SHA-256 of the quote, the scope, a 30-minute expiry and a random nonce.
3. The token reaches the Mac only as fields of the claimed message (`approval_token`, `approval_quote`), never in the
   message body, so nothing a session reads in a file, a web page or an email can be one.
4. The runner (`mac/bridge_signed_approval.py`, stdlib only) verifies it with the public keys in your policy: signature,
   key id, workspace, session, message, channel, quote hash, time window, single use (a file-locked nonce store), and
   that no deny rule matches any scope rule. A token that fails any check is refused whole and logged with the reason.
5. A verified token's scope rules are added to `--allowedTools` for that turn only, never to the session's profile and
   never on automatic turns. Deny rules still win.

Every accept and reject goes to the relayed-approvals log (`kind: "signed"`). The Worker tells Duet only which token
its approval became (key id, nonce, expiry), never the token.

## Modes

Set per policy in `[default.approval]`, or per workspace in `[workspace.<ws>.approval]`:

| mode | What counts |
|---|---|
| `text` (default) | `OWNER-APPROVAL` text blocks only; tokens are logged as rejected |
| `signed` | verified tokens only; text blocks are logged as rejected |
| `both` | either; the turn's prompt marks which kind each one was |

Use `mode = "signed"` wherever Duet forwards outside text (mail, web pages, issues) to a work session: putting such text
in a code fence or a quote does not make it safe, because a hostile text can close the fence and write its own block.

## Set it up

Worker side (in `worker/`):

```
# make an Ed25519 key (PKCS8, base64) and keep it out of the repo:
node -e 'const {privateKey}=require("node:crypto").generateKeyPairSync("ed25519");process.stdout.write(privateKey.export({format:"der",type:"pkcs8"}).toString("base64"))' > ~/approval-key.b64
chmod 600 ~/approval-key.b64
npx wrangler secret put APPROVAL_SIGNING_KEY < ~/approval-key.b64
# set the key id as a var in worker/wrangler.jsonc: "APPROVAL_KID": "main-2026"
npm run approval:pubkey -- ~/approval-key.b64   # prints the public key for the Mac
npm run deploy
```

Without `APPROVAL_SIGNING_KEY` and `APPROVAL_KID`, the Worker refuses any call that carries an approval and queues
nothing; calls without one work as before.

Mac side, in your `mac/policy.toml` (see [POLICY.md](POLICY.md)):

```toml
[default.approval]
relayed = true
mode = "both"                                  # or "signed"
public_keys = { "main-2026" = "<the printed public key>" }

[workspace.sandboxed.approval]
keys = ["main-2026"]                           # optional: narrow the trusted keys for one workspace
```

`mode = "both"` is a safe first step: signed approvals count, and text blocks still work as a fallback. If you keep
your rules in `config.toml` instead, `duet-policy import` carries `mode`, `public_keys` and a workspace's `keys` into
the policy it writes.

Check a token offline before you rely on it: `mac/tools/duet-policy explain <ws> --approval token.json` prints what it
would unlock or why it is refused, without using its nonce.

## Testing

`npm run approval:testkey` puts a throwaway key with kid `test-throwaway` into `worker/.dev.vars` for local
`wrangler dev` runs. The runner refuses that kid unless `DUET_BRIDGE_TEST=1`, so a test key can never approve a real
turn. The fixtures in `mac/tests/fixtures/` are signed with throwaway keys whose private halves were discarded.

## Token format (v1)

```
token   = b64url(payload) + "." + b64url(signature)          (base64url, no padding)
sig     = Ed25519 over the ASCII bytes "duet-approval-v1." + b64url(payload)
payload = JSON with exactly: v (1), kid, ws, sid, mid, src (Duet's id of the chat message, cmsg_ and 10-80 letters or digits), ch (string or null),
          act (<= 500 chars), qh (hex SHA-256 of the quote), scope (0-10 exact rules), iat, exp (exp - iat <= 1800),
          nonce (16 random bytes)
```
