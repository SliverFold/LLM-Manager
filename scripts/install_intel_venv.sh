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
# lm-eval's metadata caps datasets<4.0, but IFEval needs datasets>=4 features
# (see commit 5068843 — datasets 3.x cannot build IFEval's 'Json' feature).
# uv resolves transitively and refuses the combo outright, so override the
# transitive cap; datasets 4.x is what actually works with lm-eval here.
OVR="$(mktemp)"
echo 'datasets>=4,<5' > "$OVR"
uv pip install -p "$VENV/bin/python" --override "$OVR" "lm-eval[ifeval,api]==$LM_EVAL_VERSION" \
  "transformers<5" "datasets>=4,<5" "huggingface-hub>=0.34,<1" \
  || { log "ERROR: lm-eval install failed"; exit 1; }
rm -f "$OVR"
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

# ---- LiveBench (separate venv: its deps conflict with the lm-eval pins) ----
# v1/ harness = the runnable public pipeline for v1 releases; the repo root
# is LiveBench 2.0, whose scored tasks are not public, so local 2.0 runs are
# not possible. Questions for release 2026-06-25 are pre-fetched so a run
# does not hit HuggingFace mid-benchmark.
log "=== LiveBench: clone + venv ==="
mkdir -p "$HOME/.livebench"
if [ -d "$HOME/.livebench/LiveBench/.git" ]; then
  git -C "$HOME/.livebench/LiveBench" pull -q --ff-only || log "WARNING: LiveBench pull failed (using existing checkout)"
else
  git clone -q https://github.com/LiveBench/LiveBench "$HOME/.livebench/LiveBench" || { log "ERROR: LiveBench clone failed"; exit 1; }
fi
[ -x "$HOME/.livebench/.venv/bin/python" ] || python3 -m venv "$HOME/.livebench/.venv"
"$HOME/.livebench/.venv/bin/pip" install -q -e "$HOME/.livebench/LiveBench/v1" || { log "ERROR: LiveBench v1 pip install failed"; exit 1; }
# openai 2.x+ wants httpx2.Timeout; the v1 harness passes httpx 0.29 objects -> pin 1.x
"$HOME/.livebench/.venv/bin/pip" install -q "openai<2" || log "WARNING: openai pin failed"
"$HOME/.livebench/.venv/bin/pip" install -q -r "$HOME/.livebench/LiveBench/v1/livebench/code_runner/requirements_eval.txt" || log "WARNING: coding eval deps failed (coding tasks may error)"

log "=== LiveBench: pre-fetching questions (release 2026-06-25) ==="
cd "$HOME/.livebench/LiveBench/v1" && "$HOME/.livebench/.venv/bin/python" livebench/download_questions.py --livebench-release-option 2026-06-25 2>&1 | tail -5 || log "WARNING: question prefetch failed (the run will fetch lazily instead)"
log "=== LiveBench ready ==="

