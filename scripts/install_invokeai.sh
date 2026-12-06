#!/usr/bin/env bash
# vllm-model-manager: install InvokeAI (git clone + uv venv + deps)
#
# Idempotent: on a machine that already has it, updates the checkout and
# refreshes deps. AMD GPUs get the ROCm torch build (uv --torch-backend).
#
# Usage: install_invokeai.sh <dir>
set -euo pipefail
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

DIR="${1:?usage: install_invokeai.sh <dir>}"
DIR="$(eval echo "$DIR")"

if [ -d "$DIR" ] && [ -d "$DIR/.git" ]; then
  log "InvokeAI checkout exists — updating (git pull)…"
  git -C "$DIR" pull || log "WARNING: git pull failed (continuing)"
elif [ -d "$DIR" ] && [ -x "$DIR/.venv/bin/invokeai-web" ]; then
  log "InvokeAI already installed at $DIR — refreshing deps only"
else
  log "Cloning InvokeAI…"
  git clone --depth 1 https://github.com/invoke-ai/InvokeAI "$DIR"
fi

UV="$(command -v uv || true)"
if [ -z "$UV" ]; then
  log "Installing uv (astral.sh)…"
  curl -LsSf https://astral.sh/uv/install.sh | sh
  UV="$HOME/.local/bin/uv"
fi
[ -x "$DIR/.venv/bin/python" ] || { log "Creating venv (python 3.12)…"; "$UV" venv "$DIR/.venv" --python 3.12; }

source "$(dirname "${BASH_SOURCE[0]}")/media_vendor.sh"
BACKEND=()
VENDOR="$(detect_gpu_vendor)"
case "$VENDOR" in
  amd)
    log "AMD GPU detected — installing the ROCm torch build first. uv's"
    log "--torch-backend enum has no value for modern ROCm, so the trio is"
    log "pre-seeded into the venv and invokeai's install finds it satisfied."
    rocm_torch_install "$DIR/.venv/bin/python"
    BACKEND=()
    ;;
  nvidia)
    log "NVIDIA GPU detected — uv picks the CUDA torch build (auto)."
    ;;
  intel)
    log "Intel GPU detected — installing the CPU torch build. InvokeAI's Arc path"
    log "needs the separate IPEX/oneAPI stack (see InvokeAI docs); Arc GPU"
    log "acceleration is not configured by this installer yet."
    BACKEND=(--torch-backend=cpu)
    ;;
  *)
    log "No discrete GPU detected — installing CPU torch."
    BACKEND=(--torch-backend=cpu)
    ;;
esac

log "Installing InvokeAI into the venv (this pulls torch + diffusers, a few GB)…"
"$UV" pip install --python "$DIR/.venv/bin/python" \
  "invokeai @ git+https://github.com/invoke-ai/InvokeAI.git" "${BACKEND[@]}"

log "Verifying…"
[ -x "$DIR/.venv/bin/invokeai-web" ] || { log "ERROR: invokeai-web missing after install"; exit 1; }
"$DIR/.venv/bin/python" -c "import torch; print('torch', torch.__version__, 'cuda/rocm available:', torch.cuda.is_available())" || true
log "Done — web UI starts with: $DIR/.venv/bin/invokeai-web --root $DIR --host 127.0.0.1 --port 9090"
