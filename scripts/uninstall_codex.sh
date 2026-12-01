#!/usr/bin/env bash
# uninstall_codex.sh — Remove the Codex CLI (reverse of install_codex.sh).
#
# ~/.codex/ is LEFT IN PLACE — it is user configuration (config.toml, auth,
# history) and may point at backends the user set up manually.
#
# Usage: uninstall_codex.sh
set -euo pipefail

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

NPM="$(command -v npm || true)"
if [ -z "$NPM" ]; then
  log "npm not found — skipping Codex CLI removal"
else
  log "Uninstalling Codex CLI (npm -g)…"
  "$NPM" uninstall -g @openai/codex >/dev/null 2>&1 || true
  if [ -d "$HOME/.npm-global" ]; then
    "$NPM" uninstall -g --prefix "$HOME/.npm-global" @openai/codex >/dev/null 2>&1 || true
  fi
  if command -v codex >/dev/null 2>&1; then
    log "WARNING: codex CLI still on PATH ($(command -v codex)) — remove it manually"
  else
    log "Codex CLI removed"
  fi
fi

log "Done — ~/.codex/ was left in place (user configuration)"
