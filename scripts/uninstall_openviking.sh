#!/usr/bin/env bash
# vllm-model-manager: uninstall OpenViking (Hermes long-term memory).
#
# Reverses install_openviking.sh:
#   1. stops + disables + removes the two systemd user services
#   2. removes the Hermes openviking plugin for the target profile
#   3. resets the profile's memory provider to built-in and re-enables
#      built-in MEMORY.md/USER.md memory (which the installer disabled)
#   4. removes the OPENVIKING_* env vars from the profile's .env
#   5. removes ~/.openviking — ONLY if remove_workspace=true (arg 2),
#      otherwise the memory data is kept (it is the user's memories).
#
# Args: $1 = Hermes profile id ('' = sticky default),
#       $2 = remove_workspace (true/false, default false)
set -euo pipefail
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

PROFILE="${1:-}"
REMOVE_WORKSPACE="${2:-false}"
OV_HOME="$HOME/.openviking"

# Resolve the target profile ('' = sticky default ~/.hermes/active_profile)
[ -z "$PROFILE" ] && [ -f "$HOME/.hermes/active_profile" ] && \
  PROFILE=$(head -1 "$HOME/.hermes/active_profile" | tr -d '[:space:]')
[ -z "$PROFILE" ] && PROFILE="default"
if [ "$PROFILE" = "default" ]; then
  PROFILE_HOME="$HOME/.hermes"
else
  PROFILE_HOME="$HOME/.hermes/profiles/$PROFILE"
fi
log "Hermes profile: $PROFILE → $PROFILE_HOME"

log "=== OpenViking uninstall ==="

# 1. Services
log "Stopping OpenViking services …"
systemctl --user stop openviking-server.service openviking-embed.service 2>/dev/null || true
systemctl --user disable openviking-server.service openviking-embed.service 2>/dev/null || true
systemctl --user remove openviking-server.service openviking-embed.service 2>/dev/null || true
systemctl --user daemon-reload
log "Services removed"

# 2. Hermes plugin (HERMES_HOME pinned to the target profile)
export HERMES_HOME="$PROFILE_HOME"
export PATH="$HOME/.local/bin:$PROFILE_HOME/bin:$PROFILE_HOME/hermes-agent/.hermes/bin:$PATH"
command -v hermes >/dev/null 2>&1 || { log "ERROR: hermes not found"; exit 1; }

if hermes plugins list 2>/dev/null | grep -q 'openviking'; then
  log "Removing Hermes openviking plugin …"
  hermes plugins remove openviking
else
  log "Hermes openviking plugin not present"
fi

# 3. Memory provider → built-in only (only if it's openviking — never clobber
#    a custom provider), and re-enable the built-in memory the installer disabled
if grep -q 'provider: openviking' "$PROFILE_HOME/config.yaml" 2>/dev/null; then
  log "Resetting Hermes memory provider to built-in only …"
  hermes memory off
fi
hermes config set memory.memory_enabled true
hermes config set memory.user_profile_enabled true
hermes config set memory.nudge_interval 10
log "Built-in memory re-enabled for $PROFILE"

# 4. Env vars
if [ -f "$PROFILE_HOME/.env" ]; then
  if grep -q '^OPENVIKING_' "$PROFILE_HOME/.env"; then
    log "Removing OPENVIKING_* from $PROFILE_HOME/.env …"
    sed -i '/^OPENVIKING_/d' "$PROFILE_HOME/.env"
  else
    log "No OPENVIKING_* vars in .env"
  fi
fi

# 5. Data
if [ "$REMOVE_WORKSPACE" = "true" ]; then
  log "Removing $OV_HOME (including all memories) …"
  rm -rf "$OV_HOME"
else
  log "Keeping $OV_HOME (your memories) — remove it manually if you want them gone"
fi

log "=== OpenViking uninstall complete ==="
log "Restart the Hermes gateway to drop the memory provider (button in the UI)."
