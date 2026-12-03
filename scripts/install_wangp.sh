#!/usr/bin/env bash
# vllm-model-manager: install WanGP (git clone + venv + deps)
#
# Idempotent: updates the checkout and refreshes deps when already present.
# AMD GPUs get the ROCm torch build from the pytorch wheel index matching
# the installed /opt/rocm, before requirements.txt installs the rest.
#
# Usage: install_wangp.sh <dir>
set -euo pipefail
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

DIR="${1:?usage: install_wangp.sh <dir>}"
DIR="$(eval echo "$DIR")"

if [ -d "$DIR" ] && [ -d "$DIR/.git" ]; then
  log "WanGP checkout exists — updating (git pull)…"
  git -C "$DIR" pull || log "WARNING: git pull failed (continuing)"
elif [ -f "$DIR/wgp.py" ]; then
  log "WanGP already present at $DIR — refreshing deps only"
else
  log "Cloning WanGP…"
  git clone --depth 1 https://github.com/deepbeepmeep/WanGP "$DIR"
fi

PYBIN=""
for p in python3.12 python3.11 python3.13 python3; do
  PYBIN="$(command -v "$p" || true)"; [ -n "$PYBIN" ] && break
done
[ -n "$PYBIN" ] || { log "ERROR: no python found"; exit 1; }
[ -x "$DIR/.venv/bin/python" ] || { log "Creating venv ($PYBIN)…"; "$PYBIN" -m venv "$DIR/.venv"; }
"$DIR/.venv/bin/python" -m pip install -q -U pip setuptools wheel

source "$(dirname "${BASH_SOURCE[0]}")/media_vendor.sh"
VENDOR="$(detect_gpu_vendor)"
case "$VENDOR" in
  amd)
    ROCM_VER="$(torch_rocm_ver)"
    log "AMD GPU detected — installing ROCm torch (rocm$ROCM_VER) first…"
    "$DIR/.venv/bin/pip" install torch torchvision torchaudio \
      --index-url "https://download.pytorch.org/whl/rocm${ROCM_VER}"
    ;;
  nvidia)
    log "NVIDIA GPU detected — the default PyPI torch wheels are CUDA builds."
    ;;
  intel)
    log "ERROR: WanGP supports NVIDIA and AMD RDNA2+ only — no Intel/Arc backend."
    exit 1
    ;;
  *)
    log "No discrete GPU detected — installing CPU torch (video generation will be very slow)."
    ;;
esac

log "Installing WanGP dependencies (requirements.txt — several GB)…"
"$DIR/.venv/bin/pip" install -r "$DIR/requirements.txt"

log "Verifying…"
[ -f "$DIR/wgp.py" ] || { log "ERROR: wgp.py missing"; exit 1; }
"$DIR/.venv/bin/python" -c "import torch; print('torch', torch.__version__, 'gpu available:', torch.cuda.is_available())" || true
log "Done — web UI starts with: $DIR/.venv/bin/python $DIR/wgp.py (port 7860)"
