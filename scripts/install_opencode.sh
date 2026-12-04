#!/usr/bin/env bash
# install_opencode.sh — Install OpenCode (npm, machine-wide). EXPERIMENTAL harness.
#
# OpenCode is a terminal-grade coding/chat agent with a built-in Web UI
# (served by `opencode serve`). It speaks the plain OpenAI chat wire, so it
# attaches to every manager service (incl. Strata), and takes the OpenViking
# MCP bridge like any MCP client.
#
# Idempotent: re-running upgrades in place (safe Update).
#
# Usage: install_opencode.sh
set -euo pipefail

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

NPM="$(command -v npm || true)"
if [ -z "$NPM" ]; then
  log "WARNING: npm not found — cannot install OpenCode"
  exit 1
fi

NODE_MAJOR="$(node -p 'process.versions.node.split(".")[0]' 2>/dev/null || echo 0)"
if [ "${NODE_MAJOR:-0}" -lt 20 ]; then
  log "WARNING: OpenCode needs Node.js 20+ (found ${NODE_MAJOR:-unknown}) — skipping"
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
          printf '\n# LLM Manager: npm user prefix (OpenCode)\nexport PATH="%s/bin:$PATH"\n' "$HOME/.npm-global" >> "$RC"
        fi
      done
      log "npm prefix not writable — using user prefix $NPM_PREFIX"
    fi
  ;;
esac

log "Installing OpenCode (npm)… (may take a while)"
# npm 12+ blocks package lifecycle scripts by default; opencode's postinstall
# downloads its native binary, so allow just this package (flag is versioned —
# probe before using).
if "$NPM" install --help 2>/dev/null | grep -q -- '--allow-scripts'; then
  "$NPM" "${NPM_ARGS[@]}" --allow-scripts=opencode-ai opencode-ai@latest || log "WARNING: opencode-ai install failed"
else
  "$NPM" "${NPM_ARGS[@]}" opencode-ai@latest || log "WARNING: opencode-ai install failed"
fi

# --- Verify (npm can skip the postinstall that downloads the native binary —
# opencode then errors on --version; run the postinstall explicitly once) ---
log "Verifying install…"
OC_BIN="$NPM_PREFIX/bin/opencode"
[ -x "$OC_BIN" ] || OC_BIN="$(command -v opencode || true)"
if [ -n "$OC_BIN" ] && "$OC_BIN" --version 2>&1 | grep -qi 'postinstall'; then
  PKG_DIR="$NPM_PREFIX/lib/node_modules/opencode-ai"
  if [ -f "$PKG_DIR/postinstall.mjs" ]; then
    log "postinstall was skipped by npm — running it now (downloads native binary)…"
    (cd "$PKG_DIR" && node postinstall.mjs) || log "WARNING: postinstall failed"
  fi
fi
if [ -x "$HOME/.npm-global/bin/opencode" ]; then
  "$HOME/.npm-global/bin/opencode" --version 2>/dev/null | tail -1 || true
elif command -v opencode >/dev/null 2>&1; then
  opencode --version 2>/dev/null | tail -1 || true
else
  log "WARNING: opencode not found on PATH (npm missing or Node too old?)"
  exit 1
fi
bash "$(dirname "$0")/register_ov_mcp.sh" opencode || true
log "Done — pick OpenCode on a service card's Chat row to attach it (Web UI served by 'opencode serve')."
