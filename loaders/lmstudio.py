"""LM Studio loader — lms CLI (server on :45987 by default)."""
import json
import os
import re
import time
import sys
from platform_compat import IS_WINDOWS, ps_quote
from .base import Loader, _run, expand, write_scripts, which


class LMStudioLoader(Loader):
    key = 'lmstudio'
    name = 'LM Studio'
    requires_model = True   # select which model to load in the new server
    fixed_port = 45987
    # Note: context_length is NOT in param_schema — it's set via the card-level
    # Context Length slider (POST /api/service/<key>/context), which merges it
    # into default_params. build_service still reads it from params/default_params.
    # KV cache quantization: written to the per-model user-concrete-model-default-config
    # file (~/.lmstudio/.internal/user-concrete-model-default-config/<repo>/<model>.json),
    # which the llama.cpp engine reads on load. The --engine-config-file flag only
    # works with the vLLM engine, so we write the config file directly.
    # KV cache quantization is set per-service on the service card
    # (POST /api/service/<key>/kv-cache), not at service creation.
    param_schema = []

    # Perf-preset dropdown catalog (see base.Loader). LM Studio's engine reads
    # load fields from the per-model user-concrete-model-default-config file —
    # the same mechanism the KV cache control uses — so presets write fields.
    # Baseline: FA on for AMD only — the ROCm builds load with Flash Attention
    # OFF (engine bug), so fa-on is a free win there; NVIDIA already defaults
    # it on, no arm needed.
    perf_defaults = {
        'amd':    ['fa-on'],
        'nvidia': [],
        'intel':  [],
        'cpu':    [],
    }
    perf_presets = [
        {'id': 'default', 'label': 'Engine default',
         'note': "LM Studio's own defaults per model (ROCm builds load with Flash Attention off — try fa-on)."},
        {'id': 'fa-on', 'label': 'Flash Attention on',
         'fields': [('llm.load.llama.flashAttention', True)],
         'note': 'Flash Attention forced on — on ROCm the engine default is OFF (open bug), so often free tok/s.'},
        {'id': 'fa-off', 'label': 'Flash Attention off',
         'fields': [('llm.load.llama.flashAttention', False)],
         'note': 'Flash Attention forced off — the baseline arm for A/B benchmarking.'},
        # --- load keys confirmed in the llmster binary's string literals + the
        # localization catalog + real per-model files under
        # ~/.lmstudio/.internal/user-concrete-model-default-config/ . Key names
        # like llm.load.gpuAccelerate / llama.offloadLayers do NOT exist — these
        # do. (ropeFrequencyScale and speculativeDecoding.* are withheld: their
        # on-disk value shape is unverified — confirm against a GUI-written file
        # before shipping them.)
        {'id': 'cpu-only', 'label': 'CPU only (GPU offload 0)',
         'fields': [('llm.load.llama.acceleration.offloadRatio', 0)],
         'cpu_mode': 'cpu',
         'note': 'Runs the whole model on CPU (offloadRatio 0 — the only true offload key; CLI: lms load --gpu off). The model must fit in system RAM.'},
        {'id': 'offload-half', 'label': 'GPU offload 50%',
         'fields': [('llm.load.llama.acceleration.offloadRatio', 0.5)],
         'cpu_mode': 'hybrid',
         'note': 'Half the layers on GPU, rest on CPU (the value is a 0..1 ratio, not a layer count). For splitting across two GPUs use the GPU picker instead.'},
        {'id': 'experts-to-ram', 'label': 'MoE experts to RAM',
         'fields': [('llm.load.numCpuExpertLayersRatio', 1)],
         'cpu_mode': 'hybrid',
         'note': 'Expert weights forced to system RAM, attention stays on GPU — LM Studio’s --n-cpu-moe equivalent. Big VRAM saver on 35B-A3B-class MoE; speed rides RAM bandwidth.'},
        {'id': 'kv-to-ram', 'label': 'KV cache in RAM',
         'fields': [('llm.load.offloadKVCacheToGpu', False)],
         'cpu_mode': 'hybrid',
         'note': 'KV cache kept out of VRAM (llama.cpp --no-offload-kv-cache) — frees VRAM for weights or longer context at some attention cost. Independent of the KV-quant control.'},
        {'id': 'unified-kv-on', 'label': 'Unified KV cache on', 'risk': 'experimental',
         'fields': [('llm.load.useUnifiedKvCache', True)],
         'note': 'One shared KV buffer across attention types — the engine auto-toggles this per model on hybrids (Qwen3.8 files default it on); forcing it on elsewhere changes VRAM headroom. Key confirmed in the llmster binary and real per-model config files.'},
        {'id': 'weights-mlock', 'label': 'Pin weights (mlock)',
         'fields': [('llm.load.llama.keepModelInMemory', True)],
         'note': 'Weights mlocked so they cannot page out — costs RAM equal to the model, pays off on big shared-RAM or CPU/MoE paths.'},
        {'id': 'weights-no-mmap', 'label': 'No mmap load',
         'fields': [('llm.load.llama.tryMmap', False)],
         'note': 'Direct reads instead of mmap — recommended when the model exceeds system RAM (avoids page-cache thrash). Engine quirk: do NOT pair with mlock-off.'},
        {'id': 'batch-b2048', 'label': 'Eval batch 2048 (-b)',
         'fields': [('llm.load.llama.evalBatchSize', 2048)],
         'note': 'Prompt tokens scheduled per PP step (llama.cpp -b) — faster prefill on long prompts, more memory during it.'},
        {'id': 'batch-ub1024', 'label': 'Physical batch 1024 (-ub)',
         'fields': [('llm.load.llama.physicalBatchSize', 1024)],
         'note': 'Chunk actually computed at once (llama.cpp -ub, default 512) — pairs with eval batch for prefill tuning.'},
        {'id': 'cpu-threads-16', 'label': 'CPU thread pool 16',
         'fields': [('llm.load.llama.cpuThreadPoolSize', 16)],
         'cpu_mode': 'hybrid',
         'note': 'Threads for CPU-side compute — matters when offload is partial or experts live in RAM (the 9070 path). More is not always faster.'},
    ]

    def detect(self):
        binary = self._lms_binary()
        if binary:
            r = _run([binary if IS_WINDOWS else 'lms', 'version'], timeout=15)
            version = None
            if r and r.stdout:
                # lms reports a commit hash, not an X.Y.Z version
                m = re.search(r'CLI commit: (\S+)', r.stdout) or re.search(r'(\d+\.\d+\.\d+)', r.stdout)
                version = m.group(1) if m else None
            return {'installed': True, 'version': version, 'detail': f'binary: {binary}'}
        return {'installed': False, 'version': None, 'detail': 'no lms binary'}

    @staticmethod
    def _lms_binary():
        if IS_WINDOWS:
            from .lmstudio_windows import windows_lms_binary
            return windows_lms_binary()
        return which('lms')

    def _run_lms(self, *args):
        binary = self._lms_binary() if IS_WINDOWS else 'lms'
        return _run([binary, *args], timeout=15) if binary else None

    def list_models(self):
        """Models available to `lms load`, with full file details
        (displayName, params, quantization, size) — the same level of detail
        as the Paiton/vLLM model lists. One entry per file/variant.
        RACE: the first call after the local model service is down starts it
        and returns an EMPTY table — retry once after a short wait."""
        r = self._run_lms('ls', '--json')
        out = ((r.stderr or '') + (r.stdout or '')) if r else ''
        models = self._parse_lms_ls_json(out)
        if not models:
            time.sleep(1)
            r = self._run_lms('ls', '--json')
            out = ((r.stderr or '') + (r.stdout or '')) if r else ''
            models = self._parse_lms_ls_json(out)
        return models

    @staticmethod
    def _parse_lms_ls_json(out):
        try:
            entries = json.loads(out.strip())
        except (ValueError, TypeError):
            return []
        models = []
        for e in entries:
            if e.get('type') != 'llm':
                continue
            key = e.get('modelKey') or e.get('path')
            if not key:
                continue
            quant = (e.get('quantization') or {}).get('name') or ''
            variants = e.get('variants') or []
            size_gb = round(e.get('sizeBytes', 0) / 1024 ** 3, 2)
            ids = variants if variants else [key]
            for vid in ids:
                models.append({
                    'name': vid,
                    'path': None,
                    'size_gb': size_gb,
                    'format': 'gguf',
                    'source': 'lmstudio',
                    # variant ids already carry the quantization
                    'detail': quant if vid == key else '',
                })
        return models

    def _model_identifier(self, model):
        """A descriptive identifier for a model key (displayName + params +
        quantization), in the same style as the Paiton/vLLM model names — so
        the served name (and the Hermes model picker) shows the full file
        details instead of a bare model key."""
        try:
            r = self._run_lms('ls', '--json')
            entries = json.loads(r.stdout or '[]') if r else []
        except (ValueError, TypeError):
            return None
        for e in entries:
            if e.get('type') != 'llm':
                continue
            key = e.get('modelKey')
            variants = e.get('variants') or []
            if model == key or model in variants:
                display = e.get('displayName') or key
                params = e.get('paramsString') or ''
                quant = (e.get('quantization') or {}).get('name') or ''
                if params and params.lower() not in display.lower():
                    display = f'{display} {params}'
                if quant:
                    display = f'{display} ({quant})'
                return display
        return None

    def _model_full_filename(self, model):
        """The full GGUF file name for a model key (e.g. 'Qwen3.5-9B-Q4_K_M.gguf'),
        derived from displayName + quantization. Used for the process_pattern so
        the manager can match the running llama-server process (whose command
        line carries the file path, not the model key)."""
        try:
            r = self._run_lms('ls', '--json')
            entries = json.loads(r.stdout or '[]') if r else []
        except (ValueError, TypeError):
            return None
        for e in entries:
            if e.get('type') != 'llm':
                continue
            key = e.get('modelKey')
            variants = e.get('variants') or []
            if model == key or model in variants:
                display = e.get('displayName') or key
                quant = (e.get('quantization') or {}).get('name') or ''
                base = display.replace(' ', '-')
                if quant:
                    return f'{base}-{quant}.gguf'
                return f'{base}.gguf'
        return None

    def _lms_load_key(self, model):
        """What `lms load` actually accepts: a registered model key / variant
        id ('qwen3.8-27b@iq3_xxs'), or a filesystem path. Cards created from
        the file picker store the bare GGUF filename, and `lms load` fails on
        those with 'Model not found' (every relaunch after a card recreate).
        Resolve filename → key with the same displayName+quant derivation
        _model_full_filename uses; return the input unchanged when it is not
        a filename or nothing matches."""
        if not model or not str(model).lower().endswith('.gguf'):
            return model
        try:
            r = self._run_lms('ls', '--json')
            entries = json.loads(r.stdout or '[]') if r else []
        except (ValueError, TypeError):
            return model
        want = str(model).lower()
        for e in entries:
            if e.get('type') != 'llm':
                continue
            key = e.get('modelKey') or e.get('path')
            if not key:
                continue
            display = e.get('displayName') or key
            quant = (e.get('quantization') or {}).get('name') or ''
            base = display.replace(' ', '-')
            derived = f'{base}-{quant}.gguf' if quant else f'{base}.gguf'
            if derived.lower() == want:
                return key
        return model

    @staticmethod
    def _gpu_count():
        """Number of GPUs on this machine (rocm-smi or nvidia-smi)."""
        r = _run(['rocm-smi', '--showmemuse'], timeout=10)
        if r and r.stdout:
            n = len({l.split(']')[0].split('[')[1] for l in r.stdout.splitlines() if 'GPU[' in l})
            if n:
                return n
        r = _run(['nvidia-smi', '-L'], timeout=10)
        if r and r.stdout:
            n = len([l for l in r.stdout.splitlines() if l.strip()])
            if n:
                return n
        return 0

    def _write_kv_cache_config(self, model, kv_cache_quant):
        """Write the KV cache quantization setting to the per-model
        user-concrete-model-default-config file, which the llama.cpp engine
        reads on load. The --engine-config-file flag only works with the vLLM
        engine, so we write the config file directly.

        The config file path mirrors the model key:
        ~/.lmstudio/.internal/user-concrete-model-default-config/<repo>/<model>.json

        Merges with any existing config (preserves other fields).
        """
        if not model or kv_cache_quant in (None, ''):
            return
        try:
            config_dir = os.path.expanduser('~/.lmstudio/.internal/user-concrete-model-default-config')
            # The model key can have multiple parts (e.g. 'qwen/qwen3.5-9b' or
            # 'unsloth/Qwen3.8-27B-GGUF/Qwen3.8-27B-UD-IQ3_XXS.gguf'). The config
            # file path mirrors the key: all but the last part are directories,
            # the last part is the filename.
            parts = model.strip().split('/')
            if len(parts) < 2:
                return  # bare model key, no repo — can't derive the config path
            config_path = os.path.join(config_dir, *parts[:-1], parts[-1] + '.json')
            if kv_cache_quant == 'auto':
                # 'auto' = the manager stops managing this model's KV quant —
                # remove any fields we previously wrote so the engine/GUI
                # default takes effect (the engine's 'auto' is f16 KV). Never
                # create a file for a model we never wrote for.
                if not os.path.exists(config_path):
                    return
                try:
                    with open(config_path) as f:
                        config = json.load(f)
                except (ValueError, OSError):
                    return
                load_cfg = (config.get('load') or {}).get('fields')
                if isinstance(load_cfg, list):
                    load_cfg[:] = [f for f in load_cfg if not (
                        isinstance(f, dict) and f.get('key') in (
                            'llm.load.llama.kCacheQuantizationType',
                            'llm.load.llama.vCacheQuantizationType'
                        )
                    )]
                    with open(config_path, 'w') as f:
                        json.dump(config, f, indent=2)
                return
            os.makedirs(os.path.dirname(config_path), exist_ok=True)
            # Load existing config (or start fresh)
            config = {}
            if os.path.exists(config_path):
                try:
                    with open(config_path) as f:
                        config = json.load(f)
                except (ValueError, OSError):
                    config = {}
            config.setdefault('preset', '')
            config.setdefault('operation', {'fields': []})
            load_cfg = config.setdefault('load', {'fields': []})
            fields = load_cfg.setdefault('fields', [])
            # Remove any existing KV cache quantization fields (we'll replace them)
            fields[:] = [f for f in fields if not (
                isinstance(f, dict) and f.get('key') in (
                    'llm.load.llama.kCacheQuantizationType',
                    'llm.load.llama.vCacheQuantizationType'
                )
            )]
            # Add the new KV cache quantization fields
            fields.append({
                'key': 'llm.load.llama.kCacheQuantizationType',
                'value': {'checked': True, 'value': kv_cache_quant}
            })
            fields.append({
                'key': 'llm.load.llama.vCacheQuantizationType',
                'value': {'checked': True, 'value': kv_cache_quant}
            })
            # V Cache Quantization requires flash attention — ensure it's enabled
            if kv_cache_quant not in ('f16', 'bf16'):
                fa = next((f for f in fields if isinstance(f, dict) and f.get('key') == 'llm.load.llama.flashAttention'), None)
                if fa is None:
                    fields.append({'key': 'llm.load.llama.flashAttention', 'value': True})
                else:
                    fa['value'] = True
            with open(config_path, 'w') as f:
                json.dump(config, f, indent=2)
        except Exception:
            # Don't block service creation if the config write fails
            pass

    # Load-config keys the perf presets manage. They are stripped when a
    # preset sets no field (back to 'default') so the engine default returns.
    PERF_MANAGED_KEYS = (
        'llm.load.llama.flashAttention',
        'llm.load.llama.acceleration.offloadRatio',
        'llm.load.numCpuExpertLayersRatio',
        'llm.load.offloadKVCacheToGpu',
        'llm.load.llama.tryMmap',
        'llm.load.llama.keepModelInMemory',
        'llm.load.llama.evalBatchSize',
        'llm.load.llama.physicalBatchSize',
        'llm.load.llama.cpuThreadPoolSize',
    )

    def _write_perf_fields(self, model, fields_to_set):
        """Write the merged perf arms' load fields (ordered multi-select:
        later arm wins per key — base.Loader.perf_merge) into the same
        per-model config file the KV cache control uses (path rules:
        _write_kv_cache_config). Runs AFTER the KV writer, so explicit FA
        benchmark arms win over the KV writer's auto-enable of flash
        attention for quantized KV."""
        if not model:
            return
        try:
            if not isinstance(fields_to_set, list):
                fields_to_set = []
            config_dir = os.path.expanduser('~/.lmstudio/.internal/user-concrete-model-default-config')
            parts = model.strip().split('/')
            if len(parts) < 2:
                return  # bare model key, no repo — can't derive the config path
            config_path = os.path.join(config_dir, *parts[:-1], parts[-1] + '.json')
            if not os.path.exists(config_path):
                if not fields_to_set:
                    return  # nothing to reset and nothing to write
                os.makedirs(os.path.dirname(config_path), exist_ok=True)
                config = {}
            else:
                try:
                    with open(config_path) as f:
                        config = json.load(f)
                except (ValueError, OSError):
                    config = {}
            config.setdefault('preset', '')
            config.setdefault('operation', {'fields': []})
            load_cfg = config.setdefault('load', {'fields': []})
            fields = load_cfg.setdefault('fields', [])
            managed = set(self.PERF_MANAGED_KEYS) | {k for k, _ in fields_to_set if isinstance(k, str)}
            fields[:] = [f for f in fields if not (
                isinstance(f, dict) and f.get('key') in managed
            )]
            for key, val in fields_to_set:
                fields.append({'key': key, 'value': val})
            with open(config_path, 'w') as f:
                json.dump(config, f, indent=2)
        except Exception:
            # Don't block service creation if the config write fails
            pass

    def build_service(self, key, model, params):
        port = self.fixed_port
        ctx = int(params.get('context_length') or 102400)
        gpus = params.get('gpus') or []
        kv_cache_quant = params.get('kv_cache_quant') or 'auto'
        # Cards may store the bare GGUF filename; `lms load` only takes
        # registered keys/variant ids — resolve before anything embeds it.
        model = self._lms_load_key(model) or model
        identifier = self._model_identifier(model) if model else None
        full_filename = self._model_full_filename(model) if model else None
        ident_flag = f' --identifier "{identifier}"' if identifier else ''
        # Write the KV cache quantization config (if not auto)
        self._write_kv_cache_config(model, kv_cache_quant)
        # Perf preset → engine load fields (FA arms; applied after the KV
        # writer so the explicit arm wins — see _write_perf_fields).
        perf_entries, _perf_ids = self.perf_entries(
            params, 'amd' if which('rocm-smi') else ('intel' if which('xpu-smi') else 'nvidia'))
        _p_args, _p_env, p_fields = self.perf_merge(perf_entries)
        self._write_perf_fields(model, p_fields)
        if IS_WINDOWS:
            return self._build_windows_service(
                key, model, params, ctx, kv_cache_quant, full_filename or identifier or model)
        log_file = expand('~/logs/lmstudio.log')
        os.makedirs(os.path.dirname(log_file), exist_ok=True)
        # If a model is specified, load it after the server starts.
        # -y: non-interactive (auto-approve; avoids a prompt when the key
        # matches multiple variants).
        # --identifier: serve the model under a descriptive name (displayName
        # + quantization, Paiton style) so the API and the Hermes model
        # picker show the full file details.
        #
        # The load runs detached, not in the foreground. `lms load` does not
        # return until the weights are resident — minutes for a 27B split across
        # two cards — so in the foreground it also holds the HTTP Start request
        # open for that whole time (app.py runs the script with a blocking
        # subprocess.run, timeout=300: a longer load gets killed
        # mid-weight-copy, and if the manager restarts meanwhile the in-flight
        # request dies with it and the UI shows a JSON-parse error instead of a
        # real message). setsid + redirected output means the script exits
        # immediately, the pipe app.py is reading gets its EOF, and the model
        # keeps loading on its own; the status poller reports it going from
        # loading to running, and failures land in the card's log.
        load_cmd = (
            f'setsid bash -c \'lms load "{model}" --context-length {ctx} --parallel 1{ident_flag} -y'
            f' || echo "Model load failed"\' >> {log_file} 2>&1 < /dev/null &\n'
            f'echo "LM Studio load started in the background (see {log_file})"\n'
        ) if model else ''
        # Pin the model to this service's GPU(s) by writing LM Studio's
        # per-backend GPU split config (~/.lmstudio/.internal/hardware-config.json
        # — the same file the GUI's per-backend GPU settings write): disable
        # every other GPU so the model can only land on the intended card(s),
        # and apply the card's split strategy. The strategy vocabulary is the
        # app's own (evenly / priorityOrder / tensor); the app gates which
        # options its menu offers per hardware (NVIDIA/CUDA: all three, other
        # vendors: evenly only) and the manager enforces the same rule when
        # the selection is saved, so whatever is persisted is valid for the
        # machine it will run on.
        gpu_config_block = ''
        if gpus and model:
            wanted = [int(g) for g in gpus]
            others = [g for g in range(self._gpu_count()) if g not in wanted]
            strategy = str(params.get('lmstudio_gpu_strategy') or 'evenly').strip().lower()
            if strategy not in ('evenly', 'priorityorder', 'tensor') or len(wanted) < 2:
                strategy = 'evenly'
            else:
                # Canonicalize to the app's own enum casing (hardware-config.json
                # validates against the exact strings: evenly / priorityOrder / tensor).
                strategy = {'evenly': 'evenly', 'priorityorder': 'priorityOrder', 'tensor': 'tensor'}[strategy]
            prio = [int(g) for g in (params.get('lmstudio_gpu_priority') or []) if int(g) in wanted]
            if sorted(prio) != sorted(wanted):
                prio = wanted  # not a valid ordering of the selection — fall back
            split_value = {'strategy': strategy, 'disabledGpus': others, 'priority': prio, 'customRatio': []}
            gpu_config_block = f'''# Pin the model to GPU(s) {wanted} with split strategy "{strategy}"
# (LM Studio's per-backend GPU split config — normally set in the GUI).
# The writer prints 'yes' only when the on-disk config actually changed: the
# daemon caches this file at startup, so a daemon restart is needed only then
# (a restart unloads loaded models AND races the metrics collector — see below).
GPU_CHANGED=$(python3 - "$HOME/.lmstudio/.internal/hardware-config.json" <<'PYEOF'
import json, os, sys
path = sys.argv[1]
d = {{"json": [], "meta": {{"values": ["map"]}}}}
if os.path.exists(path):
    try:
        d = json.load(open(path))
    except Exception:
        pass
d.setdefault("json", [])
d.setdefault("meta", {{"values": ["map"]}})
wanted = {wanted}
others = {others}
split_value = {split_value}
changed = "no"
if not d["json"]:
    changed = "yes"
for entry in d["json"]:
    if not (isinstance(entry, list) and len(entry) == 2):
        continue
    backend, cfg = entry
    if not isinstance(cfg, dict):
        continue
    fields = cfg.setdefault("fields", [])
    for f in fields:
        if isinstance(f, dict) and f.get("key") == "load.gpuSplitConfig":
            if f.get("value") != split_value:
                f["value"] = split_value
                changed = "yes"
            break
    else:
        fields.append({{"key": "load.gpuSplitConfig", "value": split_value}})
        changed = "yes"
json.dump(d, open(path, "w"), indent=2)
print(changed)
PYEOF
)
'''
        # Start the headless daemon, server, and load the model.
        start = f"""#!/usr/bin/env bash
set -euo pipefail
mkdir -p "$(dirname {log_file})"
# The lms CLI needs its internal temp dir to exist (it is missing after some
# reinstalls — lms load then fails with ENOENT on mkdtemp). Create it if not.
mkdir -p "$HOME/.lmstudio/.internal/temp"
# Select the inference runtime matching the GPU vendor (LM Studio otherwise
# auto-picks, which can land on Vulkan/CPU and fail to load on some GPUs).
if command -v rocm-smi >/dev/null 2>&1; then
  RT=$(lms runtime ls 2>/dev/null | awk '{{print $1}}' | grep -i "amd-rocm" | head -1)
elif command -v nvidia-smi >/dev/null 2>&1; then
  RT=$(lms runtime ls 2>/dev/null | awk '{{print $1}}' | grep -i "nvidia-cuda" | head -1)
else
  RT=""
fi
[ -n "$RT" ] && lms runtime select "$RT" 2>/dev/null || true
{gpu_config_block}
# Fast path: the model is already loaded.
# NOTE: never `lms ... | grep -q` under pipefail — grep -q exits at the first
# match, the node lms CLI then dies on EPIPE, and the pipeline fails even when
# the text matched. Capture output and pattern-match in bash instead.
PS_OUT=$(lms ps 2>/dev/null || true)
if [ -n "{model}" ] && [[ "$PS_OUT" == *"{model}"* ]]; then
  echo "LM Studio model already loaded"
  exit 0
fi
# Fast path 2: a backgrounded load that has not finished yet. Start clicked
# again while weights are still copying must not queue a second load, and must
# not reach the daemon restart below (that would unload the load in flight).
if [ -n "{model}" ] && pgrep -f "lms load .*{model}" >/dev/null 2>&1; then
  echo "LM Studio load already in progress (see {log_file})"
  exit 0
fi
# Fast path 3: an API server is already listening on this port (e.g. a
# previous card's server, or one left running after unload). Reuse it when the
# GPU config on disk was already current and CORS is on — starting a second
# server on the same port fails with 'port in use'.
ST=$(lms server status 2>/dev/null || true)
HDRS=$(curl -sI -m 5 -H "Origin: http://127.0.0.1:3000" "http://127.0.0.1:{port}/v1/models" 2>/dev/null || true)
if [ "$GPU_CHANGED" != yes ] && [[ "$ST" == *"running on port {port}"* ]] && [[ "${{HDRS@L}}" == *"access-control"* ]]; then
  echo "LM Studio server already running on port {port} (reused; no daemon restart)"
  {load_cmd}
  exit 0
fi
# GPU config changed (or no live server yet): restart the daemon so it loads
# the new config at startup (this unloads any models currently loaded).
lms server stop 2>/dev/null || true
lms daemon down 2>/dev/null || true
# Wait for the daemon to actually exit — a lingering llmster holds the port
# and a second one would fight it for it.
for _i in $(seq 1 10); do pgrep -x llmster >/dev/null || break; sleep 1; done
# The metrics collector no longer respawns llmster itself (it waits for a
# running server), so exactly one daemon comes up here.
lms daemon up 2>/dev/null || true
SERVER_UP=no
for _i in $(seq 1 40); do
  ST=$(lms server status 2>/dev/null || true)
  if [[ "$ST" == *"running on port {port}"* ]] || curl -sf -m 2 "http://127.0.0.1:{port}/v1/models" >/dev/null 2>&1; then
    SERVER_UP=yes
    break
  fi
  # Only try to start a server while the port is still unclaimed (a bound
  # port = llmster's own auto-start is still coming up — starting another
  # one just fails with 'port in use').
  if ! curl -s -o /dev/null -m 2 "http://127.0.0.1:{port}/" >/dev/null 2>&1; then
    lms server start -p {port} --cors >> {log_file} 2>&1 || true
  fi
  sleep 1
done
if [ "$SERVER_UP" != yes ]; then
  echo "LM Studio server did not come up on port {port} (see {log_file})" >&2
  exit 1
fi
echo "LM Studio server running on port {port}"
{load_cmd}
"""
        stop = f"""#!/usr/bin/env bash
set -euo pipefail
# Stop the server (unloads any loaded models with it).
lms server stop 2>/dev/null || true
# Kill this model's llama-server backend process (serves on a random port).
# This is separate from the LM Studio server and is NOT killed by
# `lms server stop`. Anchored to the model filename so stopping one card
# can't kill another card's backend (they share one server on :45987).
# Quote balance matters here: one opening and one closing quote, nothing else.
# A duplicated closing quote left bash reading the remainder of the script as
# one string, so the script died with `syntax error near unexpected token '('`
# on the last echo and Stop did nothing at all (LM Studio kept serving).
LLAMA_PIDS=$(pgrep -f "llama-server.*\\.lmstudio/models.*{(full_filename or model or '').replace('.', '\\\\.')}" 2>/dev/null || true)
if [ -n "$LLAMA_PIDS" ]; then
    echo "$LLAMA_PIDS" | xargs kill 2>/dev/null || true
fi
# Shut down the headless daemon (or close the GUI app in GUI mode)
lms daemon down 2>/dev/null || true
# Also shut the GUI app down if it's still running (GUI mode fallback).
# TERM, wait, then KILL: kill -9 on the AppImage while it is mid-shutdown is
# what turned the journal into a SIGSEGV/SIGBUS coredump storm (Dec 7 stop:
# systemd logged 229 lm-studio + 19 AppImage + 5 llmster left-over processes
# and a burst of dumps), and it can leave LM Studio's config/state files
# half-written — which is the kind of thing that makes yesterday's working card
# fail to load after a reboot.
GUI_PIDS=$(ps aux | grep "lm-studio --run-as-service" | grep -v grep | awk '{{print $2}}' || true)
if [ -n "$GUI_PIDS" ]; then
    echo "$GUI_PIDS" | xargs kill 2>/dev/null || true
    for _ in 1 2 3 4 5 6 7 8 9 10; do
        STILL=$(pgrep -f "lm-studio --run-as-service" 2>/dev/null || true)
        [ -z "$STILL" ] && break
        sleep 1
    done
    STILL=$(pgrep -f "lm-studio --run-as-service" 2>/dev/null || true)
    if [ -n "$STILL" ]; then
        echo "$STILL" | xargs kill -9 2>/dev/null || true
    fi
fi
echo "LM Studio stopped (server + daemon + backend)"
"""
        start_path, stop_path = write_scripts(start, stop, key)
        load_params = {'gpus': params.get('gpus') or [], 'port': port, 'context_length': ctx, 'kv_cache_quant': kv_cache_quant,
                       'perf_preset': [x for x in (params.get('perf_preset') if isinstance(params.get('perf_preset'), list) else ([] if not params.get('perf_preset') or params.get('perf_preset') == 'default' else [params.get('perf_preset')]))]}
        if params.get('lmstudio_gpu_strategy'):
            load_params['lmstudio_gpu_strategy'] = params.get('lmstudio_gpu_strategy')
        if params.get('lmstudio_gpu_priority'):
            load_params['lmstudio_gpu_priority'] = params.get('lmstudio_gpu_priority')
        service = {
            'name': f'LM Studio ({full_filename or identifier or model or ""}) (port {port})',
            'start_script': start_path,
            'stop_script': stop_path,
            # Anchored to LM Studio's own models tree: the backend llama-server
            # runs from ~/.lmstudio/models, while a manager llama.cpp card may
            # run a same-named file from the user's GGUF dir — basename-only
            # patterns made the two card types cross-match in status checks.
            'process_pattern': (
                f'llama-server.*\\.lmstudio/models.*{full_filename.replace(".", r"\.")}'
                if full_filename
                else f'llama-server.*\\.lmstudio/models'
            ),
            'log_file': log_file,
            'loader': self.key,
            'generated': True,
            'model': model,
            'full_name': full_filename or identifier or model or '',
            'default_params': load_params,
        }
        return {'service': service, 'start_script': start_path, 'stop_script': stop_path}

    def _build_windows_service(self, key, model, params, ctx, kv_cache_quant, display_name):
        from .lmstudio_windows import instance_id, launch_payload

        log_file = expand(f'~/logs/{key}.log')
        identifier = instance_id(key)
        payload = launch_payload(model, ctx, log_file)
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        def launcher(action):
            return (f"$ErrorActionPreference = 'Stop'\nSet-Location -LiteralPath {ps_quote(repo)}\n"
                    f"& {ps_quote(sys.executable)} -m loaders.lmstudio_windows "
                    f"{action} {ps_quote(identifier)} {ps_quote(payload)}\nexit $LASTEXITCODE\n")

        # Windows PowerShell 5.1 needs a BOM to read non-ASCII paths as UTF-8.
        start, stop = write_scripts(launcher('start'), launcher('stop'), key, encoding='utf-8-sig')
        presets = params.get('perf_preset')
        if not isinstance(presets, list):
            presets = [presets] if presets and presets != 'default' else []
        service = {
            'name': f'LM Studio ({display_name}) (port {self.fixed_port})',
            'start_script': start, 'stop_script': stop, 'log_file': log_file,
            'loader': self.key, 'generated': True, 'model': model, 'full_name': display_name,
            'default_params': {
                'port': self.fixed_port, 'context_length': ctx, 'kv_cache_quant': kv_cache_quant,
                'gpus': params.get('gpus') or [], 'perf_preset': presets,
            },
        }
        return {'service': service, 'start_script': start, 'stop_script': stop}
