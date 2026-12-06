#!/usr/bin/env bash
# vllm-model-manager: install ACE-Step 1.5 (git clone + uv-managed venv).
#
# NVIDIA/CUDA: plain `uv sync` (pyproject pins the +cu128 torch).
# AMD/ROCm: pyproject pins CUDA wheels on linux, so we override the torch
# trio with the ROCm build matching the installed /opt/rocm.
#
# Usage: install_acestep.sh <dir>
set -euo pipefail
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

DIR="${1:?usage: install_acestep.sh <dir>}"
DIR="$(eval echo "$DIR")"

if [ -d "$DIR" ] && [ -d "$DIR/.git" ]; then
  log "ACE-Step checkout exists — updating (git pull)…"
  git -C "$DIR" pull || log "WARNING: git pull failed (continuing)"
else
  log "Cloning ACE-Step 1.5…"
  git clone --depth 1 https://github.com/ACE-Music/ACE-Step-1.5 "$DIR"
fi

UV="$(command -v uv || true)"
if [ -z "$UV" ]; then
  log "Installing uv (astral.sh)…"
  curl -LsSf https://astral.sh/uv/install.sh | sh
  UV="$HOME/.local/bin/uv"
fi

source "$(dirname "${BASH_SOURCE[0]}")/media_vendor.sh"
VENDOR="$(detect_gpu_vendor)"

log "uv sync (several GB of wheels)…"
(cd "$DIR" && "$UV" sync)

# pyproject pins CUDA torch on linux. uv sync has NO --override flag (that
# belongs to uv pip compile), and the old .gpu-overrides.txt was never read —
# so the resolved CUDA trio is replaced after the fact instead.
if [ "$VENDOR" = amd ]; then
  log "AMD GPU detected — replacing torch with ROCm $(torch_rocm_ver) wheels (best effort)."
  rocm_torch_install "$DIR/.venv/bin/python" || \
    log "WARNING: ROCm torch replace failed — ACE-Step may fall back to CPU."
elif [ "$VENDOR" = intel ]; then
  log "Intel GPU detected — replacing torch with XPU wheels (Arc; upstream tests"
  log "XPU on Arc iGPUs, discrete Arc expected but untested upstream)."
  "$UV" pip install -p "$DIR/.venv" \
    torch==2.8.0+xpu torchaudio==2.8.0+xpu torchvision==0.23.0+xpu \
    --index-url https://download.pytorch.org/whl/xpu || \
    log "WARNING: XPU torch replace failed — ACE-Step may fall back to CPU."
fi

log "Verifying…"
[ -x "$DIR/.venv/bin/acestep" ] || { log "ERROR: .venv/bin/acestep missing after uv sync"; exit 1; }
"$DIR/.venv/bin/python" -c "import torch; print('torch', torch.__version__, 'gpu available:', torch.cuda.is_available())" || true
log "Done — Gradio UI starts with: $DIR/.venv/bin/acestep (port 7865)"
