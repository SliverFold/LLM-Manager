#!/usr/bin/env bash
# LLM-Manager: uninstall Ollama (the in-UI installer's reverse).
#
# Removes the ~/ollama install dir and the ~/.local/bin symlink.
# Pulled models live in ~/.ollama (a DIFFERENT dir) and are NEVER touched.
# A system-wide Ollama (official script / docker) is left alone.

set -euo pipefail

log() { echo "[$(date '+%H:%M:%S')] $*"; }

DIR=""
for a in "$@"; do
  case "$a" in
    \"*\") a="${a:1:${#a}-2}" ;;
    \'*\') a="${a:1:${#a}-2}" ;;
  esac
  case "$a" in
    "~"*) a="$HOME${a:1}" ;;
  esac
  DIR="$a"
done
[ -n "$DIR" ] || DIR="$HOME/ollama"

log "=== Ollama uninstall (target: $DIR) ==="

L="$HOME/.local/bin/ollama"
if [ -L "$L" ]; then
  TGT="$(readlink -f "$L" 2>/dev/null || true)"
  case "$TGT" in
    "$DIR"/*)
      rm -f "$L"
      log "removed link $L"
      ;;
    *)
      log "keeping $L (points to $TGT — not this install)"
      ;;
  esac
fi

if [ -d "$DIR" ]; then
  rm -rf "$DIR"
  log "removed $DIR"
else
  log "$DIR not present — nothing to remove"
fi

log "=== Ollama uninstalled (models in ~/.ollama untouched) ==="
