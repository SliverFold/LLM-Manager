#!/usr/bin/env bash
# vllm-model-manager: install GuideLLM — the benchmark engine behind the
# Benchmark buttons on service cards.
#
# GuideLLM (vLLM project / Red Hat, Apache-2.0) is a multi-process,
# SLO-aware benchmarking tool for OpenAI-compatible endpoints: TTFT, ITL,
# end-to-end latency, throughput, goodput under SLO, reproducible sweeps,
# JSON/CSV/HTML reports. It is a client only — no GPU/engine needed here,
# it talks HTTP to the service under test.
#
# Lives in its own venv (default ~/guidellm-venv) so it can never fight
# the manager backend's pinned venv.
#
# Idempotent: an existing venv is reused, pip install is a refresh.
# Optional arg: $1 = venv dir (default ~/guidellm-venv)
set -euo pipefail
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

VENV="${1:-$HOME/guidellm-venv}"

log "=== GuideLLM install ==="

if [ ! -x "$VENV/bin/python" ]; then
  log "Creating venv at $VENV …"
  python3 -m venv "$VENV"
else
  log "Venv already present: $VENV"
fi

log "Installing guidellm (pip, may take a minute) …"
"$VENV/bin/python" -m pip install --upgrade pip -q
"$VENV/bin/python" -m pip install guidellm

# Compat patch: GuideLLM's OpenAI handlers unconditionally send
# stream_options.continuous_usage_stats when streaming. Some strict
# OpenAI-compatible engines (notably the stilldeadcode/radiance engine)
# reject that non-standard field with 400 Bad Request, which makes every
# benchmark request fail. It is never consumed for metrics, so strip it.
# Idempotent: no-op when already patched or the shape changed.
"$VENV/bin/python" - "$VENV/lib" <<'PYEOF' 2>/dev/null || log "stream_options patch skipped (already applied or layout changed)"
import sys, glob
target = None
for base in sys.argv[1:]:
    for p in glob.glob(f"{base}/*/site-packages/guidellm/backends/openai/request_handlers.py"):
        target = p
        break
if not target:
    print("request_handlers.py not found")
    sys.exit(1)
src = open(target).read()
old = '''            arguments.body["stream_options"] = {
                "include_usage": True,
                "continuous_usage_stats": True,
            }'''
new = '''            arguments.body["stream_options"] = {
                "include_usage": True,
            }'''
n = src.count(old)
if n:
    open(target, "w").write(src.replace(old, new))
    print(f"stream_options patch applied ({n} blocks)")
else:
    print("stream_options patch: nothing to do")
PYEOF

V="$("$VENV/bin/python" -c "import importlib.metadata as m; print(m.version('guidellm'))" 2>/dev/null || echo "?")"
log "GuideLLM: v$V"
"$VENV/bin/guidellm" --version 2>/dev/null || true

log "=== GuideLLM install complete ==="
log "Service cards now expose a Benchmark button for running models."
