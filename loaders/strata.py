"""Strata loader — serve Strata models as Docker containers (ghcr.io/niko1221/strata).

Strata is a local AI engine (chat, code, images) with an OpenAI- and
Anthropic-compatible API. The Docker image bundles a prebuilt engine for the
card, and GHCR publishes one per family (cuda13/cuda12 for NVIDIA, rocm-gfx120x
for RDNA4 — the R9700 + RX 9070 here, both gfx1201 — rocm-gfx110x for RDNA3,
rocm-gfx1151 for Ryzen AI APUs, sycl for Intel); image_tag() picks the one that
matches the host. The container listens on 8080 inside, is bound to
127.0.0.1:<port> on the host, and every request needs a bearer API key
(GET /health is keyless).

The generated service is a Docker container; its status is checked via
`docker ps --filter name=<container>` (see app.py check_service_status).
"""
import json
import os
import re
import secrets
import time
from pathlib import Path
from .base import Loader, _run, _scripts_dir, expand, load_platform_config, write_scripts, which

IMAGE = 'ghcr.io/niko1221/strata'
# GHCR publishes one image per card family, all at the same release version:
#   cuda13 / cuda12     NVIDIA (driver 580+ for cuda13, 575+ for cuda12)
#   rocm-gfx120x        AMD RDNA4 (R9700 + RX 9070, both gfx1201)
#   rocm-gfx110x        AMD RDNA3 (RX 7000 desktop/laptop, gfx1100-110x)
#   rocm-gfx1151        AMD Ryzen AI APUs (gfx1151)
#   sycl                Intel Arc
# Pulling the wrong family starts the container and then fails Strata's own
# engine check ("the engine in this image does not match this computer's
# graphics card"), so the tag is resolved per host — see image_tag().
# 0.2.24 is the newest release published for every family (checked against the
# GHCR tag list); a 'latest-<family>' tag also exists for each.
IMAGE_VERSION = '0.2.24'
IMAGE_FAMILIES = ('cuda13', 'cuda12', 'rocm-gfx120x', 'rocm-gfx110x', 'rocm-gfx1151', 'sycl')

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


def _driver_major():
    """NVIDIA driver major version (580+ = the cuda13 image), or 0 if unknown."""
    r = _run(['nvidia-smi', '--query-gpu=driver_version', '--format=csv,noheader'], timeout=10)
    m = re.match(r'\s*(\d+)', (r.stdout or '') if r else '')
    return int(m.group(1)) if m else 0


def _gfx_target():
    """This host's AMD gfx target ('1201'), or None.

    rocminfo is the only portable source: the gfx version is what picks the ROCm
    image family, and it is not in any sysfs file the container-less host keeps.
    """
    for exe in ('rocminfo', '/opt/rocm/bin/rocminfo'):
        if not which(exe):
            continue
        r = _run([exe], timeout=30)
        m = re.search(r'gfx([0-9a-f]{3,4})', ((r.stdout or '') + (r.stderr or '')) if r else '')
        if m:
            return m.group(1)
    return None


def family_of_tag(tag):
    """'0.2.24-cuda12' -> 'cuda12', '0.2.24-rocm-gfx110x' -> 'rocm-gfx110x'.

    Searched by suffix rather than split on '-': the ROCm families carry a dash
    of their own, so a split would return 'gfx110x'.
    """
    t = tag or ''
    for fam in IMAGE_FAMILIES:
        if t == fam or t.endswith('-' + fam):
            return fam
    return ''


def family_backend(fam):
    """Which vendor's stack a family runs on: cuda13 -> nvidia, rocm-* -> amd,
    sycl -> intel. Used to keep the fallback below from offering a CUDA image to
    an AMD box that simply has no rocminfo."""
    if (fam or '').startswith('cuda'):
        return 'nvidia'
    if (fam or '').startswith('rocm'):
        return 'amd'
    if fam == 'sycl':
        return 'intel'
    return ''


def host_backend():
    """'amd' | 'nvidia' | None for this computer.

    AMD first, same order as installer.detect_system(): a box with both cards
    runs the ROCm build here, and /dev/kfd is what decides the container flags.
    """
    if which('rocm-smi') or which('rocminfo') or os.path.exists('/dev/kfd'):
        return 'amd'
    if which('nvidia-smi'):
        return 'nvidia'
    return None


def host_family():
    """The image family for this computer, or None when it cannot be told.

    STRATA_IMAGE_FAMILY overrides it (a card rocminfo cannot read, or an
    experiment with another build).
    """
    over = (os.environ.get('STRATA_IMAGE_FAMILY') or '').strip()
    if over:
        return over
    backend = host_backend()
    if backend == 'amd':
        gfx = _gfx_target()
        # Family names follow upstream's tags: 120x = RDNA4, 110x = RDNA3,
        # 1151 = the Ryzen AI APUs. Anything else has no published image.
        return {'120': 'rocm-gfx120x', '115': 'rocm-gfx1151', '110': 'rocm-gfx110x'}.get((gfx or '')[:3])
    if backend == 'nvidia':
        # An unreadable driver version falls back to cuda12 (the older, wider
        # build: driver 575+), never to an image the driver might reject.
        return 'cuda13' if _driver_major() >= 580 else 'cuda12'
    return None


def image_tag():
    """Image tag to run here: the pinned version + this computer's family.

    When the family cannot be told (no rocminfo, no nvidia-smi), fall back to the
    newest Strata image already pulled for this vendor: it demonstrably runs on
    this machine, which beats guessing a family that fails the engine check.
    """
    fam = host_family()
    if fam:
        return f'{IMAGE_VERSION}-{fam}'
    backend = host_backend()
    r = _run(['docker', 'images', IMAGE, '--format', '{{.Tag}}'], timeout=10)
    tags = [t.strip() for t in ((r.stdout or '').splitlines() if r else []) if t.strip()]

    def _key(tag):
        m = re.match(r'^(\d+)\.(\d+)\.(\d+)', tag)
        return tuple(int(x) for x in m.groups()) if m else (0, 0, 0)

    cands = [t for t in tags
             if family_of_tag(t) and (not backend or family_backend(family_of_tag(t)) == backend)]
    cands.sort(key=_key, reverse=True)
    return cands[0] if cands else None


def _num(value):
    """Parse a numeric Strata param. None (or 'auto'/garbage) means 'let Strata decide'."""
    if value in (None, '', 'auto'):
        return None
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


# --- How much this machine can hold at once ----------------------------------
# All of RAM plus the VRAM of every card is the most weight bytes that can be
# resident anywhere at once, and a pack above that is what Strata's own arena
# check refuses ("the expert arena needs 54.84 GiB, 47.26 GiB is available").
# Nothing is decided from it — it only warns before a 180 GB download.
#
# This runs on whoever's machine the manager is installed on, so it probes and
# it fails closed: when the card memory cannot be read, `checked` stays False
# and NO pack gets labelled too big. Falling back to RAM alone would tell
# someone with four cards in their box that their models are impossible. Cached
# for a few minutes — hardware does not change under a running backend, but a
# backend that lives for weeks should still notice a card being added.

_CAPACITY = None
_CAPACITY_TTL_S = 300


def host_capacity():
    """Probe this machine: {'checked', 'ram_gb', 'vram_gb', 'capacity_gb',
    'cards', 'method'}. checked is False when RAM or the card memory could not
    be read, which means 'measure nothing, mark nothing'."""
    global _CAPACITY
    now = time.monotonic()
    if _CAPACITY and now - _CAPACITY[0] < _CAPACITY_TTL_S:
        return _CAPACITY[1]
    out = {'checked': False, 'ram_gb': 0.0, 'vram_gb': 0.0,
           'capacity_gb': 0.0, 'cards': 0, 'method': ''}
    try:
        with open('/proc/meminfo') as fh:
            for line in fh:
                if line.startswith('MemTotal:'):
                    out['ram_gb'] = round(int(line.split()[1]) / 1e6, 1)  # kB -> GB
                    break
    except Exception:
        pass
    vram, cards = 0.0, 0
    # 1) The kernel already publishes each card's total in bytes, so no extra
    #    tool is needed on amdgpu (and other DRM drivers). The connector dirs
    #    under /sys/class/drm have no such file, so they drop out of the glob.
    for p in sorted(Path('/sys/class/drm').glob('card*/device/mem_info_vram_total')):
        try:
            total = int(p.read_text().strip())
        except Exception:
            continue
        if total > 0:
            vram += total / 1e9
            cards += 1
    method = 'sysfs' if cards else ''
    if not cards and which('rocm-smi'):
        # 2) Older or restricted AMD stacks: rocm-smi prints the totals in
        #    bytes (same parse loaders/radiance.py uses).
        r = _run(['rocm-smi', '--showmeminfo', 'vram'], timeout=15)
        for line in ((r.stdout or '').splitlines() if r else []):
            m = re.search(r'GPU\[\d+\]\s*:\s*VRAM Total Memory \(B\):\s*(\d+)', line)
            if m and int(m.group(1)) > 0:
                vram += int(m.group(1)) / 1e9
                cards += 1
        method = 'rocm-smi' if cards else ''
    if not cards and which('nvidia-smi'):
        # 3) NVIDIA: one figure per card in MiB, header and unit suppressed.
        r = _run(['nvidia-smi', '--query-gpu=memory.total', '--format=csv,noheader,nounits'], timeout=15)
        for line in ((r.stdout or '').splitlines() if r else []):
            m = re.search(r'\d+', line or '')
            if m and int(m.group(0)) > 0:
                vram += int(m.group(0)) / 1e3
                cards += 1
        method = 'nvidia-smi' if cards else ''
    out['vram_gb'] = round(vram, 1)
    out['cards'] = cards
    out['method'] = method
    out['checked'] = out['ram_gb'] > 0 and cards > 0
    if out['checked']:
        out['capacity_gb'] = round(out['ram_gb'] + vram, 1)
    _CAPACITY = (now, out)
    return out


# --- What the Strata app already has on disk ---------------------------------
# The catalog below is every pack the engine supports, which is far more than
# any one machine has downloaded, so "can I start this now?" needs the app's own
# file lists. installer.py keeps thin wrappers around these two so its download
# and deletion paths share one implementation.

def local_layout():
    """(models_dir, fingerprint-map) of the Strata app's data dir, or (None, {})
    when the layout can't be found. Shared by local_models() and model deletion
    so the file lists both come from exactly the installed Strata build —
    deletion must never guess paths."""
    home = Path.home()
    # App data dir: app-settings.json points at it; default is ~/Documents/Strata.
    base = home / 'Documents' / 'Strata'
    try:
        settings = json.loads((home / '.local' / 'share' / 'strata' / 'app-settings.json').read_text())
        dd = (settings or {}).get('data_dir')
        if dd:
            base = Path(dd).expanduser()
    except Exception:
        pass
    # The app writes 'Models' (some builds a lowercase 'models' symlink).
    models_dir = None
    for cand in (base / 'Models', base / 'models'):
        if cand.is_dir():
            models_dir = cand
            break
    if not models_dir:
        return None, {}
    # Fingerprint from the newest installed CLI build (versioned components).
    tdir = home / '.local' / 'share' / 'strata' / 'terminal'
    fp_path = None
    if tdir.is_dir():
        cands = sorted(tdir.glob('*/data/gguf_fingerprints.json'), reverse=True)
        if cands:
            fp_path = cands[0]
    if not fp_path:
        return None, {}
    try:
        maps = json.loads(fp_path.read_text())
    except Exception:
        return None, {}
    return models_dir, maps or {}


def local_models():
    """Models the Strata app has already downloaded into its default data dir
    (~/Documents/Strata/Models). The manager's download flow only ever inspects
    Docker volumes, so without this the UI would offer to re-download a model
    that is already on the box.

    The file layout comes from the app's own gguf_fingerprints.json
    (family/model -> files under models/ + expected sizes), so the check always
    matches the installed Strata build. Returns a map keyed by 'family/model':
    {'on_disk': True, 'bytes_gb': float, 'verified': bool (sha .done markers)}."""
    out = {}
    models_dir, maps = local_layout()
    if not models_dir:
        return out
    for key, info in (maps or {}).items():
        files = (info or {}).get('files')
        if not files:
            continue
        total, complete = 0, True
        for rel in files:
            p = models_dir / rel
            if not p.exists():
                complete = False
                break
            total += p.stat().st_size
        if not complete:
            continue
        # The app appends <file>.done with a sha256 once each file is verified.
        verified = all(Path(str(models_dir / rel) + '.done').exists() for rel in files)
        out[key] = {
            'on_disk': True,
            'bytes_gb': round(total / 1e9, 1),
            'verified': verified,
        }
    return out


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
        tags = [l.strip() for l in ((r.stdout or '').splitlines() if r else []) if l.strip()]
        if tags:
            # Prefer the image built for this computer's card: with several
            # families pulled, running the wrong one only fails deep inside the
            # container.
            fam = host_family()
            mine = [t for t in tags if family_of_tag(t) == fam] if fam else []
            cur = (mine or tags)[0]
            out['installed'] = True
            out['version'] = cur
            out['detail'] = f'image {IMAGE}:{cur}'
            if fam and family_of_tag(cur) and family_of_tag(cur) != fam:
                out['detail'] += f' (built for {family_of_tag(cur)}; this card wants {fam})'
            # The Add Service dialog quotes this next to its size labels, so a
            # "too big for this machine" mark can be checked against what was
            # actually measured here (RAM, card memory, how it was read).
            out['capacity'] = host_capacity()
        else:
            out['detail'] = 'docker present, no Strata image (Install pulls it)'
        return out

    def list_models(self):
        # STRATA_MODELS is the engine's whole supported catalog, not a scan of
        # this machine, so every entry is labelled: `downloaded` means the weight
        # files are already in the Strata app's data dir and can start right
        # away, `too_big` means the pack is bigger than this machine could ever
        # hold. The Add Service dialog shows both kinds with those notes; the
        # Strata installer card lists the same catalog next to its Download
        # button.
        local = local_models()
        cap = host_capacity()
        models = []
        for name, cfg in STRATA_MODELS.items():
            if cfg.get('nvidia') and not _has_nvidia():
                continue
            have = local.get(f"{cfg.get('family')}/{cfg.get('model')}")
            entry = {
                'name': name,
                'path': None,
                # Must be a real number: the Add Service dialog filters out
                # entries with `(m.size_gb || 0) > 0`, which is exactly why no
                # Strata model has ever appeared there. Prefer the measured
                # on-disk size over the catalog's "~70 GB" estimate.
                'size_gb': (have or {}).get('bytes_gb') or _size_gb(cfg.get('size')),
                'format': 'strata',
                'source': 'strata_catalog',
                'nvidia_only': bool(cfg.get('nvidia')),
                'downloaded': bool(have),
            }
            if entry['size_gb'] and cap['checked'] and entry['size_gb'] > cap['capacity_gb']:
                # More weight bytes than RAM plus every card's VRAM can be
                # resident nowhere, so the engine would refuse it: label it
                # here, before anyone pulls a 181 GB pack to find that out.
                # Measured on this machine, and only when the measurement
                # actually found the cards — an unread GPU marks nothing.
                entry['too_big'] = True
                entry['capacity_gb'] = cap['capacity_gb']
            models.append(entry)
        return models

    def build_service(self, key, model, params):
        cfg = STRATA_MODELS.get(model)
        if not cfg:
            raise ValueError(f'Unknown Strata model: {model!r}')
        port = int(params.get('port') or 8080)
        gpus = params.get('gpus') or [0]
        gpu_spec = ','.join(str(g) for g in gpus)
        # The image has to match the card family: a CUDA build cannot run on
        # ROCm and the other way round, and the container only says so after it
        # starts (Strata's own engine check). Fail here, where the message shows
        # up in the Add-service / Create-service toast instead of in the log.
        fam = host_family()
        nvidia = bool(fam and fam.startswith('cuda'))
        tag = image_tag()
        if not tag:
            raise ValueError(
                'Strata: this card could not be identified, so the matching image '
                f'cannot be picked. Run the manager where rocm-smi/rocminfo or nvidia-smi '
                'is reachable, or set STRATA_IMAGE_FAMILY to one of: '
                + ', '.join(IMAGE_FAMILIES) + '.')
        # NVIDIA: --gpus device=… renumbers the cards inside the container, so the
        # engine's GPU= has to use container numbers (0,1,…) in the picked order
        # (Strata treats the first one as its main card). AMD passes /dev/dri,
        # where the container keeps the host's numbering.
        gpu_env = ','.join(str(i) for i in range(len(gpus))) if nvidia else gpu_spec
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
            f'  "${{DEVICE_ARGS[@]}}" \\',
            f'  "${{GROUP_ARGS[@]}}" \\',
            f'  -p 127.0.0.1:{port}:8080 \\',
            f'  --ulimit memlock=-1:-1 --shm-size 2g --stop-timeout 120 \\',
            f'  -v {volume}:/data \\',
            f'  -e FAMILY={cfg["family"]} \\',
            f'  -e MODEL={cfg["model"]} \\',
            f'  -e API_KEY="$API_KEY" \\',
            f'  -e GPU="{gpu_env}" \\',
        ] + env_lines
        run_lines.append(f'  {IMAGE}:{tag}')
        run_block = '\n'.join(run_lines)

        start = f"""#!/usr/bin/env bash
set -euo pipefail
LOG="{log_file}"
mkdir -p "$(dirname "$LOG")"
docker rm -f {container} 2>/dev/null || true
API_KEY="$(cat "{key_file}")"
# Cards reach the container differently per vendor, and the image tag is
# family-specific too, so the check runs at start (the script is regenerated on
# every Start, but a card change then needs nothing else):
#   AMD     /dev/kfd + /dev/dri, with the video/render groups
#   NVIDIA  --gpus, which needs the NVIDIA Container Toolkit on the host
#           (docker info lists the nvidia runtime); driver 580+ for cuda13.
#   other   /dev/dri only (Intel/sycl)
# The GPU= numbering above follows the family chosen when this script was
# written: a box with both vendors keeps the ROCm build (and the host's own card
# numbers) unless STRATA_IMAGE_FAMILY says otherwise.
if [ -c /dev/kfd ]; then
  DEVICE_ARGS=(--device /dev/kfd --device /dev/dri)
elif command -v nvidia-smi >/dev/null 2>&1; then
  if ! docker info 2>/dev/null | grep -qi nvidia; then
    echo "NVIDIA cards need the NVIDIA Container Toolkit (package nvidia-container-toolkit): docker cannot see the card." >&2
    exit 1
  fi
  DEVICE_ARGS=(--gpus "device={gpu_spec}")
else
  DEVICE_ARGS=(--device /dev/dri)
fi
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
