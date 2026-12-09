#!/usr/bin/env bash
# vllm-model-manager: uninstall the intelligence-benchmark engine — removes
# the eval venv (lm-eval-harness + CPU torch) AND the benchmark checkout +
# its own venv under ~/.livebench (both created by install_intel_venv.sh;
# the old uninstall left ~1 GB of clone + venv behind). Benchmark reports
# under ~/logs/benchmarks are NOT touched.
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
if [ -d "$HOME/.livebench" ]; then
  log "Removing $HOME/.livebench (LiveBench clone + venv) …"
  rm -rf "$HOME/.livebench"
else
  log "No checkout at ~/.livebench (nothing to remove)"
fi
log "=== eval venv uninstall complete ==="
