#!/usr/bin/env bash
# vllm-model-manager: install TensorRT-LLM (uv venv + tensorrt-llm)
#
# NVIDIA-ONLY: TensorRT-LLM has no ROCm/Intel path — the script refuses
# anything else. Needs CUDA 12.x/13 drivers and ~10 GB of wheels.
#
# Usage: install_tensorrt.sh <dir>
set -euo pipefail
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

DIR="${1:?usage: install_tensorrt.sh <dir>}"
DIR="$(eval echo "$DIR")"

source "$(dirname "${BASH_SOURCE[0]}")/media_vendor.sh"
VENDOR="$(detect_gpu_vendor)"
if [ "$VENDOR" != nvidia ]; then
  log "ERROR: TensorRT-LLM is NVIDIA-only (detected: $VENDOR). Nothing to install."
  exit 1
fi

UV="$(command -v uv || true)"
if [ -z "$UV" ]; then
  log "Installing uv (astral.sh)…"
  curl -LsSf https://astral.sh/uv/install.sh | sh
  UV="$HOME/.local/bin/uv"
fi
[ -d "$DIR" ] || mkdir -p "$DIR"
[ -x "$DIR/.venv/bin/python" ] || { log "Creating venv (python 3.12)…"; "$UV" venv "$DIR/.venv" --python 3.12; }

log "Installing tensorrt-llm (large wheel set, needs NVIDIA driver with CUDA 12/13)…"
"$UV" pip install -p "$DIR/.venv" tensorrt-llm

mkdir -p "$DIR/models"
log "TensorRT-LLM ready at $DIR — serve: .venv/bin/trtllm-serve <hf-model-dir> --port 8010."
