#!/usr/bin/env bash
# LLM-Manager: uninstall llama.cpp (the in-UI installer's reverse).
#
# Removes the ~/llama.cpp checkout (build + install prefix) and the
# ~/.local/bin symlinks. Models (GGUF files in the model homes) are NEVER
# touched. A manually docker-installed ggml/llama.cpp image is left alone —
# remove it with `docker rmi` if you want it gone.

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
[ -n "$DIR" ] || DIR="$HOME/llama.cpp"

log "=== llama.cpp uninstall (target: $DIR) ==="

# Symlinks: only the ones pointing INTO this install dir.
for b in llama-server llama-cli llama-bench llama-quantize; do
  L="$HOME/.local/bin/$b"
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
done

if [ -d "$DIR" ]; then
  rm -rf "$DIR"
  log "removed $DIR"
else
  log "$DIR not present — nothing to remove"
fi

log "=== llama.cpp uninstalled (models untouched) ==="
