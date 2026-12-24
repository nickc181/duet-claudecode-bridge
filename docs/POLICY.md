# Writing a policy

A policy file holds every rule that decides what a bridge session may do: the read-mode tool lists, the work-mode
profile every workspace gets, each workspace's special case, and relayed approval. It is optional. Without it the
runner reads the same rules from `config.toml` blocks, exactly as before.

## Switch it on

1. Copy the example: `cp mac/policy.example.toml mac/policy.toml` (gitignored; on Windows, next to `windows/config.toml`).
2. Edit it (shape below), or import your current `config.toml` blocks instead:
   `mac/tools/duet-policy import --out mac/policy.toml`. Comment lines above a group of rules become named groups.
3. Write a config without the rule blocks: `mac/tools/duet-policy stage-config --out /tmp/config.staged.toml`. It keeps
   every other line byte for byte, adds `policy_file = "policy.toml"`, and checks that the staged config plus the policy
   gives the same flags as your current config. Review it, then put it in place of `config.toml`.
4. Restart the runner.

Rolling back is removing the `policy_file` line and putting the rule blocks back (keep the old `config.toml`).

The runner fails closed: if `policy_file` is set and the file is missing, does not parse, has an unknown key, drops a
rule that is not there, or `config.toml` still sets a rule key, the runner stops at start with the reason. It never runs
on half a policy.

## Shape

```toml
version = 1

[default]                     # work_workspaces, work_denied_tools
[default.read]                # allowed_tools, denied_tools (read mode; unset denied_tools = the built-in list)
[default.work]                # allowed_tools, path, env, work_rules, rules
[default.work.denied_tools]   # named groups of deny rules, concatenated in file order
git_history = ["Bash(git*reset*--hard*)", "Bash(git clean*)"]
[default.approval]            # relayed (bool), channels (list), mode, public_keys

[workspace.<name>.read]       # allowed_tools, denied_tools, path, env, rules
[workspace.<name>.work]       # allowed_tools / denied_tools (replace the default's), drop, add, allow_add,
                              # path, env, work_rules, rules, repo_work_max
[workspace.<name>.approval]   # relayed, channels, mode, keys
```

- Every rule list may be a plain list or a table of named groups.
- `drop` removes default deny rules; `"group:<name>"` drops a whole group of `[default.work.denied_tools]`.
- `add` appends deny rules, `allow_add` appends allow rules. A deny rule always wins over an allow rule.
- `path = [...]` becomes `env.PATH` (joined with `:`, or `;` on Windows), placed first in `env`.
- A workspace key replaces the default's; then `drop` removes and `add` / `allow_add` append.

The example defines a `[default]` and two sample special cases: `trusted` loosens the default for a repo you trust
more, `sandboxed` tightens it (production tools denied, one wrapper allowed, approvals from one channel only).
`mac/tests/work_overrides.toml` is the same rule set written as `config.toml` blocks, and the tests prove both compile
to identical flags.

## Check a change

```
mac/tools/duet-policy lint                                  # unknown drops (error), duplicates, allows a deny always beats
mac/tools/duet-policy diff                                  # flags from config.toml blocks vs from the policy, per workspace
mac/tools/duet-policy explain <ws> 'git push origin main'   # which rule decides one call, and why
mac/tools/duet-policy test                                  # your expected verdicts (mac/policy-fixtures.toml)
```

`explain` and `test` model Claude Code's rule matching (`mac/policy_match.py`). They are advisory: they do not model
the auto-mode classifier, which decides anything no rule names in work mode. Write fixtures by hand, stating what you
decided, and never regenerate them from the policy. `mac/policy-fixtures.example.toml` shows the format for the
example policy:

```toml
case = [
  { ws = "trusted", call = "git push origin main", expect = "allow" },
  { ws = "sandboxed", call = "aws s3 ls", expect = "deny" },
  { ws = "example", mode = "read", call = "WebFetch", expect = "deny" },
]
```

`expect` is `deny` (a deny rule matches), `allow` (an allow rule matches and no deny does) or `unlisted` (no rule: the
classifier decides in work mode; read mode refuses it).

Sessions may read the policy file but not change it, and no rule in the policy can lift that; see [the policy file lock](REFERENCE.md#the-policy-file-lock).

Signed approvals have their own settings in `[default.approval]`; see [SIGNED-APPROVALS.md](SIGNED-APPROVALS.md).
