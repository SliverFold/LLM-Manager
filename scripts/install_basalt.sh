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
TAG="$(curl -fsL https://api.github.com/repos/jesdga95/basalt/releases/latest |
      python3 -c 'import json,sys; print(json.load(sys.stdin)["tag_name"])')"
log "Latest: $TAG"

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
curl -fL --retry 3 --progress-bar \
  "https://github.com/jesdga95/basalt/releases/download/$TAG/basalt-$TAG-linux-x64.tar.gz" \
  -o "$TMP/basalt.tar.gz"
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
