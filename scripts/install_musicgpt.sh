#!/usr/bin/env bash
# vllm-model-manager: install MusicGPT — a single official release binary
# (Rust, no Python). Idempotent: re-download only for a newer release.
#
# Usage: install_musicgpt.sh <dir>
set -euo pipefail
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

DIR="${1:?usage: install_musicgpt.sh <dir>}"
DIR="$(eval echo "$DIR")"
mkdir -p "$DIR"

log "Resolving the latest MusicGPT release…"
TAG="$(curl -fsSL https://api.github.com/repos/gabotechs/MusicGPT/releases/latest | python3 -c 'import json,sys; print(json.load(sys.stdin)["tag_name"])')"
log "Latest release: $TAG"

if [ -x "$DIR/musicgpt" ]; then
  CUR="$("$DIR/musicgpt" --version 2>/dev/null | grep -oE 'v?[0-9]+\.[0-9]+\.[0-9]+' | head -1 || true)"
  if [ "${CUR#v}" = "${TAG#v}" ]; then
    log "Already at $TAG — nothing to do."
    exit 0
  fi
  log "Updating ($CUR -> $TAG)…"
fi

ASSET="musicgpt-x86_64-unknown-linux-gnu"
log "Downloading $ASSET…"
curl -fL --retry 3 -o "$DIR/musicgpt.tmp" \
  "https://github.com/gabotechs/MusicGPT/releases/download/${TAG}/${ASSET}"
chmod +x "$DIR/musicgpt.tmp"
mv -f "$DIR/musicgpt.tmp" "$DIR/musicgpt"

log "Verifying…"
"$DIR/musicgpt" --version || true
log "Done — chat UI starts with: $DIR/musicgpt -p 8642"
