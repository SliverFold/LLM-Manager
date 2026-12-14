#!/usr/bin/env bash
# Uninstall the Training Center backend (checkout + Studio venv).
# ~/train (datasets, adapters, runs) is user data and is left untouched.
set -uo pipefail
DIR="${1:-$HOME/unsloth}"
log() { printf '%s\n' "$*"; }
case "$DIR" in
  "$HOME/unsloth"|*/unsloth) ;;
  *) log "ERROR: refusing to remove unexpected path: $DIR"; exit 2 ;;
esac
log "== removing $DIR (checkout + Studio venv)"
rm -rf "$DIR"
log "DONE: backend removed. Datasets/adapters in ~/train were kept."
