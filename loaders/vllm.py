"""vLLM loader — direct `vllm serve` or docker images (CUDA/ROCm).

Multi-GPU (tensor parallel > 1) notes per vendor:
  nvidia : works out of the box — `--tensor-parallel-size N` with the GPUs
           selected in the dialog.
  amd    : needs `NCCL_P2P_DISABLE=1` (no PCIe atomics / no P2P on some AMD
           topologies — RCCL falls back to the SHM transport). On topologies
           where stock RCCL still fails at init, pick a no-hostcall RCCL
           docker image in the 'Docker image' select (the dialog lists the
           images installed on this machine).

  Heterogeneous cards (e.g. 32GB + 16GB): vLLM shards the weights (1/tp per
  rank) and the KV cache (kv_heads/tp per rank), then sizes the scheduler's
  KV pool from the rank with the LEAST free memory — "every rank must agree
  on one block count, so the minimum becomes the scheduler's num_blocks".
  So the SMALLEST selected card sets the ceiling and the big card's extra
  VRAM is unreachable (the same uniform-claim rule as Radiance; the
  estimate endpoint reports the per-tp comparison so a split that makes
  things worse than one big card is visible). Verified live on this machine
  (R9700 + 9070, nohostcall RCCL image, 2026-11-17): TP2 scheduler pool was
  set by the 16GB rank exactly as the fit model predicts.

  GGUF: vLLM's GGUF support is EXPERIMENTAL. Single-card GGUF is proven on
  this box; TP>1 on a GGUF has not been verified here (the verified
  dual-card run used NVFP4 weights). The context estimate is
  architecture-driven (attention KV + GDN state, independent of the weight
  quant), so its numbers carry over to GGUF.
"""
import os
import re
import shlex
import shutil
from platform_compat import IS_WINDOWS, ps_native_arg, ps_quote
from .base import Loader, _run, expand, load_platform_config, scan_hf_cache, write_scripts, which

# Windows has no native vLLM: it runs in Docker Desktop (WSL2 + NVIDIA runtime).
WINDOWS_VLLM_IMAGE = 'vllm/vllm-openai:latest'


def _is_amd_system():
    """True if this machine has ROCm (AMD GPUs)."""
    return bool(which('rocm-smi')) or os.path.isdir('/opt/rocm')


# ---------------------------------------------------------------------------
# VRAM fit model — shared with app.py's context estimate (single source of
# truth), calibrated against vLLM's own startup reports (logs/vllm_*.log,
# "Free memory on device (F/T GiB) ... consumed memory (weights + non-torch),
# peak activation ...").
#
# Per rank, BEFORE a single KV token:
#   ~0.6 GiB        non-torch (driver context, RCCL buffers, CUDA/HIP graphs)
#   ~0.5-1.5 GiB    peak activation — scales with max_num_seqs and the
#                   context/chunk size, NOT with the card size (the same
#                   1.46 GiB peak on both the 16GB and 32GB ranks in the
#                   verified TP2 run)
# => a floor that covers small cards plus a small fraction of the claim for
# large cards. The radiance model (max(2.5, 0.18*claim) + 0.15 GiB/seq) is
# its own engine's numbers; vLLM's are leaner.
VLLM_OVERHEAD_FLOOR_GB = 1.5
VLLM_OVERHEAD_FRAC = 0.06
# vLLM does not clamp max-model-len at build time (radiance's loader does),
# so the estimate itself carries the 5% safety margin against
# plane-rearrangement weight growth and activation drift.
VLLM_FIT_MARGIN = 0.95
# Hybrid linear/full-attention models (Qwen3.8-27B: 48 GDN layers + 16
# attention layers): vLLM keeps each sequence's GDN state resident in the
# SAME GPU budget as the attention KV — page_size * (2 + num_speculative
# blocks + prefill-checkpoint blocks) copies per layer (MambaSpec.
# max_memory_usage_bytes). The state is a fixed PER-SEQUENCE cost, not a
# per-token one: one long context pays it once no matter its length, so it
# is subtracted from the per-rank headroom BEFORE dividing by the
# per-token attention KV. Calibrated live 2026-11-17 (NVFP4 27B, TP2, MTP
# on: 4 copies = 2 base + 1 spec + 1 prefill checkpoint reproduced the
# scheduler's 36,739-token pool within 2%).
VLLM_MAMBA_STATE_COPIES = 4


def vllm_gdn_state_bytes_per_seq(config, tp):
    """Per-sequence GDN (linear-attention) state in bytes PER TP RANK for
    hybrid linear/full-attention models; 0 for pure-attention models.

    vLLM's own formula (model_executor/layers/mamba/mamba_utils.py,
    gated_delta_net_state_shape): conv state (conv_dim/tp x (k-1), model
    dtype) + temporal state (n_v/tp x d_v x d_k, fp32 per mamba_ssm_dtype),
    summed over the linear-attention layers. conv_dim counts q AND k through
    the conv plus v: 2*d_k*n_k + d_v*n_v.
    """
    if not config:
        return 0
    text = config.get('text_config') or config
    layer_types = text.get('layer_types') or []
    n_gdn = sum(1 for lt in layer_types if 'linear' in str(lt))
    if not n_gdn:
        return 0
    try:
        n_k = int(text['linear_num_key_heads'])
        n_v = int(text['linear_num_value_heads'])
        d_k = int(text['linear_key_head_dim'])
        d_v = int(text['linear_value_head_dim'])
        k_conv = int(text.get('linear_conv_kernel_dim', 4))
    except (KeyError, TypeError, ValueError):
        return 0
    tp = max(1, tp or 1)
    conv_dim = 2 * d_k * n_k + d_v * n_v
    conv_bytes = (conv_dim // tp) * max(1, k_conv - 1) * 2       # model dtype (bf16)
    temporal_bytes = (n_v // tp) * d_v * d_k * 4                # fp32 (mamba_ssm_dtype)
    return n_gdn * (conv_bytes + temporal_bytes)


def vllm_claim_fit_tokens(claim_gb, model_gb, kv_per_token_bytes, tp, fixed_kv_gb=0.0):
    """How many KV tokens one rank's claim can hold (0 when the weight slice
    + overhead don't fit). With tp>1 the claim and the weight slice are per
    rank and each rank stores kv_heads/tp of the KV, so one rank's fit is
    headroom*1024**3/(kv_per_token/tp) — and vLLM's scheduler takes the MIN
    over ranks, so the bottleneck (smallest) card's fit is the ceiling.

    fixed_kv_gb: per-rank KV cost that does NOT scale with the token count
    (the GDN state of hybrid models — vllm_gdn_state_bytes_per_seq *
    VLLM_MAMBA_STATE_COPIES). It comes out of the headroom before the
    division, the same way the overhead does."""
    if not tp or tp < 1:
        tp = 1
    ovh = max(VLLM_OVERHEAD_FLOOR_GB, claim_gb * VLLM_OVERHEAD_FRAC)
    headroom = (claim_gb - (model_gb / tp if tp > 1 else model_gb) - ovh - fixed_kv_gb)
    if headroom <= 0:
        return 0
    return int(headroom * 1024**3 / (kv_per_token_bytes / tp) * VLLM_FIT_MARGIN)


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
    default_port = 8000
    name = 'vLLM'
    requires_model = True
    param_schema = [
        {'name': 'vendor', 'label': 'GPU vendor', 'type': 'select', 'default': 'auto',
         'options': ['auto', 'nvidia', 'amd']},
        {'name': 'tensor_parallel_size', 'label': 'Tensor Parallel Size', 'type': 'int', 'default': 1, 'min': 1, 'max': 16},
        {'name': 'gpu_memory_utilization', 'label': 'GPU VRAM utilization', 'type': 'float', 'default': 0.97, 'min': 0.1, 'max': 0.97, 'step': 0.01, 'percent': True},
        # KV cache quantization is set per-service on the service card
        # (POST /api/service/<key>/kv-cache), not at service creation.
        {'name': 'dtype', 'label': 'Data type', 'type': 'select', 'default': 'auto', 'options': ['auto', 'float16', 'bfloat16', 'float32']},
        {'name': 'image', 'label': 'Docker image (if no vllm binary)', 'type': 'select', 'default': '', 'options': []},
    ]

    # Perf-preset dropdown catalog, ordered by expected impact (see base.Loader).
    # Baseline: the KV watermark stays on every GPU vendor (cheap admission
    # headroom, no output change) plus Intel's cookbook scheduler recipe.
    # Attention-backend picks stay opt-in — the right one is per-card.
    perf_defaults = {
        'amd':    ['kv-watermark'],
        'nvidia': ['kv-watermark'],
        'intel':  ['xpu-batching', 'kv-watermark'],
        'cpu':    [],
    }
    perf_presets = [
        {'id': 'default', 'label': 'Engine default',
         'note': 'No extra flags — vLLM auto-picks the attention backend and graph mode.'},
        {'id': 'triton-attn', 'label': 'Triton attention', 'vendors': ['amd', 'nvidia', 'intel'],
         'args': ['--attention-backend TRITON_ATTN'],
         'note': 'Triton paged attention; autotuned, often faster decode than ROCM_ATTN on RDNA4.'},
        {'id': 'rocm-attn', 'label': 'ROCm custom attn', 'vendors': ['amd'],
         'args': ['--attention-backend ROCM_ATTN'],
         'note': "vLLM's custom HIP paged attention (the Radeon default; A/B arm against Triton)."},
        {'id': 'aiter', 'label': 'AITER kernels (exp)', 'vendors': ['amd'],
         'env': {'VLLM_ROCM_USE_AITER': '1'},
         'note': "AMD's kernel library switch — tuned for MI300/MI350, experimental on Radeon: benchmark before keeping."},
        {'id': 'flashinfer', 'label': 'FlashInfer + autotune', 'vendors': ['nvidia'],
         'args': ['--attention-backend FLASHINFER', '--enable-flashinfer-autotune'],
         'note': 'FlashInfer kernels with runtime autotuning — usually the fastest attention on modern CUDA.'},
        {'id': 'flash-attn', 'label': 'FlashAttention', 'vendors': ['nvidia'],
         'args': ['--attention-backend FLASH_ATTN'],
         'note': "vLLM's built-in FlashAttention backend (FA2/FA3 auto-selected)."},
        {'id': 'graphs-full', 'label': 'Graphs: FULL',
         'args': ["--compilation-config '{\"cudagraph_mode\": \"FULL\"}'"],
         'note': 'Full CUDA/HIP graphs for decode — lower per-token overhead, more startup time + VRAM.'},
        {'id': 'graphs-none', 'label': 'Graphs: NONE',
         'args': ["--compilation-config '{\"cudagraph_mode\": \"NONE\"}'"],
         'note': 'No graphs — fastest startup, more free VRAM, slower decode; clean baseline arm.'},
        {'id': 'prefill-fast', 'label': 'Prefill-fast batching',
         'args': ['--max-num-batched-tokens 16384'],
         'note': 'Big prefill chunks — much faster TTFT on long prompts, can stutter concurrent decode.'},
        {'id': 'decode-smooth', 'label': 'Decode-smooth batching',
         'args': ['--max-num-batched-tokens 2048'],
         'note': 'Small prefill chunks — decode stays smooth while long prompts are ingested.'},
        {'id': 'xpu-batching', 'label': 'XPU cookbook batching', 'vendors': ['intel'],
         'args': ['--max-num-batched-tokens 8192', '--max-num-seqs 64'],
         'note': 'Intel Arc XPU recipe scheduler (8192-token steps, 64 seqs) — A/B against Prefill-fast.'},
        {'id': 'xpu-wna16', 'label': 'Arc W4A16 matmul', 'vendors': ['intel'], 'risk': 'experimental',
         'env': {'VLLM_XPU_INC_WNA16_BACKEND': 'w4a16'},
         'note': "Intel's incremental XPU kernels: force the W4A16 weight-only matmul path instead of the per-op auto pick (choices auto/ark/w4a16/w4a8, envs.py) — pays off with W4-quant checkpoints on Arc."},
        {'id': 'prefix-off', 'label': 'Prefix cache off',
         'args': ['--no-enable-prefix-caching'],
         'note': 'Disable prefix caching — measures its overhead vs your reuse hit rate.'},
        {'id': 'async-sched', 'label': 'Async scheduling',
         'args': ['--async-scheduling'],
         'note': 'Overlap scheduler work with the GPU step — small steady decode gain on busy services.'},
        # --- verified against the installed build (0.32.1.dev0+rocm102): every flag
        # below exists in engine/arg_utils.py or config/*.py of /home/j/vllm-venv
        # (bare `vllm serve --help` crashes there on missing amdsmi bindings; the
        # manager's launch path is unaffected).
        {'id': 'spec-ngram', 'label': 'Spec: n-gram (no draft)',
         'args': ['--spec-method ngram --spec-tokens 2'],
         'note': 'Draft-free speculative decoding from token n-grams — free decode speedup on repetitive/tool-call/JSON output, no extra VRAM. Zero benefit on novel prose.'},
        {'id': 'spec-mtp', 'label': 'Spec: model MTP head', 'risk': 'risky',
         'args': ['--spec-method mtp --spec-tokens 2'],
         'note': 'Speculative decoding with the model’s own multi-token-prediction head — higher accept rate than n-gram, but only for models that ship MTP weights. Invalid elsewhere.'},
        {'id': 'expert-parallel', 'label': 'Expert parallel (MoE TP)',
         'args': ['--enable-expert-parallel'],
         'note': 'Shards whole experts per GPU instead of splitting each one — fewer all-reduces per MoE layer on a TP2 pair, more all2all. MoE + 2 GPUs only.'},
        {'id': 'custom-ar-off', 'label': 'Custom all-reduce OFF',
         'args': ['--disable-custom-all-reduce'],
         'note': 'Forces TP traffic onto the NCCL/RCCL path — the classic A/B on consumer PCIe where the custom IPC kernel can be slower (often a no-op on AMD, where P2P is already off).'},
        {'id': 'skinny-gemm-off', 'label': 'Skinny GEMM OFF', 'vendors': ['amd'],
         'env': {'VLLM_ROCM_USE_SKINNY_GEMM': '0'},
         'note': 'ROCm builds enable tuned small-M GEMMs by default; RDNA4 kernels are less mature than MI300’s — off falls back to hipBLASLt. Cheap reversible decode A/B.'},
        {'id': 'shared-expert-off', 'label': 'Shared-expert stream OFF',
         'env': {'VLLM_DISABLE_SHARED_EXPERTS_STREAM': '1'},
         'note': 'Shared experts run on a side stream by default; overlap costs sync overhead at small batch. Off usually helps single-user latency on MoE, hurts big-batch throughput.'},
        {'id': 'kv-watermark', 'label': 'KV watermark 5%',
         'args': ['--watermark 0.05'],
         'note': 'Keeps 5% of KV blocks free when admitting requests — stops the evict/re-preempt thrash of a near-full pool at high VRAM fill. Small tax, much steadier long sessions.'},
        {'id': 'long-prefill-cap', 'label': 'Cap long-prefill share',
         'args': ['--long-prefill-token-threshold 2048'],
         'note': 'Prompts over 2048 tokens get a bounded per-step prefill share, so an ingest can’t starve decode. Fairness under concurrent use.'},
        {'id': 'chunked-prefill-off', 'label': 'Chunked prefill OFF', 'risk': 'risky',
         'args': ['--no-enable-chunked-prefill'],
         'note': 'One full prefill per step instead of chunks — often better single-stream TTFT, but decode stalls while a long prompt ingests. Some model classes ignore the toggle.'},
        {'id': 'active-seqs-cap', 'label': 'Cap running seqs (8)',
         'args': ['--max-num-active-seqs 8'],
         'note': 'Admission-only cap: graph capture and buffers stay full-size while at most 8 requests run — keeps per-token latency smooth under load.'},
        {'id': 'mamba-state-bf16', 'label': 'GDN state → bfloat16',
         'args': ['--mamba-cache-dtype bfloat16'],
         'note': 'Qwen3.8-style hybrids keep the linear-attention state in fp32; bfloat16 roughly halves that fixed per-sequence cost — real context headroom on a 16GB card. Probe output quality once, then keep.'},
        {'id': 'kv-nvfp4', 'label': 'KV cache NVFP4', 'vendors': ['nvidia'], 'risk': 'risky',
         'args': ['--kv-cache-dtype nvfp4'],
         'note': '4-bit KV cache (nvfp4 in vLLM’s cache-dtype list): ~4x less KV VRAM than f16 — Blackwell-class hardware only, and probe output quality once before keeping. The card’s fp8/fp4 toggle covers the common cases; this is the extreme arm.'},
        {'id': 'blocks-override', 'label': 'Force KV block count', 'risk': 'risky',
         'args': ['--num-gpu-blocks-override 4096'],
         'note': 'Pins the KV pool to N blocks, skipping the profiling pass — for when profiling over/under-provisions. A wrong number crashes at runtime, not at boot; take N from the startup log.'},
        {'id': 'quick-reduce-int8', 'label': 'ROCm QuickReduce int8', 'vendors': ['amd'], 'risk': 'risky',
         'env': {'VLLM_ROCM_QUICK_REDUCE_QUANTIZATION': 'INT8'},
         'note': 'AMD low-latency all-reduce with lossy int8 reduction — can cut TP2 comm time, written for MI300-class cards and it perturbs outputs. Strictly experimental.'},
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
        if IS_WINDOWS:
            detail = (f'no vLLM docker image - run: docker pull {WINDOWS_VLLM_IMAGE} (~10 GB)'
                      if which('docker') else 'needs Docker Desktop (WSL2 backend) - vLLM has no native Windows build')
            return {'installed': False, 'version': None, 'detail': detail, 'images': []}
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
        # tp can never exceed the number of selected cards (vLLM's ranks are
        # the first `tp` visible devices — a bigger tp fails at init with a
        # rank-count error). Clamp: the card picker keeps the two in sync,
        # this covers a stale saved value after a card switch.
        tp = max(1, min(tp, len(gpus)))
        gmu = float(params.get('gpu_memory_utilization') or 0.97)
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
        # Perf preset (card dropdown) — vendor-applicable bundle of engine
        # flags/exports baked into the serve line + environment prefix.
        perf_entries, _perf_ids = self.perf_entries(params, vendor)
        p_args, p_env, _pf = self.perf_merge(perf_entries)
        if not isinstance(p_env, dict):
            p_env = {}
        if not isinstance(p_args, list):
            p_args = []
        perf_env = ''.join(f'{k}={v} ' for k, v in p_env.items())
        perf_dk = ''.join(f'    -e {k}={v} \\\n' for k, v in p_env.items())
        perf_args = ''.join(f' \\\n    {a}' for a in p_args)

        log_file = expand(f'~/logs/vllm_{key}.log')
        os.makedirs(os.path.dirname(log_file), exist_ok=True)
        devices = ','.join(map(str, gpus))

        # Build KV cache args
        kv_args = ''
        if kv_cache and kv_cache != 'auto':
            kv_args += f' \\\n    --kv-cache-dtype {kv_cache}'

        # CPU expert offload ('Experts -> RAM' on the service card): N GB of
        # weights pinned in system RAM; vLLM streams MoE experts over PCIe as
        # they activate. Without this flag vLLM loads everything on-card and
        # dies at reservation when the model is bigger than the card.
        try:
            offload_gb = int(params.get('cpu_offload_gb') or 0)
        except (TypeError, ValueError):
            offload_gb = 0
        offload_args = f' \\\n    --cpu-offload-gb {offload_gb}' if offload_gb > 0 else ''

        # Build max_num_seqs arg (if set or auto-detected)
        if max_num_seqs == 0:
            max_num_seqs = _detect_max_num_seqs(model)
        mns_args = ''
        if max_num_seqs > 0:
            mns_args = f' \\\n    --max-num-seqs {max_num_seqs}'

        # Tool-calling flags (needed for Hermes) — auto-detect the parser
        tool_parser = _detect_tool_call_parser(model)
        tool_args = f' \\\n    --enable-auto-tool-choice \\\n    --tool-call-parser {tool_parser}'

        # Context beyond the model's native window: bake a static YaRN
        # override into the serve line so vLLM serves the longer window
        # (the estimator caps the slider at 4x native; the manager passes
        # the model's native window into params at build time).
        rope_args = ''
        try:
            native_win = int(params.get('native_window') or 0)
        except (TypeError, ValueError):
            native_win = 0
        if native_win and mml > native_win:
            import json as _json
            _yarn = _json.dumps({'rope_type': 'yarn',
                                 'factor': round(mml / native_win, 4),
                                 'original_max_position_embeddings': native_win})
            rope_args = f" --rope-scaling '{_yarn}'"

        serve_flags = (
            f'--tensor-parallel-size {tp} \\\n'
            f'    --port {port} \\\n'
            f'    --host 0.0.0.0 \\\n'
            f'    --gpu-memory-utilization {gmu} \\\n'
            f'    --max-model-len {mml} \\\n'
            f'    --dtype {dtype}{kv_args}{offload_args}{mns_args}{tool_args}{rope_args}{perf_args}'
        )

        if IS_WINDOWS:
            return self._build_windows_service(
                key, model, params, gpus=gpus, port=port, tp=tp, gmu=gmu, mml=mml, dtype=dtype,
                kv_cache=kv_cache, max_num_seqs=max_num_seqs, vendor=vendor, log_file=log_file,
                # serve_flags is bash text (line continuations, single-quoted
                # JSON); shlex turns it into the argument list.
                p_env=p_env, flags=shlex.split(serve_flags.replace('\\\n', ' ')))

        if which('vllm'):
            # Binary path. AMD multi-GPU: disable P2P (no PCIe atomics on some
            # topologies — RCCL falls back to the SHM transport) and SDMA.
            env_prefix = 'HIP_VISIBLE_DEVICES' if amd else 'CUDA_VISIBLE_DEVICES'
            amd_multi_env = 'NCCL_P2P_DISABLE=1 HSA_ENABLE_SDMA=0 ' if (amd and multi_gpu) else ''
            # ROCm wheel sysdeps: if 'vllm' resolves into a venv whose pip
            # ROCm SDK bundles sysdeps (libnuma…) under
            # _rocm_sdk_*/lib/rocm_sysdeps/lib, put it on the loader path.
            # vLLM's env_override preloads libtorch_cpu.so before torch
            # arranges its own search path, and that standalone preload
            # can't resolve the sysdeps otherwise (ImportError on
            # librocm_sysdeps_numa.so.1). No-op for CUDA/non-venv layouts.
            sysdeps = ('for d in "$(dirname "$(readlink -f "$(command -v vllm)")")"'
                       '/../lib/python*/site-packages/_rocm_sdk_*/lib/rocm_sysdeps/lib; do '
                       '[ -d "$d" ] && export LD_LIBRARY_PATH="$d${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"; done\n')
            start = f"""#!/usr/bin/env bash
set -euo pipefail
mkdir -p "$(dirname {log_file})"
{sysdeps}{amd_multi_env}{perf_env}{env_prefix}={devices} nohup vllm serve "{model}" \\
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
    {gpu_flags}    {env_lines}    {perf_dk}    -e VLLM_NO_USAGE_STATS=1 \\
    -v {expand('~/.cache/huggingface')}/:/root/.cache/huggingface \\
{model_mount}    {image} vllm serve "{model}" \\
        {serve_flags} \\
    > {log_file} 2>&1
pkill -f "docker logs -f mgr_{key}" 2>/dev/null || true
nohup docker logs -f mgr_{key} >> {log_file} 2>&1 &
echo "vllm {model} starting on port {port} (log: {log_file})"
"""
        stop = f"""#!/usr/bin/env bash
set -euo pipefail
pkill -f "^vllm serve.*{model.replace('/', '\\\\/')}" 2>/dev/null || true
docker stop --time 60 mgr_{key} 2>/dev/null || true
docker rm -f mgr_{key} 2>/dev/null || true
pkill -f "docker logs -f mgr_{key}" 2>/dev/null || true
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
                'perf_preset': [x for x in (params.get('perf_preset') if isinstance(params.get('perf_preset'), list) else ([] if not params.get('perf_preset') or params.get('perf_preset') == 'default' else [params.get('perf_preset')]))],
            },
        }
        return {'service': service, 'start_script': start_path, 'stop_script': stop_path}

    def _build_windows_service(self, key, model, params, *, gpus, port, tp, gmu, mml, dtype,
                               kv_cache, max_num_seqs, vendor, log_file, p_env, flags):
        """Windows: vLLM in Docker Desktop. Port published on 127.0.0.1 only
        (no --network=host there), the Windows HF cache mounted, a local model
        dir mounted under /models. --pull never: a 10 GB image download inside
        a start request would time out; detect() says to pull it first."""
        if vendor == 'amd':
            raise NotImplementedError('vLLM on Windows needs an NVIDIA GPU (Docker Desktop has no ROCm)')
        image = params.get('image') or ''
        if not image:
            images = self._docker_images()
            image = images[0] if images else WINDOWS_VLLM_IMAGE
        container = f'mgr_{key}'
        devices = ','.join(map(str, gpus))
        served = model
        mounts = ['-v', f"{expand('~/.cache/huggingface')}:/root/.cache/huggingface"]
        model_abs = os.path.expanduser(model)
        if os.path.isdir(model_abs):
            name = re.sub(r'[^A-Za-z0-9._-]', '_', os.path.basename(os.path.normpath(model_abs)))
            served = f'/models/{name}'
            mounts += ['-v', f'{model_abs}:{served}:ro']
        env_args = []
        for k, v in {'VLLM_NO_USAGE_STATS': '1', **p_env}.items():
            env_args += ['-e', f'{k}={v}']
        run_args = (['run', '-d', '--pull', 'never', '--name', container, '--ipc=host',
                     '--gpus', f'device={devices}', '-p', f'127.0.0.1:{port}:{port}']
                    + env_args + mounts + [image, '--model', served] + flags)
        ps_args = ', '.join(ps_native_arg(a) for a in run_args)
        follow = f'/d /s /c ""docker" logs -f {container} > "{log_file}" 2>&1"'
        start = '\n'.join([
            # native stderr must not turn into terminating errors (PS 5.1)
            "$ErrorActionPreference = 'Continue'",
            f'$log = {ps_quote(log_file)}',
            'New-Item -ItemType Directory -Force -Path (Split-Path $log) | Out-Null',
            f'docker rm -f {container} 2>&1 | Out-Null',
            f'$out = docker {ps_args} 2>&1',
            'if ($LASTEXITCODE -ne 0) {',
            '    $msg = "$out"',
            "    if ($msg -match 'No such image') { $msg = " + ps_quote(
                f'image {image} is not pulled - run: docker pull {image}') + ' }',
            '    Write-Error $msg; exit 1',
            '}',
            f'Start-Process -FilePath cmd.exe -ArgumentList {ps_quote(follow)} -WindowStyle Hidden',
            f'Write-Output {ps_quote(f"vllm {model} starting in docker on port {port} (log: {log_file})")}',
        ]) + '\n'
        stop = '\n'.join([
            "$ErrorActionPreference = 'Continue'",
            f'docker stop --time 60 {container} 2>&1 | Out-Null',
            f'docker rm -f {container} 2>&1 | Out-Null',
            f'Write-Output {ps_quote(f"vllm {key} stopped")}',
        ]) + '\n'
        start_path, stop_path = write_scripts(start, stop, key)
        service = {
            'name': f'{model} (vLLM, docker)',
            'start_script': start_path,
            'stop_script': stop_path,
            'container_name': container,
            'process_pattern': f'docker logs -f {container}',
            'log_file': log_file,
            'loader': self.key,
            'generated': True,
            'default_params': {
                'gpus': gpus, 'port': port, 'tensor_parallel_size': tp,
                'gpu_memory_utilization': gmu, 'max_model_len': mml, 'dtype': dtype,
                'kv_cache': kv_cache, 'vendor': vendor, 'image': image,
                **({'max_num_seqs': max_num_seqs} if max_num_seqs > 0 else {}),
                'perf_preset': [x for x in (params.get('perf_preset') if isinstance(params.get('perf_preset'), list) else ([] if not params.get('perf_preset') or params.get('perf_preset') == 'default' else [params.get('perf_preset')]))],
            },
        }
        return {'service': service, 'start_script': start_path, 'stop_script': stop_path}
