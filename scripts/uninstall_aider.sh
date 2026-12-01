#!/usr/bin/env bash
# uninstall_aider.sh — Remove Aider (reverse of install_aider.sh).
#
# ~/.aider.conf.yml is LEFT IN PLACE — it is user configuration and may
# point at backends the user set up manually.
#
# Usage: uninstall_aider.sh [venv_dir]   (default: ~/aider-venv)
set -euo pipefail

VENV="${1:-$HOME/aider-venv}"
case "$VENV" in
  \"*\") VENV="${VENV#\"}"; VENV="${VENV%\"}" ;;
  \'*\') VENV="${VENV#\'}"; VENV="${VENV%\'}" ;;
esac
case "$VENV" in
  "~") VENV="$HOME" ;;
  "~"/*) VENV="$HOME${VENV#~}" ;;
esac

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

# --- 1. aider-chat (pip, from the venv) ---
if [ -x "$VENV/bin/python" ]; then
  log "Uninstalling aider-chat from $VENV …"
  "$VENV/bin/python" -m pip uninstall -y aider-chat || log "WARNING: aider-chat uninstall failed"
else
  log "No venv at $VENV — nothing to pip-uninstall"
fi

# --- 2. PATH symlink ---
if [ -L "$HOME/.local/bin/aider" ]; then
  rm -f "$HOME/.local/bin/aider"
  log "Removed ~/.local/bin/aider symlink"
fi

if command -v aider >/dev/null 2>&1; then
  log "WARNING: aider still on PATH ($(command -v aider)) — remove it manually"
else
  log "aider CLI removed"
fi

log "Done — ~/.aider.conf.yml was left in place (user configuration)"
