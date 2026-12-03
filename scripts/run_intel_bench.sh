#!/usr/bin/env bash
# vllm-model-manager: intelligence benchmarks against a live service.
#
# Args: <venv> <base_url> <key_file_or_empty> <model> <suite: brains|tools> <out_file>
#
# Same conventions as run_benchmark.sh: the API key travels in a 0600 file
# (the manager's job log prints the full command line), a <out>.suite sidecar
# labels the run for the archive, and the report lands at <out_file>.
#
#   brains  lm-eval-harness over the OpenAI chat endpoint, 3 tasks run as
#           PARALLEL processes (the server's continuous batching turns three
#           sequential suites into one wall-clock window):
#             leaderboard_ifeval  instruction following (120 items)
#             gsm8k               multi-step math, 5-shot (100 items)
#             mmlu_pro            10-option reasoning, generative 5-shot (100 items)
#                                 (0.4.9.x has no bare *_cot task; the default
#                                 mmlu_pro yaml is already generate-until)
#   tools   deterministic tool-calling suite (scripts/toolcall_eval.py):
#           simple / parallel / choice / no-call cases scored by AST-style
#           argument matching — no judge, no extra deps.
set -uo pipefail
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

VENV="$1"; BASE="$2"; KEYFILE="${3:-}"; MODEL="$4"; SUITE="$5"; OUT="$6"

log "=== Intelligence benchmark (${SUITE}) ${MODEL} @ ${BASE} ==="
mkdir -p "$(dirname "$OUT")"
echo "$SUITE" > "${OUT}.suite"

KEY=""
if [ -n "$KEYFILE" ] && [ -f "$KEYFILE" ]; then
  KEY="$(cat "$KEYFILE")"
fi
cleanup() { [ -n "$KEYFILE" ] && rm -f "$KEYFILE" 2>/dev/null; }
trap cleanup EXIT

START=$(date +%s)

if [ ! -x "$VENV/bin/python" ]; then
  log "ERROR: eval venv missing at $VENV — install it from the Installers section first"
  exit 1
fi

MANAGER_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

if [ "$SUITE" = "tools" ]; then
  "$VENV/bin/python" "$MANAGER_DIR/scripts/toolcall_eval.py" \
    --base-url "$BASE" --model "$MODEL" ${KEY:+--api-key "$KEY"} \
    --out "$OUT"
  RC=$?
  log "=== Tools suite finished (exit ${RC}) ==="
  [ -f "$OUT" ] && log "report saved: $OUT"
  exit $RC
fi

# ---- brains -----------------------------------------------------------------
BASE="${BASE%/}"          # lm_eval wants the full chat URL
CHAT="${BASE}/chat/completions"
TMP="$(dirname "$OUT")/.intel_${SUITE}_$(basename "$OUT")"
rm -rf "$TMP"; mkdir -p "$TMP"

run_task() {  # run_task <dir-name> <task> <limit> <max_gen_toks>
  local dir="$1" task="$2" limit="$3" toks="$4"
  # lm-eval 0.4.9 takes the key ONLY from OPENAI_API_KEY (an api_key= model arg
  # is silently ignored — and would print the key into the job log anyway).
  local margs="model=${MODEL},base_url=${CHAT},max_retries=4,timeout=600,max_gen_toks=${toks},tokenized_requests=False"
  local args=(--model local-chat-completions
    --model_args "$margs"
    --apply_chat_template
    --tasks "$task" --limit "$limit" --batch_size 1
    --fewshot_as_multiturn
    --output_path "$TMP/$dir")
  log "-> $task (limit $limit)"
  OPENAI_API_KEY="$KEY" "$VENV/bin/lm_eval" "${args[@]}" > "$TMP/$dir.log" 2>&1
  local rc=$?
  log "<- $task exit $rc"
  return $rc
}

run_task ifeval  leaderboard_ifeval 120 1024 & P1=$!
run_task gsm8k   gsm8k              100 1024 & P2=$!
run_task mmlu    mmlu_pro           100 1536 & P3=$!
wait $P1; RC1=$?
wait $P2; RC2=$?
wait $P3; RC3=$?
RC=$(( RC1 | RC2 | RC3 ))

log "merging task results..."
START="$START" python3 - "$TMP" "$OUT" "$SUITE" "$MODEL" "$BASE" <<'PYEOF'
import json, os, sys, time
from pathlib import Path
tmp, out, suite, model, base = sys.argv[1:6]
started = int(os.environ["START"])

TASK_LABEL = {"leaderboard_ifeval": "IFEval", "gsm8k": "GSM8K", "mmlu_pro": "MMLU-Pro", "mmlu_pro_cot": "MMLU-Pro"}
HEADLINE = {  # metric key shown as the chip value
    "leaderboard_ifeval": "prompt_level_strict_acc",
    "gsm8k": "exact_match,flexible-extract",
    "mmlu_pro": "exact_match",
    "mmlu_pro_cot": "exact_match",
}
results, scores = [], []
for d in sorted(Path(tmp).iterdir()):
    if not d.is_dir():
        continue
    files = sorted(d.glob("results_*.json")) + sorted(d.glob("*/results_*.json"))
    if not files:
        print(f"WARNING: no results json in {d}")
        continue
    data = json.loads(files[-1].read_text())
    for task, res in (data.get("results") or {}).items():
        metrics = {k: v for k, v in res.items()
                   if isinstance(v, (int, float)) and not k.startswith("_")}
        head_key = HEADLINE.get(task)
        head = None
        if head_key and head_key in metrics:
            head = metrics[head_key]
        elif head_key:
            # lm-eval filters rename metrics to "exact_match,get-cot-ans" etc.
            cands = [k for k in metrics
                     if k.split(",")[0] == head_key.split(",")[0]]
            if cands:
                head_key, head = cands[0], metrics[cands[0]]
        if head is None and metrics:
            head_key, head = next(iter(metrics.items()))
        n = res.get("n-samples", {}).get("original") if isinstance(res.get("n-samples"), dict) else None
        results.append({
            "task": task,
            "label": TASK_LABEL.get(task, task),
            "headline_metric": head_key,
            "score": round(float(head) * 100, 1) if head is not None else None,
            "n": n,
            "metrics": {k: round(float(v) * 100, 1) if isinstance(v, (int, float)) else v
                        for k, v in metrics.items()},
            "config_version": (data.get("config") or {}).get("model_args"),
        })
        if head is not None:
            scores.append({"label": TASK_LABEL.get(task, task),
                           "value": round(float(head) * 100, 1)})

lm_ver = None
for f in Path(tmp).glob("**/results_*.json"):
    try:
        lm_ver = (json.loads(f.read_text()).get("config") or {}).get("version") or lm_ver
    except Exception:
        pass

report = {
    "kind": "intel",
    "suite": suite,
    "model": model,
    "base_url": base,
    "lm_eval": lm_ver,
    "tasks": results,
    "scores": scores,
    "total_seconds": int(time.time()) - started,
}
Path(out).write_text(json.dumps(report, indent=1))
os.chmod(out, 0o600)
print(f"merged {len(results)} task results -> {out}")
PYEOF
MERGE_RC=$?
NRES=$(python3 -c "import json;print(len(json.load(open('$OUT')).get('tasks',[])))" 2>/dev/null || echo 0)
if [ "$NRES" = "0" ]; then
  # a task crash must not leave an empty report in the archive — keep the
  # per-task lm_eval logs next to where the report would have been instead.
  mv "$TMP" "${OUT}.tasks" 2>/dev/null
  rm -f "$OUT" "${OUT}.suite" "${OUT}.preset"
  log "ERROR: no task produced results — logs kept at ${OUT}.tasks"
  exit 1
fi
rm -rf "$TMP"

log "=== Brains suite finished (exit ${RC}, merge exit ${MERGE_RC}) ==="
[ -f "$OUT" ] && log "report saved: $OUT"
exit $(( RC | MERGE_RC ))
