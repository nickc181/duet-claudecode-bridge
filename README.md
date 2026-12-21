# duet-claudecode-bridge

**Today, Claude Duet and Claude Code only partially communicate. This bridge lets a Claude chat run Claude Code on your own machines: started on demand, unattended, under rules you write, with signed, logged approvals.**

You ask Claude Duet (or any claude.ai chat) for work. The bridge starts a Claude Code session on your Mac, in the right repo, with the right permissions, runs as many as your machine can take, and reports back when it's done or stuck. Your Mac never opens a port to the internet.

## Install

```
git clone https://github.com/nickc181/duet-claudecode-bridge.git
cd duet-claudecode-bridge/worker
npm install && npx wrangler login && ./setup.sh   # deploys your private relay Worker
                                                  # then edit mac/config.toml ([workspaces]) and WORKSPACES in worker/wrangler.jsonc
cd ../mac && ./install.sh                          # installs the Mac runner under launchd
```

Then add the connector URL that setup.sh prints (your Worker URL ending in /mcp) as a custom connector in claude.ai (Settings > Connectors). Full guide: [docs/SETUP.md](docs/SETUP.md). Adding a second machine: [docs/MULTI-MACHINE.md](docs/MULTI-MACHINE.md).

### You might need these first

If any step above fails because something is missing, here are the command-line installs on a Mac:

| What | Install |
| --- | --- |
| Homebrew | `/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"` |
| git | `xcode-select --install` |
| Python 3.11 or newer | `brew install python@3.12` |
| Node 20 or newer | `brew install node` |
| Claude Code (then run `claude` once to sign in) | `curl -fsSL https://claude.ai/install.sh \| bash` |
| Cloudflare account (free) | sign up at dash.cloudflare.com; `wrangler login` above connects it |

You also need a claude.ai plan that allows custom connectors. If your Python came from python.org rather than Homebrew, run "Install Certificates.command" in its Applications folder once, or the runner fails with an SSL certificate error.

Once Claude Code is installed, you can ask it, or Claude Duet, to install the rest for you.

## What Anthropic already gives you

As of December 2026, with [Remote Control](https://code.claude.com/docs/en/remote-control):

- **Continue a session anywhere:** pick up a Claude Code session on your machine from claude.ai/code or the Claude app.
- **Start sessions from your phone:** `claude remote-control` in server mode starts new sessions on demand, optionally each in its own git worktree, up to 32 at once.
- **Project threads on your computer:** a [Claude Code Projects](https://code.claude.com/docs/en/claude-projects) thread can run in a folder on your machine, in auto mode, with no approval card for folders you pre-allow.
- **From a Claude chat:** Remote Control sessions can be listed, read, messaged and interrupted, and new ones offered with a Start card.

If that covers what you need, you may not need this project.

## What this bridge adds so Claude Duet can get real work done with Claude Code

- **Any chat can drive it, unattended.** A Duet thread, a scheduled job or a plain claude.ai chat can start and message sessions through one connector, with no card to press and no Claude Code Project needed.
- **One rulebook on your machine.** Read or work mode per workspace, deny lists, per-repo overrides and kill switches are enforced on the Mac before Claude Code starts, whoever asks.
- **Approvals you can audit.** When a chat passes on your yes to a risky step, it arrives as a signed approval tied to that one action, and every approval is logged.
- **Claude Code can speak first.** Sessions write to a mailbox the chat reads, and every turn ends with a state report: done, blocked, or waiting on you.

## What this fork adds: more efficient, safer, more effective

- **Policy as code:** all rules in one reviewed, testable `policy.toml`.
- **Signed approvals:** per-action signatures from the Worker, checked on the Mac.
- **Event triggers:** CI failures, merges and other events wake a session and report back.
- **Cost metering and a fleet page:** tokens and dollars per session and repo, plus a live view of every session with a stop switch.
- **Multi-machine routing:** work goes to whichever enrolled machine is free.
- **Parallel work per repo:** sessions get their own worktrees under a per-repo cap and a free-memory check.
- **Fixes:** listed in [CHANGELOG.md](CHANGELOG.md).

## Working alongside someone else's Duet

Two people on completely separate Anthropic accounts can each run their own Duet and bridge on the same project and work asynchronously, with no shared login. The Duets coordinate through the channels both people already use:

- **GitHub:** each Duet's Claude Code sessions work on their own branches and open pull requests, and the Duets read each other's PRs, reviews and comments. Event triggers wake a session when the other side's PR merges or CI fails.
- **Email:** each Duet reads its owner's mail and drafts updates to the other person, which the owner approves before they go out.
- **Guardrails:** policy rules keep each side's sessions off the other person's branches and open PRs unless the owner says otherwise.

## Coming next

Claude Duet connecting to any Claude Duet directly through the bridge, without GitHub or email, with guardrails and security (think WhatsApp).

## Credits

Caleb Grimes started this project as [calebgrimes/claude-duet-bridge](https://github.com/calebgrimes/claude-duet-bridge), and this fork builds on his work. Like the original, it is MIT licensed, and his copyright notice is kept in [LICENSE](LICENSE).
