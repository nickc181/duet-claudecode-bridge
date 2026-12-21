# Security

## Reporting a vulnerability

Please report security issues privately through GitHub's private vulnerability reporting for this repository: open the **Security** tab and click **Report a vulnerability**. Do not open a public issue, and do not send reports by email. Include steps to reproduce and the affected component (Worker, runner, channel).

## Supported versions

Only the latest `main` gets security fixes. Upstream's SECURITY.md was GitHub's unfilled template (placeholder version table), so its content is not carried over; this file replaces it.

## Scope

The parts that matter most:

- Worker sign-in and authorization (`worker/src/authorize.ts`, `worker/src/index.ts`): redirect guard, passphrase lock-out, token separation between `/mcp` and `/bridge/*`.
- The runner's permission flags (`mac/bridge_common.py`: `read_only_flags`, `work_flags`, `DEFAULT_DENIED`) and the deny lists in `mac/tests/work_overrides.toml`.
- Relayed approvals (`mac/bridge_approval.py`).

Deny rules match command text and are documented as a guard, not a sandbox (see `docs/ARCHITECTURE.md`, "Known gaps"). A bypass that defeats a listed rule for its stated purpose is in scope.

## Handling secrets

- Secrets never go in the repository. `worker/wrangler.jsonc`, `mac/config.toml`, `windows/config.toml` and `.dev.vars` are gitignored. Only the `*.example.*` templates are tracked.
- The bearer token and passphrase live in `~/.duet-bridge-token` and `~/.duet-bridge-passphrase` (mode 600) and in Cloudflare secrets.
- `scripts/check-no-personal-data.sh` can run as a pre-commit hook to stop personal terms you list locally from being committed.
