#!/usr/bin/env bash
# uninstall_openhands.sh — Remove OpenHands Agent Canvas (reverse of install).
#
# ~/.openhands/ and the canvas state dirs are LEFT IN PLACE — config,
# conversation history and stored secrets (user data).
#
# Usage: uninstall_openhands.sh
set -euo pipefail

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

NPM="$(command -v npm || true)"
if [ -z "$NPM" ]; then
  log "npm not found — skipping Agent Canvas removal"
else
  log "Uninstalling Agent Canvas (npm -g)…"
  "$NPM" uninstall -g @openhands/agent-canvas >/dev/null 2>&1 || true
  if [ -d "$HOME/.npm-global" ]; then
    "$NPM" uninstall -g --prefix "$HOME/.npm-global" @openhands/agent-canvas >/dev/null 2>&1 || true
  fi
  if command -v agent-canvas >/dev/null 2>&1; then
    log "WARNING: agent-canvas still on PATH ($(command -v agent-canvas)) — remove it manually"
  else
    log "Agent Canvas removed"
  fi
fi

log "Done — ~/.openhands/ and canvas state were left in place (user configuration)"
