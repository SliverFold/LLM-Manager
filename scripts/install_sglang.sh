#!/usr/bin/env bash
# vllm-model-manager: install SGLang (uv venv + sglang[all])
#
# Vendor-aware: Nvidia gets the default CUDA wheels, AMD gets the ROCm
# torch build first (Radeon support needs ROCm 7.14+; AITER kernels may
# not cover gfx1201 — the manager launches with SGLANG_USE_AITER=0 there),
# Intel Arc B-series uses the XPU torch index. CPU-only as last resort.
#
# Usage: install_sglang.sh <dir>
set -euo pipefail
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

DIR="${1:?usage: install_sglang.sh <dir>}"
DIR="$(eval echo "$DIR")"

UV="$(command -v uv || true)"
if [ -z "$UV" ]; then
  log "Installing uv (astral.sh)…"
  curl -LsSf https://astral.sh/uv/install.sh | sh
  UV="$HOME/.local/bin/uv"
fi
[ -d "$DIR" ] || mkdir -p "$DIR"
[ -x "$DIR/.venv/bin/python" ] || { log "Creating venv (python 3.12)…"; "$UV" venv "$DIR/.venv" --python 3.12; }

source "$(dirname "${BASH_SOURCE[0]}")/media_vendor.sh"
VENDOR="$(detect_gpu_vendor)"
EXTRA=()
case "$VENDOR" in
  amd)
    log "AMD GPU detected — installing the ROCm torch build for this machine."
    rocm_torch_install "$DIR/.venv/bin/python" || \
      log "WARNING: ROCm torch install failed — SGLang will fall back to CPU."
    EXTRA=()
    ;;
  nvidia)
    log "NVIDIA GPU detected — CUDA wheels from PyPI."
    ;;
  intel)
    log "Intel GPU detected — XPU torch from the PyTorch XPU index (Arc B-series only)."
    "$UV" pip install -p "$DIR/.venv" torch torchaudio \
      --index-url https://download.pytorch.org/whl/xpu || \
      log "WARNING: XPU torch install failed — SGLang will fall back to CPU."
    ;;
  *)
    log "No CUDA/ROCm/Intel GPU found — installing CPU-only build."
    EXTRA=(--torch-backend=cpu)
    ;;
esac

log "Installing sglang[all] (large: pulls torch + flash-attn bits)…"
"$UV" pip install -p "$DIR/.venv" "${EXTRA[@]}" "sglang[all]" || \
  log "WARNING: sglang[all] install failed — on AMD the ROCm build may need the official docker image instead (see docs.sglang.io)."

# The warning above lets a broken install pass as 'updated'. Verify the
# package is actually importable before calling it done.
"$DIR/.venv/bin/python" -c "import sglang" >/dev/null 2>&1 || {
  log "ERROR: sglang is not importable in $DIR/.venv — the install did not succeed. On AMD, the supported path is the official docker image (docs.sglang.io) rather than local wheels."
  exit 1
}

mkdir -p "$DIR/models"
log "SGLang ready at $DIR — models go in $DIR/models, server: sglang serve --model-path <dir>."
