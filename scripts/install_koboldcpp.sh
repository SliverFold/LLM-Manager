#!/usr/bin/env bash
# vllm-model-manager: install KoboldCpp (single GitHub release binary)
#
# Vendor-aware: Nvidia gets the CUDA build, AMD/Intel/CPU get the nocuda
# build (its Vulkan backend covers both — the manager adds --usevulkan).
# Re-running updates the binary in place.
#
# Usage: install_koboldcpp.sh <dir>
set -euo pipefail
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

DIR="${1:?usage: install_koboldcpp.sh <dir>}"
DIR="$(eval echo "$DIR")"
mkdir -p "$DIR"

source "$(dirname "${BASH_SOURCE[0]}")/media_vendor.sh"
VENDOR="$(detect_gpu_vendor)"
if [ "$VENDOR" = nvidia ]; then
  ASSET="koboldcpp-linux-x64"          # CUDA build
  OUT="$DIR/koboldcpp"
else
  ASSET="koboldcpp-linux-x64-nocuda"   # CPU + Vulkan
  OUT="$DIR/koboldcpp-nocuda"
fi

log "Downloading $ASSET ($VENDOR build)…"
curl -fL --retry 3 --progress-bar \
  "https://github.com/LostRuins/koboldcpp/releases/latest/download/$ASSET" \
  -o "$OUT.part"
mv "$OUT.part" "$OUT"
chmod +x "$OUT"

# Remember the version for the card badge (the binary prints it on --help).
VER="$("$OUT" --help 2>&1 | grep -oE ' koboldcpp v[0-9.]+' | head -1 | tr -d ' ' || true)"
log "KoboldCpp ${VER:-installed} at $OUT — GGUF models go in $DIR/models."
mkdir -p "$DIR/models"
