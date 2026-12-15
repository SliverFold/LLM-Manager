"""Training presets + VRAM-fit estimates.

Presets are deliberately small: one honest QLoRA default, a higher-capacity
LoRA for models that fit in full precision, and a rank-32 QLoRA. All numbers
are starting points the user can override per run; the card shows what each
one changes. Estimates are footguns-away guardrails, not promises — the first
real run re-checks reality and the user can override a warning.
"""

PRESETS = {
    'qlora-r16': {
        'id': 'qlora-r16',
        'label': 'QLoRA · rank 16 (recommended)',
        'quant': '4bit', 'rank': 16, 'alpha': 32,
        'lr': 2e-4, 'epochs': 3, 'batch': 4, 'grad_accum': 4, 'seq': 1024,
        'note': '4-bit NF4 weights + bf16 LoRA math with an 8-bit optimizer '
                '(paged on NVIDIA, plain on Radeon — paged corrupts on RDNA): '
                'the smallest footprint that still learns well. Loops through your '
                'dataset 3x; rank 16 is the standard capacity for style/behavior tuning.',
    },
    'qlora-r32': {
        'id': 'qlora-r32',
        'label': 'QLoRA · rank 32 (more capacity)',
        'quant': '4bit', 'rank': 32, 'alpha': 64,
        'lr': 1e-4, 'epochs': 3, 'batch': 2, 'grad_accum': 8, 'seq': 1024,
        'note': 'Same 4-bit base, twice the LoRA width: adapts harder (more trainable '
                'params, a little more VRAM and disk), lower LR guards against overfit.',
    },
    'full-ft': {
        'id': 'full-ft',
        'label': 'Full fine-tune \u00b7 all weights',
        'quant': 'none', 'rank': 0, 'alpha': 0, 'full': True,
        'lr': 1e-5, 'epochs': 2, 'batch': 2, 'grad_accum': 8, 'seq': 1024,
        'note': 'Every weight trains \u2014 no adapter, output is a complete model. '
                'Needs roughly 5x the base weights in VRAM (weights + gradients + '
                'AdamW state): ~13 GB for a 1B model, ~75 GB for an 8B one. '
                'Realistic on a single big card up to ~4-6B; beyond that assume a '
                'multi-GPU or high-RAM rig and a long run.',
    },
    'lora-bf16': {
        'id': 'lora-bf16',
        'label': 'LoRA · 16-bit base (no quant)',
        'quant': 'none', 'rank': 16, 'alpha': 32,
        'lr': 1e-4, 'epochs': 3, 'batch': 2, 'grad_accum': 8, 'seq': 1024,
        'note': 'Full-precision weights: best gradient quality, but the whole model '
                'lives in VRAM — only fits small models (roughly 8-9B on 32 GB). '
                'Use when 4-bit training visibly underfits.',
    },
}


def preset(pid):
    return PRESETS.get(pid)


def estimate(model_gb, p, seq=None, batch=None, free_mb=None):
    """Rough VRAM need for a run. model_gb = size of the base weights on disk
    (bf16 safetensors). Returns None when inputs are missing."""
    if not model_gb or not p:
        return None
    seq = int(seq or p['seq'])
    batch = int(batch or p['batch'])
    # 4-bit NF4 packs bf16 weights to ~0.27 B/param; add bnb scale/metadata slack.
    w = model_gb * (0.31 if p['quant'] == '4bit' else 1.0)
    # activations scale with seq x batch; grad-checkpointing is assumed ON in
    # the run script, which keeps this term modest.
    act = 0.55 * batch * (seq / 1024.0)
    if p.get('full'):
        # every weight: bf16 master + bf16 grads + fp32 AdamW m/v (~4x weights)
        # + context/buffers. Optimizer stays 8-bit-paged in the run script.
        need_gb = w * 5.2 + act + 2.2
    else:
        # LoRA params + their 8-bit-paged Adam state + HIP/CUDA context + buffers
        opt = 1.2 + (0.9 if p['rank'] >= 32 else 0.4) + 1.6
        need_gb = w * 1.08 + act + opt
    out = {'model_gb': round(model_gb, 2), 'need_gb': round(need_gb, 1),
           'quant': p['quant'], 'seq': seq, 'batch': batch}
    if free_mb:
        free = free_mb / 1024.0
        out['free_gb'] = round(free, 1)
        ratio = need_gb / max(free, 0.1)
        out['fit'] = 'ok' if ratio <= 0.85 else ('warn' if ratio <= 1.0 else 'no')
        out['ratio'] = round(ratio, 2)
    return out
