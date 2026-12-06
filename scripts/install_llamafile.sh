#!/usr/bin/env bash
# vllm-model-manager: install llamafile (single GitHub release binary)
#
# The 0.10.* Linux binary bundles CUDA and Vulkan backends (driver-only,
# no SDK needed) — Nvidia and Intel work out of the box; AMD works via
# Vulkan, or ROCm after dropping the separate ggml-rocm.so from
# huggingface.co/mozilla-ai/llamafile_<ver> next to the binary.
#
# Usage: install_llamafile.sh <dir>
set -euo pipefail
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

DIR="${1:?usage: install_llamafile.sh <dir>}"
DIR="$(eval echo "$DIR")"
mkdir -p "$DIR"

log "Resolving latest llamafile release…"
source "$(dirname "${BASH_SOURCE[0]}")/media_vendor.sh"
TAG="$(latest_gh_tag mozilla-ai/llamafile)"
[ -n "$TAG" ] || { log "ERROR: cannot resolve latest llamafile release"; exit 1; }
log "Latest: $TAG"

log "Downloading llamafile-$TAG…"
curl -fL --retry 3 --progress-bar \
  "https://github.com/mozilla-ai/llamafile/releases/download/$TAG/llamafile-$TAG" \
  -o "$DIR/llamafile.part"
mv "$DIR/llamafile.part" "$DIR/llamafile"
chmod +x "$DIR/llamafile"

mkdir -p "$DIR/models"
log "llamafile $TAG at $DIR/llamafile — GGUF models go in $DIR/models."
