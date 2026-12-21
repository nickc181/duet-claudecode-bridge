# Contributing to duet-claudecode-bridge

Thanks for helping. Keep changes small and focused.

1. Run the tests before you open a pull request:
   ```
   python3 -m pytest -q mac/tests
   cd worker && node --test test/readers.test.mjs && node test/stop-hook.mjs
   ```
   Worker changes: also run `npm run check` and the end-to-end tests (see `docs/SETUP.md#tests`).
2. Tests must not touch launchd, real ports, `~/Library` or a live bridge. Use temp dirs and the throwaway config that `mac/tests/test_bridge.py` sets up.
3. A change to permissions (deny/allow lists, flags, approval rules) needs a test that shows what it blocks and what it still allows.
4. Never commit real config, logs, tokens, hostnames or personal paths. Optional guard:
   ```
   ln -s ../../scripts/check-no-personal-data.sh .git/hooks/pre-commit
   ```
   It reads your own list of terms from `$DUET_SCRUB_PATTERNS` (default `~/.config/duet-bridge-oss/scrub-patterns.txt`), which stays outside the repo.
5. Contributions are under the MIT License (see `LICENSE`).
