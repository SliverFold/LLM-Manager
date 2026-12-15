#!/usr/bin/env bash
# Install LLaMA-Factory (Training Center engine #2: CLI + LLaMA Board webui).
#
# AMD/ROCm note: the FULL torch trio (torch/torchvision/torchaudio — the
# package requires all three) is installed from ROCm wheels BEFORE the package
# itself. pip must never see a partial set: PyPI torchaudio pins the exact CUDA
# torch build and would silently replace ROCm wheels. Newer Radeon GPUs use
# AMD's per-arch wheel repo (repo.amd.com/rocm/whl/gfx.../); the pytorch.org
# ROCm leaves are older and lack RDNA4 builds. bf16->fp16 and other Radeon
# tweaks live in the generated run configs, not here.
#
#   $1 = checkout dir (default ~/llama-factory); venv lives at $1/.venv.
set -uo pipefail
DIR="${1:-$HOME/llama-factory}"
DIR="${DIR/#\~/$HOME}"   # bash never expands ~ inside arguments; do it here
log() { printf '%s\n' "$*"; }

command -v git >/dev/null 2>&1 || { log "ERROR: git is required"; exit 2; }
command -v python3 >/dev/null 2>&1 || { log "ERROR: python3 is required"; exit 2; }

if [ -d "$DIR/.git" ]; then
  log "== updating checkout: $DIR"
  git -C "$DIR" pull --ff-only || log "WARN: git pull failed; continuing with the local checkout"
else
  log "== cloning LLaMA-Factory into $DIR"
  git clone --depth 1 https://github.com/hiyouga/LLaMA-Factory "$DIR" || { log "ERROR: clone failed"; exit 2; }
fi

VENV="$DIR/.venv"
if [ ! -x "$VENV/bin/python" ]; then
  log "== creating venv: $VENV"
  python3 -m venv "$VENV" || { log "ERROR: venv creation failed"; exit 2; }
fi
PIP="$VENV/bin/pip"

log "== vendor detection"
if [ -e /dev/kfd ]; then
  # AMD GPU + ROCm kernel driver. Install the FULL torch trio (torchaudio is a
  # hard dep and its PyPI wheel pins the exact CUDA torch build — a partial
  # ROCm set gets silently replaced) from ROCm wheels before the package.
  # Newer Radeon GPUs (RDNA3/4, Strix) get official wheels from AMD's per-arch
  # repo; download.pytorch.org rocm leaves are older and lack those builds.
  log "   AMD GPU detected -> ROCm PyTorch"
  GFX="$( { rocm-smi --showhw 2>/dev/null; rocminfo 2>/dev/null; } \
          | grep -oE 'gfx[0-9a-fA-F]+' | grep -vi generic | sort -u | head -1)"
  GFX="${GFX,,}"; LEAF=""
  case "$GFX" in
    gfx90[68]|gfx90a) LEAF=gfx90X-dcgpu ;;
    gfx94*) LEAF=gfx94X-dcgpu ;;
    gfx95*) LEAF=gfx950-dcgpu ;;
    gfx101*|gfx103*) LEAF=gfx103X-all ;;
    gfx110*) LEAF=gfx110X-dgpu ;;
    gfx115[0-2]) LEAF="$GFX" ;;       # Strix Halo etc: exact-arch leaves
    gfx120*) LEAF=gfx120X-all ;;      # RDNA4 (R9700 / RX 9070 family)
  esac
  log "   gfx arch: ${GFX:-unknown}  wheel leaf: ${LEAF:-none}"
  idx_ok=0
  if [ -n "$LEAF" ]; then
    "$PIP" install torch torchvision torchaudio \
      --index-url "https://repo.amd.com/rocm/whl/$LEAF/" \
      && idx_ok=1 || log "   WARN: no $LEAF wheels for this python; trying PyTorch ROCm index"
  fi
  if [ $idx_ok -eq 0 ]; then
    "$PIP" install torch torchvision torchaudio --index-url https://download.pytorch.org/whl/rocm7.0 \
      || "$PIP" install torch torchvision torchaudio --index-url https://download.pytorch.org/whl/rocm6.4 \
      || { log "ERROR: could not install ROCm torch wheels"; exit 3; }
  fi
  # [metrics] only: torch extra would resolve the default (CUDA) build.
  log "== pip install -e '.[metrics]' (~2-5 min)"
  "$PIP" install -e "$DIR[metrics]" || { log "ERROR: llamafactory install failed"; exit 3; }
  "$PIP" install accelerate peft trl datasets || log "WARN: dependency pre-install reported an issue; the -e install above already pulled them"
  # Guard: some transitive dep may still have swapped in a CUDA torch. Fix it
  # in place rather than leave a venv where torch.cuda.is_available() is False.
  if ! "$VENV/bin/python" -c 'import torch,sys; sys.exit(0 if torch.version.hip else 1)' 2>/dev/null; then
    log "WARN: non-ROCm torch detected after install — reinstalling ROCm set"
    "$PIP" install --force-reinstall --no-deps torch torchvision torchaudio \
      --index-url "https://repo.amd.com/rocm/whl/${LEAF:-gfx120X-all}/" || \
      "$PIP" install --force-reinstall --no-deps torch torchvision torchaudio \
      --index-url https://download.pytorch.org/whl/rocm7.0 || true
    "$VENV/bin/python" -c 'import torch,sys; sys.exit(0 if torch.version.hip else 1)' 2>/dev/null \
      || { log "ERROR: torch in $VENV is not a ROCm build; Training Center runs will fail"; exit 3; }
  fi
else
  log "   no /dev/kfd — letting the package resolve its own torch (CUDA build on NVIDIA)"
  log "== pip install -e '.[torch,metrics]' (~5-15 min, downloads torch wheels)"
  "$PIP" install -e "$DIR[torch,metrics]" || { log "ERROR: llamafactory install failed"; exit 3; }
fi

if [ -x "$VENV/bin/llamafactory-cli" ]; then
  VER=$("$VENV/bin/python" -c "import importlib.metadata as m; print(m.version('llamafactory'))" 2>/dev/null || echo "?")
  log "READY: venv=$VENV  llamafactory=$VER  (cli: $VENV/bin/llamafactory-cli, webui port 7860)"
else
  log "WARN: llamafactory-cli not found in $VENV/bin — check install output above"
  exit 1
fi
