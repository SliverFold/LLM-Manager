#!/usr/bin/env bash
# install_openclaw.sh — Install OpenClaw (npm, machine-wide). EXPERIMENTAL harness.
#
# OpenClaw is a personal-agent Gateway + browser Control UI (its own skills,
# memory and MCP client). We install the package ONLY — no interactive
# onboarding here; the manager writes ~/.openclaw/openclaw.json (local mode,
# loopback bind, gateway token, provider entries) when a service attaches.
#
# SECURITY NOTE (upstream's own guidance): run it sandboxed and be careful
# with skill installs. Hermes remains the recommended default harness.
#
# Idempotent: re-running upgrades in place (safe Update).
#
# Usage: install_openclaw.sh
set -euo pipefail

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

NPM="$(command -v npm || true)"
if [ -z "$NPM" ]; then
  log "WARNING: npm not found — cannot install OpenClaw"
  exit 1
fi

NODE_MAJOR="$(node -p 'process.versions.node.split(".")[0]' 2>/dev/null || echo 0)"
if [ "${NODE_MAJOR:-0}" -lt 24 ]; then
  log "WARNING: OpenClaw needs Node.js 24.16+ / 26+ (found ${NODE_MAJOR:-unknown}) — skipping"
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
          printf '\n# LLM Manager: npm user prefix (OpenClaw)\nexport PATH="%s/bin:$PATH"\n' "$HOME/.npm-global" >> "$RC"
        fi
      done
      log "npm prefix not writable — using user prefix $NPM_PREFIX"
    fi
  ;;
esac

log "Installing OpenClaw (npm)… (may take a while)"
"$NPM" "${NPM_ARGS[@]}" openclaw@latest || log "WARNING: openclaw install failed"

# --- Verify ---
log "Verifying install…"
if [ -x "$HOME/.npm-global/bin/openclaw" ]; then
  "$HOME/.npm-global/bin/openclaw" --version 2>/dev/null | tail -1 || true
elif command -v openclaw >/dev/null 2>&1; then
  openclaw --version 2>/dev/null | tail -1 || true
else
  log "WARNING: openclaw not found on PATH (npm missing or Node too old?)"
  exit 1
fi
bash "$(dirname "$0")/register_ov_mcp.sh" openclaw || true
# Loopback-only gateway: skip the Control UI token prompt so Chat goes straight in.
# (gateway.auth.mode:"none" is OpenClaw's explicit no-auth mode for trusted local
# setups; the gateway binds to loopback, so nothing remote can reach it.)
"$HOME/.npm-global/bin/openclaw" config set gateway.auth.mode none >/dev/null 2>&1 \
  || openclaw config set gateway.auth.mode none >/dev/null 2>&1 || true
log "Done — pick OpenClaw on a service card's Chat row to attach it (Gateway + Control UI on :18789)."
