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
# --no-desktop skips upstream's desktop-launcher extraction, which is broken
# against the type2 AppImage runtime ('Unexpected argument count: 5') and
# pointless for us — the manager launches the binary directly. Older
# install.sh without the flag: rerun plain and tolerate the launcher-step
# failure as long as the AppImage itself landed.
if ! bash "$DIR/.install.sh" --appimage --no-desktop --dir "$DIR"; then
  if [ -x "$DIR/fugue" ] || ls "$DIR"/Fugue*.AppImage >/dev/null 2>&1; then
    log "installer errored, but the AppImage is in place — continuing"
  else
    bash "$DIR/.install.sh" --appimage --dir "$DIR"
  fi
fi

log "Verifying…"
# Upstream's installer names the AppImage 'fugue' (older builds used
# Fugue-*.AppImage) — require EITHER, not both: 'ls a b*' exits non-zero when
# one glob misses, which falsely failed the job after a perfect install.
if ! { [ -x "$DIR/fugue" ] || ls "$DIR"/Fugue*.AppImage >/dev/null 2>&1; }; then
  log "ERROR: no Fugue AppImage landed in $DIR"; exit 1; fi
chmod +x "$DIR"/fugue "$DIR"/Fugue*.AppImage 2>/dev/null || true

# The AppImage itself carries no generation helper (CUDA for NVIDIA, Vulkan
# otherwise). If the upstream installer didn't drop one next to it, fetch the
# helper asset from the newest release and unpack it into $DIR — the manager
# exports FUGUE_HELPER at launch when it finds one.
source "$(dirname "${BASH_SOURCE[0]}")/media_vendor.sh"
VENDOR="$(detect_gpu_vendor)"
case "$VENDOR" in nvidia) WANT=cuda ;; cpu) WANT=cpu ;; *) WANT=vulkan ;; esac
if ! ls "$DIR"/fugue-helper* >/dev/null 2>&1; then
  HELPER_URL="$(curl -fsSL 'https://api.github.com/repos/bmaltais/fugue/releases?per_page=3' \
    | python3 -c "
import json,sys,re
want=re.compile(r'helper.*(${WANT})', re.I)
for rel in json.load(sys.stdin):
    for a in rel.get('assets', []):
        if want.search(a['name']) and a['name'].endswith(('.tar.gz', '.tar.zst', '.AppImage')):
            print(a['browser_download_url']); sys.exit()
" 2>/dev/null || true)"
  if [ -n "$HELPER_URL" ]; then
    log "Fetching $VENDOR generation helper: $HELPER_URL"
    curl -fsSL -o "$DIR/.helper.tar" "$HELPER_URL" && {
      case "$HELPER_URL" in
        *.tar.zst) tar --zstd -xf "$DIR/.helper.tar" -C "$DIR" ;;
        *.tar.gz)  tar -xzf "$DIR/.helper.tar" -C "$DIR" ;;
        *)         cp "$DIR/.helper.tar" "$DIR/fugue-helper$(dirname "$HELPER_URL" | xargs basename | sed 's/.*\.\([a-z]*\)$/\.\1/')" ;;
      esac
      chmod +x "$DIR"/fugue-helper* 2>/dev/null || true
    } || log "WARNING: helper download failed — Fugue will run without GPU generation"
  else
    log "NOTE: no $WANT helper asset in recent Fugue releases — the AppImage may"
    log "still generate on CPU, or see the project's docs/helper.md."
  fi
fi
log "Done — desktop app; launch it from the media card (no web UI port)."
