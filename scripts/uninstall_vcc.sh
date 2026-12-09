#!/usr/bin/env bash
# uninstall_vcc.sh — the exact reverse of install_vcc.sh.
#
# install_vcc.sh leaves two artifacts in a Hermes profile: the
# hermes-vcc-engine plugin and context.engine=vcc. This removes both:
#   1. context.engine back to 'compressor' (the stock LLM-summary compaction)
#   2. the hermes-vcc-engine plugin itself (hermes plugins remove)
#
# NEVER touches: the profile itself, its config.yaml (other than the one
# engine key), sessions, skills, or memories.
#
# Target profile: $1 — resolved EXACTLY like install_vcc.sh (empty = the
# hermes sticky default, else 'default'). HERMES_HOME is set explicitly:
# manager jobs run with a minimal environment and a bare `hermes` there
# would silently reconfigure the wrong profile.
#
# Usage: uninstall_vcc.sh [profile]
set -euo pipefail

PROFILE="${1:-}"
# Strip one pair of surrounding quotes (the UI may quote values with spaces)
# and expand a leading ~ — deliberately WITHOUT eval (no command execution).
case "$PROFILE" in
  \"*\") PROFILE="${PROFILE#\"}"; PROFILE="${PROFILE%\"}" ;;
  \'*\') PROFILE="${PROFILE#\'}"; PROFILE="${PROFILE%\'}" ;;
esac
case "$PROFILE" in
  "~") PROFILE="$HOME" ;;
  "~"/*) PROFILE="$HOME${PROFILE#~}" ;;
esac

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

# Empty profile -> hermes sticky default, else 'default'
if [ -z "$PROFILE" ]; then
  ACTIVE_FILE="$HOME/.hermes/active_profile"
  if [ -f "$ACTIVE_FILE" ]; then
    PROFILE="$(tr -d '[:space:]' < "$ACTIVE_FILE")"
  fi
fi
PROFILE="${PROFILE:-default}"

if [ "$PROFILE" = "default" ]; then
  HERMES_HOME="$HOME/.hermes"
else
  HERMES_HOME="$HOME/.hermes/profiles/$PROFILE"
fi
export HERMES_HOME

# Manager jobs run with a minimal PATH — add the usual hermes locations.
export PATH="$HOME/.local/bin:$HOME/.hermes/bin:$HOME/.hermes/hermes-agent/.hermes/bin:$PATH"
command -v hermes >/dev/null 2>&1 || { log "ERROR: hermes CLI not found on PATH — install Hermes first"; exit 1; }

log "=== Hermes-VCC uninstall (profile: $PROFILE) ==="

[ -d "$HERMES_HOME" ] || { log "No Hermes profile at $HERMES_HOME — nothing to remove"; exit 0; }

# 1) Engine back to the stock compressor FIRST, so a running Hermes never
#    starts up with engine=vcc and the plugin already gone.
if hermes config set context.engine compressor; then
  log "context.engine set back to 'compressor'"
else
  log "WARNING: could not reset context.engine — check with: hermes config get context.engine"
fi

# 2) The plugin itself.
if hermes plugins remove hermes-vcc-engine; then
  log "plugin hermes-vcc-engine removed"
else
  log "(hermes-vcc-engine plugin not present or already removed)"
fi

log "Done. The engine takes effect on the next Hermes start."
log "=== Hermes-VCC uninstall complete ==="
