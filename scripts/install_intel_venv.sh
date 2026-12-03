#!/usr/bin/env bash
# vllm-model-manager: provision the intelligence-benchmark venv (~/.eval-venv).
#
# lm-eval-harness + CPU torch (the evals call the service over HTTP; no local
# GPU compute) + the OpenAI-completions backend. Then pre-download the three
# datasets the brains suite uses so the first benchmark run starts instantly.
#
# Idempotent: safe to re-run as an "update" (upgrades in place).
set -uo pipefail
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

VENV="${1:-$HOME/.eval-venv}"
LM_EVAL_VERSION="${LM_EVAL_VERSION:-0.4.9.1}"

command -v uv >/dev/null 2>&1 || { log "ERROR: uv not found (curl -LsSf https://astral.sh/uv/install.sh | sh)"; exit 1; }

log "=== Provisioning eval venv: $VENV ==="
if [ ! -x "$VENV/bin/python" ]; then
  uv venv --python 3.12 "$VENV"
fi
# CPU torch FIRST from the PyTorch CPU index — plain `lm-eval` would otherwise
# resolve the multi-GB CUDA wheel tree (and a flaky link turns that into a
# connection-reset failure mid-download).
uv pip install -p "$VENV/bin/python" \
  --extra-index-url https://download.pytorch.org/whl/cpu --index-strategy unsafe-best-match torch \
  || { log "ERROR: CPU torch install failed"; exit 1; }
uv pip install -p "$VENV/bin/python" "lm-eval[ifeval,api]==$LM_EVAL_VERSION" \
  "transformers<5" "datasets>=4,<5" "huggingface-hub>=0.34,<1" \
  || { log "ERROR: lm-eval install failed"; exit 1; }
# extras/pins, all learned the hard way:
#  - 'api' (tenacity + openai client) is what local-chat-completions needs
#    ('openai' is not a real extra);
#  - transformers<5: lm-eval 0.4.9 imports AutoModelForVision2Seq at module
#    import time and transformers v5 removed it;
#  - datasets>=4: google/IFEval's hub revision uses the 'Json' feature type,
#    which datasets 3.x cannot build (prefetch AND the task both die);
#  - datasets<5 + hub<1: datasets 5 drags in huggingface-hub 2.x, which
#    transformers 4.57 rejects at import (hub>=0.34,<1).

log "=== Pre-fetching benchmark datasets ==="
"$VENV/bin/python" - <<'PYEOF' || log "WARNING: dataset prefetch failed (the run will fetch lazily instead)"
from datasets import load_dataset
for spec in [
    ("openai/gsm8k", "main"),
    ("google/IFEval", None),
    ("TIGER-Lab/MMLU-Pro", None),
]:
    name, cfg = spec
    try:
        d = load_dataset(name, cfg) if cfg else load_dataset(name)
        splits = list(d.keys())
        counts = {s: len(d[s]) for s in splits}
        print(f"{name}: ok {counts}")
    except Exception as e:
        print(f"{name}: FAILED {type(e).__name__}: {e}")
PYEOF

log "=== eval venv ready ==="
"$VENV/bin/lm_eval" --version 2>/dev/null || "$VENV/bin/python" -c "import lm_eval; print('lm_eval', lm_eval.__version__)"
