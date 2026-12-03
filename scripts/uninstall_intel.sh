#!/usr/bin/env bash
# vllm-model-manager: uninstall the intelligence-benchmark engine — removes
# the eval venv (lm-eval-harness + CPU torch). Benchmark reports under
# ~/logs/benchmarks are NOT touched.
# Optional arg: $1 = venv dir (default ~/.eval-venv)
set -euo pipefail
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

VENV="${1:-$HOME/.eval-venv}"
log "=== eval venv uninstall ==="
if [ -d "$VENV" ]; then
  log "Removing $VENV …"
  rm -rf "$VENV"
else
  log "No venv at $VENV (nothing to remove)"
fi
log "=== eval venv uninstall complete ==="
