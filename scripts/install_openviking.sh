#!/usr/bin/env bash
# vllm-model-manager: install OpenViking — long-term memory for Hermes.
#
# Sets up the full local stack:
#   1. OpenViking server (own venv, port 1934)
#   2. CPU embedding service (bge-small-en-v1.5 GGUF via llama.cpp, port 8091)
#   3. systemd user services for both (auto-restart)
#   4. Hermes openviking plugin + memory provider wiring for ONE profile:
#      plugin install, memory.provider=openviking, built-in MEMORY.md/
#      USER.md memory disabled (files kept), OPENVIKING_* vars in the
#      profile's .env. $1 = profile id ('' = sticky default profile).
#
# Idempotent: existing config files and data are never overwritten.
# Optional args: $1 = Hermes profile id (default: sticky default),
#                $2 = VLM api_base (default http://127.0.0.1:8000/v1),
#                $3 = VLM model name (default Qwen3.8)
set -euo pipefail
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

OV_HOME="$HOME/.openviking"
OV_PORT=1934
EMBED_PORT=8091
MODEL_FILE="bge-small-en-v1.5-f16.gguf"
MODEL_URL="https://huggingface.co/CompendiumLabs/bge-small-en-v1.5-gguf/resolve/main/bge-small-en-v1.5-f16.gguf"
VLM_API_BASE="${2:-http://127.0.0.1:8000/v1}"
VLM_MODEL="${3:-Qwen3.8}"
VLM_API_KEY="${4:-local}"

log "=== OpenViking install ==="

# ---------------------------------------------------------------------------
# 1. venv + packages
# ---------------------------------------------------------------------------
mkdir -p "$OV_HOME"
if [ ! -x "$OV_HOME/venv/bin/python" ]; then
  log "Creating venv at $OV_HOME/venv …"
  python3 -m venv "$OV_HOME/venv"
else
  log "Venv already present: $OV_HOME/venv"
fi

log "Installing packages (openviking, openviking-sdk, llama-cpp-python) …"
"$OV_HOME/venv/bin/python" -m pip install openviking openviking-sdk llama-cpp-python
OV_VERSION=$("$OV_HOME/venv/bin/python" -c "import importlib.metadata as m; print(m.version('openviking'))" 2>/dev/null || echo "?")
log "OpenViking server: v$OV_VERSION"

# ---------------------------------------------------------------------------
# 2. Embedding model (bge-small-en-v1.5 f16 GGUF, ~67 MB)
# ---------------------------------------------------------------------------
mkdir -p "$OV_HOME/models"
if [ ! -f "$OV_HOME/models/$MODEL_FILE" ]; then
  log "Downloading embedding model (~67 MB) …"
  curl -fL --retry 3 -o "$OV_HOME/models/$MODEL_FILE.part" "$MODEL_URL"
  mv "$OV_HOME/models/$MODEL_FILE.part" "$OV_HOME/models/$MODEL_FILE"
else
  log "Embedding model present: $MODEL_FILE"
fi

# ---------------------------------------------------------------------------
# 3. Embedding service script (only if absent — never overwrite a tuned one)
# ---------------------------------------------------------------------------
if [ ! -f "$OV_HOME/embed_server.py" ]; then
  log "Writing $OV_HOME/embed_server.py …"
  cp "$(dirname "$0")/templates/embed_server.py" "$OV_HOME/embed_server.py"
else
  log "Embedding service script present (keeping existing)"
fi

# ---------------------------------------------------------------------------
# 4. Server config (only if absent — never overwrite an existing config)
# ---------------------------------------------------------------------------
if [ ! -f "$OV_HOME/ov.conf" ]; then
  log "Writing $OV_HOME/ov.conf …"
  API_KEY=$(openssl rand -hex 16)
  cat > "$OV_HOME/ov.conf" <<EOF
{
  "server": {
    "host": "127.0.0.1",
    "port": $OV_PORT,
    "auth_mode": "trusted",
    "root_api_key": "$API_KEY"
  },
  "storage": {
    "workspace": "$OV_HOME/workspace"
  },
  "embedding": {
    "dense": {
      "provider": "openai",
      "model": "bge-small-en-v1.5",
      "api_key": "***",
      "api_base": "http://127.0.0.1:$EMBED_PORT/v1",
      "dimension": 384
    }
  },
  "vlm": {
    "provider": "openai",
    "model": "$VLM_MODEL",
    "api_key": "$VLM_API_KEY",
    "api_base": "$VLM_API_BASE",
    "temperature": 0.0,
    "max_retries": 2
  }
}
EOF
else
  log "Server config present (keeping existing)"
fi

# ---------------------------------------------------------------------------
# 4b. Probe the VLM endpoint. A dead VLM is silent here: the server starts,
#      summaries queue without errors, and every find answers with nothing
#      (100% zero-result rate in ov status). Key rejection is fatal; an
#      endpoint merely down at install time is only a warning -- the engine
#      may well start later. curl -w, not -f: we want the HTTP code either way.
# ---------------------------------------------------------------------------
VLM_PROBE=$(curl -s -o /dev/null -w '%{http_code}' -m 12 \
            -H "Authorization: Bearer $VLM_API_KEY" \
            "${VLM_API_BASE%/}/models" 2>/dev/null || echo 000)
case "$VLM_PROBE" in
  401|403)
    log "ERROR: VLM endpoint at $VLM_API_BASE REJECTED the configured key (HTTP $VLM_PROBE)."
    log "Re-run with the key as \$4 (job param vlm_api_key; card fields pending) or fix"
    log "api_key in ov.conf -- otherwise Viking queues summaries that never finish."
    exit 1 ;;
  2*) log "VLM endpoint answers at $VLM_API_BASE (HTTP $VLM_PROBE)" ;;
  *)  log "WARNING: VLM endpoint at $VLM_API_BASE not answering now (HTTP $VLM_PROBE);"
      log "check 'ov status' zero-result rate after starting the engine." ;;
esac

# ---------------------------------------------------------------------------
# 5. CLI config (only if absent)
# ---------------------------------------------------------------------------
if [ ! -f "$OV_HOME/ovcli.conf" ]; then
  log "Writing $OV_HOME/ovcli.conf …"
  API_KEY=$(python3 -c "import json; print(json.load(open('$OV_HOME/ov.conf'))['server']['root_api_key'])")
  cat > "$OV_HOME/ovcli.conf" <<EOF
{
  "url": "http://127.0.0.1:$OV_PORT",
  "api_key": "***",
  "root_api_key": "$API_KEY",
  "account": "$(whoami)",
  "user": "$(whoami)"
}
EOF
else
  log "CLI config present (keeping existing)"
fi

# ---------------------------------------------------------------------------
# 6. systemd user services (write units only if absent)
# ---------------------------------------------------------------------------
mkdir -p "$HOME/.config/systemd/user"

if [ ! -f "$HOME/.config/systemd/user/openviking-embed.service" ]; then
  log "Writing openviking-embed.service …"
  cat > "$HOME/.config/systemd/user/openviking-embed.service" <<EOF
[Unit]
Description=OpenViking embedding service (bge-small-en-v1.5 GGUF on CPU)
After=network.target

[Service]
ExecStart=$OV_HOME/venv/bin/python3 $OV_HOME/embed_server.py
Restart=always
RestartSec=3
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=default.target
EOF
fi

if [ ! -f "$HOME/.config/systemd/user/openviking-server.service" ]; then
  log "Writing openviking-server.service …"
  cat > "$HOME/.config/systemd/user/openviking-server.service" <<EOF
[Unit]
Description=OpenViking server (context database for AI agents)
After=network.target openviking-embed.service
Wants=openviking-embed.service

[Service]
ExecStart=$OV_HOME/venv/bin/openviking-server --config $OV_HOME/ov.conf
Restart=always
RestartSec=5
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=default.target
EOF
fi

systemctl --user daemon-reload
log "Starting embedding service …"
systemctl --user enable --now openviking-embed.service

log "Waiting for embedding service health …"
for _ in $(seq 1 60); do
  if curl -fsS "http://127.0.0.1:$EMBED_PORT/health" 2>/dev/null | grep -q '"ready": true'; then
    break
  fi
  sleep 2
done
curl -fsS "http://127.0.0.1:$EMBED_PORT/health" >/dev/null || { log "ERROR: embedding service did not become healthy"; exit 1; }
log "Embedding service healthy"

log "Starting OpenViking server …"
systemctl --user enable --now openviking-server.service

log "Waiting for OpenViking server health …"
for _ in $(seq 1 60); do
  if curl -fsS "http://127.0.0.1:$OV_PORT/health" 2>/dev/null | grep -q '"healthy": true'; then
    break
  fi
  sleep 2
done
curl -fsS "http://127.0.0.1:$OV_PORT/health" >/dev/null || { log "ERROR: OpenViking server did not become healthy"; exit 1; }
log "OpenViking server healthy"

# ---------------------------------------------------------------------------
# 7. Hermes integration (profile-aware)
#    $1 = profile id ('' = sticky default ~/.hermes/active_profile).
#    The profile's plugin + memory provider get wired; the built-in
#    MEMORY.md/USER.md memory is switched OFF (files stay on disk).
#    HERMES_HOME is pinned so the CLI can never touch the wrong profile.
# ---------------------------------------------------------------------------
PROFILE="${1:-}"
if [ -z "$PROFILE" ]; then
  ACTIVE_FILE="$HOME/.hermes/active_profile"
  PROFILE=$( [ -f "$ACTIVE_FILE" ] && head -1 "$ACTIVE_FILE" | tr -d '[:space:]' || true )
  [ -z "$PROFILE" ] && PROFILE="default"
fi
if [ "$PROFILE" = "default" ]; then
  PROFILE_HOME="$HOME/.hermes"
else
  PROFILE_HOME="$HOME/.hermes/profiles/$PROFILE"
fi
if [ ! -f "$PROFILE_HOME/config.yaml" ]; then
  log "ERROR: no Hermes profile '$PROFILE' (expected $PROFILE_HOME/config.yaml)"
  exit 1
fi
log "Hermes profile: $PROFILE → $PROFILE_HOME"

export HERMES_HOME="$PROFILE_HOME"
export PATH="$HOME/.local/bin:$PROFILE_HOME/bin:$PROFILE_HOME/hermes-agent/.hermes/bin:$PATH"
command -v hermes >/dev/null 2>&1 || { log "ERROR: hermes not found — install Hermes first"; exit 1; }

# 7a. openviking plugin (install also sets memory.provider: openviking)
# 'plugins list' doesn't always show it (disabled / failed-load states), and
# 'plugins install' then dies with "Plugin 'openviking' already exists", which
# killed the whole update job even though the server itself updated fine.
# Refresh in place instead of failing.
if hermes plugins list 2>/dev/null | grep -qi 'openviking'; then
  log "Hermes openviking plugin already installed — refreshing from upstream…"
  hermes plugins update openviking || log "WARNING: plugin refresh failed — keeping the existing plugin"
else
  log "Installing Hermes openviking plugin…"
  _pout="$(hermes plugins install openviking --enable --yes-deps 2>&1 || true)"
  printf '%s\n' "$_pout" | sed 's/^/  /'
  if printf '%s' "$_pout" | grep -qi 'already exists'; then
    log "Plugin present but not listed — refreshing via 'hermes plugins update'…"
    hermes plugins update openviking || log "WARNING: plugin refresh failed — keeping the existing plugin"
  elif printf '%s' "$_pout" | grep -qiE '\berror\b'; then
    log "ERROR: openviking plugin install failed"
    exit 1
  fi
fi

# 7b. memory provider (verify — the install sets it; fallback if absent)
if ! hermes config get memory.provider 2>/dev/null | grep -q 'openviking'; then
  log "Setting memory provider: openviking …"
  hermes config set memory.provider openviking
fi

# 7c. Built-in memory (MEMORY.md/USER.md) off for this profile — the files
#     stay on disk, they just stop being injected/updated. OpenViking
#     replaces them as the long-term memory.
hermes config set memory.memory_enabled false
hermes config set memory.user_profile_enabled false
hermes config set memory.nudge_interval 0
log "Built-in memory disabled for $PROFILE (files kept on disk)"

# 7d. Memory provider env vars → the PROFILE's .env (never overwrite existing values)
ENV_FILE="$PROFILE_HOME/.env"
touch "$ENV_FILE"
for kv in \
  "OPENVIKING_ENDPOINT=http://127.0.0.1:$OV_PORT" \
  "OPENVIKING_API_KEY=$(python3 -c "import json; print(json.load(open('$OV_HOME/ov.conf'))['server']['root_api_key'])")" \
  "OPENVIKING_ACCOUNT=$(whoami)" \
  "OPENVIKING_USER=$(whoami)"; do
  key="${kv%%=*}"
  if grep -q "^${key}=" "$ENV_FILE"; then
    log "$key already set in .env (keeping existing)"
  else
    echo "$kv" >> "$ENV_FILE"
    log "$key set in .env"
  fi
done

log "=== OpenViking install complete ==="
log "Server: http://127.0.0.1:$OV_PORT  |  Embeddings: http://127.0.0.1:$EMBED_PORT"
log "Memory provider wired on profile '$PROFILE'. Restart the Hermes gateway to load it (button in the UI)."
