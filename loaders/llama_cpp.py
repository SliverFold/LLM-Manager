"""llama.cpp loader — standalone llama-server on GGUF files (ROCm/CUDA/CPU)."""
import os
import shutil
import subprocess
import re
from platform_compat import IS_WINDOWS, ps1_start, ps1_stop
from .base import (Loader, _run, expand, load_platform_config, pid_file,
                   scan_gguf_dirs, write_scripts, which)


def _manager_windows_binary():
    """Windows: the build the manager's installer put in ~/llama.cpp/bin (with
    the CUDA runtime) wins over another llama-server earlier on PATH, which
    may be a CUDA build without cudart that runs on the CPU. None elsewhere."""
    if not IS_WINDOWS:
        return None
    exe = os.path.join(os.path.expanduser('~'), 'llama.cpp', 'bin', 'llama-server.exe')
    return exe if os.path.isfile(exe) else None


class LlamaCppLoader(Loader):
    key = 'llama_cpp'
    default_port = 8010
    name = 'llama.cpp (llama-server)'
    requires_model = True
    param_schema = [
        # Context length is a per-service card setting, not a dialog option.
        {'name': 'gpu_layers', 'label': 'GPU layers (-1 = all)', 'type': 'int', 'default': -1, 'min': -1, 'max': 512},
    ]

    # Perf-preset dropdown catalog, ordered by expected impact (see base.Loader).
    # Flag vocabulary verified against the installed llama-server --help
    # (-fa takes on|off|auto; --load-mode replaces the old --mlock/--no-mmap).
    # Baseline: FA on for the GPU vendors (this build's 'auto' already picks it
    # on, so the arm just pins what auto does); the measured-optimal Arc trio
    # for Intel. Nothing baseline for pure-CPU runs.
    perf_defaults = {
        'amd':    ['fa-on'],
        'nvidia': ['fa-on'],
        'intel':  ['sycl-big-batch', 'sycl-l0', 'sycl-icl'],
        'cpu':    [],
    }
    perf_presets = [
        {'id': 'default', 'label': 'Engine default',
         'note': 'No extra flags — llama.cpp auto-picks load mode and attention paths.'},
        {'id': 'fa-on', 'label': 'Flash Attention on',
         'args': ['--flash-attn on'],
         'note': 'Force Flash Attention — the single biggest tok/s toggle on GPU builds.'},
        {'id': 'fa-off', 'label': 'Flash Attention off',
         'args': ['--flash-attn off'],
         'note': 'Force standard attention — the baseline arm when A/B-testing FA.'},
        {'id': 'fa-ub1024', 'label': 'FA + ubatch 1024', 'vendors': ['amd', 'nvidia'],
         'args': ['--flash-attn on', '-ub 1024'],
         'note': 'Flash Attention with a bigger physical batch window (long-context prefill).'},
        {'id': 'mmq-kernels', 'label': 'Integer GEMM kernels', 'vendors': ['amd', 'nvidia'],
         'env': {'GGML_CUDA_FORCE_MMQ': '1'},
         'note': 'Force MMQ (quant-aware integer matmul) instead of cuBLAS/HIP BLAS — often faster on consumer cards.'},
        {'id': 'blas-kernels', 'label': 'BLAS GEMM kernels', 'vendors': ['amd', 'nvidia'],
         'env': {'GGML_CUDA_FORCE_CUBLAS': '1'},
         'note': 'Force cuBLAS/rocBLAS matmul — the other half of the MMQ A/B pair.'},
        {'id': 'pdl-off', 'label': 'Kernel PDL off', 'vendors': ['nvidia'],
         'env': {'GGML_CUDA_PDL': '0'},
         'note': 'Programmatic Dependent Launch chains CUDA kernels with less sync overhead on recent NVIDIA GPUs — on by default where supported; off is the clean A/B baseline (env read in ggml-cuda.cu; no-op on builds compiled without PDL).'},
        {'id': 'load-mlock', 'label': 'mlock weights',
         'args': ['--load-mode mlock'],
         'note': 'Pin weights in RAM (no swap/eviction under memory pressure; slower load).'},
        {'id': 'cpu-moe', 'label': 'MoE experts → CPU',
         'args': ['--cpu-moe'],
         'note': 'All MoE expert weights to CPU RAM — frees big VRAM for KV (MoE models only).'},
        {'id': 'sycl-big-batch', 'label': 'SYCL big batch', 'vendors': ['intel'],
         'args': ['-b 8192', '-ub 4096'],
         'note': 'Measured-optimal batch/micro-batch for Arc SYCL prefill — smaller values cost throughput on Intel builds.'},
        {'id': 'sycl-l0', 'label': 'SYCL pin Level Zero', 'vendors': ['intel'],
         'env': {'SYCL_DEVICE_FILTER': 'level_zero', 'SYCL_CACHE_PERSISTENT': '1'},
         'note': 'Force the Level Zero backend and persist the kernel cache across launches.'},
        {'id': 'sycl-icl', 'label': 'SYCL cmd-lists', 'vendors': ['intel'],
         'env': {'SYCL_PI_LEVEL_ZERO_USE_IMMEDIATE_COMMANDLISTS': '1'},
         'note': 'oneAPI immediate command lists — lower launch overhead on Intel GPUs.'},
        # --- every flag below verified in the installed llama-server --help
        # (install/bin/llama-server, build current).
        {'id': 'cpu-only', 'label': 'CPU only (0 GPU layers)',
         'args': ['--n-gpu-layers 0'],
         'cpu_mode': 'cpu',
         'note': 'Whole model on CPU (-ngl 0) — baseline arm, and the fallback when the GPU is busy with another service. Threads stay auto-picked.'},
        {'id': 'spec-ngram', 'label': 'Spec: n-gram (no draft)',
         'args': ['--spec-type ngram-mod'],
         'note': 'Draft-free speculative decoding from token n-grams — no extra model or VRAM; helps repetitive/tool-call output, no-op on novel prose.'},
        {'id': 'swa-full', 'label': 'Full SWA cache',
         'args': ['--swa-full'],
         'note': 'Keeps sliding-window-attention layers’ KV at full size instead of the compressed cache — for models with SWA (Gemma/Qwen hybrids). Costs VRAM, can fix long-context quality.'},
        {'id': 'fit-on', 'label': 'Auto-fit to VRAM',
         'args': ['--fit on'],
         'note': 'llama.cpp auto-shrinks unset knobs (ctx, layers) to fit free VRAM — the squeeze-into-the-16GB-card arm. Explicit card settings override it.'},
        {'id': 'slots-4', 'label': '4 parallel slots',
         'args': ['-np 4'],
         'note': 'Four concurrent requests share one model load (continuous batching does the mixing). Decode slows per added stream; prefill pipelines.'},
        {'id': 'nocb', 'label': 'Cont. batching OFF',
         'args': ['--no-cont-batching'],
         'note': 'Disables continuous batching — clean single-stream baseline for benchmarking; hurts anything concurrent.'},
        {'id': 'moe-cache-2g', 'label': 'MoE VRAM cache 2GB',
         'args': ['--moe-cache-mib 2048'],
         'cpu_mode': 'hybrid',
         'note': 'With experts in RAM (cpu-moe arm), keeps a 2GB hot copy of them in VRAM — cuts the PCIe round-trips on hot experts. Pair with cpu-moe.'},
        {'id': 'metrics', 'label': 'Prometheus metrics',
         'args': ['--metrics'],
         'note': 'Exposes /metrics (prometheus format) — feed Grafana or eyeball tok/s curves while A/B-ing the other arms.'},
        {'id': 'check-tensors', 'label': 'Validate tensors',
         'args': ['--check-tensors'],
         'note': 'Scans model tensors for NaN/invalid values at load — first thing to try when a quant behaves strangely. Slower startup only.'},
    ]

    def detect(self):
        binary = _manager_windows_binary() or which('llama-server') or which('llama-server-macos')
        if binary:
            r = _run([binary, '--version'], timeout=10)
            version = r.stdout.strip().splitlines()[0] if r and r.stdout else None
            return {'installed': True, 'version': version, 'detail': f'binary: {binary}'}
        r = _run(['docker', 'images', '--format', '{{.Repository}}:{{.Tag}}'], timeout=15)
        images = [l for l in (r.stdout or '').splitlines() if 'llama' in l.lower() and ('ggml' in l.lower() or 'llamacpp' in l.lower() or 'llama.cpp' in l.lower())] if r else []
        if images:
            return {'installed': True, 'version': None, 'detail': f'docker image: {images[0]}'}
        return {'installed': False, 'version': None, 'detail': 'no llama-server binary or docker image'}

    def list_models(self):
        return scan_gguf_dirs()

    def build_service(self, key, model, params):
        gpus = params.get('gpus') or [0]
        port = params.get('port') or 8010
        # Context window: the card's context slider persists max_model_len
        # (start_service carries default_params through here) — prefer it,
        # fall back to the legacy context_length field (older cards).
        ctx = int(params.get('max_model_len') or params.get('context_length') or 4096)
        ngl = int(params.get('gpu_layers') if params.get('gpu_layers') is not None else -1)
        # KV cache quantization (--cache-type-k/v): f16 is llama.cpp's engine
        # default; q8_0/q5_0/q4_0 shrink the KV cache ~2x/2.5x/6x so the same
        # card holds a bigger context (the card's KV row offers those).
        kv = str(params.get('kv_cache_type') or 'f16')
        if kv not in ('f16', 'bf16', 'q8_0', 'q5_0', 'q4_0', 'q5_1', 'q4_1'):
            kv = 'f16'

        # Context above the model's native window: apply YaRN at serve time.
        # llama.cpp derives the scaling factor from -c vs the original
        # training ctx; we pin the original from the model metadata the
        # manager passes into build_service params.
        rope_flags = ''
        try:
            native_win = int(params.get('native_window') or 0)
        except (TypeError, ValueError):
            native_win = 0
        if native_win and ctx > native_win:
            rope_flags = f' --rope-scaling yarn --yarn-orig-ctx {native_win}'
        kv_flags = '' if kv == 'f16' else f'    --cache-type-k {kv} \\\n    --cache-type-v {kv} \\\n'
        log_file = os.path.expanduser(f'~/logs/llamacpp_{key}.log')
        os.makedirs(os.path.dirname(log_file), exist_ok=True)
        # model may be a path or a bare name (resolve against gguf_dirs)
        model_path = model if os.path.isabs(model) or os.path.exists(model) else self._resolve(model)
        # Fail loud, not silent: a bare name that resolves to nothing used to
        # get baked into the start script and only failed at server boot.
        if not os.path.exists(model_path):
            raise FileNotFoundError(
                f"model not found: {model_path} — it is not in the configured "
                f"GGUF dirs (Settings → GGUF directories) and no file by that "
                f"name exists; re-pick the model on this service card")
        model_base = os.path.basename(model_path)
        # Qwen4-style sibling GGUFs: vision projector (mmproj-*.gguf) and MTP
        # spec-decode head (mtp-*.gguf) live next to the main file and are
        # wired automatically (matched by shared name prefix; largest quant
        # wins if several exist).
        extra_flags = ''
        _mm = self._sibling_gguf(model_path, 'mmproj')
        _mtp = self._sibling_gguf(model_path, 'mtp')
        if _mm:
            extra_flags += f' -mm "{_mm}"'
        if _mtp:
            extra_flags += f' --spec-type draft-mtp -md "{_mtp}"'
        # Anchor status/pkill patterns to the FULL model path, not the basename:
        # the LM Studio backend llama-server serves same-named files from
        # ~/.lmstudio/models, so basename matching made the two card types
        # cross-match (false "running" status, and cross-kills on stop).
        model_path_re = model_path.replace('.', r'\.')
        hip = ','.join(map(str, gpus))
        # Vendor-aware GPU env: HIP on AMD, CUDA on NVIDIA (llama.cpp honors
        # whichever matches its build).
        amd = bool(which('rocm-smi')) or os.path.isdir('/opt/rocm')
        gpu_env = 'HIP_VISIBLE_DEVICES' if amd else 'CUDA_VISIBLE_DEVICES'
        # Perf preset (card dropdown) — vendor-applicable flags/exports baked
        # into the llama-server line (native) or -e lines (docker).
        _vendor = 'amd' if amd else ('intel' if (which('sycl-ls') or which('xpu-smi')) else 'nvidia')
        perf_entries, _perf_ids = self.perf_entries(params, _vendor)
        p_args, p_env, _pf = self.perf_merge(perf_entries)
        if not isinstance(p_env, dict):
            p_env = {}
        if not isinstance(p_args, list):
            p_args = []
        perf_exports = ''.join(f'export {k}={v}\n' for k, v in p_env.items())
        perf_dk = ''.join(f'    -e {k}={v} \\\n' for k, v in p_env.items())
        perf_flags = ''.join(f' {a}' for a in p_args)

        # Native install ships a ~/.local/bin symlink into ~/llama.cpp/install/bin,
        # but CMake installs with a CLEARED runtime path — the binary dies with
        # "error while loading shared libraries: libllama-server-impl.so" unless
        # the sibling lib dir is on LD_LIBRARY_PATH. (Fresh installs also get a
        # proper RPATH from the installer's CMAKE_INSTALL_RPATH; this covers
        # installs made before that fix. `${...:-}` keeps `set -u` happy.)
        lib_export = ''
        _bin = _manager_windows_binary() or which('llama-server')
        _libdirs: list = []
        if _bin:
            _libdir = os.path.normpath(os.path.join(os.path.dirname(os.path.realpath(_bin)), '..', 'lib'))
            _libdirs = [_libdir] if os.path.isdir(_libdir) else []
            # The system hip-runtime (CachyOS v3/znver4 build 10.1-2.1) SIGSEGVs
            # inside hipMemcpyAsync during weight upload on RDNA4 (upstream CLR
            # alignment bug: ROCm/rocm-systems#11256, fix #16099; tracked as
            # CachyOS/CachyOS-PKGBUILDS#2143). A generic x86-64 build of the same
            # sources works; if one was extracted to ~/rocm-hip-generic/lib,
            # prefer it over /opt/rocm's runtime.
            _hipdir = os.path.expanduser('~/rocm-hip-generic/lib')
            if os.path.isfile(os.path.join(_hipdir, 'libamdhip64.so.7')):
                _libdirs.insert(0, _hipdir)
            if _libdirs:
                lib_export = f'export LD_LIBRARY_PATH="{":".join(_libdirs)}:$\u007bLD_LIBRARY_PATH:-}}"\n'

        # The Throughput Card scrapes llama-server's Prometheus counters
        # (llamacpp:prompt_tokens_total, prompt_tokens_cached_total, ...) from
        # /metrics for real cache-hit % and token totals, so enable --metrics
        # by default on the NATIVE path. Probed against the ACTUAL binary at
        # script-build time (with the sibling lib dir on LD_LIBRARY_PATH — the
        # cleared RPATH makes a bare --help invocation die on missing .so's),
        # and the flag stays off if the probe can't confirm it: --metrics is
        # upstream's 'not recommended, disabled by default' surface, so a
        # future llama.cpp that drops it must not brick every card. Metrics
        # then silently fall back to log parsing. Docker path left alone
        # (can't probe the image's help cheaply).
        _has_metrics = not any('--metrics' in a for a in p_args)
        if _has_metrics and _bin:
            try:
                _env = dict(os.environ)
                _ld = ':'.join(_libdirs) if _libdirs else ''
                if _ld:
                    _env['LD_LIBRARY_PATH'] = (f"{_ld}:{_env['LD_LIBRARY_PATH']}"
                                               if _env.get('LD_LIBRARY_PATH') else _ld)
                _hp = subprocess.run([str(_bin), '--help'], capture_output=True,
                                     text=True, timeout=15, env=_env)
                _has_metrics = '--metrics' in (_hp.stdout or '')
            except Exception:
                _has_metrics = False
        metrics_flag = ' --metrics' if _has_metrics else ''
        # Port-qualified: two llama.cpp services sharing one model file are the
        # SAME process to a bare `-m <path>` pattern, so both cards resolve to one
        # pid (and Stop on one reads as a crash to the other's watchdog).
        process_pattern = f'llama-server -m {model_path_re}.*--port {port}\\b'

        if IS_WINDOWS:
            if not _bin:
                raise FileNotFoundError('llama-server.exe is not on PATH — install llama.cpp first')
            kv_args = '' if kv == 'f16' else f' --cache-type-k {kv} --cache-type-v {kv}'
            # 127.0.0.1, not 0.0.0.0: binding all interfaces pops the Windows
            # firewall dialog behind a hidden window.
            arg_line = (f'-m "{model_path}" --port {port} --host 127.0.0.1 -c {ctx} '
                        f'--gpu-layers {ngl}{rope_flags}{extra_flags}{perf_flags}{metrics_flag}{kv_args}')
            env = dict(p_env)
            env[gpu_env] = hip
            pidf = pid_file(key)
            start = ps1_start(_bin, arg_line, env, log_file, pidf,
                              f'llama-server {model_base} starting on port {port} (log: {log_file})')
            stop = ps1_stop(pidf, 'llama-server.exe', model_path, f'llama-server {key} stopped')
            # psutil gives the exe's full path and unquoted args.
            process_pattern = r'llama-server(?:\.exe)? -m ' + re.escape(model_path) + rf'.*--port {port}\b'
        elif which('llama-server'):
            start = f"""#!/usr/bin/env bash
set -euo pipefail
{lib_export}{perf_exports}mkdir -p "$(dirname {log_file})"
{gpu_env}={hip} nohup llama-server \
    -m "{model_path}" \
    --port {port} \
    --host 0.0.0.0 \
    -c {ctx} \
    --gpu-layers {ngl}{rope_flags}{extra_flags}{perf_flags}{metrics_flag} \
{kv_flags}    > {log_file} 2>&1 &
echo "llama-server {model_base} starting on port {port} (log: {log_file})"
"""
        else:
            image = self._first_docker_image()
            # Vendor-aware GPU passthrough: /dev/kfd + video group for AMD ROCm,
            # --gpus device=N for NVIDIA.
            if amd:
                docker_gpu = ('--device /dev/kfd --device /dev/dri \\\n    '
                              '--group-add=video --cap-add=SYS_PTRACE --security-opt seccomp=unconfined \\\n'
                              f'    -e HIP_VISIBLE_DEVICES={hip} \\\n')
            else:
                docker_gpu = f'--gpus "device={hip}" \\\n'
            start = f"""#!/usr/bin/env bash
set -euo pipefail
mkdir -p "$(dirname {log_file})"
docker rm -f mgr_{key} 2>/dev/null || true
docker run -d --name mgr_{key} \\
    --network=host --ipc=host \\
    {docker_gpu}    {perf_dk}    -v "{model_path}":/models/model.gguf:ro \\
    {image} llama-server \\
        -m /models/model.gguf \
        --port {port} \
        --host 0.0.0.0 \
        -c {ctx} \
        --gpu-layers {ngl}{rope_flags}{perf_flags} \
{kv_flags}    > {log_file} 2>&1
echo "llama-server {model_base} starting on port {port} (log: {log_file})"
"""
        if not IS_WINDOWS:
            stop = f"""#!/usr/bin/env bash
set -euo pipefail
pkill -f "^llama-server -m {model_path_re}" 2>/dev/null || true
docker rm -f mgr_{key} 2>/dev/null || true
echo "llama-server {key} stopped"
"""
        start_path, stop_path = write_scripts(start, stop, key)
        service = {
            'name': f'{model_base} (llama.cpp)',
            'start_script': start_path,
            'stop_script': stop_path,
            'process_pattern': process_pattern,
            'log_file': log_file,
            'loader': self.key,
            'generated': True,
            'default_params': {'gpus': gpus, 'port': port, 'context_length': ctx, 'gpu_layers': ngl, 'kv_cache_type': kv,
                               'perf_preset': [x for x in (params.get('perf_preset') if isinstance(params.get('perf_preset'), list) else ([] if not params.get('perf_preset') or params.get('perf_preset') == 'default' else [params.get('perf_preset')]))]},
        }
        return {'service': service, 'start_script': start_path, 'stop_script': stop_path}

    def _sibling_gguf(self, model_path, kind):
        """Find a kind-prefixed sibling GGUF (mmproj-/mtp-) sharing the model's
        name prefix; with several quants present, the largest file wins."""
        import glob
        mdir = os.path.dirname(model_path) or '.'
        stem = os.path.basename(model_path)
        stem = stem[:-5] if stem.endswith('.gguf') else stem
        a = stem.split('-')
        best = None
        for cand in glob.glob(os.path.join(mdir, f'{kind}-*.gguf')):
            b = os.path.basename(cand)[:-5].split('-')[1:]
            common = 0
            for x, y in zip(a, b):
                if x != y:
                    break
                common += 1
            if common >= 2:
                sz = os.path.getsize(cand)
                if best is None or sz > best[0]:
                    best = (sz, cand)
        return best[1] if best else None

    def _resolve(self, name):
        """Resolve a bare model name against the configured GGUF dirs."""
        for m in scan_gguf_dirs():
            if m['name'] == name or m['name'].startswith(name):
                return m['path']
        return name

    def _first_docker_image(self):
        r = _run(['docker', 'images', '--format', '{{.Repository}}:{{.Tag}}'], timeout=15)
        images = [l for l in (r.stdout or '').splitlines() if 'llama' in l.lower()] if r else []
        return images[0] if images else 'ggml/llama.cpp:latest'
