#!/usr/bin/env bash
# install_vcc.sh — Install Hermes-VCC (instant context compaction) into a
# Hermes profile and switch its compaction engine to `vcc`.
#
# VCC replaces the LLM-summary compaction (minutes on local dense models)
# with a deterministic projection that runs in well under 100 ms — zero
# extra model calls. Every summary line keeps a [#N] link back to the
# original message so nothing is lost.
#
# Target profile: $1. Empty = the hermes sticky default
# (~/.hermes/active_profile), else 'default'. HERMES_HOME is set EXPLICITLY
# from the profile: manager jobs run with a minimal environment and no
# HERMES_HOME, and a bare `hermes` there would silently install/configure
# the wrong profile.
#
# The engine hot-reloads into a running gateway when Hermes supports it;
# otherwise it loads on the NEXT Hermes start — the manager UI offers a
# "Restart Hermes" button after install; /vcc in a chat toggles it at
# runtime afterwards.
#
# Idempotent: re-running upgrades the plugin in place (safe Update) and
# heals a plugin dir that exists but is untracked (adopt) or unlisted in
# plugins.enabled (enable).
# Rollback: `hermes config set context.engine compressor` (+ remove the
# plugin with `hermes plugins remove hermes-vcc-engine`).
#
# Usage: install_vcc.sh [profile]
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

log "Target profile: $PROFILE  (HERMES_HOME=$HERMES_HOME)"
log "hermes: $(hermes --version 2>/dev/null | head -1 || echo version unknown)"

# 1) Install (or upgrade) the plugin from the catalog, enabled.
# A profile may already hold the plugin dir WITHOUT an install record (a
# self-cloned copy, or one dropped in by an older card). 'plugins install'
# then dies with "already exists". Worse: since Hermes 1.0.2's exact-key
# enablement, a plugin dir that is not listed under plugins.enabled loads
# NOTHING — silently, with the agent falling back to slow LLM compaction.
# Heal both cases instead of failing the card.
# (--plain: full names, no Rich-table truncation to grep against)
if hermes plugins list --plain 2>/dev/null | grep -q 'hermes-vcc-engine'; then
  log "Plugin already present — adopting (if self-cloned), updating, ensuring enabled …"
  hermes plugins adopt hermes-vcc-engine 2>/dev/null || true  # no-op when already tracked
  hermes plugins update hermes-vcc-engine || log "WARNING: plugin refresh failed — keeping the existing plugin"
  hermes plugins enable hermes-vcc-engine || log "WARNING: 'plugins enable' failed — check 'hermes plugins list'"
else
  log "Installing hermes-vcc-engine (curated catalog) … (git clone, may take a moment)"
  hermes plugins install danbiocchi/hermes-vcc-engine --enable --yes-deps
fi

# 2) Switch this profile's compaction engine to vcc.
log "Setting context.engine=vcc …"
hermes config set context.engine vcc

# 3) Verify (filesystem only — no extra CLI round-trips).
log "Verifying …"
FOUND=0
for d in "$HERMES_HOME/plugins/"*vcc*; do
  if [ -f "$d/plugin.yaml" ]; then
    log "  plugin dir: $d"
    FOUND=1
  fi
done
[ "$FOUND" = 1 ] || log "WARNING: no vcc plugin directory found under $HERMES_HOME/plugins"
if grep -q 'engine: vcc' "$HERMES_HOME/config.yaml" 2>/dev/null; then
  log "  config: context.engine=vcc confirmed in $HERMES_HOME/config.yaml"
else
  log "WARNING: 'engine: vcc' not found in $HERMES_HOME/config.yaml"
fi
if grep -q 'hermes-vcc-engine' "$HERMES_HOME/config.yaml" 2>/dev/null; then
  log "  config: plugin listed in plugins.enabled (exact-key enablement)"
else
  log "WARNING: plugin NOT in plugins.enabled — Hermes >=1.0.2 will not load it"
fi

log "Done — restart Hermes to activate (manager UI: 'Restart Hermes' on this card). /vcc toggles it in-chat afterwards."
