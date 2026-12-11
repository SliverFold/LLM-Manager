"""Run persistence: ~/logs/benchcenter/<run id>.json (+ .progress.json, .log,
.cancel). Older benchmark archives (GuideLLM reports in ~/logs/benchmarks,
basalt-bench runs in ~/logs/basalt-bench) are listed read-only next to the
new runs; their files are never modified or moved."""
import csv
import io
import json
import os
import re
import time
from pathlib import Path

from . import schema

_ID = re.compile(r'^[A-Za-z0-9_.-]{1,120}$')


def root():
    d = Path(os.environ.get('BENCHCENTER_DIR') or (Path.home() / 'logs' / 'benchcenter'))
    d.mkdir(parents=True, exist_ok=True)
    return d


def valid_id(rid):
    return bool(_ID.match(str(rid or ''))) and '..' not in str(rid)


def run_path(rid):
    if not valid_id(rid):
        raise ValueError('bad run id')
    return root() / f'{rid}.json'


def progress_path(rid):
    return root() / f'{rid}.progress.json'


def log_path(rid):
    return root() / f'{rid}.log'


def cancel_path(rid):
    return root() / f'{rid}.cancel'


def write_json_atomic(path, data):
    path = Path(path)
    tmp = path.with_name(path.name + f'.tmp{os.getpid()}')
    tmp.write_text(json.dumps(data, indent=1, default=str), encoding='utf-8')
    for _ in range(20):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:  # Windows: a reader has the file open for a moment
            time.sleep(0.05)
    os.replace(tmp, path)


def save_run(rec):
    write_json_atomic(run_path(rec['id']), rec)


def load_run(rid):
    try:
        return schema.migrate(json.loads(run_path(rid).read_text(encoding='utf-8')))
    except (OSError, ValueError):
        return None


def load_progress(rid):
    try:
        return json.loads(progress_path(rid).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


def _summary(rec):
    t = rec.get('target') or {}
    env = rec.get('environment') or {}
    return {
        'id': rec.get('id'), 'name': rec.get('name'), 'kind': rec.get('kind'),
        'preset': rec.get('preset'), 'status': rec.get('status'),
        'created': rec.get('created'), 'finished': rec.get('finished'),
        'tags': rec.get('tags') or [], 'favorite': bool(rec.get('favorite')),
        'target': {k: t.get(k) for k in ('id', 'name', 'backend', 'model')},
        'backend_version': ((env.get('backend') or {}).get('version')),
        'model_fingerprint': ((env.get('model') or {}).get('fingerprint')),
        'hardware_fingerprint': env.get('hardware_fingerprint'),
        'configs': len(rec.get('configs') or []),
        'recommendations': len(rec.get('recommendations') or []),
        'headline': schema.headline(rec),
        'legacy': rec.get('legacy'),
    }


def list_runs(q=None, tag=None, favorite=None, backend=None, status=None,
              sort='created', desc=True, include_legacy=True, limit=500):
    rows = []
    for f in root().glob('*.json'):
        if f.name.endswith('.progress.json'):
            continue
        try:
            rec = schema.migrate(json.loads(f.read_text(encoding='utf-8')))
        except (OSError, ValueError):
            continue
        if isinstance(rec, dict) and rec.get('id'):
            rows.append(_summary(rec))
    if include_legacy:
        rows += legacy_runs()
    ql = (q or '').lower().strip()

    def keep(r):
        if ql and ql not in json.dumps([r.get('name'), r.get('target'), r.get('tags'),
                                        r.get('preset')]).lower():
            return False
        if tag and tag not in (r.get('tags') or []):
            return False
        if favorite is not None and bool(r.get('favorite')) != favorite:
            return False
        if backend and (r.get('target') or {}).get('backend') != backend:
            return False
        if status and r.get('status') != status:
            return False
        return True

    rows = [r for r in rows if keep(r)]

    def key(r):
        if sort in (schema.SUMMARY_KEYS):
            v = (r.get('headline') or {}).get(sort)
            return (v is None, v if v is not None else 0)
        v = r.get(sort)
        return (v is None, v if v is not None else '')

    rows.sort(key=key, reverse=False)
    if desc:
        # keep "missing values last" regardless of direction
        present = [r for r in rows if not key(r)[0]]
        missing = [r for r in rows if key(r)[0]]
        rows = list(reversed(present)) + missing
    return rows[:limit]


def update_meta(rid, name=None, tags=None, favorite=None):
    rec = load_run(rid)
    if not rec:
        return None
    if name is not None:
        rec['name'] = str(name)[:200]
    if tags is not None:
        rec['tags'] = sorted({str(t)[:40] for t in tags if str(t).strip()})[:20]
    if favorite is not None:
        rec['favorite'] = bool(favorite)
    save_run(rec)
    return _summary(rec)


def delete_runs(ids):
    """Delete the selected runs' files (record, progress, log). Legacy
    archives are not touched. Returns the ids actually deleted."""
    gone = []
    for rid in ids or []:
        if not valid_id(rid) or str(rid).startswith('legacy'):
            continue
        hit = False
        for p in (run_path(rid), progress_path(rid), log_path(rid), cancel_path(rid)):
            try:
                p.unlink()
                hit = True
            except OSError:
                pass
        if hit:
            gone.append(rid)
    return gone


CSV_COLUMNS = ('run_id', 'run_name', 'config_id', 'config_label', 'origin', 'status',
               'params') + schema.SUMMARY_KEYS


def export_csv(rec):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(CSV_COLUMNS)
    for c in rec.get('configs') or []:
        s = c.get('summary') or {}
        w.writerow([rec.get('id'), rec.get('name'), c.get('id'), c.get('label'), c.get('origin'),
                    c.get('status'), json.dumps(c.get('params') or {}, sort_keys=True)]
                   + ['' if s.get(k) is None else s.get(k) for k in schema.SUMMARY_KEYS])
    return buf.getvalue()


# ---------------------------------------------------------------- legacy archives

def _legacy_dirs():
    home = Path(os.environ.get('BENCHCENTER_LEGACY_HOME') or Path.home())
    return home / 'logs' / 'benchmarks', home / 'logs' / 'basalt-bench'


def legacy_runs(limit=200):
    """Old GuideLLM and basalt-bench results as read-only history rows."""
    rows = []
    gdir, bdir = _legacy_dirs()
    if gdir.is_dir():
        for f in sorted(gdir.glob('*.json'), reverse=True)[:limit]:
            try:
                raw = json.loads(f.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
            kind = 'intel' if raw.get('kind') == 'intel' else 'guidellm'
            svc = f.stem.rsplit('_', 2)[0]
            rows.append({
                'id': f'legacy-{kind}-{f.stem}', 'name': f'{kind} · {svc}', 'kind': 'legacy',
                'preset': kind, 'status': 'done', 'created': f.stat().st_mtime, 'finished': f.stat().st_mtime,
                'tags': [], 'favorite': False,
                'target': {'id': f'service:{svc}', 'name': svc, 'backend': None, 'model': None},
                'configs': 0, 'recommendations': 0, 'headline': {k: None for k in schema.SUMMARY_KEYS},
                'legacy': {'source': kind, 'file': str(f)},
            })
    if bdir.is_dir():
        for f in sorted(bdir.glob('*.json'), reverse=True)[:limit]:
            try:
                raw = json.loads(f.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
            h = {k: None for k in schema.SUMMARY_KEYS}
            h['decode_tps'] = ((raw.get('summary') or {}).get('decode_tps'))
            rows.append({
                'id': f'legacy-basalt-{f.stem}', 'name': f'basalt-bench · {raw.get("model")}',
                'kind': 'legacy', 'preset': raw.get('suite'), 'status': raw.get('status') or 'done',
                'created': raw.get('started') or f.stat().st_mtime, 'finished': None,
                'tags': [], 'favorite': False,
                'target': {'id': 'media:basalt', 'name': raw.get('model'), 'backend': 'basalt',
                           'model': raw.get('model')},
                'configs': 1, 'recommendations': 0, 'headline': h,
                'legacy': {'source': 'basalt-bench', 'file': str(f), 'options': raw.get('options')},
            })
    return rows
