"""Adapter library: folders under ~/train/adapters with adapter_config.json.

Any PEFT-style output (Unsloth, LLaMA-Factory, Axolotl) lands here and looks
the same: adapter_config.json + adapter_model.safetensors (+ tokenizer files).
P1 lists/inspects/deletes; P2 attaches them to services.
"""
import json
import time
from pathlib import Path

from .paths import ADAPTERS


def list_adapters():
    out = []
    try:
        dirs = sorted(ADAPTERS.iterdir(), key=lambda p: p.name)
    except OSError:
        return out
    for d in dirs:
        if not d.is_dir():
            continue
        cfg_p = d / 'adapter_config.json'
        if not cfg_p.exists():
            continue
        try:
            cfg = json.loads(cfg_p.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            cfg = {}
        try:
            size_mb = sum(f.stat().st_size for f in d.rglob('*') if f.is_file()) / 1024 ** 2
        except OSError:
            size_mb = 0
        meta = {}
        try:
            meta = json.loads((d / 'trainmeta.json').read_text(encoding='utf-8'))
        except (OSError, ValueError):
            pass
        out.append({'id': d.name, 'path': str(d),
                    'base_model': cfg.get('base_model_name_or_path') or meta.get('model'),
                    'rank': cfg.get('r'), 'alpha': cfg.get('lora_alpha'),
                    'size_mb': round(size_mb, 1),
                    'created': meta.get('created') or time.strftime('%Y-%m-%d', time.localtime(d.stat().st_mtime)),
                    'meta': meta})
    return out


def find(adapter_id):
    d = ADAPTERS / adapter_id
    if d.is_dir() and (d / 'adapter_config.json').exists():
        return d
    return None
