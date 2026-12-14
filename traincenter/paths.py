"""Shared paths + small JSON-store helpers for the Training Center.

Data lives in ~/train (override with TRAINDIR), next to the tool homes the
manager already uses (~/unsloth, ~/ComfyUI-plain, ~/vllm-venv), so users can
browse their adapters/datasets without digging through app-data dirs.
"""
import json
import os
import re
import threading
from pathlib import Path

HOME = Path(os.environ.get('TRAINDIR') or (Path.home() / 'train')).expanduser()
DATASETS = HOME / 'datasets'
ADAPTERS = HOME / 'adapters'
RUNS = HOME / 'runs'
LOGS = HOME / 'logs'


def ensure_dirs():
    for d in (HOME, DATASETS, ADAPTERS, RUNS, LOGS):
        d.mkdir(parents=True, exist_ok=True)


_SLUG_RE = re.compile(r'[^a-z0-9._-]+')


def slugify(name: str) -> str:
    s = _SLUG_RE.sub('-', (name or '').strip().lower()).strip('-._')
    return s[:80] or 'item'


def unique_slug(store_dir: Path, name: str) -> str:
    base = slugify(name)
    cand, n = base, 2
    while (store_dir / cand).exists():
        cand = f'{base}-{n}'
        n += 1
    return cand


def read_json(path: Path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return default


def write_json(path: Path, data) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + '.tmp')
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding='utf-8')
    os.replace(tmp, p)


def tail_text(path, limit_bytes=200_000):
    """Last chunk of a log file as text (utf-8, errors replaced)."""
    try:
        with open(path, 'rb') as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - limit_bytes))
            if size > limit_bytes:
                # drop a partial first line
                f.readline()
            return f.read().decode('utf-8', errors='replace')
    except OSError:
        return ''
