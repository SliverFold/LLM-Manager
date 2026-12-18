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
import time
import urllib.error
import urllib.request
import secrets
from pathlib import Path
from .base import (Loader, _run, expand, load_platform_config, service_key_file,
                   write_scripts, which)
from .hardware import host_profile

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
# 0.2.27 is the newest release published for every family (checked against the
# GHCR tag list; 0.2.26 skipped gfx120x); a 'latest-<family>' tag also exists
# for each. 0.2.27 adds the Qwen4-35B-A3B family (its strata-q4-lite engine +
# the Compact/Balanced/Ultra .strata packs and Unsloth GGUF builds).
IMAGE_VERSION = '0.2.27'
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
# VRAM held back per card (--vram-reserve-mib) for the desktop, driver and
# whatever else shares the card. The 0.1.73 HIP auto-sizing claims the whole
# card, which starves the desktop; 1.5 GiB/card is the standing default on this
# host. Always baked into STRATA_SET — an empty param means "the default", not
# "0"; a card setting can raise or lower it, but there is no auto for this one.
VRAM_RESERVE_DEFAULT_MIB = 1536
# Families whose DFlash2 drafter is a separate pack the image only fetches when
# it is NAMED: entrypoint.sh is explicit that "auto uses one that is already in
# /data and never downloads at a start, mtp / dflash2 name it and fetch it
# once". A fresh service left at auto therefore booted with NO drafter at all
# (the slow-card incident). So 'auto' resolves to dflash2 on these families,
# which downloads it once on first start (verified per family with
# `strata drafting plan --family X --model Y`). hy4-flash carries DFly2 inside
# the model file, inkling-2-mini downloads dflash2 beside the pack at setup,
# and the qwen4/qwen36/ornith packs ship MTP layers their auto does find —
# those families keep passing auto through.
DFLASH2_FAMILIES = ('qwen', 'swift', 'coder', 'unsloth', 'gyro', 'nvfp4')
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
    # Qwen4-35B-A3B (newest family — needs image 0.2.27+): Strata's own
    # .strata v1.2 packs (Compact/Balanced/Ultra) plus Unsloth GGUF builds.
    # Sizes are the container's own download math (model + PLE table + MTP +
    # Loop + engine): verified Compact probe reported 33.6 GB.
    # VRAM: Compact: 12-16 GB cards; Balanced: 24 GB; Ultra: 32 GB+.
    'Qwen4-35B-A3B Compact (Strata)': {'family': 'qwen4-35b-a3b', 'model': 'Compact', 'size': '~34 GB', 'bits': 'Strata v1.2', 'repo': 'strata-engine/Qwen4-35B-A3B-Strata'},
    'Qwen4-35B-A3B Balanced (Strata)': {'family': 'qwen4-35b-a3b', 'model': 'Balanced', 'size': '~45 GB', 'bits': 'Strata v1.2', 'repo': 'strata-engine/Qwen4-35B-A3B-Strata'},
    'Qwen4-35B-A3B Ultra (Strata)': {'family': 'qwen4-35b-a3b', 'model': 'Ultra', 'size': '~50 GB', 'bits': 'Strata v1.2', 'repo': 'strata-engine/Qwen4-35B-A3B-Strata'},
    'Qwen4-35B-A3B UD-Q4_K_XL (Unsloth)': {'family': 'qwen4-35b-a3b', 'model': 'UD-Q4_K_XL', 'size': '~38 GB', 'bits': '4-bit Unsloth GGUF', 'repo': 'strata-engine/Qwen4-35B-A3B-Strata'},
    'Qwen4-35B-A3B UD-IQ4_XS (Unsloth)': {'family': 'qwen4-35b-a3b', 'model': 'UD-IQ4_XS', 'size': '~34 GB', 'bits': '4-bit Unsloth GGUF', 'repo': 'strata-engine/Qwen4-35B-A3B-Strata'},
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


def tag_key(tag):
    """Sort key for a Strata tag: '0.2.28-rocm-gfx120x' -> (0, 2, 28).

    Non-numeric tags ('latest-<family>') sort below every release, so a pin
    comparison never mistakes them for an upgrade.
    """
    m = re.match(r'^(\d+)\.(\d+)\.(\d+)', tag or '')
    return tuple(int(x) for x in m.groups()) if m else (0, 0, 0)


def installed_tags():
    r = _run(['docker', 'images', IMAGE, '--format', '{{.Tag}}'], timeout=10)
    return [t.strip() for t in ((r.stdout or '').splitlines() if r else []) if t.strip()]


def image_tag():
    """Image tag to run here: newest image pulled for this computer's family.

    The IMAGE_VERSION pin is a floor, not the answer: the Update flow pulls a new
    image, and a card that kept starting the pinned tag would run an engine the
    Update button has already replaced (installed image and started image drift
    apart, and the newer image's fixes never reach the service). When nothing is
    pulled for the family yet, start the pinned tag and let Docker pull it.

    When the family cannot be told (no rocminfo, no nvidia-smi), fall back to the
    newest Strata image already pulled for this vendor: it demonstrably runs on
    this machine, which beats guessing a family that fails the engine check.
    """
    fam = host_family()
    tags = installed_tags()
    if fam:
        mine = [t for t in tags
                if family_of_tag(t) == fam and tag_key(t) >= tag_key(IMAGE_VERSION)]
        if mine:
            return sorted(mine, key=tag_key, reverse=True)[0]
        return f'{IMAGE_VERSION}-{fam}'
    backend = host_backend()
    cands = [t for t in tags
             if family_of_tag(t) and (not backend or family_backend(family_of_tag(t)) == backend)]
    cands.sort(key=tag_key, reverse=True)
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
# The measuring lives in loaders/hardware.py, which every hardware claim in the
# manager reads from. This only reshapes it into the four numbers the model list
# labels against, and keeps the fail-closed rule: when a card's memory could not
# be read, `checked` is False and NO pack gets labelled too big.


def host_capacity():
    """{'checked', 'ram_gb', 'vram_gb', 'capacity_gb', 'cards', 'method'} for
    this machine, from the shared profile in loaders/hardware.py."""
    p = host_profile()
    return {'checked': p['checked'], 'ram_gb': p['ram_gb'], 'vram_gb': p['vram_gb'],
            'capacity_gb': p['capacity_gb'], 'cards': len(p['cards']), 'method': p['method']}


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


# Model file suffixes Strata's MODEL_PATH accepts directly inside its folder.
_MODEL_SUFFIXES = ('.gguf', '.strata', '.safetensors')


def host_model_dir(model):
    """The host folder holding a catalog pack the Strata app already downloaded,
    or None. Returns {'dir': path, 'mount': container path} only when it is safe
    to point a container at it: every file present, each one sha-verified by the
    app's own <file>.done marker, all of them in ONE folder (MODEL_PATH wants the
    folder holding the shards), and no other model's files sharing that folder —
    the engine would otherwise be handed an ambiguous pile of shards.

    Why this exists: the app keeps its downloads in <data_dir>/Models, while a
    container only looks in its own /data volume, so a service for a pack the
    manager itself reports as "on disk, verified" quietly started downloading
    84.5 GB again and sat there for half an hour with nothing moving on the
    cards. Mounting the folder read-only and naming it with MODEL_PATH is the
    image's documented answer (docs/DOCKER.md, "Files you already have"), whose
    outcome line is "Nothing was downloaded"."""
    cfg = STRATA_MODELS.get(model)
    if not cfg:
        return None
    models_dir, maps = local_layout()
    info = (maps or {}).get(f'{cfg["family"]}/{cfg["model"]}')
    files = (info or {}).get('files') or []
    if not models_dir or not files:
        return None
    expected, folders = [], set()
    for rel in files:
        f = models_dir / rel
        if not f.is_file() or f.suffix.lower() not in _MODEL_SUFFIXES:
            return None
        if not Path(str(f) + '.done').exists():
            return None
        expected.append(f)
        folders.add(f.parent)
    if len(folders) != 1:
        return None
    folder = folders.pop()
    try:
        neighbours = [x for x in folder.iterdir()
                      if x.suffix.lower() in _MODEL_SUFFIXES and x not in expected]
    except OSError:
        return None
    if neighbours:
        return None
    name = re.sub(r'[^A-Za-z0-9._-]', '-', folder.name) or 'model'
    return {'dir': str(folder), 'mount': f'/host-models/{name}'}


# What the image prints while a service is still coming up. A running Strata
# container can spend tens of minutes on model files before anything answers on
# its port, and the card said "running" the whole time — indistinguishable from
# a hang, which is exactly what a "why won't it load" report turns out to be.
# The log already says what is happening; these patterns turn that line back
# into a number the card can show. Ordered: first match wins.
def _is_serving(port):
    """True when the service's OpenAI endpoint answers. Any HTTP status counts
    (a 404 still means a server is there); a refused connection, a reset from
    docker's port proxy, or a timeout means nothing is serving yet."""
    try:
        req = urllib.request.Request(
            f'http://127.0.0.1:{int(port)}/v1/models',
            headers={'User-Agent': 'vllm-model-manager'})
        with urllib.request.urlopen(req, timeout=1.5) as r:
            return 200 <= r.status < 600
    except urllib.error.HTTPError:
        return True
    except (OSError, ValueError, urllib.error.URLError):
        return False


_PHASE_PATTERNS = (
    ('verifying', re.compile(r'(?:The model files are on this computer; checking them'
                             r'|Checking that the model files are complete[^:]*)'
                             r': (\d+(?:\.\d+)?) of (\d+(?:\.\d+)?) GB')),
    ('files', re.compile(r'(?:Getting|Downloading) the model files: '
                         r'(\d+(?:\.\d+)?) of (\d+(?:\.\d+)?) GB')),
    ('extra', re.compile(r'Downloading the (?:picture reader|draft layer)[^:]*?: '
                         r'(\d+(?:\.\d+)?) of (\d+(?:\.\d+)?) GB')),
    ('net', re.compile(r'Waiting for \S+ to answer \((\d+) s so far\)')),
    # Strata measures and re-tunes the preset for these cards before it ever
    # starts the engine: it loads the model, drops it, tries new settings, and
    # only then serves. The pass is once per preset (TUNE=quick says up to 20
    # minutes), and without it here the card shows a bare "running" while VRAM
    # climbs and falls — which reads exactly like a hang, and cost two Stops on
    # this machine before the engine had a chance to come up.
    ('tuning', re.compile(r'(?:Tuning for the best speed|Measuring your current settings'
                          r'|Trying settings that need no restart|Trying: )')),
    ('preparing', re.compile(r'Preparing (?:the draft layer|the model data)[^(]*'
                             r'\(still working, (\d+) min so far\)')),
)

# A phase line this old says nothing about the present (the container may be
# loading weights or be stuck) — better to show no phase than a stale one.
_PHASE_FRESH_S = 300
# A tuning round is silent while it measures: the log here sat empty for nearly
# two minutes between lines, and a round can run longer. The caller only asks
# about containers docker reports as running, so the wider window cannot dress
# up a dead one as still working.
_PHASE_TUNE_FRESH_S = 1800


def prepare_phase(log_file, port):
    """The phase a running Strata container is in before it can serve, read from
    its own log tail: {'kind': 'verifying' | 'files' | 'extra' | 'net' |
    'tuning' | 'preparing', 'have_gb', 'total_gb', 'seconds', 'minutes'} — or
    None when there is nothing honest to say: the port already answers, the log
    went quiet, or nothing matches. Read-only; never starts or stops anything."""
    try:
        path = Path(log_file)
        size = path.stat().st_size
        age = time.time() - path.stat().st_mtime
        with path.open('rb') as fh:
            fh.seek(max(0, size - 8192))
            tail = fh.read().decode('utf-8', 'replace')
    except (OSError, ValueError):
        return None
    # Answering on the API is the end of any preparing phase, no matter what the
    # last log line was. A TCP connect is NOT the test: docker binds the published
    # port as soon as the container exists, so it accepts while the engine is still
    # loading and the phase would vanish at exactly the wrong moment.
    if _is_serving(port):
        return None
    for line in reversed(tail.splitlines()):
        line = line.strip()
        if not line:
            continue
        for kind, rx in _PHASE_PATTERNS:
            m = rx.search(line)
            if not m:
                continue
            if age > (_PHASE_TUNE_FRESH_S if kind == 'tuning' else _PHASE_FRESH_S):
                return None
            out = {'kind': kind}
            if kind == 'net':
                out['seconds'] = int(m.group(1))
            elif kind == 'preparing':
                out['minutes'] = int(m.group(1))
            elif kind != 'tuning':
                out['have_gb'] = float(m.group(1))
                out['total_gb'] = float(m.group(2))
            return out
        # Only the LAST phase line counts; anything else in the tail (a token
        # count, an error) means the phase changed and the card says nothing.
        return None
    return None


class StrataLoader(Loader):
    key = 'strata'
    default_port = 8080
    name = 'Strata'
    requires_model = True
    # Flags/Options arms. Everything the Strata entrypoint tunes at launch
    # that the card does NOT already expose as a control (context slider, KV
    # select, parallel select, draft select, tune select, the RAM-budget
    # sliders all exist as params - no arm repeats them). SET names ride in
    # STRATA_SET via 'fields' (see build_service); unknown SET names only
    # produce an engine warning, never a failed start.
    perf_presets = [
        {'id': 'low-ram', 'label': 'Low-RAM mode', 'risk': 'safe',
         'note': 'Engine keeps less of the model resident in system RAM (smaller expert arena) - try when the box is short on free RAM or swaps while this service runs.',
         'fields': [('low-ram', 1)]},
        {'id': 'experts-from-file', 'label': 'Experts from file (no RAM arena)', 'risk': 'safe',
         'note': 'Skip the RAM expert arena entirely (engine --mmap-experts): the file tier serves experts with its own page-locked hot complement (measured 91-95% expert-cache hit, 0 decode file reads). Deliberate fallback for 0.1.73 HIP: when the arena DOES fit, the serve path stalls at slot-lending and the watchdog loops; the accidental "RAM 1 GiB short" run that fell back to this path is the only one that loaded.',
         'fields': [('mmap-experts', 1)]},
        {'id': 'kv-streaming', 'label': 'KV streaming to RAM', 'cpu_mode': 'hybrid', 'risk': 'experimental',
         'note': 'Stream KV-cache cells to system RAM instead of keeping them all in VRAM - longer context or more parallel streams at a decode-speed cost; needs free RAM.',
         'fields': [('kv-streaming', 1)]},
        {'id': 'draft-off', 'label': 'Drafting off', 'risk': 'safe',
         'note': 'Force the speculative draft layer off even when the image would fetch/use one - A/B decode stability, or free its VRAM for the KV cache.',
         'env': {'DRAFTING': 'off'}},
        {'id': 'tune-thorough', 'label': 'Thorough tune', 'risk': 'safe',
         'note': 'Let the image search harder for the best per-card preset (more measurement passes, slower first start) - try after a card change when speed looks off.',
         'env': {'TUNE': 'thorough'}},
    ]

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
            # Newest first, so the version shown on the card is the tag
            # image_tag() will actually start (docker lists in pull order).
            cur = sorted(mine or tags, key=tag_key, reverse=True)[0]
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
        log_file = os.path.expanduser(f'~/logs/strata_{key}.log')
        os.makedirs(os.path.dirname(log_file), exist_ok=True)

        # Per-service API key: written once at generation time (the start script
        # reads it), so the key survives container recreation and can be used by
        # clients (Hermes, strata connect, the manager's chat page). Re-generation
        # (changed params) must keep the existing key — clients already use it.
        # The file lives in the SHARED config tree, not next to the code: the
        # installed Manager and the AppImage are different code trees, and when
        # each kept its own key file the same card started with one key while
        # Hermes was configured with the other — chats died with HTTP 401.
        key_file = service_key_file('strata', key)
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
        # The image's unset default is NOT "on" — it is its own auto rule, and its
        # GPU reader wants a >=24 GB card (docs/strata-plan.md), so on a split-card
        # host auto resolves to off. "on" therefore has to travel to the container
        # like every other value; only an explicit 'auto' defers to the image.
        if vision != 'auto':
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
        # engine's own setup output). The image's own auto NEVER downloads a
        # drafter (see DFLASH2_FAMILIES), so auto resolves to the named drafter
        # on families that have one — naming it fetches it exactly once. The
        # resolved value is what echoes into default_params, so the card shows
        # the flag that is really in the container, not the word "auto".
        drafting = params.get('drafting') or 'auto'
        if drafting == 'auto' and cfg['family'] in DFLASH2_FAMILIES:
            drafting = 'dflash2'
        if drafting != 'auto':
            env_lines.append(f'      -e DRAFTING="{drafting}" \\')
        tune = params.get('tune') or TUNE_DEFAULT
        if tune != 'auto':
            env_lines.append(f'      -e TUNE="{tune}" \\')
        # CPU/RAM offload budget — see STRATA_SET_FLAGS: the only way these reach
        # the engine, since the entrypoint ignores the direct env names.
        set_vals = {pname: _num(params.get(pname)) for _flag, pname in STRATA_SET_FLAGS}
        # The 1.5 GiB/card floor is the standing default: empty/0 on the card
        # means "use the default", and the resolved number echoes into
        # default_params so the card shows what the container actually gets.
        if set_vals['vram_reserve_mib'] is None:
            set_vals['vram_reserve_mib'] = VRAM_RESERVE_DEFAULT_MIB
        # Per-card floors (vram_reserve_cards, aligned with the picked gpus):
        # the engine has ONE --vram-reserve-mib for every card, so the smallest
        # target becomes that flag and each card wanting more gets the
        # DIFFERENCE claimed by scripts/strata_reserve_hold before the engine
        # measures free VRAM — it sizes the expert cache around what is free at
        # load ("the VRAM reserve was lowered ... so the expert cache fits"),
        # so a pre-claimed block lands as an extra floor on that card only.
        per_card = params.get('vram_reserve_cards')
        hold_pairs = []
        if isinstance(per_card, (list, tuple)) and per_card:
            base_mib = set_vals['vram_reserve_mib']
            targets = [(v if isinstance(v, int) and v > 0 else base_mib)
                       for v in per_card[:len(gpus)]]
            floor_mib = min([base_mib] + targets)
            set_vals['vram_reserve_mib'] = floor_mib
            hold_pairs = [f'{gpus[i]}:{tgt - floor_mib}'
                          for i, tgt in enumerate(targets) if tgt > floor_mib]
        set_items = [f'{flag}={set_vals[pname]}'
                     for flag, pname in STRATA_SET_FLAGS if set_vals[pname]]
        if set_items:
            env_lines.append('      -e STRATA_SET="' + ' '.join(set_items) + '" \\')
        # Flags/Options arms: the Strata entrypoint builds the serve command
        # itself, so arms travel the only two ways it listens - container env
        # and SET names carried inside STRATA_SET. Arms put SET names in
        # 'fields' (e.g. {'low-ram': 1}); they merge into the SAME STRATA_SET
        # line (arm wins over the card's param value) so a second -e can never
        # clobber the first. Unknown SET names only warn, never fail the start.
        _vendor = 'nvidia' if nvidia else (
            'amd' if (fam or '').startswith('rocm') else 'intel')
        _p_entries, _p_ids = self.perf_entries(params, _vendor)
        _p_args, _p_env, _p_fields = self.perf_merge(_p_entries)
        for _flag, _val in (_p_fields or []):
            set_items = [s for s in set_items if not s.startswith(_flag + '=')]
            set_items.append(f'{_flag}={_val}')
        if set_items and not any('STRATA_SET' in l for l in env_lines):
            env_lines.append('      -e STRATA_SET="' + ' '.join(set_items) + '" \\')
        elif set_items:
            env_lines[-1] = ('      -e STRATA_SET="' + ' '.join(set_items) + '" \\')
        for _k, _v in (_p_env or {}).items():
            env_lines.append(f'      -e {_k}="{_v}" \\')
        host_pack = host_model_dir(model)
        # Build the docker run lines as a list: every line except the last ends
        # with a continuation backslash (a blank line after a backslash would
        # terminate the command and drop the image argument).
        # Stop grace lives in one place so the two places that need it agree.
        # app.py runs the stop script with subprocess.run(timeout=90) and then
        # polls `docker ps` for up to 120 s more; a grace longer than that 90 s
        # budget (it used to be 120) means Python kills the `docker stop` client
        # while the container is still draining. The card then reports "Stop
        # timed out: container is still alive after 2 minutes" although the
        # container was shutting down, the stop log tail is orphaned, and the
        # next Start has to log "A server of this preset stopped earlier and was
        # never cleared; clearing it before the start". 60 s is what radiance
        # uses and fits inside the budget with room for the teardown itself.
        stop_grace = 60
        run_lines = [
            f'docker run -d --name {container} \\',
            f'  "${{DEVICE_ARGS[@]}}" \\',
            f'  "${{GROUP_ARGS[@]}}" \\',
            f'  -p 127.0.0.1:{port}:8080 \\',
            f'  --ulimit memlock=-1:-1 --shm-size 2g --stop-timeout {stop_grace} \\',
            f'  -v {volume}:/data \\',
            # A pack the app already downloaded and verified gets mounted, not
            # fetched again (host_model_dir): read-only, with MODEL_PATH naming
            # the folder that holds its shards.
            *([f'  -v "{host_pack["dir"]}:{host_pack["mount"]}:ro" \\',
               f'  -e MODEL_PATH="{host_pack["mount"]}" \\'] if host_pack else []),
            f'  -e FAMILY={cfg["family"]} \\',
            f'  -e MODEL={cfg["model"]} \\',
            f'  -e API_KEY="$API_KEY" \\',
            f'  -e GPU="{gpu_env}" \\',
        ] + env_lines
        # Bigger per-card floors ride in as claimed VRAM: the shim starts
        # scripts/strata_reserve_hold, waits for it to grab the difference,
        # then hands over to the image's own ENTRYPOINT (tini + entrypoint.sh,
        # CMD args passed through). AMD images only — the holder is a HIP
        # binary, and NVIDIA containers renumber the cards inside anyway.
        if hold_pairs and _vendor == 'amd':
            mgr_scripts = os.path.normpath(os.path.join(
                os.path.dirname(os.path.abspath(__file__)), os.pardir, 'scripts'))
            run_lines.append(f'  -e STRATA_RESERVE_HOLD="{",".join(hold_pairs)}" \\')
            run_lines.append(f'  -v "{mgr_scripts}":/opt/llm-mgr:ro \\')
            run_lines.append('  --entrypoint /opt/llm-mgr/strata_hold_entry.sh \\')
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
# When this pack is already on the box (downloaded and sha-verified by the Strata
# app) its folder is mounted read-only and named with MODEL_PATH, so the container
# uses the files you have instead of downloading tens of GB again into this volume.
# A pack you have never downloaded is left alone: the image fetches it into /data
# exactly as before.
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
docker stop --time {stop_grace} {container} 2>/dev/null || true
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
                # The per-card list is stored verbatim (the card's inputs show
                # the targets, not the computed hold differences).
                'vram_reserve_cards': (list(per_card)[:len(gpus)]
                                       if isinstance(per_card, (list, tuple)) and per_card else None),
            },
        }
        return {'service': service, 'start_script': start_path, 'stop_script': stop_path}
