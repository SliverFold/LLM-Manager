#!/usr/bin/env bash
# vllm-model-manager: install Basalt (prebuilt release archive)
#
# NVIDIA BLACKWELL-ONLY (sm_120, CUDA 13): the script refuses other
# vendors and refuses non-Blackwell Nvidia cards, because the binary has
# no other kernels. Prebuilt archives need glibc 2.38+ / GLIBCXX_3.4.32.
#
# Usage: install_basalt.sh <dir>
set -euo pipefail
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

DIR="${1:?usage: install_basalt.sh <dir>}"
DIR="$(eval echo "$DIR")"

source "$(dirname "${BASH_SOURCE[0]}")/media_vendor.sh"
VENDOR="$(detect_gpu_vendor)"
if [ "$VENDOR" != nvidia ]; then
  log "ERROR: Basalt is NVIDIA-only (detected: $VENDOR) — and only Blackwell. Nothing to install."
  exit 1
fi
CAPS="$(nvidia-smi --query-gpu=compute_cap --format=csv,noheader 2>/dev/null || true)"
if ! echo "$CAPS" | grep -Eq '^12\.'; then
  log "ERROR: Basalt needs a Blackwell GPU (compute capability 12.x). Found: ${CAPS:-unknown}."
  exit 1
fi

log "Resolving latest basalt release…"
TAG="$(latest_gh_tag jesdga95/basalt)"
[ -n "$TAG" ] || { log "ERROR: cannot resolve latest basalt release"; exit 1; }
log "Latest: $TAG"

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
ASSET="basalt-$TAG-linux-x64.tar.gz"
# Upstream publishes release.json with a sha256 per asset; nothing read it until
# now. The size floor catches an error page, but a truncated or swapped archive
# would install cleanly and only fail at launch. Same rule as the LocalAI card:
# no digest for the exact file we are about to run means we do not run it.
curl -fsSL --retry 3 \
  "https://github.com/jesdga95/basalt/releases/download/$TAG/release.json" \
  -o "$TMP/release.json" || true
WANT="$(awk -v a="\"$ASSET\"" 'index($0,a){f=1;next}
       f && /sha256/ { n=split($0,p,/:/); gsub(/[^0-9a-f]/,"",p[n]); print substr(p[n],1,64); exit }' \
      "$TMP/release.json" 2>/dev/null)"
[ -n "$WANT" ] || { log "ERROR: no sha256 for $ASSET in release.json -- refusing to install an unverified archive."; exit 1; }
curl -fL --retry 3 --progress-bar \
  "https://github.com/jesdga95/basalt/releases/download/$TAG/$ASSET" \
  -o "$TMP/basalt.tar.gz"
GOT="$(sha256sum "$TMP/basalt.tar.gz" | cut -d' ' -f1)"
[ "$WANT" = "$GOT" ] || { log "ERROR: checksum mismatch for $ASSET: expected $WANT got $GOT"; exit 1; }
log "checksum verified ($GOT)"
mkdir -p "$DIR"
tar -xzf "$TMP/basalt.tar.gz" -C "$TMP"
# The archive may root at basalt-<ver>/ — lift whatever holds bin/basalt.
ROOT="$TMP"
[ -d "$ROOT/bin" ] || ROOT="$(find "$TMP" -maxdepth 2 -type d -name bin | head -1)"
[ -n "$ROOT" ] && ROOT="$(dirname "$ROOT")" || { log "ERROR: bin/basalt not in archive"; exit 1; }
cp -a "$ROOT"/. "$DIR"/
chmod +x "$DIR/bin/basalt" 2>/dev/null || true

mkdir -p "$DIR/models"
log "Basalt $TAG installed at $DIR — .basalt packs go in $DIR/models."
log "NOTE: needs CUDA 13 driver and glibc 2.38+; the manager writes basalt_config.json on Start."
