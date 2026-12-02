#!/usr/bin/env bash
# vllm-model-manager: uninstall GuideLLM — removes the benchmark venv.
# Optional arg: $1 = venv dir (default ~/guidellm-venv)
set -euo pipefail
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

VENV="${1:-$HOME/guidellm-venv}"
log "=== GuideLLM uninstall ==="
if [ -d "$VENV" ]; then
  log "Removing $VENV …"
  rm -rf "$VENV"
else
  log "No venv at $VENV (nothing to remove)"
fi
log "=== GuideLLM uninstall complete ==="
