"""Paiton loader — serve Paiton release models on the R9700 via the repo's Docker launchers.

Paiton is a plugin + per-model release servers tuned for the Radeon AI PRO R9700.
Each chat/LLM model in the paiton-vllm-plugin repo has a Docker launcher
(`run-*.sh` or `serve-docker.sh`) that builds the correct, performance-qualified
`docker run` command (pinned image, KV budgets, draft model, etc.). This loader
generates start/stop scripts that delegate to those launchers, parameterized by
port + container name + card (--devices).

Multi-GPU: the Qwen3.8 release is ONE GPU per server — the launcher's
--devices takes a single card, and the release is R9700-only (--list-gpus marks
the RX 9070 "not supported by this release"). Paiton's only multi-GPU release
is Qwen3.8 Flash Next (TP2, two R9700s), which is not in this catalog. So the
manager treats every Paiton service as single-card: the card picker offers each
card individually (no multi options) and the estimate compares cards side by
side.

The generated service is a Docker container; its status is checked via
`docker ps --filter name=<container>` (see app.py check_service_status).
"""
import os
from .base import Loader, _run, expand, load_platform_config, write_scripts, which


# The Paiton plugin repo (where the launchers live). Overridable via platform.json.
def _repo():
    cfg = load_platform_config()
    return expand(cfg.get('paiton_repo', '~/paiton-vllm-plugin'))


# Catalog of Paiton chat/LLM models that have Docker launchers in the repo.
# Keyed by display name (shown in the Add Service dropdown); build_service maps
# the selected name to this config.
#   type 'flags': launcher takes --name/--port flags (Qwen3.8 run-*.sh -> launch-rocm10.py).
#   type 'env':   launcher reads PAITON_* env vars for port/container (serve-docker.sh).
PAITON_MODELS = {
    # Qwen4-35B-A3B (newest Paiton release): one image serves both weight
    # sets; the launcher takes --gpu/--cache/--port/--weights and hardcodes
    # the container name (paiton-qwen4-35b-<port>). Weights self-fetch into
    # the home cache dir on first start — not the repo's model-cache.
    'Qwen4-35B-A3B (3-bit W3A8)': {
        'slug': 'qwen4-35b',
        'dir': 'Qwen4-35B-A3B',
        'launcher': 'run-qwen4-35b.sh',
        'type': 'q4',
        'weights_variant': '3bit',
        'home_cache': '~/paiton-models/qwen4-35b',
        'gpus': 1,
        'context_max': 499712,
    },
    'Qwen4-35B-A3B (4-bit W4A8)': {
        'slug': 'qwen4-35b-4bit',
        'dir': 'Qwen4-35B-A3B',
        'launcher': 'run-qwen4-35b.sh',
        'type': 'q4',
        'weights_variant': '4bit',
        'home_cache': '~/paiton-models/qwen4-35b',
        'gpus': 1,
        'context_max': 262144,
    },
    'Qwen3.8 27B (3-bit W3A4)': {
        'slug': 'qwen38-w3a4',
        'dir': 'Qwen3.8-MXFP4-DFlash2',
        # model-cache dir for this launcher's weights (differs from the slug).
        'cache': 'qwen38-nvfp4',
        'launcher': 'run-3bit.sh',
        'type': 'flags',
        'gpus': 1,
        'weights': {
            'PAITON_TARGET_DIR': 'model-cache/qwen38-nvfp4',
            'PAITON_DRAFT_DIR': 'model-cache/qwen38-dflash2',
            'PAITON_W3ROT_DIR': 'model-cache/qwen38-w3rot-int3',
            'PAITON_CACHE_DIR': 'runtime-cache/qwen38-rocm10-20261107',
        },
        # The long-context profile: 3-bit W3A4 weights, --mode long --vision
        # (245,000-token window, measured KV budget with the vision encoder
        # loaded), thinking on, and the 0.97 GPU memory reservation.
        'extra_flags': ('--mode long --vision --thinking on '
                        '--gpu-memory-utilization 0.97 --kv-cache-memory-bytes 9256000000'),
        # Largest --context the launcher accepts for this entry's mode
        # (contradictory flags are refused): long + vision caps at 245,000.
        'context_max': 245000,
    },
    'Qwen3.8 27B (MXFP4)': {
        'slug': 'qwen38-mxfp4',
        'dir': 'Qwen3.8-MXFP4-DFlash2',
        # r6+ (Dec 2026) launchers on main serve the 3-bit weights only and
        # refuse run-mxfp4.sh outright: the MXFP4 rows run on image r5 with
        # the launcher checked out at its tag. A git worktree keeps the r5
        # launcher beside main (other Paiton cards keep using main's);
        # weights/cache still resolve under the main repo root ($ROOT).
        'worktree': '.worktrees/qwen38-r5',
        'launcher': 'run-mxfp4.sh',
        'type': 'flags',
        'gpus': 1,
        'weights': {
            'PAITON_TARGET_DIR': 'model-cache/qwen38-mxfp4',
            'PAITON_DRAFT_DIR': 'model-cache/qwen38-dflash2',
            'PAITON_CACHE_DIR': 'runtime-cache/qwen38-rocm10-20261123-r5',
        },
        # The launcher's 65k preset switches to the long-context mode
        # automatically when --context is above 65,536. MXFP4 long mode is
        # the one-request profile: its fp8 KV pool holds 231,067 tokens
        # (262,144 cannot start), 200,000 is the mode's default context, and
        # 220,000 is the largest tested — that's the ceiling the card's
        # estimate uses (see the paiton branch of /api/vllm/estimate-max-context).
        'context_max': 220000,
    },
    'GPT-OSS 20B': {
        'slug': 'gpt-oss-20b',
        'dir': 'GPT-OSS-20B',
        'launcher': 'serve-docker.sh',
        'type': 'env',
        'port_var': 'PAITON_PORT',
        'name_var': 'PAITON_CONTAINER',
        'gpus': 1,
    },
    'MiniCPM5 2B': {
        'slug': 'minicpm5-2b',
        'dir': 'MiniCPM5-2B',
        'launcher': 'serve-docker.sh',
        'type': 'env',
        'port_var': 'PAITON_PORT',
        'name_var': 'PAITON_CONTAINER',
        'gpus': 1,
    },
    'Ornith 1.5 35B': {
        'slug': 'ornith-1.5',
        'dir': 'Ornith-1.5',
        'launcher': 'serve-docker.sh',
        'type': 'env',
        'port_var': 'PAITON_HOST_PORT',
        'name_var': 'PAITON_CONTAINER_NAME',
        'gpus': 1,
    },
    'Qwen3-Coder 30B': {
        'slug': 'qwen3-coder-30b',
        'dir': 'Qwen3-Coder-30B',
        'launcher': 'serve-docker.sh',
        'type': 'env',
        'port_var': 'PAITON_HOST_PORT',
        'name_var': 'PAITON_CONTAINER_NAME',
        'gpus': 1,
    },
    # Inkling 2 Mini: serve-docker.sh is fully self-contained (it pulls its own
    # pinned image and downloads the weights — 3-bit experts included — into
    # ~/.cache/paiton-inkling-2-mini at first start). The W3 entry just sets
    # PAITON_W3=1, which switches the launcher to the 3-bit image.
    'Inkling 2 Mini (MXFP4)': {
        'slug': 'inkling-2-mini',
        'dir': 'Inkling-2-Mini',
        'launcher': 'serve-docker.sh',
        'type': 'env',
        'port_var': 'PAITON_PORT',
        'name_var': 'PAITON_CONTAINER',
        'gpus': 1,
    },
    'Inkling 2 Mini (3-bit W3)': {
        'slug': 'inkling-2-mini-w3',
        'dir': 'Inkling-2-Mini',
        'launcher': 'serve-docker.sh',
        'type': 'env',
        'port_var': 'PAITON_PORT',
        'name_var': 'PAITON_CONTAINER',
        'gpus': 1,
        'env': {'PAITON_W3': '1'},
    },
    'Qwen3.8 NEO CODER MAX': {
        'slug': 'qwen38-neo-coder',
        'dir': 'Qwen3.8-NEO-CODER-MAX',
        'launcher': 'serve-docker.sh',
        'type': 'env',
        'port_var': 'PAITON_NEO_PORT',
        'name_var': None,  # container name is hardcoded paiton-qwen38-neo in the launcher
        'fixed_container': 'paiton-qwen38-neo',
        'gpus': 1,
    },
}


class PaitonLoader(Loader):
    key = 'paiton'
    default_port = 8000
    # Launcher flags only exist for the two 'flags' type models, whose
    # launcher (models/Qwen3.8-MXFP4-DFlash2/launch-rocm10.py) has a real
    # tuning surface; run-3bit.sh/run-mxfp4.sh pass everything through
    # ("$@"). The env-type serve-docker.sh launchers accept none, so every
    # arm is gated to those model keys ('models') - the API hides them on
    # other services and perf_entries drops them when baking scripts.
    _FLAG_MODELS = ['Qwen3.8 27B (3-bit W3A4)', 'Qwen3.8 27B (MXFP4)']
    perf_presets = [
        {'id': 'prefix-cache', 'label': 'Prefix caching', 'risk': 'safe',
         'vendors': ['amd'], 'models': _FLAG_MODELS,
         'note': "Cache the hybrid model's recurrent state per 2048-token block so repeated prompt prefixes skip recompute - helps when many requests share a long system prompt.",
         'args': ['--prefix-caching', 'on']},
        {'id': 'capture-wide', 'label': 'Wide graph capture', 'risk': 'safe',
         'vendors': ['amd'], 'models': _FLAG_MODELS,
         'note': 'Capture CUDA-graph step sizes up to 256 tokens (default 64) so steps that admit a new request stay graph-captured - try with concurrent requests.',
         'args': ['--capture-sizes', 'wide']},
        {'id': 'lm-head-fp8', 'label': 'LM head FP8', 'risk': 'safe',
         'vendors': ['amd'], 'models': _FLAG_MODELS,
         'note': 'Keep the FP8 output head (1.19 GiB) instead of the bf16 copy (2.37 GiB); the ~1.2 GiB freed goes to the KV cache (long-kv4: +59k tokens).',
         'args': ['--lm-head', 'fp8']},
        {'id': 'emb-to-ram', 'label': 'Embedding in host RAM', 'cpu_mode': 'hybrid', 'risk': 'experimental',
         'vendors': ['amd'], 'models': _FLAG_MODELS,
         'note': 'Move the 2.4 GiB input embedding to pinned system memory and give the VRAM to the KV cache (the default of mode long-kv4; experimental in long).',
         'args': ['--system-memory-weights']},
        {'id': 'emb-to-vram', 'label': 'Embedding on GPU', 'risk': 'safe',
         'vendors': ['amd'], 'models': _FLAG_MODELS,
         'note': 'Opposite A/B of "Embedding in host RAM": keep the embedding on the GPU in long-kv4 (smaller KV cache, no host pin).',
         'args': ['--no-system-memory-weights']},
        {'id': 'host-pools-gtt', 'label': 'GTT host pools', 'cpu_mode': 'hybrid', 'risk': 'safe',
         'vendors': ['amd'], 'models': _FLAG_MODELS,
         'note': 'Allocate the pinned host tables (embedding, host KV tier) as driver-owned GTT memory, which compaction cannot move - removes brief GPU pauses under load.',
         'args': ['--host-pools', 'gtt']},
        {'id': 'gdn-lazy', 'label': 'Lazy state alloc', 'risk': 'safe',
         'vendors': ['amd'], 'models': _FLAG_MODELS,
         'note': "Allocate the hybrid model's GDN recurrent state lazily instead of up front (auto by default) - A/B it when KV sizing or startup memory looks wrong.",
         'args': ['--gdn-state', 'lazy']},
        {'id': 'no-long-prefill', 'label': 'Off: long-prefill split', 'risk': 'safe',
         'vendors': ['amd'], 'models': _FLAG_MODELS,
         'note': 'Disable the long-prefill threshold path (long prompts are chunked the normal way) - try when very long first tokens feel slower than expected.',
         'args': ['--long-prefill-threshold', 'off']},
        {'id': 'profile-desktop', 'label': 'Desktop profile', 'risk': 'safe',
         'vendors': ['amd'], 'models': _FLAG_MODELS,
         'note': 'Tune the card for sharing with a desktop: 32k context, 2 GiB KV, one request, 1024-token prefill chunks.',
         'args': ['--profile', 'desktop']},
        {'id': 'ignore-vram-check', 'label': 'Ignore VRAM check', 'risk': 'experimental',
         'vendors': ['amd'], 'models': _FLAG_MODELS,
         'note': 'Start even when the launcher\'s free-VRAM precheck fails - only when you know the numbers are wrong (e.g. just freed VRAM); the load may still fail.',
         'args': ['--ignore-vram-check']},
    ]

    def perf_entries(self, params, vendor):
        """Vendor gate from base + the 'models' gate: arms whose 'models'
        list excludes this service's model are skipped, so a stale selection
        never bakes a flag the launcher would reject."""
        entries, ids = super().perf_entries(params, vendor)
        model = params.get('model')
        keep_e, keep_i = [], []
        for e, pid in zip(entries, ids):
            if e.get('models') and model not in e['models']:
                continue
            keep_e.append(e)
            keep_i.append(pid)
        return keep_e, keep_i

    name = 'Paiton'
    requires_model = True
    # KV cache quantization (FP8 / 4-bit) is set per-service on the service
    # card (POST /api/service/<key>/kv-cache), not at service creation.
    param_schema = []

    def detect(self):
        repo = _repo()
        if not os.path.isdir(os.path.join(repo, 'paiton_vllm_plugin')):
            return {'installed': False, 'version': None, 'detail': f'no Paiton repo at {repo}'}
        if not which('docker'):
            return {'installed': False, 'version': None, 'detail': 'docker not found'}
        r = _run(['docker', 'images', 'ghcr.io/eliovp/paiton-vllm-plugin', '--format', '{{.Tag}}'], timeout=10)
        tags = [l for l in (r.stdout or '').splitlines() if l.strip()] if r else []
        return {
            'installed': True,
            'version': f'{len(tags)} image(s)' if tags else 'repo present',
            'detail': f'repo: {repo}',
        }

    def list_models(self):
        repo = _repo()
        models = []
        for name, cfg in PAITON_MODELS.items():
            # Report the real model-cache size: the Add Service dialog hides
            # 0 GB entries (weights not on disk yet), so the flat 0.0 the
            # catalog used to carry made every Paiton model invisible.
            size_gb, cache_dir = self._cache_size(repo, cfg)
            models.append({
                'name': name,
                'slug': cfg['slug'],
                'path': cache_dir,
                'size_gb': size_gb,
                'format': 'paiton',
                'source': 'paiton_repo',
            })
        return models

    @staticmethod
    def _cache_size(repo, cfg):
        """(size_gb, dir) of a launcher's weights on disk. Weights land in
        <repo>/model-cache/<cache|slug> (Inkling self-fetches to ~/.cache at
        first start instead). (0.0, None) = not downloaded."""
        cands = [os.path.join(repo, 'model-cache', cfg.get('cache') or cfg['slug'])]
        if cfg['slug'].startswith('inkling'):
            cands.append(expand('~/.cache/paiton-inkling-2-mini'))
        if cfg.get('home_cache'):
            # Qwen4 weights self-fetch into a home cache dir (the image's
            # --cache mount), not the repo's model-cache.
            cands.append(expand(cfg['home_cache']))
        for d in cands:
            if not os.path.isdir(d):
                continue
            total = 0
            for root, _, files in os.walk(d):
                for fn in files:
                    try:
                        total += os.path.getsize(os.path.join(root, fn))
                    except OSError:
                        pass
            if total:
                return round(total / 1024 ** 3, 1), d
        return 0.0, None

    def build_service(self, key, model, params):
        cfg = PAITON_MODELS.get(model)
        if not cfg:
            raise ValueError(f'Unknown Paiton model: {model!r}')
        port = int(params.get('port') or 8000)
        gpus = params.get('gpus') or [0]
        repo = _repo()
        # Container name: the service key (unique per service), unless the launcher
        # hardcodes it (NEO).
        container = cfg.get('fixed_container') or key
        log_file = f'/home/{os.getlogin()}/logs/paiton_{key}.log'
        os.makedirs(os.path.dirname(log_file), exist_ok=True)
        # Optional 'worktree': launcher lives in a linked worktree of the repo
        # (e.g. the r5 tag for the MXFP4 row) instead of the main checkout.
        launcher = os.path.join(repo, cfg.get('worktree', ''), 'models', cfg['dir'], cfg['launcher'])
        # KV cache selection (passed as a --kv-cache flag to the launcher for the
        # Qwen3.8 models).
        kv_cache = params.get('kv_cache') or 'fp8'

        # %VRAM (gpu_memory_utilization, set on the service card via
        # POST /api/service/<key>/vram) and context (max_model_len, via
        # POST /api/service/<key>/max-model-len) map to the launcher's
        # --gpu-memory-utilization / --context.
        try:
            gmu = float(params.get('gpu_memory_utilization'))
            if not (0 < gmu < 1):
                gmu = None
        except (TypeError, ValueError):
            gmu = None
        try:
            mml = int(params.get('max_model_len'))
            if mml <= 0:
                mml = None
        except (TypeError, ValueError):
            mml = None

        # Flags/Options arms (Paiton launcher is AMD-only, vendor fixed).
        _p_entries, _p_ids = self.perf_entries(params, 'amd')
        _p_args, _p_env, _pf = self.perf_merge(_p_entries)
        perf_extra_flags = ' ' + ' '.join(_p_args or [])
        perf_exports = ''.join(f'export {k}="{v}"\n' for k, v in (_p_env or {}).items())
        perf_env_extra = ''.join(f' {k}={v}' for k, v in (_p_env or {}).items())

        if cfg['type'] == 'q4':
            # Qwen4-35B-A3B: the launcher takes --gpu/--cache/--port/--weights
            # (no --name, no env vars) and hardcodes the container name.
            # Weights self-fetch into the home cache dir on first start.
            container = f"paiton-qwen4-35b-{port}"
            cache_dir = expand(cfg.get('home_cache', '~/paiton-models/qwen4-35b'))
            q4_extra = f' --weights {cfg.get("weights_variant", "3bit")}'
            context_max = cfg.get('context_max')
            if mml is not None and context_max and mml <= context_max:
                q4_extra += f' --max-model-len {int(mml)}'
            if params.get('thinking') is False:
                q4_extra += ' --thinking off'
            q4_extra += perf_extra_flags
            start = f"""#!/usr/bin/env bash
set -euo pipefail
ROOT="{repo}"
{perf_exports}LOG="{log_file}"
mkdir -p "$(dirname "$LOG")" '{cache_dir}'
docker rm -f {container} 2>/dev/null || true
nohup bash "{launcher}" --gpu {int(gpus[0])} --cache '{cache_dir}' --port {port}{q4_extra} >> "$LOG" 2>&1 &
echo "paiton {model} starting on port {port} (log: $LOG)"
"""
        elif cfg['type'] == 'flags':
            # Qwen3.8: the launcher needs the PAITON_* checkpoint/cache dirs set,
            # and takes --name/--port flags (run-*.sh -> launch-rocm10.py --detach).
            # Weights env vars come from the catalog entry (3-bit and MXFP4 use
            # different targets; only 3-bit needs the W3 rotation dir).
            weights_lines = ''.join(
                f'export {var}="$ROOT/{path}"\n' for var, path in cfg.get('weights', {}).items()
            )
            extra_flags = ''
            if kv_cache and kv_cache != 'auto':
                extra_flags += f' --kv-cache {kv_cache}'
            # Per-model launcher flags (e.g. the Qwen3.8 3-bit W3A4 long-context
            # profile: --mode long --vision --thinking on, memory reservation).
            extra_flags += ' ' + (cfg.get('extra_flags') or '').strip()
            # Card %VRAM / context choices (set on the service card). Appended
            # AFTER the profile's extra_flags so an explicit user choice
            # overrides a profile pin — argparse takes the last occurrence.
            # --devices: the card the service card's picker selected (one GPU
            # per server — the launcher refuses anything but a 32 GiB R9700,
            # so a 9070 selection fails at start with the launcher's own
            # message instead of silently running on the wrong card).
            extra_flags = f' --devices {int(gpus[0])}' + extra_flags
            if gmu is not None:
                extra_flags += f' --gpu-memory-utilization {gmu:g}'
            # The launcher refuses a --context that contradicts the mode's
            # window, so pass it only within the entry's context_max; above
            # that the launcher keeps the mode's own window (and the card's
            # estimate caps the slider to what fits).
            context_max = cfg.get('context_max')
            if mml is not None and context_max and mml <= context_max:
                extra_flags += f' --context {mml}'
            extra_flags += perf_extra_flags
            start = f"""#!/usr/bin/env bash
set -euo pipefail
ROOT="{repo}"
{weights_lines}{perf_exports}LOG="{log_file}"
mkdir -p "$(dirname "$LOG")"
docker rm -f {container} 2>/dev/null || true
bash "{launcher}" --name {container} --port {port} --detach --compile-cache{extra_flags}
pkill -f "docker logs -f {container}" 2>/dev/null || true
nohup docker logs -f {container} >> "$LOG" 2>&1 &
echo "paiton {model} starting on port {port} (log: $LOG)"
"""
        else:
            # env type: the launcher reads PAITON_* env vars for port/container and
            # runs `docker run` in the foreground, so background it with nohup.
            env_prefix = cfg['port_var'] + '=' + str(port)
            if cfg.get('name_var'):
                env_prefix += ' ' + cfg['name_var'] + '=' + container
            # Extra per-entry env vars (e.g. PAITON_W3=1 to pick the 3-bit
            # image in the Inkling launcher).
            for var, val in (cfg.get('env') or {}).items():
                env_prefix += f' {var}={val}'
            env_prefix += perf_env_extra
            start = f"""#!/usr/bin/env bash
set -euo pipefail
ROOT="{repo}"
LOG="{log_file}"
mkdir -p "$(dirname "$LOG")"
docker rm -f {container} 2>/dev/null || true
{env_prefix} nohup bash "{launcher}" >> "$LOG" 2>&1 &
echo "paiton {model} starting on port {port} (log: $LOG)"
"""

        stop = f"""#!/usr/bin/env bash
set -euo pipefail
docker stop --time 60 {container} 2>/dev/null || true
docker rm -f {container} 2>/dev/null || true
pkill -f "docker logs -f {container}" 2>/dev/null || true
echo "paiton {model} stopped"
"""

        start_path, stop_path = write_scripts(start, stop, key)
        service = {
            'name': f'{model} (Paiton)',
            'start_script': start_path,
            'stop_script': stop_path,
            'process_pattern': container,
            'container_name': container,
            'log_file': log_file,
            'loader': self.key,
            'generated': True,
            'default_params': {
                'gpus': gpus,
                'port': port,
                'kv_cache': kv_cache,
                # Keep the card's %VRAM / context across the start-regen (the
                # start path merges these back into the service's params —
                # dropping them here wiped the card settings on every start).
                **({'gpu_memory_utilization': gmu} if gmu is not None else {}),
                **({'max_model_len': mml} if mml is not None else {}),
            },
        }
        return {'service': service, 'start_script': start_path, 'stop_script': stop_path}
