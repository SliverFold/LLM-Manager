"""Ollama loader — one server, many GGUF models (OpenAI API on :11434)."""
import os
import re
import shutil
import urllib.request
from platform_compat import IS_WINDOWS, ps1_start, ps1_stop, ps_quote
from .base import Loader, _run, expand, pid_file, write_scripts, which


class OllamaLoader(Loader):
    key = 'ollama'
    # Flags/Options arms: Ollama tunes the whole server through env vars
    # (names re-verified against the installed 0.40.22 binary's strings —
    # OLLAMA_MULTIUSER_CACHE is gone from it, so the old multiuser-kv arm
    # was removed rather than left decorative). Per-model load options
    # (num_gpu, num_ctx...) ride the API, not the start script, so they
    # are out of scope here.
    # Baseline: flash attention on every GPU vendor (current builds default it
    # on; the arm pins it explicitly and makes the A/B visible on the card).
    perf_defaults = {
        'amd':    ['flash-attn'],
        'nvidia': ['flash-attn'],
        'intel':  ['flash-attn'],
        'cpu':    [],
    }
    perf_presets = [
        {'id': 'flash-attn', 'label': 'Flash attention on', 'risk': 'safe',
         'note': 'Force flash attention on for every model - newer Ollama builds already default it; pick this to be sure and A/B it on the benchmark.',
         'env': {'OLLAMA_FLASH_ATTENTION': '1'}},
        {'id': 'kv-q8', 'label': 'KV cache q8_0', 'risk': 'safe',
         'note': 'Quantize the KV cache to 8-bit: about half the KV VRAM at long context, a hair of quality cost.',
         'env': {'OLLAMA_KV_CACHE_TYPE': 'q8_0'}},
        {'id': 'parallel-4', 'label': '4 parallel requests', 'risk': 'safe',
         'note': 'Serve up to 4 concurrent requests from one loaded model (each takes its own KV slots - watch VRAM).',
         'env': {'OLLAMA_NUM_PARALLEL': '4'}},
        {'id': 'keep-60m', 'label': 'Keep model 60 min', 'risk': 'safe',
         'note': 'Unload only after an hour idle (default is 5 min) - no reload wait between chats, but the card stays claimed.',
         'env': {'OLLAMA_KEEP_ALIVE': '60m'}},
        {'id': 'two-models', 'label': 'Two models loaded', 'risk': 'safe',
         'note': 'Keep two different models resident at once instead of swapping on every switch - needs room for both.',
         'env': {'OLLAMA_MAX_LOADED_MODELS': '2'}},
        {'id': 'sched-spread', 'label': 'Spread over GPUs', 'cpu_mode': 'hybrid', 'risk': 'safe',
         'note': 'Distribute a loaded model across all visible GPUs (Ollama\'s multi-card mode) instead of packing it on one.',
         'env': {'OLLAMA_SCHED_SPREAD': '1'}},
        {'id': 'cpu-only', 'label': 'Force CPU runner', 'cpu_mode': 'cpu', 'risk': 'experimental',
         'note': 'Run on the CPU even with a GPU present - frees the whole card for another engine; noticeably slower.',
         'env': {'OLLAMA_LLM_LIBRARY': 'cpu'}},
        {'id': 'ctx-32k', 'label': 'Default context 32k', 'risk': 'safe',
         'note': 'Raise the server-wide default context window (Ollama caps models without one at 4096 tokens).',
         'env': {'OLLAMA_CONTEXT_LENGTH': '32768'}},
        {'id': 'igpu-on', 'label': 'iGPU support (exp)', 'vendors': ['amd', 'intel'], 'risk': 'experimental',
         'note': "Enable Ollama's integrated-GPU path (Intel Arc iGPU / AMD APU graphics) so the built-in graphics gets used, not just the discrete card. No effect on desktop dGPUs; experimental.",
         'env': {'OLLAMA_IGPU_ENABLE': '1'}},
    ]

    name = 'Ollama'
    requires_model = False   # the service is the server; model is optional (pull at start)
    fixed_port = 11434
    param_schema = []

    def detect(self):
        binary = which('ollama')
        if binary:
            r = _run(['ollama', '-v'], timeout=10)
            version = None
            if r and r.stdout:
                m = re.search(r'client version is (\S+)', r.stdout) or re.search(r'([\d.]+)', r.stdout)
                version = m.group(1) if m else None
            return {'installed': True, 'version': version, 'detail': f'binary: {binary}'}
        r = _run(['docker', 'images', 'ollama/ollama', '--quiet'], timeout=10)
        if r and r.stdout.strip():
            return {'installed': True, 'version': None, 'detail': 'docker image: ollama/ollama'}
        return {'installed': False, 'version': None, 'detail': 'no ollama binary or docker image'}

    def list_models(self):
        """List models via API, CLI, or the local model store (manifests)."""
        models = []
        # 1) API (if the server is running)
        try:
            with urllib.request.urlopen('http://localhost:11434/api/tags', timeout=3) as r:
                data = r.read()
            import json
            for m in json.loads(data).get('models', []):
                models.append({
                    'name': m.get('name'),
                    'path': None,
                    'size_gb': round(m.get('size', 0) / 1024 ** 3, 1),
                    'format': 'gguf',
                    'source': 'ollama_api',
                })
        except Exception:
            pass
        # 2) fallback: `ollama list` (works without the server if a store exists)
        if not models:
            r = _run(['ollama', 'list'], timeout=10)
            if r and r.stdout:
                for line in r.stdout.splitlines()[1:]:
                    parts = line.strip().split()
                    if len(parts) >= 2:
                        models.append({
                            'name': parts[0],
                            'path': None,
                            'size_gb': 0.0,
                            'format': 'gguf',
                            'source': 'ollama_cli',
                        })
        # 3) fallback: scan the default install location (~/.ollama/models/manifests)
        if not models:
            from .base import ollama_store_models
            models = ollama_store_models()
        return models

    def build_service(self, key, model, params):
        port = self.fixed_port
        log_file = os.path.expanduser('~/logs/ollama.log')
        os.makedirs(os.path.dirname(log_file), exist_ok=True)
        home = expand('~')
        # Flags/Options arms: ollama is tuned through server env vars (per-model
        # load options go through the API, not the start script, so arms are
        # env-level only). Native branch exports before 'ollama serve'; the
        # docker branch passes them as -e on 'docker run'.
        _vendor = ('amd' if os.path.exists('/dev/kfd')
                   else 'intel' if (which('sycl-ls') or which('xpu-smi')) else 'nvidia')
        _p_entries, _p_ids = self.perf_entries(params, _vendor)
        _p_args, _p_env, _pf = self.perf_merge(_p_entries)
        exports = ''.join(f'export {k}="{v}"\n' for k, v in (_p_env or {}).items())
        perf_dk = ''.join(f'    -e {k}="{v}"\\\n' for k, v in (_p_env or {}).items())

        process_pattern = 'ollama serve|ollama/ollama'
        if IS_WINDOWS:
            exe = which('ollama')
            if not exe:
                raise FileNotFoundError('ollama.exe is not on PATH — install Ollama first')
            api = f'http://localhost:{port}/api/version'
            # The Ollama tray app usually serves already; then only pull.
            up = (f"function Test-Up {{ try {{ Invoke-WebRequest {ps_quote(api)} "
                  "-UseBasicParsing -TimeoutSec 2 | Out-Null; $true } catch { $false } }\n")
            pull = (f'& {ps_quote(exe)} pull {ps_quote(model)}\n' if model else '')
            pre = up + f"if (Test-Up) {{\n{pull}    Write-Output 'ollama already running'\n    exit 0\n}}\n"
            post = ('for ($i = 0; $i -lt 30 -and -not (Test-Up); $i++) { Start-Sleep 1 }\n' + pull)
            pidf = pid_file(key)
            start = ps1_start(exe, 'serve', _p_env or {}, log_file, pidf,
                              f'ollama starting on port {port} (log: {log_file})', pre=pre, post=post)
            stop = ps1_stop(pidf, 'ollama.exe', ' serve', 'ollama stopped')
            process_pattern = r'ollama(?:\.exe)?"? serve'
        elif which('ollama'):
            pull = f'ollama pull "{model}" || true\n' if model else ''
            start = f"""#!/usr/bin/env bash
set -euo pipefail
mkdir -p "$(dirname {log_file})"
if curl -s -m 2 http://localhost:{port}/api/version >/dev/null 2>&1; then
  echo "ollama already running"
  exit 0
fi
{exports}{pull}nohup ollama serve > {log_file} 2>&1 &
echo "ollama starting on port {port} (log: {log_file})"
"""
        else:
            pull = f'docker exec ollama-server ollama pull "{model}" || true\n' if model else ''
            start = f"""#!/usr/bin/env bash
set -euo pipefail
mkdir -p "$(dirname {log_file})"
if curl -s -m 2 http://localhost:{port}/api/version >/dev/null 2>&1; then
  echo "ollama already running"
  exit 0
fi
docker rm -f ollama-server 2>/dev/null || true
docker run -d --name ollama-server --network host \
    -v {home}/.ollama:/root/.ollama \
{perf_dk}    ollama/ollama > {log_file} 2>&1
{pull}echo "ollama starting on port {port} (log: {log_file})"
"""
        if not IS_WINDOWS:
            stop = f"""#!/usr/bin/env bash
set -euo pipefail
pkill -f "^ollama serve" 2>/dev/null || true
docker rm -f ollama-server 2>/dev/null || true
echo "ollama stopped"
"""
        start_path, stop_path = write_scripts(start, stop, key)
        service = {
            'name': f'Ollama (port {port})' + (f' + {model}' if model else ''),
            'start_script': start_path,
            'stop_script': stop_path,
            'process_pattern': process_pattern,
            'log_file': log_file,
            'loader': self.key,
            'generated': True,
            'default_params': {'gpus': params.get('gpus') or [], 'port': port},
        }
        return {'service': service, 'start_script': start_path, 'stop_script': stop_path}
