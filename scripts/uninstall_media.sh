#!/usr/bin/env bash
# vllm-model-manager: uninstall one media backend — stop its processes,
# then delete its managed directory. Model weights under that directory go
# with it (they live inside the backend's dir by design).
#
# Usage: uninstall_media.sh <slug> <dir>
set -euo pipefail
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

SLUG="${1:?usage: uninstall_media.sh <slug> <dir>}"
DIR="${2:?usage: uninstall_media.sh <slug> <dir>}"
DIR="$(eval echo "$DIR")"

# Path-anchored patterns: they match the real binaries but never this
# script's own cmdline (which only carries the bare dir argument).
case "$SLUG" in
  invokeai) PATTERNS=("$DIR/.venv/bin/invokeai" "$DIR/.venv/bin/invokeai-web" "$DIR/.venv/bin/python3.12 invokeai" ) ;;
  wangp)    PATTERNS=("$DIR/wgp.py") ;;
  acestep)  PATTERNS=("$DIR/.venv/bin/acestep") ;;
  localai)  PATTERNS=("$DIR/local-ai") ;;
  litellm)  PATTERNS=("$DIR/venv/bin/litellm" "$DIR/venv/bin/python.* litellm") ;;
  musicgpt) PATTERNS=("$DIR/musicgpt") ;;
  fugue)    PATTERNS=("$DIR/fugue") ;;
  diffrhythm) PATTERNS=() ;;
  sglang)   PATTERNS=("$DIR/.venv/bin/sglang" "$DIR/.venv/bin/python -m sglang") ;;
  tensorrt) PATTERNS=("$DIR/.venv/bin/trtllm-serve" "$DIR/.venv/bin/python -m tensorrt") ;;
  koboldcpp) PATTERNS=("$DIR/koboldcpp" "$DIR/koboldcpp-nocuda") ;;
  llamafile) PATTERNS=("$DIR/llamafile") ;;
  basalt)   PATTERNS=("$DIR/bin/basalt" "$DIR/basalt") ;;
  *) log "ERROR: unknown media backend: $SLUG"; exit 1 ;;
esac

for pat in ${PATTERNS[@]+"${PATTERNS[@]}"}; do
  if pkill -f -- "$pat" 2>/dev/null; then
    log "Stopped processes matching: $pat"
  fi
done
sleep 1
for pat in ${PATTERNS[@]+"${PATTERNS[@]}"}; do
  pkill -9 -f -- "$pat" 2>/dev/null || true
done

if [ -d "$DIR" ]; then
  log "Removing $DIR…"
  rm -rf -- "$DIR"
else
  log "$DIR does not exist — nothing to remove."
fi

# LocalAI keeps gallery models in the XDG dir; drop them too so re-install
# starts clean (the shared ~/.cache blobs are left alone).
if [ "$SLUG" = "localai" ] && [ -d "$HOME/.local/share/local-ai/models" ]; then
  log "Removing LocalAI gallery models (~/.local/share/local-ai/models)…"
  rm -rf "$HOME/.local/share/local-ai/models"
fi

log "Done — $SLUG uninstalled."
