"""The older benchmark runners (GuideLLM, Brains/Tools/LiveBench, basalt-bench)
started from the Benchmark Center as adapter suites.

Nothing is re-implemented: the Center calls the manager's existing endpoints
(/api/benchmarks/run, /api/basalt/bench), so the same installer job runs and
writes the same archive file, and everything that reads those archives keeps
working. The Center only

- writes a native run record that points `legacy.file` at the archive (the
  history then lists that file once, as this record, not twice),
- follows the job: progress file, stage = last log line, cancel,
- when the job ends, parses the archive with legacy.py into the record's
  summary (same units as the legacy rows: see legacy.py)."""
import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import legacy, schema, store

# suite -> how to start it. 'target' is the Center target kind it applies to,
# 'source' the archive type legacy.py parses.
SUITES = {
    'guidellm-quick': {'target': 'service', 'source': 'guidellm', 'suite': 'quick', 'label': 'GuideLLM quick'},
    'guidellm-full': {'target': 'service', 'source': 'guidellm', 'suite': 'full', 'label': 'GuideLLM full'},
    'brains': {'target': 'service', 'source': 'intel', 'suite': 'brains', 'label': 'Brains'},
    'tools': {'target': 'service', 'source': 'intel', 'suite': 'tools', 'label': 'Tools'},
    'livebench': {'target': 'service', 'source': 'intel', 'suite': 'livebench', 'label': 'LiveBench'},
    'basalt-quick': {'target': 'basalt', 'source': 'basalt', 'suite': 'quick', 'label': 'basalt-bench quick'},
    'basalt-full': {'target': 'basalt', 'source': 'basalt', 'suite': 'full', 'label': 'basalt-bench full'},
}
POLL_S = 2.0


def suites_for(t):
    """Suite names that apply to a Center target."""
    kind = 'basalt' if str(t.get('id') or '').startswith('media:basalt:') else (
        'service' if t.get('kind') == 'service' else None)
    return [k for k, s in SUITES.items() if s['target'] == kind]


def _post(manager_url, path, body, timeout=60):
    """POST to the manager; returns (status, json). Replaced in tests."""
    req = urllib.request.Request(manager_url + path, data=json.dumps(body).encode(),
                                 headers={'Content-Type': 'application/json'}, method='POST')
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b'{}')
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b'{}')
        except ValueError:
            return e.code, {'message': str(e)}
    except (OSError, ValueError) as e:
        return 0, {'message': f'manager not reachable: {e}'}


def start(t, suite, manager_url, installer, name=None):
    """Start a legacy suite for target t. Returns (record, error)."""
    spec = SUITES.get(suite)
    if not spec or suite not in suites_for(t):
        return None, f'suite {suite!r} does not apply to {t.get("name")}'
    if spec['target'] == 'service':
        if not t.get('running'):
            return None, f'{t["name"]} is not running: start it first'
        code, d = _post(manager_url, '/api/benchmarks/run',
                        {'service_key': t['service_key'], 'suite': spec['suite']})
    else:
        if t.get('running'):
            return None, 'Basalt is running: stop it first, basalt-bench needs the GPU to itself'
        code, d = _post(manager_url, '/api/basalt/bench',
                        {'model': t['model_slug'], 'suite': spec['suite'], 'gpu': t.get('gpu') or 0})
    if code != 200 or not d.get('success') or not d.get('job'):
        return None, d.get('message') or f'the manager refused the {spec["label"]} run (HTTP {code})'
    job_id = d['job']
    out_file = d.get('out_file')
    if not out_file and spec['source'] == 'basalt':
        stem = ((installer.JOBS.get(job_id) or {}).get('result')) if installer else None
        out_file = str(legacy.dirs()[1] / f'{stem}.json') if stem else None

    rec = schema.new_run('legacy-suite', suite, t, {'suite': suite}, name=name or f'{spec["label"]} · {t["name"]}')
    rec.update({'status': 'running', 'started': time.time(), 'job_id': job_id,
                'legacy': {'source': 'basalt-bench' if spec['source'] == 'basalt' else spec['source'],
                           'suite': suite, 'file': out_file, 'job': job_id}})
    store.save_run(rec)
    store.write_json_atomic(store.progress_path(rec['id']), {
        'run_id': rec['id'], 'status': 'running', 'stage': f'{spec["label"]}: starting', 'phase': None,
        'done': 0, 'total': 0, 'percent': None, 'counts': {'passed': 0, 'failed': 0, 'skipped': 0},
        'pid': None, 'pid_create_time': None, 'started': time.time(), 'kind': 'legacy-suite',
        'target': t.get('name'), 'job_id': job_id, 'updated': time.time()})
    return rec, None


def _last_line(log_file, limit=4096):
    try:
        with open(log_file, 'rb') as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - limit))
            lines = [ln.strip() for ln in f.read().decode('utf-8', 'replace').splitlines() if ln.strip()]
        return lines[-1][:200] if lines else None
    except OSError:
        return None


def finish(rid, job_status):
    """Close the record once the job has ended: numbers from the archive."""
    rec = store.load_run(rid)
    if not rec:
        return None
    lg = rec.get('legacy') or {}
    f = Path(lg['file']) if lg.get('file') else None
    parsed = None
    if f and f.is_file():
        _raw, parsed = legacy._parsed(f, 'basalt' if lg.get('source') == 'basalt-bench' else 'guidellm')
    if job_status == 'cancelled':
        status = 'cancelled'
    elif job_status == 'done' and parsed:
        status = 'done'
    else:
        status = 'failed'
    if parsed:
        rec['configs'] = [{'id': 'legacy', 'origin': 'baseline', 'params': None,
                           'status': 'done', 'summary': dict(parsed['summary'])}]
        rec['baseline_config'] = 'legacy'
        lg['sources'] = legacy._SOURCE_NOTES.get(parsed['kind'], {})
    rec['legacy'] = lg
    rec['status'] = status
    rec['finished'] = time.time()
    store.save_run(rec)
    p = store.load_progress(rid) or {'run_id': rid}
    p.update({'status': status, 'stage': f'finished: {status}', 'updated': time.time()})
    store.write_json_atomic(store.progress_path(rid), p)
    return rec


def follow(rid, installer, poll_s=POLL_S, max_s=6 * 3600):
    """Mirror the installer job into the run's progress until it ends; a
    cancel file stops the job right away."""
    deadline = time.time() + max_s
    while time.time() < deadline:
        rec = store.load_run(rid) or {}
        job_id = rec.get('job_id')
        job = installer.JOBS.get(job_id) or {}
        status = job.get('status')
        if store.cancel_path(rid).exists() and status == 'running':
            installer.cancel_job(job_id)
            status = 'cancelled'
        if status and status != 'running':
            try:
                store.cancel_path(rid).unlink()
            except OSError:
                pass
            return finish(rid, status)
        p = store.load_progress(rid)
        if p and p.get('status') == 'running':
            line = _last_line(job.get('log_file')) if job.get('log_file') else None
            if line:
                p['stage'] = line
            p['updated'] = time.time()
            p['elapsed_s'] = time.time() - (p.get('started') or time.time())
            store.write_json_atomic(store.progress_path(rid), p)
        time.sleep(poll_s)
    return finish(rid, 'failed')


def follow_in_background(rid, installer):
    threading.Thread(target=follow, args=(rid, installer), daemon=True, name=f'bc-legacy-{rid}').start()
