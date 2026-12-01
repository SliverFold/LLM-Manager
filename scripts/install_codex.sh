#!/usr/bin/env bash
# install_codex.sh — Install the OpenAI Codex CLI (npm, machine-wide).
#
# Codex is the open-source terminal coding agent (Apache-2.0). Pointed at a
# local OpenAI-compatible endpoint it needs NO account and NO cloud
# subscription — the manager's "Connect to active model" writes its
# ~/.codex/config.toml and the API key export.
#
# Idempotent: re-running upgrades in place (safe Update).
#
# Usage: install_codex.sh
set -euo pipefail

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

NPM="$(command -v npm || true)"
if [ -z "$NPM" ]; then
  log "WARNING: npm not found — cannot install Codex CLI"
  exit 1
fi

NODE_MAJOR="$(node -p 'process.versions.node.split(".")[0]' 2>/dev/null || echo 0)"
if [ "${NODE_MAJOR:-0}" -lt 18 ]; then
  log "WARNING: Codex CLI needs Node.js 18+ (found ${NODE_MAJOR:-unknown}) — skipping"
  exit 1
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
          printf '\n# LLM Manager: npm user prefix (Codex CLI)\nexport PATH="%s/bin:$PATH"\n' "$HOME/.npm-global" >> "$RC"
        fi
      done
      log "npm prefix not writable — using user prefix $NPM_PREFIX"
    fi
  ;;
esac

log "Installing Codex CLI (npm)… (may take a while)"
"$NPM" "${NPM_ARGS[@]}" @openai/codex@latest || log "WARNING: @openai/codex install failed"

# --- Verify ---
log "Verifying install…"
if [ -x "$HOME/.npm-global/bin/codex" ]; then
  "$HOME/.npm-global/bin/codex" --version 2>/dev/null | head -1 || true
elif command -v codex >/dev/null 2>&1; then
  codex --version 2>/dev/null | head -1 || true
else
  log "WARNING: codex CLI not found on PATH (npm missing or Node too old?)"
fi
log "Done — use the manager's 'Connect to active model' to point Codex at a local service"
