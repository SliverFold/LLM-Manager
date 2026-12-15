#!/usr/bin/env bash
# Install LLaMA-Factory (Training Center engine #2: CLI + LLaMA Board webui).
#
# AMD/ROCm note: torch is installed from the PyTorch ROCm index BEFORE the
# package itself, so pip never pulls CUDA wheels (AMD's official LLaMA-Factory
# playbook does the same). bf16->fp16 and other Radeon tweaks live in the
# generated run configs, not here.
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
  # AMD GPU + ROCm kernel driver: install ROCm torch first (try current index,
  # fall back to the previous one; both fail fast on 404).
  log "   AMD GPU detected -> ROCm PyTorch"
  "$PIP" install torch torchvision --index-url https://download.pytorch.org/whl/rocm7.0 \
    || "$PIP" install torch torchvision --index-url https://download.pytorch.org/whl/rocm6.4 \
    || { log "ERROR: could not install ROCm torch wheels"; exit 3; }
  # [metrics] only: torch extra would resolve the default (CUDA) build.
  log "== pip install -e '.[metrics]' (~2-5 min)"
  "$PIP" install -e "$DIR[metrics]" || { log "ERROR: llamafactory install failed"; exit 3; }
  "$PIP" install accelerate peft trl datasets || log "WARN: dependency pre-install reported an issue; the -e install above already pulled them"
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
