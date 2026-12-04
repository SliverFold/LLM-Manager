#!/usr/bin/env bash
# uninstall_openclaw.sh — Remove OpenClaw (reverse of install_openclaw.sh).
#
# ~/.openclaw/ is LEFT IN PLACE — config, gateway token, agent workspace and
# chat history (user data). Remove it manually if you really want a clean slate.
#
# Usage: uninstall_openclaw.sh
set -euo pipefail

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

# Stop the gateway first if it is running (best-effort).
if command -v openclaw >/dev/null 2>&1; then
  openclaw gateway stop >/dev/null 2>&1 || true
elif [ -x "$HOME/.npm-global/bin/openclaw" ]; then
  "$HOME/.npm-global/bin/openclaw" gateway stop >/dev/null 2>&1 || true
fi

NPM="$(command -v npm || true)"
if [ -z "$NPM" ]; then
  log "npm not found — skipping OpenClaw removal"
else
  log "Uninstalling OpenClaw (npm -g)…"
  "$NPM" uninstall -g openclaw >/dev/null 2>&1 || true
  if [ -d "$HOME/.npm-global" ]; then
    "$NPM" uninstall -g --prefix "$HOME/.npm-global" openclaw >/dev/null 2>&1 || true
  fi
  if command -v openclaw >/dev/null 2>&1; then
    log "WARNING: openclaw still on PATH ($(command -v openclaw)) — remove it manually"
  else
    log "OpenClaw removed"
  fi
fi

log "Done — ~/.openclaw/ was left in place (config + agent workspace)"
