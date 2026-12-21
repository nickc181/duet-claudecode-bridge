# Fleet page and cost meter

`mac/fleet.py` is a small local process that shows what the bridge is doing: every session, its state (running,
queued and why, idle, ended), what it has cost, and spend per day, per workspace and per repo. It only reads what the
runner and Claude Code already write. It writes nothing but its own database and log.

## Open the page

```
python3 mac/fleet.py serve          # meter every 60 s, plus the page
open http://127.0.0.1:8791/
```

The page listens on 127.0.0.1 only, so it is reachable from this Mac alone. To keep it running in the background:

```
python3 mac/fleet.py install        # writes ~/Library/LaunchAgents/<label>.plist from
                                    # mac/launchd/com.example.duet-bridge.fleet.plist.template and loads it
python3 mac/fleet.py status         # loaded? page up? how fresh is the meter?
python3 mac/fleet.py uninstall      # unload and remove it
```

The label defaults to `com.example.duet-bridge.fleet`; set `DUET_BRIDGE_FLEET_LABEL` before `install` to use your own.
The plist runs the meter at `Nice` 10 as a background process.

Which runner it watches: `DUET_BRIDGE_CONFIG` (the plist sets it to the config of the checkout you installed from)
wins; else `DUET_BRIDGE_LIVE_DIR`; else this checkout's `mac/` folder. Point it at the checkout the runner actually runs
from, so a stale `config.toml` in another worktree never stands in for the live state.

## What the numbers mean

- **Cost** is the API list price of every call in every transcript (`~/.claude/projects/...`, subagents included),
  counted once per message, plus Claude Code's own per-session totals for side calls that never reach a transcript.
  On a subscription plan this is an "API list-price equivalent", never a bill. Models without a known price are
  counted as unknown, not as zero.
- **Attribution**: a session links to its bridge session through the runner's files; its workspace is the bridge
  session's, else the longest `[workspaces]` folder holding its working directory; its repo is the work turn's repo,
  else the git checkout's main repo (a worktree counts as its repo). Sessions with no bridge link show as "other".
- The first scan backfills every transcript; totals stay hidden until that pass has finished, so you never see a
  partial sum.

## Stop

Each running bridge session has a Stop button. It ends the session at the Worker (the same as Duet ending it), and the
runner stops its turn within about a minute. The button needs the page's own token, so another site cannot press it.

## Files

- `~/Library/Application Support/duet-bridge/meter.db`: the meter (SQLite, safe to delete; the next scan rebuilds it).
- `~/Library/Logs/duet-bridge-fleet.log`: the meter and page log.
