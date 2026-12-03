#!/usr/bin/env bash
# LiveBench suite runner (vllm-model-manager intelligence benchmarks).
# Args: <venv> <base_url> <key_file_or_empty> <model> <suite:livebench> <out_file>
# Same conventions as run_intel_bench.sh: API key read from a 0600 file (never
# argv — the job log prints the full command line), a <out>.suite sidecar,
# and a kind='intel' JSON report with scores[] at <out_file>.
#
# Harness: official LiveBench v1 (github.com/LiveBench/LiveBench, cloned to
# ~/.livebench by install_intel_venv.sh). v1/ is used on purpose: the repo
# root is LiveBench 2.0, whose scored tasks are not public, so 2.0 cannot be
# run locally; 2026-06-25 is the newest v1 release and the one the cloud
# reference table quotes. Questions come from the pre-downloaded jsonl
# (--question-source jsonl) — the HF category datasets now serve 2.0 samples.
# Key env var is LIVEBENCH_API_KEY (their --api-base path), not OPENAI_API_KEY.
# Categories scored: reasoning, math, data_analysis, instruction_following,
# language. Skipped: coding + agentic_coding (no public questions in this
# release) and judge-graded language tasks (language = 'connections' only).
set -u
VENV="$1"; BASE_URL="$2"; KEY_FILE="$3"; MODEL="$4"; SUITE="$5"; OUT="$6"
LOGF="${OUT%.json}.log"
log() { echo "$(date '+%F %T') $*" | tee -a "$LOGF"; }
echo "$SUITE" > "${OUT}.suite"

REPO="$HOME/.livebench/LiveBench/v1"
PY="$VENV/bin/python"
if [ ! -x "$PY" ] || [ ! -d "$REPO/livebench" ]; then
  log "LiveBench is not installed — use the 'Brains & Tools' card in Installers to install/update it."
  rm -f "$OUT" "${OUT}.suite" "${OUT}.preset"
  exit 1
fi
KEY=""
[ -n "$KEY_FILE" ] && [ -f "$KEY_FILE" ] && KEY="$(cat "$KEY_FILE")"
export LIVEBENCH_API_KEY="$KEY"   # their --api-base path reads this, not OPENAI_API_KEY

REL="2026-06-25"
CATS="live_bench/reasoning live_bench/math live_bench/data_analysis live_bench/instruction_following live_bench/language"
cd "$REPO" || exit 1
RC=0
log "=== LiveBench suite starting (model=$MODEL base=$BASE_URL release=$REL) ==="

for cat in $CATS; do
  log "--- generate answers: $cat"
  "$PY" livebench/gen_api_answer.py --question-source jsonl --bench-name "$cat" \
    --model "$MODEL" --api-base "$BASE_URL" --livebench-release-option "$REL" \
    --max-tokens 8192 --parallel 4 --resume 2>&1 | tee -a "$LOGF"
  c=${PIPESTATUS[0]}; [ $c -ne 0 ] && { log "WARNING: gen failed for $cat (exit $c)"; RC=1; }
done

for cat in $CATS; do
  log "--- ground-truth judgment sweep: $cat"
  "$PY" livebench/gen_ground_truth_judgment.py --question-source jsonl --bench-name "$cat" \
    --model "$MODEL" --livebench-release-option "$REL" 2>&1 | tee -a "$LOGF" | tail -3
done

log "--- aggregate results"
"$PY" livebench/show_livebench_result.py --question-source jsonl --bench-name $CATS \
  --livebench-release-option "$REL" --ignore-missing-judgments 2>&1 | tee -a "$LOGF" | tail -25

# all_groups.csv / all_tasks.csv are wide-format ('model,<cat>,...' rows).
"$PY" - "$OUT" "$MODEL" "$BASE_URL" <<'PYEOF' 2>&1 | tee -a "$LOGF"
import csv, json, sys, time
out_path, model, base = sys.argv[1:4]
def read_wide(path):
    try:
        with open(path) as f:
            rows = list(csv.reader(f))
        if len(rows) < 2:
            return {}
        return {h: rows[1][i] for i, h in enumerate(rows[0]) if i > 0}
    except FileNotFoundError:
        return {}
cats = {}
for k, v in read_wide('all_groups.csv').items():
    if v in ('', None) or k.lower() == 'average':
        continue
    try:
        cats[k.title()] = round(float(v), 1)
    except ValueError:
        pass
tasks = read_wide('all_tasks.csv')
notes = ["Release 2026-06-25 (newest LiveBench v1; LiveBench 2.0's scored tasks are not public, so 2.0 cannot run locally)."]
if cats:
    notes.append("Overall = mean of the " + str(len(cats)) + " locally-scorable categories (" + ', '.join(sorted(cats)) + ").")
    notes.append("Skipped: Coding + Agentic Coding (no public questions in this release) and judge-graded language tasks (Language = the 'connections' task only). Cloud dropdown numbers are full overall, so local-vs-cloud is approximate.")
scores = ([{'label': 'LiveBench', 'value': round(sum(cats.values())/len(cats), 1)}] if cats else []) + \
         [{'label': k, 'value': v} for k, v in sorted(cats.items())]
if not scores:
    print('LIVEBENCH_PARSE_FAIL: no group scores', file=sys.stderr)
    sys.exit(3)
json.dump({'kind': 'intel', 'suite': 'livebench', 'model': model, 'base_url': base,
           'generated_at': time.strftime('%Y-%m-%d %H:%M:%S'), 'scores': scores, 'notes': notes},
          open(out_path, 'w'), indent=1)
print('WROTE', out_path, *[f"{s['label']}={s['value']}" for s in scores])
PYEOF
MERGE_RC=$?
[ $MERGE_RC -ne 0 ] && [ ! -f "$OUT" ] && rm -f "$OUT" "${OUT}.suite" "${OUT}.preset"
log "=== LiveBench suite finished (merge exit ${MERGE_RC}) ==="
exit $MERGE_RC
