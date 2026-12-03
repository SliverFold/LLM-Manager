#!/usr/bin/env bash
# vllm-model-manager: install DiffRhythm (git clone + venv + deps).
#
# CLI/scripts only — no server. Lyrics need system espeak-ng
# (sudo apt install espeak-ng) which this script does not install.
# On AMD, the pinned torchaudio (2.6.0) predates RDNA4 ROCm wheels, so
# the GPU path is best-effort; the model also runs on CPU.
#
# Usage: install_diffrhythm.sh <dir>
set -euo pipefail
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

DIR="${1:?usage: install_diffrhythm.sh <dir>}"
DIR="$(eval echo "$DIR")"

if [ -d "$DIR" ] && [ -d "$DIR/.git" ]; then
  log "DiffRhythm checkout exists — updating (git pull)…"
  git -C "$DIR" pull || log "WARNING: git pull failed (continuing)"
else
  log "Cloning DiffRhythm…"
  git clone --depth 1 https://github.com/ASLP-lab/DiffRhythm "$DIR"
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
  intel)
    log "ERROR: DiffRhythm supports NVIDIA only (official CUDA Docker; ROCm is"
    log "possible but untested by upstream, Intel unsupported)."
    exit 1
    ;;
  amd)
    ROCM_VER="$(torch_rocm_ver)"
    log "AMD GPU detected — installing ROCm torch first, then the rest of the"
    log "requirements without letting pip re-pull CUDA torch builds."
    "$DIR/.venv/bin/pip" install torch torchvision torchaudio \
      --index-url "https://download.pytorch.org/whl/rocm${ROCM_VER}"
    grep -viE '^(torch|torchvision|torchaudio|triton)([=<> ]|$)' "$DIR/requirements.txt" > "$DIR/.reqs-nontorch.txt"
    "$DIR/.venv/bin/pip" install -r "$DIR/.reqs-nontorch.txt"
    ;;
  nvidia)
    log "NVIDIA GPU detected — requirements.txt pulls the CUDA torch build."
    "$DIR/.venv/bin/pip" install -r "$DIR/requirements.txt"
    ;;
  *)
    log "No discrete GPU detected — installing requirements as-is (CPU torch)."
    "$DIR/.venv/bin/pip" install -r "$DIR/requirements.txt"
    ;;
esac

command -v espeak-ng >/dev/null 2>&1 || log "NOTE: espeak-ng is not installed — singing lyrics will fail (install it with your package manager)."
log "Verifying…"
[ -f "$DIR/infer/infer.py" ] || { log "ERROR: infer/infer.py missing"; exit 1; }
log "Done — generate with: $DIR/.venv/bin/python $DIR/infer/infer.py (see scripts/infer_prompt_ref.sh)"
