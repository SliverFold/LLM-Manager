#!/usr/bin/env bash
# uninstall_qwen_tools.sh — Remove the Qwen tools (reverse of install_qwen_tools.sh).
#
#   - qwen-agent: pip-uninstalls from the given venv.
#   - qwen-code:  npm -g uninstalls the CLI (tries the default prefix and
#                 the user-local ~/.npm-global prefix).
#
# ~/.qwen/settings.json is LEFT IN PLACE — it's user configuration and may
# point at backends the user set up manually.
#
# Usage: uninstall_qwen_tools.sh [venv_dir]   (default: ~/vllm-venv)
set -euo pipefail

VENV="${1:-$HOME/vllm-venv}"
# Strip one pair of surrounding quotes (the UI may quote paths with spaces)
# and expand a leading ~ — deliberately WITHOUT eval (no command execution).
case "$VENV" in
  \"*\") VENV="${VENV#\"}"; VENV="${VENV%\"}" ;;
  \'*\') VENV="${VENV#\'}"; VENV="${VENV%\'}" ;;
esac
case "$VENV" in
  "~") VENV="$HOME" ;;
  "~"/*) VENV="$HOME${VENV#~}" ;;
esac

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

# --- 1. qwen-agent (pip, from the venv) ---
if [ -x "$VENV/bin/python" ]; then
  log "Uninstalling qwen-agent from $VENV …"
  "$VENV/bin/python" -m pip uninstall -y qwen-agent || log "WARNING: qwen-agent uninstall failed"
else
  log "No venv at $VENV — nothing to pip-uninstall"
fi

# --- 2. qwen-code (npm, machine-wide CLI) ---
NPM="$(command -v npm || true)"
if [ -z "$NPM" ]; then
  log "npm not found — skipping Qwen Code CLI removal"
else
  log "Uninstalling Qwen Code CLI (npm -g)…"
  "$NPM" uninstall -g @qwen-code/qwen-code >/dev/null 2>&1 || true
  if [ -d "$HOME/.npm-global" ]; then
    "$NPM" uninstall -g --prefix "$HOME/.npm-global" @qwen-code/qwen-code >/dev/null 2>&1 || true
  fi
  if command -v qwen >/dev/null 2>&1; then
    log "WARNING: qwen CLI still on PATH ($(command -v qwen)) — remove it manually"
  else
    log "Qwen Code CLI removed"
  fi
fi

log "Done — ~/.qwen/settings.json was left in place (user configuration)"
