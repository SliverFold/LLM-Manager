"""Radiance loader — serve Radiance models as Docker containers (stilldeadcode/radiance).

Radiance is an inference server for AMD GPUs written in C++20/HIP. It serves
language and vision-language models, embeddings, rerankers, audio, image, video
and 3D generation behind one process and one port. The Docker image bundles the
engine + kernels for the card (gfx1201 covers both local cards).

The container uses host networking (the server binds the host's own addresses),
serves on the port named in its radiance.yaml config (default 8000), and reads a
per-service API key from the RADIANCE_API_KEY env var (never written into the
config file). Models are .rad containers under /models, mounted read-only from
~/radiance/models.

The generated service is a Docker container; its status is checked via
`docker ps --filter name=<container>` (see app.py check_service_status).
"""
import json
import os
import re
import secrets
import struct
import time
from .base import Loader, _run, expand, load_platform_config, service_key_file, write_scripts, which, _scripts_dir
from .strata import _run as _strata_run  # reuse the same _run helper (same base)

IMAGE = 'stilldeadcode/radiance'
IMAGE_TAG = 'latest'

# .rad container layout (rad_format.h, spec §4.2): magic "RAD1" (LE u32) +
# format version u32, then the header's section table. Offsets below are from
# the start of the file; the string blob holds every string, referenced by
# offset (0 = empty).
_RAD_MAGIC = 0x31444152
_RAD_KV_SIZE = 24  # RadFileKV: stroff key, u32 type, u32 pad, union {i64,f64,stroff}
_RAD_T_INT = 1     # RAD_P_INT
_RAD_T_STR = 2     # RAD_P_STR
_RAD_T_RANGE = 3   # RAD_P_RANGE (value carries the low bound)
_RAD_T_F64 = 100   # RAD_KV_F64


def parse_radiance_config(rad_path):
    """Parse a Radiance .rad container's metadata section (RAD1, format v2).

    The container embeds the model's full HF config as a fixed-stride
    RadFileKV table (key string-offset, type, value) — the HF repos ship only
    the quantized container, no config.json. Returns an HF-style config dict
    (with nested text_config) so the manager's shared architecture helpers
    (KV-per-token, RoPE-scaling detection) work unchanged on Radiance models,
    or None when the file isn't a readable .rad container.
    """
    try:
        with open(rad_path, 'rb') as f:
            header = f.read(256)
    except OSError:
        return None
    if len(header) < 232:
        return None
    magic, version = struct.unpack_from('<II', header, 0)
    if magic != _RAD_MAGIC or version != 2:
        return None
    # RadFileHeader: str_off/str_bytes @56, meta_off/meta_count @72
    str_off, _str_bytes, meta_off, meta_count = struct.unpack_from('<QQQQ', header, 56)
    if not (0 < meta_count <= 4096):
        return None
    # Everything we need (the string blob + the meta table) lives before the
    # weight data blob — read just that, not the whole container.
    try:
        with open(rad_path, 'rb') as f:
            data = f.read(max(256, str_off + _str_bytes, meta_off + meta_count * _RAD_KV_SIZE))
    except OSError:
        return None
    if str_off + _str_bytes > len(data) or meta_off + meta_count * _RAD_KV_SIZE > len(data):
        return None

    def s(off):
        if not off:
            return ''
        end = data.find(b'\x00', str_off + off)
        return data[str_off + off:end].decode('utf-8', 'replace')

    meta = {}
    for e in range(meta_count):
        base = meta_off + e * _RAD_KV_SIZE
        key_off, ktype, _pad, raw = struct.unpack_from('<QIIQ', data, base)
        if ktype == _RAD_T_F64:
            val = struct.unpack_from('<d', data, base + 16)[0]
        elif ktype == _RAD_T_INT:
            val = struct.unpack_from('<q', data, base + 16)[0]
        elif ktype in (_RAD_T_STR, _RAD_T_RANGE):
            val = s(raw)
        else:
            continue
        meta[s(key_off)] = val

    # Numeric fields may be stored as strings — coerce ("11 11 10"-style
    # lists and enums don't parse and stay strings).
    for k, v in list(meta.items()):
        if isinstance(v, str) and v.strip():
            try:
                meta[k] = int(v)
            except ValueError:
                try:
                    meta[k] = float(v)
                except ValueError:
                    pass

    def num(key, default=None):
        v = meta.get(key, default)
        if v is None:
            return default
        try:
            return int(v)
        except (TypeError, ValueError):
            return default

    text = {k[len('text_config.'):]: v
            for k, v in meta.items() if k.startswith('text_config.')}
    if not text and num('n_layers') is None:
        return None
    lt = text.get('layer_types')
    if isinstance(lt, str):
        text['layer_types'] = [w for w in lt.split() if w]
    # rope_parameters -> rope_scaling, only when the model actually declares
    # scaling (rope_type "default" = capped at the native window)
    rope_type = text.get('rope_parameters.rope_type')
    if isinstance(rope_type, str) and rope_type not in ('default', ''):
        try:
            factor = float(text.get('rope_parameters.factor') or 1.0)
        except (TypeError, ValueError):
            factor = 1.0
        text['rope_scaling'] = {'type': rope_type, 'factor': factor}
    # Short-hparam fallbacks (n_layers, ...) for containers without the
    # dotted text_config table.
    for hf_key, src in (('num_hidden_layers', 'n_layers'),
                        ('num_key_value_heads', 'n_head_kv'),
                        ('num_attention_heads', 'n_head'),
                        ('hidden_size', 'n_embd'),
                        ('head_dim', 'head_dim'),
                        ('max_position_embeddings', 'n_ctx_train')):
        if text.get(hf_key) is None:
            v = num(src)
            if v is not None:
                text[hf_key] = v
    return {
        'architectures': [meta['architectures']] if meta.get('architectures') else None,
        'model_type': meta.get('model_type'),
        'text_config': text,
    }

# The Radiance model catalog lives in installer.py (RADIANCE_MODELS) so the
# installer card and the Add Service dialog share one source of truth.
def _radiance_models():
    from installer import RADIANCE_MODELS
    return RADIANCE_MODELS


# Card total VRAM is a fixed hardware constant — but a rocm-smi read of it is
# not. "VRAM Total Memory" dips during driver state transitions (boot settle,
# container teardown): this box read the 9070 at 15514 MiB at boot and 15497
# MiB during a stop/start transition instead of its true 16304. Every claim
# built on such a read under-sized the model (97% of 15497 = 15032, which
# reads as "stuck at 92%" of the real card), and every estimate built on it
# wandered. The total never DECREASES at runtime, so the value to trust is a
# sticky max: a fresh read may raise it (driver settling, bigger card) but
# can never lower it. The max is persisted across backend restarts so a
# first-read-after-restart dip can't re-shrink the claim. If you ever swap to
# a SMALLER card, delete ~/.cache/llm-manager/card_vram_mib.json to re-probe.
_CARD_VRAM_MIB_CACHE: dict = {}
_CARD_VRAM_MIB_TS: dict = {}
_CARD_VRAM_MIB_TTL_S = 300  # 5 min: re-probe if the last read is older
_CARD_VRAM_STICKY_FILE = os.path.expanduser(
    '~/.cache/llm-manager/card_vram_mib.json')


def _card_vram_sticky_load():
    try:
        with open(_CARD_VRAM_STICKY_FILE) as f:
            return {int(k): int(v) for k, v in json.load(f).items()}
    except Exception:
        return {}


def _card_vram_sticky_save(sticky):
    try:
        os.makedirs(os.path.dirname(_CARD_VRAM_STICKY_FILE), exist_ok=True)
        with open(_CARD_VRAM_STICKY_FILE, 'w') as f:
            json.dump({str(k): v for k, v in sticky.items()}, f)
    except Exception:
        pass


def _card_vram_mib(gpu_index):
    """Total VRAM of one card in MiB (sticky-max across probes and restarts;
    fallback 16 GiB).

    Matches ONLY the "VRAM Total Memory" line — the "VRAM Total Used Memory"
    line also contains "Total Memory", and claiming on the used figure would
    make the yaml's gpu-memory-mib depend on what happens to be resident.
    The returned value is the highest total ever read for the card: a
    transition-dip read (module comment) can lower a single probe but never
    the sticky value, so the claim math only ever gets the true total.
    """
    ts = _CARD_VRAM_MIB_TS.get(gpu_index)
    if ts is not None and (time.monotonic() - ts) < _CARD_VRAM_MIB_TTL_S:
        # TS and cache are always written together, so a live TS implies an
        # entry — direct index, no None path (keeps the type int at callers).
        return _CARD_VRAM_MIB_CACHE[gpu_index]
    sticky = _card_vram_sticky_load()
    try:
        r = _run(['rocm-smi', '--showmeminfo', 'vram'], timeout=15)
        for line in (r.stdout or '').splitlines() if r else []:
            m = re.search(r'GPU\[(\d+)\]\s*:\s*VRAM Total Memory \(B\):\s*(\d+)', line)
            if not m:
                continue
            g = int(m.group(1))
            v = int(m.group(2)) // (1024 * 1024)
            if v < 1024:  # a real card is >= 1 GiB; reject a garbage/partial read
                continue
            known = max(_CARD_VRAM_MIB_CACHE.get(g, 0), sticky.get(g, 0))
            best = max(v, known)  # sticky max — a dip read can never lower it
            _CARD_VRAM_MIB_CACHE[g] = best
            _CARD_VRAM_MIB_TS[g] = time.monotonic()
            if best > sticky.get(g, 0):
                sticky[g] = best
        _card_vram_sticky_save(sticky)
    except Exception:
        pass
    # A failed re-probe keeps the (sticky) cached value rather than falling
    # to the 16 GiB default — a hiccup should not silently shrink the claim.
    return _CARD_VRAM_MIB_CACHE.get(gpu_index,
           sticky.get(gpu_index, 16 * 1024))


# ---------------------------------------------------------------------------
# VRAM fit model — shared with app.py's context estimate (single source of
# truth), calibrated against the engine's own startup reports
# (logs/radiance_*.log, "startup report" table).
#
# Inside one card's claim, per rank, BEFORE a single KV token:
#   ~2.2 GiB        driver-held + drift + activation arena + step staging +
#                   hardware queues (9070 report, 11.94 GiB claim)
#   ~0.15 GiB/seq   linear/conv attention state (1.16 GiB at 8 sequences)
# On big cards the fixed costs scale with the claim (~4.8 GiB inside a 27 GiB
# claim on the R9700), hence a floor plus a fraction of the claim. The old
# max(1 GiB, 5%-of-claim) model promised 2-7x the context radiance can
# allocate: it advertised 250K tokens on the 16 GB card while the engine OOMed
# at a 75% claim (fixed KV state didn't fit the leftovers).
OVERHEAD_FLOOR_GB = 2.5
OVERHEAD_FRAC = 0.18
KV_FIXED_PER_SEQ_GB = 0.15


def claim_fit_tokens(claim_gb, model_gb, kv_per_token_bytes, tp, max_num_seqs=8):
    """How many KV tokens one rank's claim can hold (0 when the model + fixed
    costs don't fit). The engine OOMs when the fixed KV state (linear/conv)
    doesn't fit the claim's leftovers; beyond that it shrinks the token pool
    and refuses over-length prompts — so this is the honest ceiling for
    max-model-len. With tp>1 the claim, the weight slice and the KV slice are
    all per rank, so one rank's fit is the context ceiling."""
    if not tp or tp < 1:
        tp = 1
    ovh = max(OVERHEAD_FLOOR_GB, claim_gb * OVERHEAD_FRAC)
    headroom = (claim_gb
                - (model_gb / tp if tp > 1 else model_gb)
                - ovh
                - KV_FIXED_PER_SEQ_GB * max_num_seqs)
    if headroom <= 0:
        return 0
    return int(headroom * 1024**3 / (kv_per_token_bytes / tp))


def kv_per_token_bytes(text_config, kv_cache_dtype):
    """KV cache bytes per token: 2 * kv_heads * head_dim * layers * dtype.
    Hybrid (linear + full attention) models count only their full_attention
    layers — the linear layers keep a small per-sequence state instead,
    charged separately (KV_FIXED_PER_SEQ_GB). None when the config is unknown.
    """
    dtype_bytes = {'fp8': 1, 'i8': 1, 'i6r': 0.75, 'i4r': 0.5,
                   'auto': 1, 'bf16': 2, 'fp16': 2, 'bfloat16': 2}.get(
        kv_cache_dtype, 2)
    heads = text_config.get('num_key_value_heads')
    dim = text_config.get('head_dim')
    layers = text_config.get('num_hidden_layers')
    if not (heads and dim and layers):
        return None
    lt = text_config.get('layer_types')
    if isinstance(lt, list) and lt:
        full = sum(1 for x in lt if 'full' in str(x))
        if full:
            layers = full
    return int(2 * heads * dim * layers * dtype_bytes)


class RadianceLoader(Loader):
    key = 'radiance'
    default_port = 8000
    name = 'Radiance'
    requires_model = True
    # Flags/Options arms: every arm is a set of model-level radiance.yaml
    # keys (entry 'fields' pairs -> rendered as 'key: value' lines in the
    # models.<id> block; keys per the image's own `radiance --help` config
    # reference and docs/MULTIMODEL.md). The card's Context/Max sequences/KV
    # dtype selects already cover max-model-len / max-num-seqs / kv-cache-dtype
    # — arms only add what those controls don't reach.
    perf_presets = [
        {'id': 'default', 'label': 'Engine default',
         'note': 'No extra keys — radiance uses the .rad container’s own defaults.'},
        {'id': 'state-f16', 'label': 'Recurrent state → f16',
         'fields': [('state-cache-dtype', 'f16')],
         'note': 'Linear-attention/delta-net state in half precision — roughly halves that fixed per-sequence cost on hybrid models (Qwen3.8 class). Probe quality once.'},
        {'id': 'batch-4096', 'label': 'Prefill chunk 4096',
         'fields': [('max-num-batched-tokens', 4096)],
         'note': 'Smaller prefill chunks per step (default 8192) — decode stays smoother while long prompts ingest; TTFT a bit slower.'},
        {'id': 'batch-2048', 'label': 'Prefill chunk 2048',
         'fields': [('max-num-batched-tokens', 2048)],
         'note': 'The doc-recommended chunk budget for large hybrid/MoE models under concurrent use.'},
        {'id': 'spec-off', 'label': 'Drafter OFF',
         'fields': [('num-speculative-tokens', 0)],
         'note': 'Disables the container’s built-in drafter — the baseline arm when spec decode misbehaves or output must be byte-exact.'},
        {'id': 'ngram-spec', 'label': 'N-gram drafting',
         'fields': [('spec-ngram', 4)],
         'note': 'Prompt-lookup drafting (no draft weights) — complements the built-in drafter on repetitive/tool-call output.'},
        {'id': 'draft-adaptive', 'label': 'Adaptive draft window',
         'fields': [('draft-window', 'adaptive')],
         'note': 'Draft depth adapts to recent acceptance rate instead of staying fixed — usually better mixed workloads.'},
        {'id': 'expert-tiered', 'label': 'Tiered MoE experts', 'cpu_mode': 'hybrid',
         'fields': [('placement', 'expert_tiered'), ('host-pool-mib', 12288)],
         'note': 'Heat-driven expert offload: hottest experts stay in VRAM, the rest live in a 12 GB pinned RAM pool. Big VRAM saver on MoE; speed rides RAM bandwidth — size the pool to your RAM.'},
        {'id': 'vision-to-ram', 'label': 'Encoders in RAM', 'cpu_mode': 'hybrid',
         'fields': [('vision-tower-placement', 'ram')],
         'note': 'Vision/audio towers kept in host RAM, freeing their VRAM for KV — text-only use of a multimodal model.'},
        {'id': 'prefix-ram-4g', 'label': 'Prefix cache RAM 4GB',
         'fields': [('prefix-cache-mib', 4096)],
         'note': 'Evicted prefix-cache blocks spill to a 4 GB host-RAM tier instead of being dropped — long sessions with big reusable prompts.'},
        {'id': 'tp-wire-wht6', 'label': 'TP wire: lossy int8', 'risk': 'risky',
         'fields': [('tp-wire', 'wht6')],
         'note': 'TP>1 all-reduce over a lossy int8/WHT6 wire — can roughly halve PCIe traffic on a two-card setup; perturbs outputs. Experimental A/B.'},
    ]
    # Port is the dialog's generic Port field (not a schema field); GPUs come
    # from the dialog's GPU checkboxes and drive cards in the yaml. 'tp'
    # overrides the catalog default — 'auto' keeps min(catalog tp, #GPUs).
    # %VRAM (gpu_memory_utilization) is set on the service card
    # (POST /api/service/<key>/vram) and maps to memory.gpu-memory-mib.
    param_schema = [
        {'name': 'tp', 'label': 'Tensor parallel (cards)', 'type': 'select',
         'default': 'auto', 'options': ['auto', '1', '2']},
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
            out['detail'] = 'docker present, no Radiance image (Install pulls it)'
        return out

    def list_models(self):
        models = []
        models_dir = os.path.expanduser('~/radiance/models')
        for name, cfg in _radiance_models().items():
            # Report the real .rad size when the model is downloaded: the
            # Add Service dialog hides 0 GB catalog entries (not yet
            # downloaded), so a flat 0.0 made every Radiance model invisible.
            rad = os.path.join(models_dir, cfg.get('file', ''))
            size_gb = round(os.path.getsize(rad) / 1024**3, 2) if os.path.isfile(rad) else 0.0
            models.append({
                'name': name,
                'path': rad if size_gb > 0 else None,
                'size_gb': size_gb,
                'format': 'rad',
                'source': 'radiance_catalog',
            })
        return models

    def build_service(self, key, model, params):
        cfg = _radiance_models().get(model)
        if not cfg:
            raise ValueError(f'Unknown Radiance model: {model!r}')
        port = int(params.get('port') or 8000)
        gpus = params.get('gpus') or [0]
        container = key
        models_dir = os.path.expanduser('~/radiance/models')
        log_file = os.path.expanduser(f'~/logs/radiance_{key}.log')
        os.makedirs(os.path.dirname(log_file), exist_ok=True)

        # Per-service API key: written once at generation time (the start script
        # reads it), so the key survives container recreation and can be used by
        # clients (Hermes, the manager's chat page). Re-generation (changed params)
        # must keep the existing key — clients already use it.
        # Shared config tree, not next to the code: see loaders/base.py
        # service_key_file() — one card, one key, whichever Manager starts it.
        scripts_dir = _scripts_dir()
        os.makedirs(scripts_dir, exist_ok=True)
        key_file = service_key_file('radiance', key)
        existing_key = (params.get('existing_key')
                        or (open(key_file).read().strip() if os.path.exists(key_file) else ''))
        api_key = existing_key or secrets.token_hex(24)
        with open(key_file, 'w') as f:
            f.write(api_key)
        os.chmod(key_file, 0o600)

        # Generate the per-service radiance.yaml config. The model entry's name is
        # the model id a request gives; its model is the .rad file under /models.
        # tp can never exceed the number of selected cards (a 27B model runs
        # tp=1 on a single 32GB card); `cards` names the GPUs the model may use
        # (radiance reads cards from the config, not from a GPU env var).
        # 'auto' keeps the catalog default; an explicit choice overrides it
        # (clamped to the number of selected cards).
        tp_choice = str(params.get('tp') or 'auto').strip().lower()
        tp = min(int(cfg.get('tp', 1)), len(gpus))
        if tp_choice not in {'auto', ''}:
            try:
                tp = max(1, min(int(tp_choice), len(gpus)))
            except ValueError:
                pass
        cards = ', '.join(str(g) for g in gpus)
        model_id = cfg['file'].rsplit('.', 1)[0]  # e.g. qwen3.8-27b-mxfp4
        # Per-model serving options (radiance.yaml model keys). Defaults sized
        # for a single 32 GB card: 64K context at 8 sequences. KV cache dtype
        # is per-model: fp8 for FP8/MXFP4 trunks, i8 for the W8A8/IQR int8
        # family (their plugins refuse an E4M3 cache). Override via params
        # when the dialog exposes them.
        max_model_len = int(params.get('max_model_len') or 64000)
        max_num_seqs = int(params.get('max_num_seqs') or 8)
        kv_cache = params.get('kv_cache') or cfg.get('kv_cache') or 'fp8'
        # Container metadata (architecture for the fit math below + the native
        # window for the YaRN factor).
        native_cfg = None
        native_window = None
        try:
            native_cfg = parse_radiance_config(os.path.join(models_dir, cfg['file']))
            native_window = ((native_cfg or {}).get('text_config') or {}).get('max_position_embeddings')
        except Exception:
            native_window = None
        # Memory: with the card's %VRAM setting (gpu_memory_utilization, set via
        # POST /api/service/<key>/vram) radiance claims a fixed amount of VRAM
        # on EVERY card in the `cards:` list — memory.gpu-memory-mib is one
        # value, not a per-card map. On heterogeneous cards that value must fit
        # the smallest selected card, so apply the fraction per card and take
        # the minimum (a summed claim would exceed the small card's VRAM).
        try:
            gmu_f = float(params['gpu_memory_utilization']) if params.get('gpu_memory_utilization') is not None else None
        except (TypeError, ValueError):
            gmu_f = None
        if gmu_f is not None and 0 < gmu_f <= 1:
            claim_mib = min(int(_card_vram_mib(g) * gmu_f) for g in gpus)
            memory_block = f'memory:\n  gpu-memory-mib: {claim_mib}'
            effective_claim_gb = claim_mib / 1024
        else:
            memory_block = 'memory:\n  gpu-headroom-mib: 160'
            # Default headroom: each card claims total-minus-160 MiB; the
            # bottleneck is still the smallest card.
            effective_claim_gb = (min(_card_vram_mib(g) for g in gpus) - 160) / 1024
        # Context window fit: radiance sizes its KV pool from max-model-len and
        # refuses to start (out of memory) when the fixed KV state
        # (~0.15 GiB/seq, linear/conv) doesn't fit the claim's leftovers —
        # observed with a 264K window on a 12.2 GiB dual-card claim while the
        # card's readout still advertised it. Clamp the window to what the
        # claim actually holds (same model as the estimate endpoint, 5% margin
        # for plane-rearrangement weight growth); below the native window the
        # YaRN line simply doesn't apply.
        try:
            rad_path = os.path.join(models_dir, cfg['file'])
            if os.path.isfile(rad_path):
                model_gb = os.path.getsize(rad_path) / 1024**3
                kv_pt = kv_per_token_bytes(
                    (native_cfg or {}).get('text_config') or {}, kv_cache)
                if kv_pt:
                    fit = claim_fit_tokens(
                        effective_claim_gb, model_gb, kv_pt, tp, max_num_seqs)
                    cap = max(2048, (int(fit * 0.95) // 1024) * 1024)
                    if fit and max_model_len > cap:
                        max_model_len = cap
        except Exception:
            pass  # fit math is best-effort — never block a start on it
        # Context beyond the container's native window: radiance applies
        # static YaRN over the container's own rotary keys at serve time
        # (rope-scaling: yarn:FACTOR — no reconvert), so the card can push a
        # 262K-native model to 500K+ whenever the VRAM fits it. Factor is
        # target/native, rounded; skipped when the .rad can't be parsed
        # (radiance then refuses an oversized window with a clear error).
        rope_line = ''
        if native_window and max_model_len > native_window:
            rope_line = f'    rope-scaling: yarn:{round(max_model_len / native_window, 4)}\n'
        # Flags/Options arms: model-level radiance.yaml keys, merged in load
        # order (later arm wins per key — base.Loader.perf_merge) and rendered
        # into the models.<id> block below.
        _p_entries, _p_ids = self.perf_entries(params, 'amd')
        _p_args, _p_env, _p_fields = self.perf_merge(_p_entries)
        arm_lines = ''.join(f'    {_k}: {_v}\n' for _k, _v in (_p_fields or []))
        radiance_yaml = f"""# Generated by LLM Manager for service {key}
server:
  host: "::"
  port: {port}
  api-key-env: RADIANCE_API_KEY
cards: [{cards}]
{memory_block}
scheduler:
  load-timeout: 600s
models:
  {model_id}:
    model: /models/{cfg['file']}
    tp: {tp}
    max-model-len: {max_model_len}
    max-num-seqs: {max_num_seqs}
    kv-cache-dtype: {kv_cache}
{rope_line}{arm_lines}"""
        yaml_file = os.path.join(scripts_dir, f'radiance_{key}.yaml')
        with open(yaml_file, 'w') as f:
            f.write(radiance_yaml)

        # GPU selection goes in the radiance.yaml `cards:` key (above); the
        # image has no GPU env var of its own (its defaults are
        # GPU_MAX_ALLOC_PERCENT / GPU_MAX_HEAP_SIZE).
        run_lines = [
            f'docker run -d --name {container} \\',
            f'  --device /dev/kfd --device /dev/dri \\',
            f'  --network host \\',
            f'  --ulimit memlock=-1:-1 \\',
            f'  -v {models_dir}:/models:ro \\',
            f'  -v {yaml_file}:/etc/radiance/radiance.yaml:ro \\',
            f'  -e RADIANCE_API_KEY="$API_KEY" \\',
            f'  {IMAGE}:{IMAGE_TAG} \\',
            f'  --config /etc/radiance/radiance.yaml',
        ]
        run_block = '\n'.join(run_lines)

        start = f"""#!/usr/bin/env bash
set -euo pipefail
LOG="{log_file}"
mkdir -p "$(dirname "$LOG")"
docker rm -f {container} 2>/dev/null || true
API_KEY="$(cat "{key_file}")"
{run_block}
pkill -f "docker logs -f {container}" 2>/dev/null || true
nohup docker logs -f {container} >> "$LOG" 2>&1 &
echo "radiance {model} starting on port {port} (log: $LOG)"
"""

        stop = f"""#!/usr/bin/env bash
set -euo pipefail
docker stop --time 60 {container} 2>/dev/null || true
docker rm {container} 2>/dev/null || true
pkill -f "docker logs -f {container}" 2>/dev/null || true
echo "radiance {model} stopped"
"""

        start_path, stop_path = write_scripts(start, stop, key)
        # Persist the tunables that matter across restarts: the start path
        # replaces the service's default_params with these, so drop anything
        # out here and the card's %VRAM / context / tp choices are lost.
        kept = {k: params[k] for k in
                ('max_model_len', 'max_num_seqs', 'kv_cache', 'gpu_memory_utilization')
                if params.get(k) is not None}
        service = {
            'name': f'{model} (Radiance)',
            'start_script': start_path,
            'stop_script': stop_path,
            'container_name': container,
            'log_file': log_file,
            'loader': self.key,
            'generated': True,
            'api_key': api_key,
            'default_params': {
                **kept,
                'gpus': gpus,
                'port': port,
                'tp': tp_choice or 'auto',
            },
        }
        return {'service': service, 'start_script': start_path, 'stop_script': stop_path}
