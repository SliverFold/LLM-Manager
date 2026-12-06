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
  # No api.github.com here — it rate-limits residential IPs with empty/429
  # bodies that used to crash this lookup. Scrape the release tag from the
  # HTML releases page (covers pre-releases, which /releases/latest skips),
  # then read that release's asset list.
  TAG="$(curl -fsSL 'https://github.com/bmaltais/fugue/releases' 2>/dev/null \
        | grep -oE '/bmaltais/fugue/releases/tag/[^"?]+' | head -1 | sed 's#.*/tag/##' || true)"
  [ -n "$TAG" ] || TAG="$(latest_gh_tag bmaltais/fugue)"
  case "$TAG" in */*|'') TAG="" ;; esac   # landed on /releases → no tagged release
  HELPER_URL=""
  if [ -n "$TAG" ]; then
    HELPER_URL="$(curl -fsSL "https://github.com/bmaltais/fugue/releases/expanded_assets/$TAG" 2>/dev/null \
      | grep -oE 'https://github\.com/[^"]*helper[^"]*\.(tar\.gz|tar\.zst|AppImage)' \
      | grep -i -- "$WANT" | head -1 || true)"
  fi
  if [ -n "$HELPER_URL" ]; then
    log "Fetching $VENDOR generation helper: $HELPER_URL"
    curl -fsSL -o "$DIR/.helper.tar" "$HELPER_URL" && {
      case "$HELPER_URL" in
        *.tar.zst) tar --zstd -xf "$DIR/.helper.tar" -C "$DIR" ;;
        *.tar.gz)  tar -xzf "$DIR/.helper.tar" -C "$DIR" ;;
        *)         HB="$(basename "$HELPER_URL")"
                   cp "$DIR/.helper.tar" "$DIR/fugue-helper.${HB##*.}" ;;
      esac
      chmod +x "$DIR"/fugue-helper* 2>/dev/null || true
    } || log "WARNING: helper download failed — Fugue will run without GPU generation"
  elif [ -n "$TAG" ]; then
    log "NOTE: no $WANT helper asset in $TAG — the AppImage may"
    log "still generate on CPU, or see the project's docs/helper.md."
  else
    log "NOTE: could not resolve a tagged Fugue release (only pre-releases? network?) — skipping the helper lookup."
  fi
fi
log "Done — desktop app; launch it from the media card (no web UI port)."
