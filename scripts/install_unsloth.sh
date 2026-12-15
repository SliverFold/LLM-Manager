#!/usr/bin/env bash
# Install the Training Center backend: Unsloth + Unsloth Studio.
#
# AMD/ROCm note: the official installer run from a checkout (./install.sh
# --local) is the documented ROCm path — it pins the vendor-correct ROCm
# torch wheels itself. We never let pip pull CUDA wheels here.
#
#   $1 = checkout dir (default ~/unsloth); Studio lives at $1/studio.
# The manager owns start/stop for Studio, so installer autostart is skipped.
set -uo pipefail
DIR="${1:-$HOME/unsloth}"
DIR="${DIR/#\~/$HOME}"   # bash never expands ~ inside arguments; do it here
log() { printf '%s\n' "$*"; }

command -v git >/dev/null 2>&1 || { log "ERROR: git is required"; exit 2; }

if [ -d "$DIR/.git" ]; then
  log "== updating checkout: $DIR"
  git -C "$DIR" pull --ff-only || log "WARN: git pull failed; continuing with the local checkout"
else
  log "== cloning unsloth into $DIR"
  git clone --depth 1 https://github.com/unslothai/unsloth "$DIR" || { log "ERROR: clone failed"; exit 2; }
fi

cd "$DIR"
log "== ./install.sh --local (pins ROCm PyTorch on AMD cards; ~5-15 min, downloads torch wheels)"
export UNSLOTH_STUDIO_HOME="$DIR/studio"
export UNSLOTH_SKIP_AUTOSTART=1
./install.sh --local
rc=$?
if [ $rc -ne 0 ]; then
  log "ERROR: install.sh exited with rc=$rc — scroll up for the failing step"
  exit $rc
fi

VENV="$DIR/studio/unsloth_studio"
if [ -x "$VENV/bin/python" ]; then
  log "READY: venv=$VENV"
else
  log "WARN: expected venv not found at $VENV — check install output above"
  exit 1
fi
