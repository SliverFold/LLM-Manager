"""Strata loader — serve Strata models as Docker containers (ghcr.io/niko1221/strata).

Strata is a local AI engine (chat, code, images) with an OpenAI- and
Anthropic-compatible API. The Docker image bundles a prebuilt engine for the
card; `rocm-gfx120x` covers both local cards (R9700 + RX 9070, both gfx1201).
The container listens on 8080 inside, is bound to 127.0.0.1:<port> on the host,
and every request needs a bearer API key (GET /health is keyless).

The generated service is a Docker container; its status is checked via
`docker ps --filter name=<container>` (see app.py check_service_status).
"""
import os
import secrets
from .base import Loader, _run, _scripts_dir, expand, load_platform_config, write_scripts, which

IMAGE = 'ghcr.io/niko1221/strata'
IMAGE_TAG = '0.2.24-rocm-gfx120x'  # AMD RDNA4 (gfx1200/gfx1201): R9700 + RX 9070

# Deliberate container defaults (see docs/strata-plan.md for the log evidence).
# CONTEXT: the engine's "auto" takes the model's whole window (128k on the big
# packs), which is what spilled KV out of VRAM in the slow runs — 64k keeps the
# resident KV cells on the card on this host.
CONTEXT_DEFAULT = 65536
# TUNE: if unset the image never runs `--tune` at all, so the per-card expert
# cache / prefill depth stay guesses. Changing the card list deletes the saved
# preset anyway (the entrypoint re-does the one-time model prep), so re-tuning
# after a GPU change is expected rather than a surprise.
TUNE_DEFAULT = 'quick'
# Engine flags that carry the CPU/RAM offload settings. These are NOT
# first-class container env — the entrypoint warns and drops RESIDENT_BUDGET_GIB,
# LAYER_SPLIT, KV_STREAMING, LOW_RAM — so they ride in STRATA_SET, which the
# entrypoint turns into repeated `--set name=value` for the engine. Unknown
# names only produce a warning, never a failed start.
STRATA_SET_FLAGS = (
    ('resident-budget-gib', 'ram_budget_gib'),   # GiB of experts pinned in RAM
    ('ram-keep-gib', 'ram_keep_gib'),            # GiB left free before the arena is used
    ('kv-resident', 'kv_resident_cells'),        # KV cells kept in VRAM
    ('pool-workers', 'pool_workers'),            # CPU worker threads
    ('vram-reserve-mib', 'vram_reserve_mib'),    # VRAM held back for the desktop/driver
)

# Catalog of models servable from the container — the FULL setup catalog
# (docs/MODELS.md, v0.2.24). Keyed by display name (shown in the Add Service
# dropdown and the card picker); build_service maps the name to (family, model).
# Sizes are download estimates. 'nvidia' marks NVIDIA-only builds (NVFP4):
# listed for NVIDIA hosts, flagged in the picker, not runnable on AMD cards.
STRATA_MODELS = {
    # Qwen3.8-Flash-Next (ISTA-DASLab original packs)
    'Qwen3.8-Flash-Next Q2_0': {'family': 'qwen', 'model': 'Q2_0', 'size': '~66 GB', 'bits': '2-bit', 'repo': 'ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-GGUF'},
    'Qwen3.8-Flash-Next IQ2_XS': {'family': 'qwen', 'model': 'IQ2_XS', 'size': '~70 GB', 'bits': '2-bit', 'repo': 'ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-GGUF'},
    'Qwen3.8-Flash-Next IQ3_XXS': {'family': 'qwen', 'model': 'IQ3_XXS', 'size': '~76 GB', 'bits': '3-bit', 'repo': 'ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-GGUF'},
    'Qwen3.8-Flash-Next IQ3_S': {'family': 'qwen', 'model': 'IQ3_S', 'size': '~80 GB', 'bits': '3-bit', 'repo': 'ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-GGUF'},
    # Swift 1.5-35B-A3B (UkisAI fine-tune, ISTA-DASLab GGUFs)
    'Swift 1.5 IQ2_XS': {'family': 'swift', 'model': 'IQ2_XS', 'size': '~10.7 GB', 'bits': '2-bit', 'repo': 'ukisai/Swift-1.5-Qwen3.8-Flash-Next-GSQ-RCO-GGUF'},
    'Swift 1.5 IQ3_XXS': {'family': 'swift', 'model': 'IQ3_XXS', 'size': '~13.4 GB', 'bits': '3-bit', 'repo': 'ukisai/Swift-1.5-Qwen3.8-Flash-Next-GSQ-RCO-GGUF'},
    'Swift 1.5 IQ3_S': {'family': 'swift', 'model': 'IQ3_S', 'size': '~15.6 GB', 'bits': '3-bit', 'repo': 'ukisai/Swift-1.5-Qwen3.8-Flash-Next-GSQ-RCO-GGUF'},
    # Qwen3.8-Flash-Next Coder (ISTA-DASLab)
    'Qwen3.8-Flash-Next Coder': {'family': 'coder', 'model': 'IQ1_M', 'size': '~60 GB', 'bits': '1-bit (code)', 'repo': 'ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-Coder-GGUF'},
    # Qwen3.8-Flash-Next (Unsloth dynamic quants, v3.1 set)
    'Qwen3.8-Flash-Next UD-IQ1_M (Unsloth)': {'family': 'unsloth', 'model': 'UD-IQ1_M', 'size': '~55 GB', 'bits': '1-bit', 'repo': 'unsloth/Qwen3.8-Flash-Next-GGUF'},
    'Qwen3.8-Flash-Next UD-Q2_0 (Unsloth)': {'family': 'unsloth', 'model': 'UD-Q2_0', 'size': '~68 GB', 'bits': '2-bit', 'repo': 'unsloth/Qwen3.8-Flash-Next-GGUF'},
    'Qwen3.8-Flash-Next UD-IQ2_XS (Unsloth)': {'family': 'unsloth', 'model': 'UD-IQ2_XS', 'size': '~72 GB', 'bits': '2-bit', 'repo': 'unsloth/Qwen3.8-Flash-Next-GGUF'},
    'Qwen3.8-Flash-Next UD-Q2_K_XL (Unsloth)': {'family': 'unsloth', 'model': 'UD-Q2_K_XL', 'size': '~75 GB', 'bits': '2-bit', 'repo': 'unsloth/Qwen3.8-Flash-Next-GGUF'},
    'Qwen3.8-Flash-Next UD-IQ3_XXS (Unsloth)': {'family': 'unsloth', 'model': 'UD-IQ3_XXS', 'size': '~80 GB', 'bits': '3-bit', 'repo': 'unsloth/Qwen3.8-Flash-Next-GGUF'},
    'Qwen3.8-Flash-Next UD-Q3_K_XL (Unsloth)': {'family': 'unsloth', 'model': 'UD-Q3_K_XL', 'size': '~85 GB', 'bits': '3-bit', 'repo': 'unsloth/Qwen3.8-Flash-Next-GGUF'},
    'Qwen3.8-Flash-Next UD-IQ4_XS (Unsloth)': {'family': 'unsloth', 'model': 'UD-IQ4_XS', 'size': '~94 GB', 'bits': '4-bit', 'repo': 'unsloth/Qwen3.8-Flash-Next-GGUF'},
    'Qwen3.8-Flash-Next UD-IQ4_XS-v31 (Unsloth)': {'family': 'unsloth', 'model': 'UD-IQ4_XS-v31', 'size': '~94 GB', 'bits': '4-bit (v3.1)', 'repo': 'unsloth/Qwen3.8-Flash-Next-GGUF'},
    'Qwen3.8-Flash-Next UD-Q4_K_XL (Unsloth)': {'family': 'unsloth', 'model': 'UD-Q4_K_XL', 'size': '~111 GB', 'bits': '4-bit', 'repo': 'unsloth/Qwen3.8-Flash-Next-GGUF'},
    'Qwen3.8-Flash-Next UD-Q5_K_XL (Unsloth)': {'family': 'unsloth', 'model': 'UD-Q5_K_XL', 'size': '~158 GB', 'bits': '5-bit', 'repo': 'unsloth/Qwen3.8-Flash-Next-GGUF'},
    'Qwen3.8-Flash-Next UD-Q6_K_XL (Unsloth)': {'family': 'unsloth', 'model': 'UD-Q6_K_XL', 'size': '~169 GB', 'bits': '6-bit', 'repo': 'unsloth/Qwen3.8-Flash-Next-GGUF'},
    'Qwen3.8-Flash-Next Q8_0 (Unsloth)': {'family': 'unsloth', 'model': 'Q8_0', 'size': '~188 GB', 'bits': '8-bit', 'repo': 'unsloth/Qwen3.8-Flash-Next-GGUF'},
    # Qwen3.8-Flash-Next (Gyro, agentionai)
    'Qwen3.8-Flash-Next Gyro-S': {'family': 'gyro', 'model': 'Gyro-S', 'size': '~58.5 GB', 'bits': 'Gyro-S', 'repo': 'agentionai/Qwen3.8-Flash-Next-Gyro-GGUF'},
    'Qwen3.8-Flash-Next Gyro-M': {'family': 'gyro', 'model': 'Gyro-M', 'size': '~92 GB', 'bits': 'Gyro-M', 'repo': 'agentionai/Qwen3.8-Flash-Next-Gyro-GGUF'},
    # Qwen3.8-Flash-Next NVFP4 — NVIDIA cards only (flagged in the picker)
    'Qwen3.8-Flash-Next NVFP4 (Strata)': {'family': 'nvfp4', 'model': 'NVFP4', 'size': '~128 GB', 'bits': 'NVFP4 (4-bit)', 'repo': 'sergqwer/strata-nvfp4', 'nvidia': True},
    'Qwen3.8-Flash-Next NVFP4 (NVIDIA)': {'family': 'nvfp4', 'model': 'NVFP4-NVIDIA', 'size': '~128 GB', 'bits': 'NVFP4 (4-bit)', 'repo': 'nvidia/Qwen3.8-Flash-Next-FP4-Local', 'nvidia': True},
    'Qwen3.8-Flash-Next NVFP4-QAD (NVIDIA)': {'family': 'nvfp4', 'model': 'NVFP4-QAD', 'size': '~102 GB', 'bits': 'NVFP4-QAD (4-bit)', 'repo': 'nvidia/Qwen3.8-Flash-Next-FP4-Local', 'nvidia': True},
    # Qwen3.6-35B-A3B (Unsloth MTP GGUFs)
    'Qwen3.6-35B-A3B UD-Q4_K_XL': {'family': 'qwen36', 'model': 'UD-Q4_K_XL', 'size': '~23 GB', 'bits': '4-bit', 'repo': 'unsloth/Qwen3.6-35B-A3B-MTP-GGUF'},
    'Qwen3.6-35B-A3B UD-Q6_K_XL': {'family': 'qwen36', 'model': 'UD-Q6_K_XL', 'size': '~33 GB', 'bits': '6-bit', 'repo': 'unsloth/Qwen3.6-35B-A3B-MTP-GGUF'},
    'Qwen3.6-35B-A3B Q8_0': {'family': 'qwen36', 'model': 'Q8_0', 'size': '~38 GB', 'bits': '8-bit', 'repo': 'unsloth/Qwen3.6-35B-A3B-MTP-GGUF'},
    # Ornith-1.5-35B-A3B (Ornith AI GGUFs, new in 0.2.23+)
    'Ornith-1.5 Q4_K_M': {'family': 'ornith', 'model': 'Q4_K_M', 'size': '~20 GB', 'bits': '4-bit', 'repo': 'ornith-ai/Ornith-1.5-35B-A3B-GGUF'},
    'Ornith-1.5 Q5_K_M': {'family': 'ornith', 'model': 'Q5_K_M', 'size': '~24 GB', 'bits': '5-bit', 'repo': 'ornith-ai/Ornith-1.5-35B-A3B-GGUF'},
    'Ornith-1.5 Q6_K': {'family': 'ornith', 'model': 'Q6_K', 'size': '~28 GB', 'bits': '6-bit', 'repo': 'ornith-ai/Ornith-1.5-35B-A3B-GGUF'},
    'Ornith-1.5 Q8_0': {'family': 'ornith', 'model': 'Q8_0', 'size': '~35 GB', 'bits': '8-bit', 'repo': 'ornith-ai/Ornith-1.5-35B-A3B-GGUF'},
    # Tencent Hy4-Flash (Strata native .strata)
    'Hy4-Flash SQ-64': {'family': 'hy4-flash', 'model': 'SQ-64', 'size': '~130 GB', 'bits': 'SQ-64', 'repo': 'strata-engine/Hy4-Flash-Strata'},
    'Hy4-Flash SQ-96': {'family': 'hy4-flash', 'model': 'SQ-96', 'size': '~157 GB', 'bits': 'SQ-96', 'repo': 'strata-engine/Hy4-Flash-Strata'},
    'Hy4-Flash SQ-128': {'family': 'hy4-flash', 'model': 'SQ-128', 'size': '~181 GB', 'bits': 'SQ-128', 'repo': 'strata-engine/Hy4-Flash-Strata'},
    # Inkling-2-Mini (Thinking Machines)
    'Inkling-2-Mini SQ-10': {'family': 'inkling-2-mini', 'model': 'SQ-10', 'size': '~10.5 GB', 'bits': 'SQ-10', 'repo': 'strata-engine/Inkling-2-Mini-Strata'},
    'Inkling-2-Mini SQ-15': {'family': 'inkling-2-mini', 'model': 'SQ-15', 'size': '~14.3 GB', 'bits': 'SQ-15', 'repo': 'strata-engine/Inkling-2-Mini-Strata'},
    'Inkling-2-Mini SQ-20': {'family': 'inkling-2-mini', 'model': 'SQ-20', 'size': '~19.4 GB', 'bits': 'SQ-20', 'repo': 'strata-engine/Inkling-2-Mini-Strata'},
    'Inkling-2-Mini GSQ-RCO IQ3_S': {'family': 'inkling-2-mini', 'model': 'GSQ-RCO-IQ3_S', 'size': '~11.4 GB', 'bits': '3.5-bit', 'repo': 'ISTA-DASLab/Inkling-2-Mini-GSQ-RCO-GGUF'},
    'Inkling-2-Mini UD-Q4_K_XL': {'family': 'inkling-2-mini', 'model': 'UD-Q4_K_XL', 'size': '~17.6 GB', 'bits': '4-bit', 'repo': 'unsloth/Inkling-2-Mini-GGUF'},
}


def _size_gb(text):
    """'~80 GB' / '~10.7 GB' -> 80.0 / 10.7 (0.0 when unparseable)."""
    num = ''
    for ch in (text or ''):
        if ch.isdigit() or ch == '.':
            num += ch
        elif num:
            break
    try:
        return float(num)
    except ValueError:
        return 0.0


def _has_nvidia():
    """Cheap host check: the NVFP4 packs only run on NVIDIA cards."""
    return which('nvidia-smi') is not None


def _num(value):
    """Parse a numeric Strata param. None (or 'auto'/garbage) means 'let Strata decide'."""
    if value in (None, '', 'auto'):
        return None
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


class StrataLoader(Loader):
    key = 'strata'
    name = 'Strata'
    requires_model = True
    param_schema = [
        # Context + KV cache format are per-service settings (set at service
        # creation defaults / on the service card), not dialog options.
        {'name': 'vision', 'label': 'Picture reading', 'type': 'select', 'default': 'on',
         'options': ['on', 'off', 'gpu', 'cpu']},
        {'name': 'parallel', 'label': 'Parallel requests', 'type': 'select', 'default': 'auto',
         'options': ['auto', 1, 2, 3, 4, 6, 8]},
        {'name': 'drafting', 'label': 'Draft layer', 'type': 'select', 'default': 'auto',
         'options': ['auto', 'mtp', 'dflash2', 'off']},
        # Tuning is what makes the per-card expert cache/prefill/spec choices;
        # unset, the image never tunes the preset at all.
        {'name': 'tune', 'label': 'Tune for these cards', 'type': 'select', 'default': 'quick',
         'options': ['auto', 'quick', 'thorough', 'skip']},
    ]

    def detect(self):
        out = {'installed': False, 'version': None, 'detail': ''}
        if not which('docker'):
            out['detail'] = 'docker not found'
            return out
        r = _run(['docker', 'images', IMAGE, '--format', '{{.Tag}}'], timeout=10)
        tags = [l for l in (r.stdout or '').splitlines() if l.strip()] if r else []
        if tags:
            out['installed'] = True
            out['version'] = tags[0]
            out['detail'] = f'image {IMAGE}:{tags[0]}'
        else:
            out['detail'] = 'docker present, no Strata image (Install pulls it)'
        return out

    def list_models(self):
        models = []
        for name, cfg in STRATA_MODELS.items():
            if cfg.get('nvidia') and not _has_nvidia():
                continue
            models.append({
                'name': name,
                'path': None,
                # Must be a real number: the Add Service dialog filters out
                # entries with `(m.size_gb || 0) > 0`, which is exactly why no
                # Strata model has ever appeared there.
                'size_gb': _size_gb(cfg.get('size')),
                'format': 'strata',
                'source': 'strata_catalog',
                'nvidia_only': bool(cfg.get('nvidia')),
            })
        return models

    def build_service(self, key, model, params):
        cfg = STRATA_MODELS.get(model)
        if not cfg:
            raise ValueError(f'Unknown Strata model: {model!r}')
        port = int(params.get('port') or 8080)
        gpus = params.get('gpus') or [0]
        gpu_spec = ','.join(str(g) for g in gpus)
        container = key
        volume = f'strata-data-{key}'
        log_file = f'/home/{os.getlogin()}/logs/strata_{key}.log'
        os.makedirs(os.path.dirname(log_file), exist_ok=True)

        # Per-service API key: written once at generation time (the start script
        # reads it), so the key survives container recreation and can be used by
        # clients (Hermes, strata connect, the manager's chat page). Re-generation
        # (changed params) must keep the existing key — clients already use it.
        scripts_dir = _scripts_dir()
        os.makedirs(scripts_dir, exist_ok=True)
        key_file = os.path.join(scripts_dir, f'strata_{key}.key')
        existing_key = (params.get('existing_key')
                        or (open(key_file).read().strip() if os.path.exists(key_file) else ''))
        api_key = existing_key or secrets.token_hex(24)
        with open(key_file, 'w') as f:
            f.write(api_key)
        os.chmod(key_file, 0o600)

        # Optional env vars (omit the auto defaults so Strata picks for the card).
        env_lines = []
        # Context window. The card's Context slider saves through the shared
        # endpoint, which writes max_model_len, so that key wins; 'context' is
        # this loader's own key (creation defaults + the card's Strata settings),
        # 'context_length' the LM Studio spelling. An explicit 'auto' asks
        # Strata for the model's full window (the slow 128k KV spill — see
        # CONTEXT_DEFAULT).
        if params.get('context') == 'auto':
            context = 'auto'
        else:
            context = (_num(params.get('max_model_len')) or _num(params.get('context'))
                       or _num(params.get('context_length')) or CONTEXT_DEFAULT)
        if str(context) != 'auto':
            env_lines.append(f'      -e CONTEXT="{context}" \\')
        vision = params.get('vision') or 'on'
        if vision != 'on':
            env_lines.append(f'      -e VISION="{vision}" \\')
        kv = params.get('kv') or 'int8'
        if kv != 'int8':
            env_lines.append(f'      -e KV="{kv}" \\')
        # Streams: the image's own choice is "fit to the card"; only pin a number
        # when the user asked for one (forcing 1 was a silent single-stream cap).
        parallel = _num(params.get('parallel')) or 'auto'
        if parallel != 'auto':
            env_lines.append(f'      -e PARALLEL="{parallel}" \\')
        # Draft layer = speculative decoding ("about twice as fast" per the
        # engine's own setup output); auto lets the image fetch/use the MTP pack.
        drafting = params.get('drafting') or 'auto'
        if drafting != 'auto':
            env_lines.append(f'      -e DRAFTING="{drafting}" \\')
        tune = params.get('tune') or TUNE_DEFAULT
        if tune != 'auto':
            env_lines.append(f'      -e TUNE="{tune}" \\')
        # CPU/RAM offload budget — see STRATA_SET_FLAGS: the only way these reach
        # the engine, since the entrypoint ignores the direct env names.
        set_vals = {pname: _num(params.get(pname)) for _flag, pname in STRATA_SET_FLAGS}
        set_items = [f'{flag}={set_vals[pname]}'
                     for flag, pname in STRATA_SET_FLAGS if set_vals[pname]]
        if set_items:
            env_lines.append('      -e STRATA_SET="' + ' '.join(set_items) + '" \\')
        # Build the docker run lines as a list: every line except the last ends
        # with a continuation backslash (a blank line after a backslash would
        # terminate the command and drop the image argument).
        run_lines = [
            f'docker run -d --name {container} \\',
            f'  --device /dev/kfd --device /dev/dri \\',
            f'  "${{GROUP_ARGS[@]}}" \\',
            f'  -p 127.0.0.1:{port}:8080 \\',
            f'  --ulimit memlock=-1:-1 --shm-size 2g --stop-timeout 120 \\',
            f'  -v {volume}:/data \\',
            f'  -e FAMILY={cfg["family"]} \\',
            f'  -e MODEL={cfg["model"]} \\',
            f'  -e API_KEY="$API_KEY" \\',
            f'  -e GPU="{gpu_spec}" \\',
        ] + env_lines
        run_lines.append(f'  {IMAGE}:{IMAGE_TAG}')
        run_block = '\n'.join(run_lines)

        start = f"""#!/usr/bin/env bash
set -euo pipefail
LOG="{log_file}"
mkdir -p "$(dirname "$LOG")"
docker rm -f {container} 2>/dev/null || true
API_KEY="$(cat "{key_file}")"
RENDER_GID="$(getent group render | cut -d: -f3)"
GROUP_ARGS=(--group-add video)
[ -n "$RENDER_GID" ] && GROUP_ARGS+=(--group-add "$RENDER_GID")
{run_block}
pkill -f "docker logs -f -t {container}" 2>/dev/null || true
# -t matters: without Docker's timestamps there was no way to line a container
# failure up with the engine's own (timestamped) setup log.
nohup docker logs -f -t {container} >> "$LOG" 2>&1 &
echo "strata {model} starting on port {port} (log: $LOG)"
"""

        stop = f"""#!/usr/bin/env bash
set -euo pipefail
docker stop --time 120 {container} 2>/dev/null || true
docker rm {container} 2>/dev/null || true
pkill -f "docker logs -f -t {container}" 2>/dev/null || true
echo "strata {model} stopped"
"""

        start_path, stop_path = write_scripts(start, stop, key)
        service = {
            'name': f'{model} (Strata)',
            'start_script': start_path,
            'stop_script': stop_path,
            'container_name': container,
            'log_file': log_file,
            'loader': self.key,
            'generated': True,
            'api_key': api_key,
            'default_params': {
                'gpus': gpus,
                'port': port,
                'context': context,
                # Mirror the effective window into the key the card's Context
                # slider reads back (max_model_len), so the slider doesn't show
                # a stale number; the slider's own writes win from then on.
                'max_model_len': (context if context != 'auto' else None),
                'vision': vision,
                'kv': kv,
                'parallel': parallel,
                'drafting': drafting,
                'tune': tune,
                # Echo the offload knobs back: the card reads them from GET /config,
                # and the Start-time default_params merge must not drop them.
                **set_vals,
            },
        }
        return {'service': service, 'start_script': start_path, 'stop_script': stop_path}
