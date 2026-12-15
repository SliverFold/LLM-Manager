"""Hardware support matrix for the Training Center engines.

Badges on the card answer one question: will THIS engine train on THESE
GPUs? The matrix is sourced, not guessed (as of 2026-12):

  Unsloth      — official AMD support (AMD technical article, 2026): RDNA 4
                 (gfx1200/1201), RDNA 3.5 (gfx115x), RDNA 3, CDNA all Full;
                 RDNA 2 (gfx1030) Limited, Linux only. Known gfx1201 issues:
                 torch._grouped_mm null HIP kernel on ROCm <= 7.12 (upstream
                 guard, unsloth PR #7292), Qwen3.5 SFT recompile-limit bug,
                 some installer builds miss-map the R9700 name -> CPU torch.
  LLaMA-Factory— AMD official playbook for Radeon RDNA4 (gfx1201): works
                 with fp16 instead of bf16, plain AdamW (paged/8-bit paged
                 optimizers unreliable on consumer Radeon; RadeonForge
                 reports paged_adamw_* / adamw_bnb_8bit SILENTLY corrupt
                 training), math SDPA only (FlashAttention doesn't compile
                 for gfx1201), GPU-reset crashes during LF/Unsloth training
                 fixed in ROCm 10.1 (ROCm known-issues #7699).
  NVIDIA       — both engines fully supported (CUDA), no caveats.

run-config decisions that FOLLOW from this (fp16, adamw) live in runs.py.
"""
import re
import subprocess
import time

_gfx_at = 0.0
_gfx_found = []


def gfx_arches(ttl=120.0):
    """Lowercased gfx targets present on this machine (cheap, cached)."""
    global _gfx_at, _gfx_found
    now = time.time()
    if now - _gfx_at < ttl:
        return _gfx_found
    out = []
    try:
        r = subprocess.run(['rocm-smi', '--showhw'],
                           capture_output=True, text=True, timeout=6)
        txt = r.stdout or ''
        for m in re.finditer(r'gfx[0-9a-fA-F]+', txt):
            g = m.group(0).lower()
            if 'generic' not in g and g not in out:
                out.append(g)
    except (OSError, subprocess.SubprocessError):
        pass
    if not out:
        try:
            r = subprocess.run(['rocminfo'], capture_output=True, text=True, timeout=6)
            for m in re.finditer(r'gfx[0-9a-fA-F]+', r.stdout or ''):
                g = m.group(0).lower()
                if 'generic' not in g and g not in out:
                    out.append(g)
        except (OSError, subprocess.SubprocessError):
            pass
    _gfx_at = now
    _gfx_found = out
    return out


def _arch_of(gfx):
    """RDNA/CDNA family for a gfx target (same grouping as the install script)."""
    if not gfx:
        return None
    if gfx.startswith('gfx120'):
        return 'rdna4'
    if gfx.startswith('gfx115'):
        return 'rdna3.5'
    if gfx.startswith(('gfx110', 'gfx111', 'gfx112', 'gfx115')):
        return 'rdna3'
    if gfx.startswith(('gfx101', 'gfx103')):
        return 'rdna2'
    if gfx.startswith(('gfx90', 'gfx94', 'gfx95', 'gfx10', 'gfx11')):
        return 'cdna'
    return 'other'


# engine -> family -> (status, one-line note)
_SUPPORT = {
    'unsloth': {
        'cuda':   ('works', 'Official CUDA support.'),
        'rdna4':  ('works', 'Official AMD support: RDNA 4 is Full on Linux/Windows/WSL.'),
        'rdna3.5': ('works', 'Official AMD support: Strix Halo / RDNA 3.5 is Full.'),
        'rdna3':  ('works', 'Official AMD support: RDNA 3 is Full.'),
        'cdna':   ('works', 'Official AMD support: Instinct CDNA is Full (Linux).'),
        'rdna2':  ('limited', 'RDNA 2 support is Limited (Linux only, gfx1030).'),
        'other':  ('untested', 'This AMD architecture is not in the support list.'),
    },
    'llamafactory': {
        'cuda':   ('works', 'Official CUDA support.'),
        'rdna4':  ('works', 'AMD publishes an official LLaMA-Factory playbook for RDNA 4.'),
        'rdna3.5': ('works', 'Covered by AMD\u2019s Radeon LLaMA-Factory playbook (Strix Halo).'),
        'rdna3':  ('works', 'ROCm wheels exist; the AMD playbook covers this family.'),
        'cdna':   ('works', 'Fully supported on Instinct (ROCm).'),
        'rdna2':  ('untested', 'ROCm support on RDNA 2 is unofficial for training.'),
        'other':  ('untested', 'This AMD architecture is not in the support list.'),
    },
}

# per (engine, family) caveat lines shown in the badge tooltip
_CAVEATS = {
    ('unsloth', 'rdna4'): [
        'Keep the checkout updated: older builds mis-map the R9700 name to CPU torch, and ROCm \u2264 7.12 needs the grouped_mm guard.',
        'Paged/8-bit-paged optimizers are unreliable on Radeon \u2014 the Manager switches runs to adamw_8bit automatically.',
    ],
    ('unsloth', 'rdna3'): [
        'Paged/8-bit-paged optimizers are unreliable on Radeon \u2014 the Manager switches runs to adamw_8bit automatically.',
    ],
    ('llamafactory', 'rdna4'): [
        'fp16 is used instead of bf16 and plain AdamW instead of paged optimizers (applied automatically).',
        'FlashAttention is unavailable on gfx1201 \u2014 math SDPA is used; GPU-reset crashes are fixed on ROCm \u2265 10.1.',
    ],
    ('llamafactory', 'rdna3'): [
        'fp16 + plain AdamW are applied automatically on Radeon; FlashAttention unavailable.',
    ],
}

_STATUS_BADGE = {'works': 'emerald', 'limited': 'amber',
                 'untested': 'amber', 'none': 'red'}


def report(gpu_rows):
    """Verdicts per engine for this machine. gpu_rows come from the
    manager's get_gpu_info() (name/vendor/memory fields)."""
    vendors = {(g.get('vendor') or '').lower() for g in gpu_rows}
    families = set()
    arches = []
    if 'amd' in vendors:
        arches = gfx_arches()
        families = {_arch_of(g) for g in arches} - {None}
    if 'nvidia' in vendors:
        families.add('cuda')
    if not gpu_rows:
        families = {'none'}
    engines = {}
    for engine, table in _SUPPORT.items():
        fams = sorted(families or {'none'})
        worst = 'works'
        notes, caveats = [], []
        rank = {'works': 0, 'limited': 1, 'untested': 2, 'none': 3}
        for fam in fams:
            status, note = table.get(fam, ('none', 'No usable GPU detected.'))
            if rank[status] > rank[worst]:
                worst = status
            notes.append(note)
            caveats += _CAVEATS.get((engine, fam), [])
        engines[engine] = {'status': worst, 'badge': _STATUS_BADGE[worst],
                           'families': fams, 'arches': arches,
                           'note': notes[0] if notes else '',
                           'caveats': caveats}
    return {'gpus': [{'name': g.get('name'), 'vendor': g.get('vendor'),
                      'vram_mb': g.get('memory_total')} for g in gpu_rows],
            'arches': arches, 'engines': engines}
