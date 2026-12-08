#!/usr/bin/env bash
# Bump VERSION the safe way: increments the patch number AND stamps today's
# date on line 2.  Plain `echo 0.5.x > VERSION` silently drops the date line,
# which kills the date shown under the sidebar footer (the updater's own
# _bump_version in app.py does this correctly; this script matches it).
#   usage: scripts/bump_version.sh commit   # bump + git add VERSION
set -euo pipefail
cd "$(dirname "$0")/.."
line1=$(head -1 VERSION | tr -d '[:space:]')
base=${line1%.*}; patch=${line1##*.}
if ! [[ "$patch" =~ ^[0-9]+$ ]]; then
  echo "VERSION line 1 is not X.Y.N: '$line1'" >&2; exit 1
fi
new="$base.$((patch + 1))"
printf '%s\n%s\n' "$new" "$(date +%F)" > VERSION
echo "VERSION: $line1 -> $new ($(date +%F))"
if [[ "${1:-}" == "commit" ]]; then
  git add VERSION
  echo "staged VERSION"
fi
