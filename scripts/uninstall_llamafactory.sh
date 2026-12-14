#!/usr/bin/env bash
# Uninstall LLaMA-Factory (checkout + venv).
# ~/train (datasets, adapters, runs) is user data and is left untouched.
set -uo pipefail
DIR="${1:-$HOME/llama-factory}"
log() { printf '%s\n' "$*"; }
case "$DIR" in
  "$HOME/llama-factory"|*/llama-factory) ;;
  *) log "ERROR: refusing to remove unexpected path: $DIR"; exit 2 ;;
esac
log "== removing $DIR (checkout + venv)"
rm -rf "$DIR"
rm -rf "$HOME/.cache/llamafactory" 2>/dev/null
log "DONE: LLaMA-Factory removed. Datasets/adapters in ~/train were kept."
