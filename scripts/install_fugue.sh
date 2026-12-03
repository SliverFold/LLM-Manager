#!/usr/bin/env bash
# vllm-model-manager: install Fugue (bmaltais) using its own install.sh.
#
# Fugue ships as an AppImage + generation-helper tarballs (pre-releases).
# We force --appimage so it never needs sudo/pacman (CachyOS is Arch-based
# and the upstream script would otherwise try `sudo pacman -U`), and point
# --dir at our managed directory.
#
# Usage: install_fugue.sh <dir>
set -euo pipefail
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

DIR="${1:?usage: install_fugue.sh <dir>}"
DIR="$(eval echo "$DIR")"
mkdir -p "$DIR"

log "Fetching Fugue's official installer…"
curl -fsSL -o "$DIR/.install.sh" \
  https://raw.githubusercontent.com/bmaltais/fugue/main/install.sh

log "Running it (AppImage mode, --dir $DIR)…"
bash "$DIR/.install.sh" --appimage --dir "$DIR"

log "Verifying…"
ls "$DIR"/fugue "$DIR"/Fugue*.AppImage >/dev/null 2>&1 || {
  log "ERROR: no Fugue AppImage landed in $DIR"; exit 1; }
chmod +x "$DIR"/fugue "$DIR"/Fugue*.AppImage 2>/dev/null || true
log "Done — desktop app; launch it from the media card (no web UI port)."
