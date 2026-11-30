#!/usr/bin/env bash
# install_qwen_tools.sh — Install the Qwen tools into ANY Python venv.
#
# Installs two independent components:
#   - qwen-agent  (pip, venv-local): Qwen's agent SDK — function calling,
#     MCP client, code interpreter, RAG, Gradio GUI (mcp + code_interpreter extras).
#   - qwen-code   (npm, machine-wide): terminal coding agent (Claude Code-style).
#
# The tools are CLIENT-SIDE: they work with any backend that serves an
# OpenAI-compatible API (vLLM, Paiton, LM Studio, Radiance, Ollama, ...) —
# which model and which backend they talk to is the tools' own configuration,
# not this installer's.
#
# Idempotent: re-running upgrades both components in place (safe Update).
#
# Usage: install_qwen_tools.sh <venv_dir>
set -euo pipefail

VENV="${1:?usage: install_qwen_tools.sh <venv_dir>}"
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

# --- 1. qwen-agent (pip, into the venv) ---
log "Installing qwen-agent (pip) into $VENV … (may take a while)"
"$VENV/bin/python" -m pip install -U "qwen-agent[mcp,code_interpreter]" || log "WARNING: qwen-agent install failed"

# --- 2. qwen-code (npm, machine-wide CLI) ---
NPM="$(command -v npm || true)"
if [ -z "$NPM" ]; then
  log "WARNING: npm not found — skipping Qwen Code (qwen-agent still installed)"
else
  NODE_MAJOR="$(node -p 'process.versions.node.split(".")[0]' 2>/dev/null || echo 0)"
  if [ "${NODE_MAJOR:-0}" -lt 22 ]; then
    log "WARNING: Qwen Code needs Node.js 22+ (found ${NODE_MAJOR:-unknown}) — skipping"
  else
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
              printf '\n# LLM Manager: npm user prefix (Qwen Code CLI)\nexport PATH="%s/bin:$PATH"\n' "$HOME/.npm-global" >> "$RC"
            fi
          done
          log "npm prefix not writable — using user prefix $NPM_PREFIX"
        fi
      ;;
    esac
    log "Installing Qwen Code CLI (npm)…"
    "$NPM" "${NPM_ARGS[@]}" @qwen-code/qwen-code@latest || log "WARNING: qwen-code install failed"
  fi
fi

# --- 3. Qwen Code default endpoint settings (only when none exist) ---
# Points Qwen Code at a local OpenAI-compatible endpoint so it works out of
# the box. Never overwrites an existing settings file — the user's own
# backend choice always wins.
QWEN_CFG="$HOME/.qwen/settings.json"
if [ -f "$QWEN_CFG" ]; then
  log "Qwen Code settings already exist at $QWEN_CFG — leaving as-is"
else
  mkdir -p "$HOME/.qwen"
  cat > "$QWEN_CFG" <<'EOF'
{
  "security": { "auth": { "selectedType": "openai" } },
  "model": { "name": "Qwen3.8" },
  "modelProviders": {
    "openai": [
      {
        "id": "Qwen3.8",
        "name": "Qwen3.8 27B (local vLLM :8000)",
        "baseUrl": "http://127.0.0.1:8000/v1",
        "envKey": "VLLM_API_KEY",
        "generationConfig": {
          "contextWindowSize": 262144,
          "timeout": 120000,
          "maxRetries": 2,
          "samplingParams": { "temperature": 0.6, "top_p": 0.9, "max_tokens": 8192 }
        }
      }
    ]
  }
}
EOF
  log "Wrote Qwen Code settings: $QWEN_CFG (local vLLM :8000, model Qwen3.8 — edit to point at any backend)"
fi

# --- 4. Verify ---
log "Verifying install…"
"$VENV/bin/python" - <<'EOF'
from importlib.metadata import version
print(f"qwen-agent {version('qwen-agent')} — OK")
EOF
if [ -x "$HOME/.npm-global/bin/qwen" ]; then
  "$HOME/.npm-global/bin/qwen" --version 2>/dev/null | head -1 || true
elif command -v qwen >/dev/null 2>&1; then
  qwen --version 2>/dev/null | head -1 || true
else
  log "WARNING: qwen CLI not found on PATH (npm missing or Node < 22?)"
fi
log "Done — point the tools at any OpenAI-compatible backend (e.g. http://127.0.0.1:8000/v1)"
