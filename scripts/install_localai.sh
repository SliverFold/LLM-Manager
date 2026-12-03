#!/usr/bin/env bash
# vllm-model-manager: install LocalAI — a single official release binary.
# Idempotent: re-download only when the installed binary reports an older
# version than the latest GitHub release.
#
# Usage: install_localai.sh <dir>
set -euo pipefail
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

DIR="${1:?usage: install_localai.sh <dir>}"
DIR="$(eval echo "$DIR")"
mkdir -p "$DIR"

log "Resolving the latest LocalAI release…"
TAG="$(curl -fsSL https://api.github.com/repos/mudler/LocalAI/releases/latest | python3 -c 'import json,sys; print(json.load(sys.stdin)["tag_name"])')"
log "Latest release: $TAG"

if [ -x "$DIR/local-ai" ]; then
  CUR="$("$DIR/local-ai" --version 2>/dev/null | grep -oE 'v?[0-9]+\.[0-9]+\.[0-9]+' | head -1 || true)"
  if [ "v${CUR#v}" = "$TAG" ]; then
    log "Already at $TAG — nothing to do."
    exit 0
  fi
  log "Updating ($CUR -> $TAG)…"
fi

ASSET="local-ai-${TAG}-linux-amd64"
log "Downloading $ASSET (~200 MB)…"
curl -fL --retry 3 -o "$DIR/local-ai.tmp" \
  "https://github.com/mudler/LocalAI/releases/download/${TAG}/${ASSET}"
chmod +x "$DIR/local-ai.tmp"
mv -f "$DIR/local-ai.tmp" "$DIR/local-ai"

log "Verifying…"
"$DIR/local-ai" --version || true
log "Done — server starts with: $DIR/local-ai (web UI on the port passed to it)"
