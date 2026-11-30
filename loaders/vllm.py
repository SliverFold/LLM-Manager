"""vLLM loader — direct `vllm serve` or docker images (CUDA/ROCm).

Multi-GPU (tensor parallel > 1) notes per vendor:
  nvidia : works out of the box — `--tensor-parallel-size N` with the GPUs
           selected in the dialog.
  amd    : needs `NCCL_P2P_DISABLE=1` (no PCIe atomics / no P2P on some AMD
           topologies — RCCL falls back to the SHM transport). On topologies
           where stock RCCL still fails at init, pick a no-hostcall RCCL
           docker image in the 'Docker image' select (the dialog lists the
           images installed on this machine).
"""
import os
import shutil
from .base import Loader, _run, expand, load_platform_config, scan_hf_cache, write_scripts, which


def _is_amd_system():
    """True if this machine has ROCm (AMD GPUs)."""
    return bool(which('rocm-smi')) or os.path.isdir('/opt/rocm')


def _detect_tool_call_parser(model):
    """Auto-detect the appropriate tool-call parser based on the model name."""
    model_lower = model.lower()
    if 'qwen' in model_lower:
        return 'qwen3_coder'
    elif 'llama' in model_lower:
        return 'llama3_json'
    elif 'mistral' in model_lower or 'mixtral' in model_lower:
        return 'mistral'
    elif 'gemma' in model_lower:
        return 'functiongemma'
    elif 'phi' in model_lower:
        return 'phi4_mini_json'
    elif 'deepseek' in model_lower:
        return 'deepseek_v3'
    elif 'mistral' in model_lower:
        return 'mistral'
    else:
        return 'openai'  # default

def _detect_max_num_seqs(model):
    """Auto-detect max_num_seqs for hybrid models (linear + full attention).
    Returns 0 if not needed (let vLLM auto-detect)."""
    # Check if the model has Mamba/hybrid layers by reading its config
    import json
    from pathlib import Path
    hf_cache = Path.home() / '.cache' / 'huggingface' / 'hub'
    cache_dir = hf_cache / f'models--{model.replace("/", "--")}'
    if cache_dir.exists():
        for config_file in cache_dir.glob('snapshots/*/config.json'):
            try:
                with open(config_file) as f:
                    config = json.load(f)
                # Check for hybrid/mamba layers
                text_config = config.get('text_config', config)
                layer_types = text_config.get('layer_types', None)
                if layer_types:
                    # Hybrid model — set max_num_seqs to 32 (safe default)
                    return 32
                # Check for mamba_ssm_dtype (indicates Mamba layers)
                if text_config.get('mamba_ssm_dtype'):
                    return 32
            except Exception:
                continue
    return 0  # let vLLM auto-detect

class VllmLoader(Loader):
    key = 'vllm'
    name = 'vLLM'
    requires_model = True
    param_schema = [
        {'name': 'vendor', 'label': 'GPU vendor', 'type': 'select', 'default': 'auto',
         'options': ['auto', 'nvidia', 'amd']},
        {'name': 'tensor_parallel_size', 'label': 'Tensor Parallel Size', 'type': 'int', 'default': 1, 'min': 1, 'max': 16},
        {'name': 'gpu_memory_utilization', 'label': 'GPU VRAM utilization', 'type': 'float', 'default': 0.9, 'min': 0.1, 'max': 0.97, 'step': 0.01, 'percent': True},
        # KV cache quantization is set per-service on the service card
        # (POST /api/service/<key>/kv-cache), not at service creation.
        {'name': 'dtype', 'label': 'Data type', 'type': 'select', 'default': 'auto', 'options': ['auto', 'float16', 'bfloat16', 'float32']},
        {'name': 'image', 'label': 'Docker image (if no vllm binary)', 'type': 'select', 'default': '', 'options': []},
    ]

    def detect(self):
        binary = which('vllm')
        images = self._docker_images()
        if binary:
            r = _run(['vllm', '--version'], timeout=15)
            version = r.stdout.strip().splitlines()[-1] if r and r.stdout else None
            return {'installed': True, 'version': version, 'detail': f'binary: {binary}', 'images': images}
        if images:
            return {'installed': True, 'version': None, 'detail': f'{len(images)} docker image(s): {images[0]}', 'images': images}
        return {'installed': False, 'version': None, 'detail': 'no vllm binary or docker image', 'images': []}

    def _docker_images(self):
        r = _run(['docker', 'images', '--format', '{{.Repository}}:{{.Tag}}'], timeout=15)
        return [l for l in (r.stdout or '').splitlines() if 'vllm' in l.lower()] if r else []

    def list_models(self):
        return scan_hf_cache()

    def build_service(self, key, model, params):
        gpus = params.get('gpus') or [0]
        port = params.get('port') or 8000
        tp = int(params.get('tensor_parallel_size') or 1)
        gmu = float(params.get('gpu_memory_utilization') or 0.9)
        # Context length: no longer a dialog option — the script uses the
        # default (102400) unless the caller passes max_model_len explicitly.
        mml = int(params.get('max_model_len') or 102400)
        dtype = params.get('dtype') or 'auto'
        kv_cache = params.get('kv_cache') or 'auto'
        max_num_seqs = int(params.get('max_num_seqs') or 0)  # 0 = let vLLM auto-detect
        vendor = (params.get('vendor') or 'auto').lower()
        if vendor not in ('nvidia', 'amd'):
            vendor = 'amd' if _is_amd_system() else 'nvidia'
        amd = vendor == 'amd'
        multi_gpu = len(gpus) > 1

        log_file = expand(f'~/logs/vllm_{key}.log')
        os.makedirs(os.path.dirname(log_file), exist_ok=True)
        devices = ','.join(map(str, gpus))

        # Build KV cache args
        kv_args = ''
        if kv_cache and kv_cache != 'auto':
            kv_args += f' \\\n    --kv-cache-dtype {kv_cache}'

        # Build max_num_seqs arg (if set or auto-detected)
        if max_num_seqs == 0:
            max_num_seqs = _detect_max_num_seqs(model)
        mns_args = ''
        if max_num_seqs > 0:
            mns_args = f' \\\n    --max-num-seqs {max_num_seqs}'

        # Tool-calling flags (needed for Hermes) — auto-detect the parser
        tool_parser = _detect_tool_call_parser(model)
        tool_args = f' \\\n    --enable-auto-tool-choice \\\n    --tool-call-parser {tool_parser}'

        serve_flags = (
            f'--tensor-parallel-size {tp} \\\n'
            f'    --port {port} \\\n'
            f'    --host 0.0.0.0 \\\n'
            f'    --gpu-memory-utilization {gmu} \\\n'
            f'    --max-model-len {mml} \\\n'
            f'    --dtype {dtype}{kv_args}{mns_args}{tool_args}'
        )

        if which('vllm'):
            # Binary path. AMD multi-GPU: disable P2P (no PCIe atomics on some
            # topologies — RCCL falls back to the SHM transport) and SDMA.
            env_prefix = 'HIP_VISIBLE_DEVICES' if amd else 'CUDA_VISIBLE_DEVICES'
            amd_multi_env = 'NCCL_P2P_DISABLE=1 HSA_ENABLE_SDMA=0 ' if (amd and multi_gpu) else ''
            start = f"""#!/usr/bin/env bash
set -euo pipefail
mkdir -p "$(dirname {log_file})"
{amd_multi_env}{env_prefix}={devices} nohup vllm serve "{model}" \\
    {serve_flags} \\
    > {log_file} 2>&1 &
echo "vllm {model} starting on port {port} (log: {log_file})"
"""
        else:
            image = params.get('image') or ''
            if not image:
                image = (self._docker_images()[0]
                         if self._docker_images()
                         else ('rocm/vllm:latest' if amd else 'vllm/vllm-openai:latest'))
            # Local model paths: mount the checkpoint dir into the container at
            # the same path so `vllm serve <path>` can see it (HF repo names
            # resolve from the mounted HF cache or a download instead).
            model_mount = ''
            model_abs = os.path.expanduser(model)
            if os.path.isdir(model_abs):
                model_mount = f'    -v {model_abs}:{model_abs} \\\n'
            if amd:
                gpu_flags = ('--device /dev/kfd --device /dev/dri \\\n    '
                             '--group-add=video --cap-add=SYS_PTRACE --security-opt seccomp=unconfined \\\n')
                env_lines = f'    -e HIP_VISIBLE_DEVICES={devices} \\\n'
                if multi_gpu:
                    env_lines += ('    -e NCCL_P2P_DISABLE=1 \\\n'
                                  '    -e HSA_ENABLE_SDMA=0 \\\n'
                                  '    -e VLLM_ROCM_USE_AITER=1 \\\n')
            else:
                gpu_flags = f'--gpus "device={devices}" \\\n    '
                env_lines = ''
            start = f"""#!/usr/bin/env bash
set -euo pipefail
mkdir -p "$(dirname {log_file})"
docker rm -f mgr_{key} 2>/dev/null || true
docker run -d --name mgr_{key} \\
    --network=host --ipc=host \\
    {gpu_flags}    {env_lines}    -e VLLM_NO_USAGE_STATS=1 \\
    -v {expand('~/.cache/huggingface')}/:/root/.cache/huggingface \\
{model_mount}    {image} vllm serve "{model}" \\
        {serve_flags} \\
    > {log_file} 2>&1
echo "vllm {model} starting on port {port} (log: {log_file})"
"""
        stop = f"""#!/usr/bin/env bash
set -euo pipefail
pkill -f "^vllm serve.*{model.replace('/', '\\\\/')}" 2>/dev/null || true
docker rm -f mgr_{key} 2>/dev/null || true
echo "vllm {key} stopped"
"""
        start_path, stop_path = write_scripts(start, stop, key)
        service = {
            'name': f'{model} (vLLM)',
            'start_script': start_path,
            'stop_script': stop_path,
            'process_pattern': f'vllm serve.*{model}',
            'log_file': log_file,
            'loader': self.key,
            'generated': True,
            'default_params': {
                'gpus': gpus, 'port': port, 'tensor_parallel_size': tp,
                'gpu_memory_utilization': gmu, 'max_model_len': mml, 'dtype': dtype,
                'kv_cache': kv_cache, 'vendor': vendor,
                **({'max_num_seqs': max_num_seqs} if max_num_seqs > 0 else {}),
            },
        }
        return {'service': service, 'start_script': start_path, 'stop_script': stop_path}
