#!/usr/bin/env bash
# install_openhands.sh — Install OpenHands Agent Canvas (npm). EXPERIMENTAL harness.
#
# Agent Canvas is the OpenHands web frontend + agent server stack
# (browser canvas on :8000 by default; the manager relocates it so it never
# collides with the vLLM :8000 service). Prerequisites: Node 24+ and uv.
#
# SECURITY NOTE: the default local backend runs agents directly on this
# machine (full filesystem access). Hermes remains the recommended default.
#
# Idempotent: re-running upgrades in place (safe Update).
#
# Usage: install_openhands.sh
set -euo pipefail

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

NPM="$(command -v npm || true)"
if [ -z "$NPM" ]; then
  log "WARNING: npm not found — cannot install Agent Canvas"
  exit 1
fi

NODE_MAJOR="$(node -p 'process.versions.node.split(".")[0]' 2>/dev/null || echo 0)"
if [ "${NODE_MAJOR:-0}" -lt 24 ]; then
  log "WARNING: Agent Canvas needs Node.js 24+ (found ${NODE_MAJOR:-unknown}) — skipping"
  exit 1
fi

if ! command -v uv >/dev/null 2>&1; then
  log "WARNING: 'uv' not found — Agent Canvas needs uv to run its agent server."
  log "         Install it with: curl -LsSf https://astral.sh/uv/install.sh | sh"
fi

# npm's default global prefix is often root-owned (/usr) — a non-root
# install would fail with EACCES. Fall back to a user-local prefix and
# make sure its bin dir is on PATH in future shells.
NPM_PREFIX="$("$NPM" config get prefix 2>/dev/null || echo "$HOME/.npm-global")"
NPM_ARGS=(install -g)
case "$NPM_PREFIX" in
  "$HOME"/*) : ;;  # user-owned prefix: use as-is
  *)
    if [ ! -w "$NPM_PREFIX/bin" ]; then
      NPM_PREFIX="$HOME/.npm-global"
      mkdir -p "$NPM_PREFIX/bin"
      NPM_ARGS=(install -g --prefix "$NPM_PREFIX")
      for RC in "$HOME/.bashrc" "$HOME/.zshrc"; do
        if [ -f "$RC" ] && ! grep -qs "npm-global/bin" "$RC"; then
          printf '\n# LLM Manager: npm user prefix (Agent Canvas)\nexport PATH="%s/bin:$PATH"\n' "$HOME/.npm-global" >> "$RC"
        fi
      done
      log "npm prefix not writable — using user prefix $NPM_PREFIX"
    fi
  ;;
esac

log "Installing OpenHands Agent Canvas (npm)… (may take a while)"
"$NPM" "${NPM_ARGS[@]}" @openhands/agent-canvas@latest || log "WARNING: @openhands/agent-canvas install failed"

# --- Verify ---
log "Verifying install…"
if [ -x "$HOME/.npm-global/bin/agent-canvas" ] || command -v agent-canvas >/dev/null 2>&1; then
  "$NPM" ls -g --depth=0 @openhands/agent-canvas 2>/dev/null | grep -o '@openhands/agent-canvas@[0-9][^ ]*' | head -1 || true
else
  log "WARNING: agent-canvas not found on PATH (npm missing or Node too old?)"
  exit 1
fi
bash "$(dirname "$0")/register_ov_mcp.sh" openhands || true
log "Done — pick OpenHands on a service card's Chat row to attach it (Canvas UI)."
