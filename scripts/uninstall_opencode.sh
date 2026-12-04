#!/usr/bin/env bash
# uninstall_opencode.sh — Remove OpenCode (reverse of install_opencode.sh).
#
# ~/.config/opencode + ~/.local/share/opencode are LEFT IN PLACE — user
# configuration and session history.
#
# Usage: uninstall_opencode.sh
set -euo pipefail

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

NPM="$(command -v npm || true)"
if [ -z "$NPM" ]; then
  log "npm not found — skipping OpenCode removal"
else
  log "Uninstalling OpenCode (npm -g)…"
  "$NPM" uninstall -g opencode-ai >/dev/null 2>&1 || true
  if [ -d "$HOME/.npm-global" ]; then
    "$NPM" uninstall -g --prefix "$HOME/.npm-global" opencode-ai >/dev/null 2>&1 || true
  fi
  if command -v opencode >/dev/null 2>&1; then
    log "WARNING: opencode still on PATH ($(command -v opencode)) — remove it manually"
  else
    log "OpenCode removed"
  fi
fi

log "Done — OpenCode config/sessions were left in place (user configuration)"
