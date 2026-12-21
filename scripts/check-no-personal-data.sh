#!/bin/bash
# check-no-personal-data.sh: fail if any tracked or about-to-be-tracked file contains a term from your private list.
#
#   scripts/check-no-personal-data.sh          scan the working tree (tracked + untracked, not ignored)
#   scripts/check-no-personal-data.sh --staged scan only what is staged (use this as a pre-commit hook)
#   scripts/check-no-personal-data.sh -v       also print the matching lines (they hold the terms: local use only)
#
# The list lives OUTSIDE the repository so the terms themselves are never committed:
#   $DUET_SCRUB_PATTERNS, default ~/.config/duet-bridge-oss/scrub-patterns.txt
#   one fixed string per line, matched case-insensitively; blank lines and lines starting with # are ignored.
#
# Optional pre-commit hook (per clone, nothing global):
#   printf '#!/bin/sh\nexec scripts/check-no-personal-data.sh --staged\n' > .git/hooks/pre-commit && chmod +x .git/hooks/pre-commit
set -euo pipefail

PATTERNS="${DUET_SCRUB_PATTERNS:-$HOME/.config/duet-bridge-oss/scrub-patterns.txt}"
MODE=tree
VERBOSE=0
for a in "$@"; do
  case "$a" in
    --staged) MODE=staged ;;
    -v) VERBOSE=1 ;;
    *) echo "usage: $0 [--staged] [-v]" >&2; exit 2 ;;
  esac
done

if [ ! -f "$PATTERNS" ]; then
  echo "check-no-personal-data: no pattern file at $PATTERNS (set DUET_SCRUB_PATTERNS). Nothing checked." >&2
  exit 0
fi

cd "$(git rev-parse --show-toplevel)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
grep -v -e '^[[:space:]]*#' -e '^[[:space:]]*$' "$PATTERNS" > "$TMP/patterns" || true
if [ ! -s "$TMP/patterns" ]; then
  echo "check-no-personal-data: $PATTERNS has no patterns. Nothing checked." >&2
  exit 0
fi

check_file() {  # $1 = path shown, stdin = content
  local out
  if out="$(grep -n -i -F -f "$TMP/patterns" -a)"; then
    echo x >> "$TMP/hits"   # a file, because check_file runs in a pipeline subshell
    if [ "$VERBOSE" = 1 ]; then
      printf '%s\n' "$out" | sed "s#^#$1:#"
    else
      printf '%s\n' "$out" | cut -d: -f1 | sed "s#^#$1:#; s#\$#: matches a private term (run with -v to see it)#"
    fi
  fi
  return 0
}

# File names count too (a path can name a project).
if [ "$MODE" = staged ]; then
  git diff --cached --name-only --diff-filter=ACMR -z > "$TMP/files"
else
  git ls-files -co --exclude-standard -z > "$TMP/files"
fi
tr '\0' '\n' < "$TMP/files" | check_file "(file names)"

while IFS= read -r -d '' f; do
  if [ "$MODE" = staged ]; then
    git show ":$f" 2>/dev/null | check_file "$f"
  elif [ -f "$f" ]; then
    check_file "$f" < "$f"
  fi
done < "$TMP/files"

hits=$( [ -f "$TMP/hits" ] && wc -l < "$TMP/hits" | tr -d " " || echo 0 )
if [ "$hits" -gt 0 ]; then
  echo "check-no-personal-data: $hits file(s) contain private terms from $PATTERNS." >&2
  exit 1
fi
echo "check-no-personal-data: clean ($(wc -l < "$TMP/patterns" | tr -d ' ') patterns, mode: $MODE)."
