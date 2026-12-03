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

AMD=false
( lspci 2>/dev/null | grep -qi 'amd' && lspci 2>/dev/null | grep -qi 'vga\|display' ) && AMD=true
EXTRA=()
if $AMD; then
  ROCM_VER="$(ls -d /opt/rocm-* 2>/dev/null | sed 's/.*rocm-//' | sort -Vr | head -1 | cut -d. -f1-2 || true)"
  [ -n "$ROCM_VER" ] || ROCM_VER="6.4"
  log "AMD GPU detected — overriding torch with ROCm $ROCM_VER wheels (best effort)."
  cat > "$DIR/.rocm-overrides.txt" <<EOF
torch==2.8.0+rocm${ROCM_VER}
torchaudio==2.8.0+rocm${ROCM_VER}
torchvision==0.23.0+rocm${ROCM_VER}
EOF
  EXTRA=(--override "$DIR/.rocm-overrides.txt"
         --extra-index-url "https://download.pytorch.org/whl/rocm${ROCM_VER}")
fi

log "uv sync (several GB of wheels)…"
(cd "$DIR" && "$UV" sync "${EXTRA[@]+"${EXTRA[@]}"}")

log "Verifying…"
[ -x "$DIR/.venv/bin/acestep" ] || { log "ERROR: .venv/bin/acestep missing after uv sync"; exit 1; }
"$DIR/.venv/bin/python" -c "import torch; print('torch', torch.__version__, 'gpu available:', torch.cuda.is_available())" || true
log "Done — Gradio UI starts with: $DIR/.venv/bin/acestep (port 7865)"
