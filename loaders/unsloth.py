"""Unsloth loader — Unsloth Studio as a Manager backend (load + serve models).

`unsloth studio run --model X` brings up one Studio instance — Web UI plus an
OpenAI/Anthropic-compatible /v1 API — and loads the model through Studio's own
engine management (llama.cpp GGUF by default; `--engine vllm` when that engine
is installed in the Studio venv; on AMD the ROCm build, needs glibc >= 2.39).
This is the SAME Studio instance the Training Center card drives (port 8888,
~/unsloth/studio): either card can start/stop one Studio, and adapters trained
in the Training Center are served from here (Studio loads/merges them itself).

Auth: Studio owns its API keys (hashed in studio/auth.db, one per launch name,
cached and REUSED across restarts so clients don't churn). We launch with
--api-key-name llm-manager and _UNSLOTH_START_API_KEY_MARKER=1, which makes the
CLI print `UNSLOTH_START_API_KEY: ***` (and the actually bound port) once the
server is up; the backend captures that onto the card like the strata cards
hold theirs. Loopback bind — Studio's LAN mode is its own Settings toggle.

One Studio per machine by design: the start script tears down any instance
that holds the port (including the bare one the Training Center starts) before
launching with this card's model, and refuses if a FOREIGN process holds it
(Studio would silently shift ports and the card would go blind).
"""
import os
import shlex
from .base import (Loader, _run, expand, load_platform_config, scan_gguf_dirs,
                   scan_hf_cache, which, write_scripts)

STUDIO_BIN = os.path.expanduser('~/unsloth/studio/unsloth_studio/bin/unsloth')
STUDIO_HOME = os.path.expanduser('~/unsloth/studio')
# The launch-name label Studio caches its key under — stable across restarts.
KEY_NAME = 'llm-manager'
# Matches both the `studio` and `studio run` forms, whichever Manager card
# (or the Training Center) started them: the console script lands in the
# cmdline as .../unsloth_studio/bin/unsloth studio [run].
PROC_RX = r'unsloth_studio/bin/unsloth studio'


def _is_amd_system():
    return bool(which('rocm-smi')) or os.path.isdir('/opt/rocm')


class UnslothLoader(Loader):
    key = 'unsloth'
    name = 'Unsloth Studio'
    fixed_port = 8888
    requires_model = True
    param_schema = [
        {'name': 'engine', 'label': 'Engine', 'type': 'select', 'default': 'auto',
         'options': ['auto', 'vllm']},
        # Studio's UD quants plus the stock ones; 'auto' lets Studio pick.
        {'name': 'gguf_variant', 'label': 'GGUF variant', 'type': 'select',
         'default': 'auto',
         'options': ['auto', 'UD-Q4_K_XL', 'UD-Q6_K_XL', 'UD-Q8_K_XL',
                     'Q4_K_M', 'Q5_K_M', 'Q6_K', 'Q8_0', 'IQ4_XS']},
        {'name': 'context_length', 'label': 'Context length', 'type': 'int',
         'default': 16384, 'min': 1024, 'max': 1048576},
        {'name': 'parallel', 'label': 'Parallel slots', 'type': 'int',
         'default': 4, 'min': 1, 'max': 8},
        {'name': 'kv_cache_quant', 'label': 'KV cache quant', 'type': 'select',
         'default': 'auto', 'options': ['auto', 'f16', 'q8_0', 'q4_0']},
        # auto = Studio's own fit policy (offload until the card fills, KV
        # auto-fit); full/cpu force llama-server's -ngl for A/B and testing.
        {'name': 'gpu_offload', 'label': 'GPU offload', 'type': 'select',
         'default': 'auto', 'options': ['auto', 'full', 'cpu']},
    ]

    perf_defaults = {'amd': [], 'nvidia': [], 'intel': [], 'cpu': []}
    # Pass-through flags reach the bundled llama-server (last-wins over
    # Studio's auto values; the managed denylist is network/auth/slots only).
    perf_presets = [
        {'id': 'default', 'label': 'Engine default',
         'note': 'Studio auto: context fit (--fit) on, flash-attn on, '
                 'spec-decode defaults, jinja chat template.'},
        {'id': 'mlock', 'label': 'mlock weights',
         'args': ['--mlock'],
         'note': 'Pin weights in RAM — no page faults mid-decode; pays RAM at load.'},
        {'id': 'no-mmap', 'label': 'No mmap',
         'args': ['--no-mmap'],
         'note': 'Read the whole GGUF into RAM instead of mapping — slower load, '
                 'stable reads from HDD/NFS mounts.'},
        {'id': 'flash-off', 'label': 'Flash-attn OFF',
         'args': ['--flash-attn off'],
         'note': 'A/B arm: standard attention path — compare speed/quality vs the '
                 'flash kernel on RDNA4.'},
        {'id': 'ctx-unbounded', 'label': 'Auto-fit OFF', 'risk': 'risky',
         'args': ['--fit off'],
         'note': 'Disables Studio\'s auto context/layer fitting: the context box '
                 'is used verbatim and an over-sized KV pool OOMs at load.'},
    ]

    def detect(self):
        binary = STUDIO_BIN if os.path.exists(STUDIO_BIN) else which('unsloth')
        if not binary:
            return {'installed': False, 'version': None,
                    'detail': 'not installed — use the Installer card (Unsloth) '
                              'to set up Studio'}
        r = _run([binary, '--version'], timeout=25)
        version = None
        if r and r.stdout:
            for line in r.stdout.splitlines():
                if 'unsloth' in line.lower():
                    version = line.strip().split()[-1]
                    break
        return {'installed': True, 'version': version,
                'detail': f'studio: {os.path.dirname(binary)}'}

    def list_models(self):
        # HF-cached repos (GGUF or safetensors — Studio takes both; its GGUF
        # resolver picks/ downloads the variant) + local GGUF directories.
        return scan_hf_cache() + scan_gguf_dirs()

    def build_service(self, key, model, params):
        port = int(params.get('port') or self.fixed_port)
        gpus = params.get('gpus') or [0]
        devices = ','.join(map(str, gpus))
        env_prefix = 'HIP_VISIBLE_DEVICES' if _is_amd_system() else 'CUDA_VISIBLE_DEVICES'
        engine = params.get('engine') or 'auto'
        variant = str(params.get('gguf_variant') or 'auto').strip()
        try:
            ctx = int(params.get('context_length') or 16384)
        except (TypeError, ValueError):
            ctx = 16384
        try:
            par = max(1, min(int(params.get('parallel') or 4), 8))
        except (TypeError, ValueError):
            par = 4
        kq = params.get('kv_cache_quant') or 'auto'
        offload = params.get('gpu_offload') or 'auto'

        log_file = expand(f'~/logs/unsloth_{key}.log')
        os.makedirs(os.path.dirname(log_file), exist_ok=True)

        # Perf preset bundle (same machinery as the vLLM loader).
        vendor = 'amd' if _is_amd_system() else 'nvidia'
        perf_entries, _ids = self.perf_entries(params, vendor)
        p_args, p_env, _pf = self.perf_merge(perf_entries)
        p_args = p_args if isinstance(p_args, list) else []
        p_env = p_env if isinstance(p_env, dict) else {}

        flags = [f'--api-key-name {KEY_NAME}']
        if engine == 'vllm':
            flags.append('--engine vllm')
        # org/repo:variant syntax covers an inline variant; a chosen variant
        # only rides as its own flag when the name doesn't already carry one.
        if variant and variant != 'auto' and ':' not in model:
            flags.append(f'--gguf-variant {shlex.quote(variant)}')
        flags.append(f'-c {ctx}')
        flags.append(f'--parallel {par}')
        if kq and kq != 'auto':
            flags.append(f'--cache-type-k {kq} --cache-type-v {kq}')
        if offload == 'cpu':
            flags.append('-ngl 0')
        elif offload == 'full':
            flags.append('-ngl 999')
        flags.extend(p_args)
        flags_joined = ' \\\n    '.join(flags)
        env_prefix_line = ''.join(f'{k}={v} ' for k, v in p_env.items())

        start = f"""#!/usr/bin/env bash
set -euo pipefail
mkdir -p "$(dirname {log_file})"
# ONE Studio per machine: tear down any instance holding the port first —
# including the bare one the Training Center card starts — so this card's
# model is the one that comes up.
pkill -TERM -f '{PROC_RX}' 2>/dev/null || true
for _i in $(seq 1 24); do
    (exec 3<>/dev/tcp/127.0.0.1/{port}) 2>/dev/null || break
    exec 3>&- 3<&- 2>/dev/null || true
    sleep 0.5
done
if (exec 3<>/dev/tcp/127.0.0.1/{port}) 2>/dev/null; then
    exec 3>&- 3<&- 2>/dev/null || true
    echo "port {port} is still held by a foreign process — Studio would shift to another port and this card would lose it; free {port} or move the card" >&2
    exit 1
fi
cd {os.path.dirname(STUDIO_HOME)}
# The marker env makes the CLI print UNSLOTH_START_PORT/UNSLOTH_START_API_KEY
# once the server is up — the backend reads them off the log onto the card.
UNSLOTH_STUDIO_HOME={STUDIO_HOME} _UNSLOTH_START_API_KEY_MARKER=1 {env_prefix_line}{env_prefix}={devices} nohup {STUDIO_BIN if os.path.exists(STUDIO_BIN) else 'unsloth'} studio run --model "{model}" \\
    -p {port} -H 127.0.0.1 \\
    {flags_joined} \\
    >> {log_file} 2>&1 &
echo "unsloth studio run ({model}) starting on port {port} (log: {log_file})"
"""
        stop = f"""#!/usr/bin/env bash
set -euo pipefail
pkill -TERM -f '{PROC_RX}' 2>/dev/null || true
sleep 2
# graceful shutdown owns the engine subprocess; this only catches an orphaned
# llama-server slot (path is unique to Studio — LM Studio's server is not hit)
pkill -f 'llama-server.*unsloth/studio/cache/llama-slots' 2>/dev/null || true
echo "unsloth studio stopped"
"""
        start_path, stop_path = write_scripts(start, stop, key)
        service = {
            'name': f'{model} (Unsloth Studio)',
            'start_script': start_path,
            'stop_script': stop_path,
            'process_pattern': PROC_RX,
            'log_file': log_file,
            'loader': self.key,
            'generated': True,
            'default_params': {
                'gpus': gpus, 'port': port, 'engine': engine,
                'gguf_variant': variant, 'context_length': ctx,
                'parallel': par, 'kv_cache_quant': kq, 'gpu_offload': offload,
                'perf_preset': [x for x in (
                    params.get('perf_preset')
                    if isinstance(params.get('perf_preset'), list)
                    else ([] if not params.get('perf_preset') or params.get('perf_preset') == 'default'
                          else [params.get('perf_preset')]))],
            },
        }
        return {'service': service, 'start_script': start_path, 'stop_script': stop_path}
