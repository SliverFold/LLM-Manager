#!/usr/bin/env bash
# vllm-model-manager: install the LiteLLM proxy (OpenAI-compatible router)
# into ~/litellm/venv. Pure Python — no torch, no GPU wheels — so this is
# fast and identical on AMD/NVIDIA/Windows-WSL. The Manager generates
# ~/litellm/config.yaml (routes to every running service + cloud endpoint)
# right before each start, so nothing to configure by hand here.
#
# Usage: install_litellm.sh <dir>
set -euo pipefail
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

DIR="${1:-$HOME/litellm}"
DIR="$(eval echo "$DIR")"
VENV="$DIR/venv"
mkdir -p "$DIR"

UV="$(command -v uv || true)"
if [ -n "$UV" ]; then
  if [ ! -x "$VENV/bin/python" ]; then
    log "Creating venv ($VENV)…"
    # 3.12 first: litellm's dependency tree (fastapi/pydantic/openai) is best
    # tested there; fall back to whatever python3 uv picks.
    if "$UV" venv "$VENV" --python 3.12 2>/dev/null; then :; else
      "$UV" venv "$VENV"
    fi
  fi
  log "Installing litellm[proxy]…"
  "$UV" pip install -p "$VENV" 'litellm[proxy]' 'litellm[extra_proxy]'
else
  if [ ! -x "$VENV/bin/python" ]; then
    log "Creating venv ($VENV) with python3 -m venv…"
    python3 -m venv "$VENV"
  fi
  log "Installing litellm[proxy]…"
  "$VENV/bin/pip" install -U pip wheel >/dev/null
  "$VENV/bin/pip" install 'litellm[proxy]' 'litellm[extra_proxy]'
fi

log "Installed: $("$VENV/bin/litellm" --version 2>&1 | grep -m1 -oE '[0-9]+(\.[0-9]+)+')"
log "Done — LiteLLM installed under $DIR (proxy entry: $VENV/bin/litellm)."
log "The Manager writes config.yaml (routes for your running services + cloud"
log "endpoints) automatically when the gateway starts."
