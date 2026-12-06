#!/usr/bin/env bash
# vllm-model-manager: run a GuideLLM benchmark against a live service.
#
# Args: <venv> <base_url> <key_file_or_empty> <model> <suite: quick|full> <out_file> <tokenizer_dir_or_empty>
#
# The API key is read from a 0600 file (never argv — the manager's job log
# prints the full command line). GuideLLM options use the JSON-object form
# (`--backend '{"kind":...,...}'`); the space/comma form rejects list values.
#
#   quick  1 stream x 6 requests, 128 prompt / 256 output tokens (~1-2 min)
#          → single-user tok/s, TTFT, ITL.
#   full   concurrent sweep 1,2,4,8 streams x 8 requests, 512/256 tokens
#          (~5-10 min) → per-level throughput, TTFT, ITL + saturation.
set -uo pipefail
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

VENV="$1"; BASE="$2"; KEYFILE="${3:-}"; MODEL="$4"; SUITE="$5"; OUT="$6"; TKDIR="${7:-}"

log "=== Benchmark (${SUITE}) ${MODEL} @ ${BASE} ==="
mkdir -p "$(dirname "$OUT")"
echo "$SUITE" > "${OUT}.suite"

KEY=""
if [ -n "$KEYFILE" ] && [ -f "$KEYFILE" ]; then
  KEY="$(cat "$KEYFILE")"
fi
cleanup() { [ -n "$KEYFILE" ] && rm -f "$KEYFILE" 2>/dev/null; }
trap cleanup EXIT

# GuideLLM appends /v1/... paths itself, so strip a trailing /v1 from the base.
BASE="${BASE%/v1}"

BACKEND="{\"kind\":\"openai_http\",\"target\":\"${BASE}\",\"model\":\"${MODEL}\""
if [ -n "$KEY" ]; then
  BACKEND="${BACKEND},\"api_key\":\"${KEY}\""
fi
BACKEND="${BACKEND}}"

if [ "$SUITE" = "full" ]; then
  PROFILE='{"kind":"concurrent","streams":[1,2,4,8]}'
  CONSTRAINT='{"kind":"max_requests","count":8}'
  DATA='{"kind":"synthetic_text","prompt_tokens":512,"output_tokens":256}'
else
  PROFILE='{"kind":"concurrent","streams":[1]}'
  CONSTRAINT='{"kind":"max_requests","count":6}'
  DATA='{"kind":"synthetic_text","prompt_tokens":128,"output_tokens":256}'
fi

log "profile: ${PROFILE}"
log "requests: ${CONSTRAINT}"
log "data: ${DATA}"
[ -n "$TKDIR" ] && log "tokenizer (closest local match): ${TKDIR}"

ARGS=(run
  --backend "$BACKEND"
  --profile "$PROFILE"
  --constraint "$CONSTRAINT"
  --data "$DATA"
  --output "{\"kind\":\"json\",\"path\":\"${OUT}\"}"
  --disable-console-interactive)
if [ -n "$TKDIR" ]; then
  ARGS+=(--tokenizer "{\"kind\":\"huggingface_auto\",\"model\":\"${TKDIR}\"}")
fi

"$VENV/bin/guidellm" "${ARGS[@]}"
RC=$?

log "=== Benchmark finished (exit ${RC}) ==="
if [ -f "$OUT" ]; then
  log "report saved: $OUT"
  # The report embeds the backend config, api_key included — redact it and
  # lock the file down before anything else reads it.
  python3 - "$OUT" <<'PYEOF' || true
import json, os, sys
p = sys.argv[1]
try:
    d = json.load(open(p))
    be = (d.get('config') or {}).get('spec', {}).get('backend')
    if isinstance(be, dict) and be.get('api_key'):
        be['api_key'] = '***redacted***'
        json.dump(d, open(p, 'w'))
except Exception as e:
    print(f"redaction skipped: {e}")
PYEOF
  # chmod outside the redaction try: an unparseable report must never sit
  # world-readable with a live api_key in it.
  chmod 600 "$OUT" 2>/dev/null || true
else
  log "ERROR: no report file produced"
fi
exit $RC
