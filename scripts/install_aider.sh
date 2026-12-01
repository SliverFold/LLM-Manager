#!/usr/bin/env bash
# install_aider.sh — Install Aider (terminal pair-programmer, MIT).
#
# Aider is a Python CLI. It is installed into a DEDICATED venv
# (~/aider-venv) — the system Python on modern distros is PEP-668
# externally-managed, so a plain `pip install --user` would be refused —
# and a symlink lands in ~/.local/bin so `aider` is on PATH.
#
# Pointed at a local OpenAI-compatible endpoint it needs NO account and NO
# cloud — the manager's "Connect to active model" writes its
# ~/.aider.conf.yml (base URL + API key included).
#
# Idempotent: re-running upgrades in place (safe Update).
#
# Usage: install_aider.sh [venv_dir]   (default: ~/aider-venv)
set -euo pipefail

VENV="${1:-$HOME/aider-venv}"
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

if [ ! -x "$VENV/bin/python" ]; then
  log "No venv at $VENV — creating one (python3 -m venv)"
  python3 -m venv "$VENV"
fi

log "Installing aider-chat (pip) into $VENV … (may take a while)"
"$VENV/bin/python" -m pip install -U aider-chat || log "WARNING: aider-chat install failed"

# --- Put `aider` on PATH via ~/.local/bin ---
mkdir -p "$HOME/.local/bin"
ln -sf "$VENV/bin/aider" "$HOME/.local/bin/aider"
for RC in "$HOME/.bashrc" "$HOME/.zshrc"; do
  if [ -f "$RC" ] && ! grep -qs '.local/bin' "$RC"; then
    printf '\n# LLM Manager: ~/.local/bin on PATH (Aider)\nexport PATH="$HOME/.local/bin:$PATH"\n' >> "$RC"
    log "Added ~/.local/bin to PATH in $RC"
  fi
done

# --- Verify ---
log "Verifying install…"
if [ -x "$HOME/.local/bin/aider" ]; then
  "$HOME/.local/bin/aider" --version 2>/dev/null | head -1 || true
elif command -v aider >/dev/null 2>&1; then
  aider --version 2>/dev/null | head -1 || true
else
  log "WARNING: aider not found on PATH (is ~/.local/bin on PATH?)"
fi
log "Done — use the manager's 'Connect to active model' to point Aider at a local service"
