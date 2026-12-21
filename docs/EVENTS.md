# Event triggers

Event triggers turn things that happen outside a turn into a report for Duet, or into a wake for an open session:
a CI run failed or recovered, a pull request was merged, a run ledger shows the same failure several times in a row,
or a workspace's bridge turns keep failing the same way. They are off until you add `events.toml`.

## Switch it on

```
cp mac/events.example.toml mac/events.toml        # gitignored; next to config.toml
python3 mac/duet-bridge.py events --once --dry-run --since 24h   # what it would do, sends nothing
python3 mac/duet-bridge.py events --status                       # what it has seen so far
```

The serve loop re-reads `events.toml` on every tick (every `interval_secs`, 300 by default), so no restart is needed.
Kill switch: create `duet-events.OFF` next to `config.toml`; nothing is polled or sent until you remove it.

## Sources

Each source uses what the Mac already has. No webhook, no new secret, no Worker change.

| Source | Reads | Events |
|---|---|---|
| `github_runs` | `gh run list` per repo (the logged-in gh CLI, read-only commands only) | `ci_failed`, `ci_recovered` |
| `github_merged_prs` | `gh pr list --state merged` per repo | `pr_merged` |
| `runs_logs` | append-only ledgers with lines `<timestamp> end gate=<gate> commit=<commit>` | `repeated_failure`, `streak_recovered` |
| `turns` | `duet-turns.jsonl`, one line per finished bridge turn (the runner writes it) | `repeated_failure` |

By default the GitHub sources watch the GitHub origin of every folder under `[workspaces]`. The first poll of a repo
only remembers what is there, so you never get a flood of old events. Every event is handled once.

## Rules

The first `[[rules]]` entry that matches an event decides; with no rules at all, every event is reported.

```toml
[[rules]]
event = "ci_failed"
branch = "duet/ses-*"          # a branch a bridge session made
action = "wake"
target = "branch_owner"        # the session whose id is in the branch name
cooldown_secs = 3600

[[rules]]
event = ["ci_failed", "ci_recovered"]
repo = "example-org/*"
action = "report"
cooldown_secs = 1800
```

- Match keys (globs, or lists of globs): `event`, `repo`, `branch`, `workflow`, `source`, `name`.
- `action`: `report` (to Duet's mailbox, sender `bridge-events`), `wake` or `ignore`.
- `target` for a wake: `branch_owner`, `event_session` (for turn streaks, the session of the last turn) or an explicit
  session id. The session must be open and have run a turn on this Mac; otherwise the event is reported instead.
- `cooldown_secs`: after a rule fires for a subject (event type, repo or name, workflow, branch), that subject stays
  quiet this long.

A wake is queued like a continue-mode auto-turn: quiet hours (22:00 to 08:00 in the configured `timezone`) hold it,
the daily cap and `duet-continue.OFF` apply, and it never replaces a turn that is running or a step Duet asked for.
Every wake brief ends with a guardrail: investigate and report back; do not merge, push to main, or rerun or dispatch
any workflow.

Limits on top of the rules: `max_reports_per_hour` (extra events are dropped, with one summary report the next hour)
and `max_wakes_per_day` (an extra wake becomes a report). `mac/events.example.toml` documents every key.
