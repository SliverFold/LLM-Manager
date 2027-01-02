"""Flask blueprint for the Benchmark Center (/api/benchcenter/*).

The manager passes its own objects in (services dict, save function,
installer module, basalt_tools); engine start/stop always goes through the
manager's existing HTTP endpoints so there is exactly one way to run a
service. One benchmark job runs at a time (they share the GPU)."""
import json
import os
import secrets
import socket
import sys
import threading
import time
from pathlib import Path

from flask import Blueprint, Response, jsonify, request

from . import (adapters, apply as applymod, client, legacy_suites, presets, quality, recommend, schema,
               stats, store, telemetry, tuning, workloads)

bp = Blueprint('benchcenter', __name__, url_prefix='/api/benchcenter')
CTX = {}
REPO = Path(__file__).resolve().parent.parent
_RUN_LOCK = threading.Lock()


def init_app(app, ctx):
    CTX.update(ctx)
    app.register_blueprint(bp)


def _manager_url():
    return CTX.get('manager_url') or f'http://127.0.0.1:{os.environ.get("PORT", 9000)}'


def _port_open(port, timeout=0.3):
    try:
        with socket.create_connection(('127.0.0.1', int(port)), timeout=timeout):
            return True
    except (OSError, ValueError, TypeError):
        return False


# ---------------------------------------------------------------- targets

def list_targets():
    out = []
    services = CTX.get('services') or {}
    for key, svc in services.items():
        if not isinstance(svc, dict):
            continue
        dp = svc.get('default_params') or {}
        port = dp.get('port') or svc.get('port')
        if not port:
            continue
        loader = svc.get('loader') or 'vllm'
        vendor = None
        try:
            vendor = CTX['service_gpu_vendor'](key) if CTX.get('service_gpu_vendor') else None
        except Exception:
            vendor = None
        out.append({'id': f'service:{key}', 'kind': 'service', 'service_key': key,
                    'name': svc.get('name') or key, 'backend': loader, 'port': int(port),
                    'base_url': f'http://127.0.0.1:{port}/v1', 'model': svc.get('model') or svc.get('name'),
                    'max_ctx': dp.get('max_model_len') or dp.get('context_length'),
                    'ctx_param': 'max_model_len' if loader == 'llama_cpp' else None,
                    'gpu_vendor': vendor, 'has_key': bool(svc.get('api_key'))})
    inst = CTX.get('installer')
    if inst is not None:
        try:
            det = inst.detect_media_backend('basalt')
        except Exception:
            det = {'installed': False}
        if det.get('installed'):
            spec = inst.MEDIA_BACKENDS['basalt']
            bt = CTX['basalt_tools']
            for m in inst.list_media_models('basalt').get('models') or []:
                if not m.get('downloaded'):
                    continue
                pack = inst.media_model_launch_path('basalt', m['slug'])
                if not pack:
                    continue
                pack_name = Path(pack).name
                opts = bt.load_options(det['dir'], pack_name)
                out.append({'id': f'media:basalt:{m["slug"]}', 'kind': 'media', 'slug': 'basalt',
                            'model_slug': m['slug'], 'name': f'Basalt · {m.get("name") or pack_name}',
                            'backend': 'basalt', 'port': spec['port'],
                            'base_url': f'http://127.0.0.1:{spec["port"]}/v1', 'model': None,
                            'model_path': pack, 'dir': det['dir'], 'pack_name': pack_name,
                            'max_ctx': int(opts.get('max-context') or 8192), 'ctx_param': 'max-context',
                            'gpu': 0})
    for t in out:
        t['running'] = _port_open(t['port'])
        t['legacy_suites'] = legacy_suites.suites_for(t)
    return out


def get_target(tid):
    return next((t for t in list_targets() if t['id'] == tid), None)


def _api_key(t):
    if t.get('kind') == 'service':
        return ((CTX.get('services') or {}).get(t['service_key']) or {}).get('api_key') or None
    return None


def _adapter(t):
    return adapters.for_target(t, CTX)


class HttpControl:
    """Start/stop/readiness through the manager's own endpoints."""

    def __init__(self, t):
        self.t = t

    def _post(self, path, body=None, timeout=900):
        import urllib.request
        import urllib.error
        req = urllib.request.Request(_manager_url() + path, data=json.dumps(body or {}).encode(), method='POST',
                                     headers={'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                d = json.load(r)
        except urllib.error.HTTPError as e:
            try:
                d = json.loads(e.read().decode())
            except Exception:
                d = {'success': False, 'message': f'HTTP {e.code}'}
        except Exception as e:
            d = {'success': False, 'message': str(e)}
        return bool(d.get('success')), d.get('message') or ''

    def is_running(self):
        return _port_open(self.t['port'])

    def stop(self):
        if not self.is_running():
            return True, 'already stopped'
        if self.t['kind'] == 'media':
            ok, msg = self._post('/api/media/backend/stop', {'slug': self.t['slug']})
        else:
            ok, msg = self._post(f'/api/service/{self.t["service_key"]}/stop')
        deadline = time.time() + 60
        while time.time() < deadline and self.is_running():
            time.sleep(1)
        return (ok or not self.is_running()), msg

    def start(self):
        if self.t['kind'] == 'media':
            return self._post('/api/media/backend/start', {'slug': self.t['slug'], 'model': self.t['model_slug'],
                                                           'gpu': self.t.get('gpu') or 0})
        return self._post(f'/api/service/{self.t["service_key"]}/start')

    def wait_ready(self, timeout=900):
        ok, info = client.wait_ready(self.t['base_url'], self.t.get('model'), _api_key(self.t), timeout=timeout)
        return ok, (f'ready ({info})' if ok else info)

    def smoke(self):
        ids = client.list_models(self.t['base_url'], _api_key(self.t)) or [self.t.get('model')]
        tps = []
        for i in range(3):
            r = client.chat(self.t['base_url'], ids[0], [{'role': 'user', 'content': f'Count from 1 to 20. ({i})'}],
                            max_tokens=64, api_key=_api_key(self.t), timeout=300)
            if not r['ok']:
                return False, r['error']
            tps.append(r['metrics'].get('decode_tps'))
        med = stats.summarize(tps)
        return True, f'3/3 requests ok, decode {med["median"]:.1f} tok/s' if med else '3/3 requests ok'


# ---------------------------------------------------------------- runs / jobs

def _pid_alive(pid, ct):
    try:
        import psutil
        proc = psutil.Process(int(pid))
        # A runner the Manager started but never waited on stays in the process
        # table as a zombie once it exits (POSIX only). Its pid and create_time
        # both still answer, so without this a finished bench keeps reporting
        # status 'running' and never gets reconciled to 'interrupted'.
        if proc.status() == psutil.STATUS_ZOMBIE:
            return False
        return proc.create_time() == ct
    except Exception:
        return False


def active_runs():
    """Running jobs from their progress files (works after a page reload or a
    manager restart). A dead runner marks its run 'interrupted'."""
    out = []
    for f in store.root().glob('*.progress.json'):
        try:
            p = json.loads(f.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if p.get('status') != 'running':
            continue
        if not p.get('pid'):
            # still starting: the job worker has not spawned the runner yet
            job = ((CTX.get('installer') and CTX['installer'].JOBS) or {}).get(p.get('job_id') or '') or {}
            if job.get('status') == 'running' or time.time() - (p.get('updated') or 0) < 60:
                out.append(p)
                continue
        if not _pid_alive(p.get('pid'), p.get('pid_create_time')):
            if time.time() - (p.get('updated') or 0) < 60:
                # A liveness miss on a runner that is still writing progress is
                # the check being wrong, not the run being over — the windows
                # shards have reported pid death for a three-second-old run
                # whose log had not been written yet. Trust the writes: a
                # crashed runner goes quiet, and the same 60 s grace the
                # missing-pid path above uses then ends it.
                out.append(p)
                continue
            p['status'] = 'interrupted'
            store.write_json_atomic(f, p)
            rec = store.load_run(p['run_id'])
            if rec and rec.get('status') in ('running', 'queued'):
                rec['status'] = 'interrupted'
                rec['finished'] = time.time()
                store.save_run(rec)
            continue
        out.append(p)
    return out


def _busy_targets():
    busy = {}
    for p in active_runs():
        rec = store.load_run(p['run_id']) or {}
        busy[(rec.get('target') or {}).get('id')] = p['run_id']
    return busy


def _start_job(rec, req):
    inst = CTX['installer']
    req_path = store.root() / f'{rec["id"]}.request.json'
    store.write_json_atomic(req_path, req)
    cmd = [sys.executable, str(REPO / 'scripts' / 'benchcenter_run.py'), str(req_path)]
    with inst.JOBS_LOCK:
        ts = int(time.time())
        job_id = f'benchcenter-{rec["id"]}'
        log_file = inst.LOG_DIR / f'benchcenter_{ts}.log'
        inst.JOBS[job_id] = {'kind': 'benchcenter', 'status': 'running', 'log_file': str(log_file),
                             'started_at': time.strftime('%Y-%m-%dT%H:%M:%S'), 'result': rec['id']}
    inst.LOG_DIR.mkdir(exist_ok=True)
    threading.Thread(target=inst._job_worker, args=(job_id, log_file, cmd, str(REPO)), daemon=True).start()
    rec['job_id'] = job_id
    store.save_run(rec)
    # an initial progress file so the UI can attach before the runner writes
    store.write_json_atomic(store.progress_path(rec['id']), {
        'run_id': rec['id'], 'status': 'running', 'stage': 'starting', 'done': 0, 'total': 0, 'percent': 0,
        'counts': {'passed': 0, 'failed': 0, 'skipped': 0}, 'pid': None, 'pid_create_time': None,
        'started': time.time(), 'kind': rec['kind'], 'target': rec['target'].get('name'), 'job_id': job_id,
        'updated': time.time()})
    threading.Thread(target=_bind_pid, args=(job_id, rec['id']), daemon=True).start()
    return job_id


def _bind_pid(job_id, rid):
    """Until the runner writes its own pid, keep the job's pid in the
    progress file so liveness checks are right from the first second."""
    import psutil
    inst = CTX['installer']
    for _ in range(100):
        pid = (inst.JOBS.get(job_id) or {}).get('proc_pid')
        if pid:
            p = store.load_progress(rid) or {}
            if not p.get('pid'):
                try:
                    p['pid'] = pid
                    p['pid_create_time'] = psutil.Process(pid).create_time()
                    store.write_json_atomic(store.progress_path(rid), p)
                except psutil.Error:
                    pass
            return
        time.sleep(0.1)


def _key_file(t, rid):
    k = _api_key(t)
    if not k:
        return None
    p = store.root() / f'.key_{rid}'
    p.write_text(k, encoding='utf-8')
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass
    return str(p)


def _common_request(t, body, rec, kind):
    ad = _adapter(t)
    return {
        'run_id': rec['id'], 'kind': kind, 'token': secrets.token_hex(16), 'manager_url': _manager_url(),
        'target': {**{k: t.get(k) for k in ('id', 'name', 'backend', 'port', 'base_url', 'model', 'model_path',
                                             'max_ctx', 'ctx_param')}, 'key_file': _key_file(t, rec['id'])},
        'limits': telemetry.clean_limits(body.get('limits')),
        'profile': body.get('profile') or 'coding_agent', 'weights': body.get('weights'),
        'requirements': body.get('requirements') or {}, 'custom': body.get('custom'),
        'baseline_params': ad.current(t), 'backend_info': {'name': ad.name, **ad.info(t)},
        'workload_label': body.get('workload_label') or 'current system load',
        'max_ctx': body.get('max_ctx'), 'max_ttft_ms': body.get('max_ttft_ms'),
        'max_concurrency': body.get('max_concurrency'), 'was_running': bool(t.get('running')),
    }


@bp.route('/targets')
def r_targets():
    return jsonify({'success': True, 'targets': list_targets(), 'busy': _busy_targets()})


@bp.route('/capabilities')
def r_caps():
    t = get_target(request.args.get('target') or '')
    if not t:
        return jsonify({'success': False, 'message': 'unknown target'}), 404
    ad = _adapter(t)
    return jsonify({'success': True, 'backend': ad.name, 'info': ad.info(t),
                    'params': [p.to_dict() for p in ad.capabilities(t)], 'current': ad.current(t),
                    'tunable': [p.id for p in ad.tunable(t)], 'supports_restart': ad.supports_restart(t)})


@bp.route('/presets')
def r_presets():
    return jsonify({'success': True, 'presets': {k: v['label'] for k, v in presets.PRESETS.items() if k != 'screen'},
                    'quality_suites': {k: len(v) for k, v in quality.SUITES.items()},
                    'profiles': {k: v for k, v in recommend.PROFILES.items()},
                    'limits': telemetry.DEFAULT_LIMITS, 'requirements': recommend.DEFAULT_REQ,
                    'ctx_points': [{'tokens': p, 'label': workloads.ctx_label(p)} for p in workloads.CTX_POINTS],
                    'phases': tuning.PHASE_LABELS})


def _prior(tid):
    for r in store.list_runs(include_legacy=False):
        if (r.get('target') or {}).get('id') == tid and r.get('status') == 'done':
            return r.get('headline')
    return None


@bp.route('/estimate', methods=['POST'])
def r_estimate():
    body = request.get_json(silent=True) or {}
    t = get_target(body.get('target') or '')
    if not t:
        return jsonify({'success': False, 'message': 'unknown target'}), 404
    try:
        plan = presets.build_plan(body.get('preset') or 'quick', body.get('custom'))
    except ValueError as e:
        return jsonify({'success': False, 'message': str(e)}), 400
    return jsonify({'success': True, 'estimate': presets.estimate(plan, t.get('max_ctx'), _prior(t['id'])),
                    'plan': plan})


@bp.route('/run', methods=['POST'])
def r_run():
    body = request.get_json(silent=True) or {}
    t = get_target(body.get('target') or '')
    if not t:
        return jsonify({'success': False, 'message': 'unknown target'}), 404
    preset = body.get('preset') or 'quick'
    if preset not in ('quick', 'standard', 'deep', 'custom'):
        return jsonify({'success': False, 'message': 'preset must be quick, standard, deep or custom'}), 400
    if not t['running']:
        return jsonify({'success': False, 'message': f'{t["name"]} is not running: start it first '
                                                     '(a benchmark never starts a service by itself)'}), 409
    with _RUN_LOCK:
        act = active_runs()
        if act:
            return jsonify({'success': False, 'message': f'a benchmark is already running ({act[0]["run_id"]}); '
                                                         'one at a time keeps the measurements clean'}), 409
        rec = schema.new_run('benchmark', preset, t, {k: v for k, v in body.items() if k != 'target'},
                             name=body.get('name'))
        rec['tags'] = [str(x) for x in body.get('tags') or []][:10]
        store.save_run(rec)
        req = _common_request(t, body, rec, 'benchmark')
        job = _start_job(rec, req)
    return jsonify({'success': True, 'run_id': rec['id'], 'job': job})


@bp.route('/legacy/suites')
def r_legacy_suites():
    return jsonify({'success': True, 'suites': {k: {'label': s['label'], 'target': s['target'], 'source': s['source']}
                                                for k, s in legacy_suites.SUITES.items()}})


@bp.route('/legacy/run', methods=['POST'])
def r_legacy_run():
    """Run one of the older benchmark suites (GuideLLM, Brains/Tools/LiveBench,
    basalt-bench) through the manager's own endpoint, tracked as a Center run."""
    body = request.get_json(silent=True) or {}
    t = get_target(body.get('target') or '')
    if not t:
        return jsonify({'success': False, 'message': 'unknown target'}), 404
    with _RUN_LOCK:
        act = active_runs()
        if act:
            return jsonify({'success': False, 'message': f'a benchmark is already running ({act[0]["run_id"]}); '
                                                         'one at a time keeps the measurements clean'}), 409
        rec, err = legacy_suites.start(t, body.get('suite') or '', _manager_url(), CTX.get('installer'),
                                       name=body.get('name'))
        if err:
            return jsonify({'success': False, 'message': err}), 409
    threading.Thread(target=_bind_pid, args=(rec['job_id'], rec['id']), daemon=True).start()
    legacy_suites.follow_in_background(rec['id'], CTX['installer'])
    return jsonify({'success': True, 'run_id': rec['id'], 'job': rec['job_id']})


@bp.route('/autotune', methods=['POST'])
def r_autotune():
    out, code = start_autotune(request.get_json(silent=True) or {})
    return jsonify(out), code


def start_autotune(body):
    t = get_target(body.get('target') or '')
    if not t:
        return {'success': False, 'message': 'unknown target'}, 404
    if not body.get('allow_restart'):
        return {'success': False, 'message': 'auto-tuning restarts the engine for every candidate: '
                                             'confirm "allow controlled restarts" first'}, 400
    ad = _adapter(t)
    if not ad.supports_restart(t):
        return {'success': False, 'message': f'{ad.name}: no tunable parameters (passive backend)'}, 400
    tunable = {p.id: p for p in ad.tunable(t)}
    want = body.get('params') or list(tunable)
    unsupported = [p for p in want if p not in tunable]
    if unsupported:
        return {'success': False, 'message': f'not tunable on this engine build: {unsupported}'}, 400
    if not want:
        return {'success': False, 'message': 'nothing to tune: no parameter is confirmed by the engine --help'}, 400
    params = []
    for pid in want:
        p = tunable[pid].to_dict()
        override = (body.get('values') or {}).get(pid)
        if override:
            vals = []
            for v in override:
                c, e = ad.validate(t, {pid: v})
                if not e:
                    vals.append(c[pid])
            p['tune_values'] = vals or p['tune_values']
        params.append(p)
    resume = body.get('resume_run')
    with _RUN_LOCK:
        if active_runs():
            return {'success': False, 'message': 'a benchmark is already running'}, 409
        if applymod.lock_owner(t['id']):
            return {'success': False, 'message': 'settings of this service are being applied right now'}, 409
        rec = store.load_run(resume) if resume else None
        if rec is None:
            rec = schema.new_run('autotune', 'autotune', t, {k: v for k, v in body.items() if k != 'target'},
                                 name=body.get('name') or f'Auto-tune · {t["name"]}')
        rec['status'] = 'queued'
        store.save_run(rec)
        req = _common_request(t, body, rec, 'autotune')
        req['tuning'] = {'params': params, 'baseline': ad.current(t),
                         'max_configs': int(body.get('max_configs') or 12),
                         'max_seconds': float(body.get('max_seconds') or 0),
                         'finalists': int(body.get('finalists') or 2),
                         'phases': body.get('phases') or tuning.PHASES,
                         'context_points': body.get('context_points'),
                         'concurrency_levels': body.get('concurrency_levels'),
                         'stability_seconds': body.get('stability_seconds')}
        if resume and (rec.get('request') or {}).get('original_baseline') is not None:
            req['tuning']['baseline'] = rec['request']['original_baseline']
        rec['request']['original_baseline'] = req['tuning']['baseline']
        rec['request']['was_running'] = req['was_running']
        if resume:
            req['was_running'] = bool(rec['request'].get('was_running'))
        store.save_run(rec)
        job = _start_job(rec, req)
    return {'success': True, 'run_id': rec['id'], 'job': job}, 200


@bp.route('/active')
def r_active():
    return jsonify({'success': True, 'runs': active_runs()})


@bp.route('/progress/<rid>')
def r_progress(rid):
    if not store.valid_id(rid):
        return jsonify({'success': False}), 400
    active_runs()  # refreshes 'interrupted'
    p = store.load_progress(rid)
    if not p:
        return jsonify({'success': False, 'message': 'no progress for this run'}), 404
    return jsonify({'success': True, 'progress': p})


@bp.route('/log/<rid>')
def r_log(rid):
    if not store.valid_id(rid):
        return jsonify({'success': False}), 400
    n = min(int(request.args.get('lines') or 200), 2000)
    try:
        lines = store.log_path(rid).read_text(encoding='utf-8', errors='replace').splitlines()[-n:]
    except OSError:
        lines = []
    return jsonify({'success': True, 'lines': lines})


@bp.route('/cancel', methods=['POST'])
def r_cancel():
    rid = (request.get_json(silent=True) or {}).get('run_id') or ''
    if not store.valid_id(rid):
        return jsonify({'success': False, 'message': 'bad run id'}), 400
    p = store.load_progress(rid)
    if not p or p.get('status') != 'running':
        return jsonify({'success': False, 'message': 'the run is not running'}), 409
    store.cancel_path(rid).write_text(str(time.time()), encoding='utf-8')
    threading.Thread(target=_cancel_watch, args=(rid,), daemon=True).start()
    return jsonify({'success': True, 'message': 'cancelling: the runner stops after the current request and '
                                                'restores anything it changed'})


def _cancel_watch(rid, grace=180):
    """Hard stop only when the runner ignores the cancel file for `grace` s.
    Kills the runner's own process tree (by job), never an engine."""
    deadline = time.time() + grace
    while time.time() < deadline:
        p = store.load_progress(rid) or {}
        if p.get('status') != 'running' or not _pid_alive(p.get('pid'), p.get('pid_create_time')):
            return
        time.sleep(2)
    rec = store.load_run(rid) or {}
    inst = CTX.get('installer')
    if inst and rec.get('job_id'):
        inst.cancel_job(rec['job_id'])
    p = store.load_progress(rid) or {}
    p['status'] = 'cancelled'
    store.write_json_atomic(store.progress_path(rid), p)
    rec['status'] = 'cancelled'
    rec['finished'] = time.time()
    store.save_run(rec)
    if rec.get('kind') == 'autotune':  # the runner could not restore: do it here
        t = get_target((rec.get('target') or {}).get('id') or '')
        base = (rec.get('request') or {}).get('original_baseline')
        if t and base is not None:
            mode = 'restart' if (rec.get('request') or {}).get('was_running') else 'save'
            applymod.run_apply(_adapter(t), t, base, mode, HttpControl(t), source={'run': rid, 'reason': 'cancel'})


@bp.route('/internal/apply', methods=['POST'])
def r_internal_apply():
    """Runner-only: persist params and restart/stop the engine. Requires the
    run's token and that the run is the active one for this target."""
    body = request.get_json(silent=True) or {}
    rid = body.get('run_id') or ''
    if not store.valid_id(rid):
        # bound the id before it is interpolated into a path (CodeQL path-injection)
        return jsonify({'success': False, 'message': 'unknown run'}), 403
    try:
        req = json.loads((store.root() / f'{rid}.request.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return jsonify({'success': False, 'message': 'unknown run'}), 403
    if not secrets.compare_digest(str(req.get('token') or ''), str(body.get('token') or '')):
        return jsonify({'success': False, 'message': 'bad token'}), 403
    t = get_target(body.get('target_id') or '')
    if not t or t['id'] != req['target']['id']:
        return jsonify({'success': False, 'message': 'target mismatch'}), 403
    ad = _adapter(t)
    clean, err = ad.validate(t, body.get('params') or {})
    if err:
        return jsonify({'success': False, 'message': err}), 400
    ctl = HttpControl(t)
    if body.get('restart') or body.get('stop'):
        ok, msg = ctl.stop()
        if not ok:
            return jsonify({'success': False, 'message': f'stop failed: {msg}'}), 500
    ad.write(t, clean)
    if body.get('restart'):
        ok, msg = ctl.start()
        if not ok:
            return jsonify({'success': False, 'message': msg or 'start failed'}), 500
    return jsonify({'success': True})


@bp.route('/resume', methods=['POST'])
def r_resume():
    rid = (request.get_json(silent=True) or {}).get('run_id') or ''
    rec = store.load_run(rid) if store.valid_id(rid) else None
    if not rec or rec.get('kind') != 'autotune' or rec.get('status') not in ('interrupted', 'cancelled', 'failed'):
        return jsonify({'success': False, 'message': 'only an interrupted auto-tuning run can be resumed'}), 400
    body = dict(rec.get('request') or {})
    body.update({'target': rec['target']['id'], 'resume_run': rid, 'allow_restart': True})
    out, code = start_autotune(body)
    return jsonify(out), code


# ---------------------------------------------------------------- history

@bp.route('/runs')
def r_runs():
    a = request.args
    fav = a.get('favorite')
    rows = store.list_runs(q=a.get('q'), tag=a.get('tag'), backend=a.get('backend'), status=a.get('status'),
                           favorite=None if fav is None else fav in ('1', 'true'),
                           sort=a.get('sort') or 'created', desc=a.get('dir', 'desc') != 'asc',
                           include_legacy=a.get('legacy', '1') != '0')
    return jsonify({'success': True, 'runs': rows})


def _source(row):
    return (row.get('legacy') or {}).get('source') or 'benchcenter'


def _service_key(row):
    """Group rows by the service they measured. Legacy basalt-bench rows all
    carry target 'media:basalt', so they are told apart by model."""
    t = row.get('target') or {}
    tid = t.get('id') or ''
    if tid == 'media:basalt':
        return f'media:basalt|{t.get("model") or ""}'
    return tid


def _measured(row):
    return row.get('status') == 'done' and any(v is not None for v in (row.get('headline') or {}).values())


def summary():
    """Newest measured run per service across the Center and the legacy
    archives (each source also on its own), plus the runs going on now.
    Intel brains/tools reports carry no performance numbers and stay out."""
    services = {}
    for row in store.list_runs(sort='created', desc=True, limit=100000):
        if not _measured(row):
            continue
        key = _service_key(row)
        if not key:
            continue
        s = services.setdefault(key, {'key': key, 'target': row.get('target'), 'latest': None, 'by_source': {}})
        if s['latest'] is None:
            s['latest'] = row
        s['by_source'].setdefault(_source(row), row)

    def when(row):
        return row.get('finished') or row.get('created') or 0

    out = sorted(services.values(), key=lambda s: when(s['latest']), reverse=True)
    running = []
    for p in active_runs():
        rec = store.load_run(p['run_id']) or {}
        t = rec.get('target') or {}
        running.append({'run_id': p['run_id'], 'kind': p.get('kind') or rec.get('kind'),
                        'stage': p.get('stage'), 'phase': p.get('phase'), 'percent': p.get('percent'),
                        'eta_s': p.get('eta_s'), 'started': p.get('started'),
                        'target': {k: t.get(k) for k in ('id', 'name', 'backend', 'model')} if t
                        else {'id': None, 'name': p.get('target')}})
    return {'services': out, 'running': running}


@bp.route('/summary')
def r_summary():
    return jsonify({'success': True, **summary()})


@bp.route('/runs/<rid>')
def r_run_get(rid):
    rec = store.load_run(rid) if store.valid_id(rid) else None
    if not rec:
        return jsonify({'success': False, 'message': 'unknown run'}), 404
    return jsonify({'success': True, 'run': rec})


@bp.route('/runs/<rid>/meta', methods=['POST'])
def r_run_meta(rid):
    b = request.get_json(silent=True) or {}
    s = store.update_meta(rid, name=b.get('name'), tags=b.get('tags'), favorite=b.get('favorite')) \
        if store.valid_id(rid) else None
    if not s:
        return jsonify({'success': False, 'message': 'unknown run'}), 404
    return jsonify({'success': True, 'run': s})


@bp.route('/runs/delete', methods=['POST'])
def r_runs_delete():
    ids = (request.get_json(silent=True) or {}).get('ids') or []
    running = {p['run_id'] for p in active_runs()}
    ids = [i for i in ids if i not in running]
    return jsonify({'success': True, 'deleted': store.delete_runs(ids)})


@bp.route('/runs/<rid>/export')
def r_export(rid):
    rec = store.load_run(rid) if store.valid_id(rid) else None
    if not rec:
        return jsonify({'success': False, 'message': 'unknown run'}), 404
    if request.args.get('fmt') == 'csv':
        return Response(store.export_csv(rec), mimetype='text/csv',
                        headers={'Content-Disposition': f'attachment; filename={rid}.csv'})
    return Response(json.dumps(schema.sanitize(rec), indent=1, default=str), mimetype='application/json',
                    headers={'Content-Disposition': f'attachment; filename={rid}.json'})


@bp.route('/runs/<rid>/configs/<cid>/export')
def r_export_cfg(rid, cid):
    rec = store.load_run(rid) if store.valid_id(rid) else None
    c = next((c for c in (rec or {}).get('configs') or [] if c['id'] == cid), None)
    if not c:
        return jsonify({'success': False, 'message': 'unknown configuration'}), 404
    out = {'backend': rec['target'].get('backend'), 'target': rec['target'].get('id'), 'params': c['params'],
           'measured': c.get('summary'), 'run': rid, 'config': cid}
    return Response(json.dumps(out, indent=1, default=str), mimetype='application/json',
                    headers={'Content-Disposition': f'attachment; filename={rid}-{cid}.json'})


@bp.route('/recommendations', methods=['POST'])
def r_recommend():
    b = request.get_json(silent=True) or {}
    rec = store.load_run(b.get('run_id') or '') if store.valid_id(b.get('run_id') or '') else None
    if not rec:
        return jsonify({'success': False, 'message': 'unknown run'}), 404
    out = recommend.recommend(rec.get('configs') or [], baseline_id=rec.get('baseline_config'),
                              req=b.get('requirements'), profile=b.get('profile') or 'coding_agent',
                              weights=b.get('weights'), env=rec.get('environment'))
    if b.get('save'):
        rec['recommendations'] = out['recommendations']
        rec['rejected'] = out['rejected']
        store.save_run(rec)
    return jsonify({'success': True, **out})


# ---------------------------------------------------------------- comparison

_ENV_FACTORS = (('hardware', lambda r: (r.get('environment') or {}).get('hardware_fingerprint')),
                ('backend version', lambda r: ((r.get('environment') or {}).get('backend') or {}).get('version')),
                ('model revision', lambda r: (((r.get('environment') or {}).get('model') or {}).get('fingerprint') or {}).get('value')),
                ('quantization', lambda r: ((r.get('environment') or {}).get('model') or {}).get('quantization')),
                ('configured context', lambda r: (r.get('environment') or {}).get('configured_ctx')),
                ('background workload', lambda r: (r.get('environment') or {}).get('workload_profile')),
                ('suite version', lambda r: r.get('suite_version')),
                ('preset', lambda r: r.get('preset')),
                ('runtime configuration', lambda r: schema.config_hash(_base_cfg(r).get('params'))))


def _base_cfg(r):
    cfgs = r.get('configs') or []
    return next((c for c in cfgs if c['id'] == r.get('baseline_config')), None) or (cfgs[0] if cfgs else {})


def compare(recs, base_id=None):
    base = next((r for r in recs if r['id'] == base_id), recs[0])
    rows = []
    for r in recs:
        c = _base_cfg(r)
        s = c.get('summary') or {}
        bs = _base_cfg(base).get('summary') or {}
        changed = [name for name, fn in _ENV_FACTORS if r is not base and fn(r) != fn(base)]
        cache_state = 'engine cache not cleared'
        rows.append({
            'id': r['id'], 'name': r.get('name'), 'created': r.get('created'), 'is_baseline': r is base,
            'source': (r.get('legacy') or {}).get('source') or 'benchcenter',
            'summary': s,
            'diff': {k: {'abs': (s.get(k) - bs.get(k)) if isinstance(s.get(k), (int, float)) and isinstance(bs.get(k), (int, float)) and not isinstance(s.get(k), bool) else None,
                         'pct': stats.pct_change(s.get(k), bs.get(k)) if not isinstance(s.get(k), bool) else None}
                     for k in schema.SUMMARY_KEYS},
            'changed_factors': changed,
            'comparable': len(changed) <= 1,
            'note': ('identical conditions' if not changed else
                     f'only {changed[0]} changed: differences can be attributed to it' if len(changed) == 1 else
                     'several factors changed (' + ', '.join(changed) + '): differences cannot be attributed to one cause'),
            'cache_state': cache_state,
            'env': {'gpus': [g.get('name') for g in (r.get('environment') or {}).get('gpus') or []],
                    'backend': (r.get('environment') or {}).get('backend'),
                    'model': {k: ((r.get('environment') or {}).get('model') or {}).get(k) for k in ('id', 'path', 'quantization')},
                    'workload': (r.get('environment') or {}).get('workload_profile'),
                    'params': c.get('params')},
            'series': series(c),
        })
    return {'baseline': base['id'], 'rows': rows}


def series(c):
    res = c.get('results') or {}
    lc = [p for p in (res.get('long_context') or {}).get('points') or [] if p.get('status') == 'ok']
    cc = [x for x in (res.get('concurrency') or {}).get('levels') or [] if x.get('status') == 'ok']
    st = (res.get('stability') or {}).get('series') or []
    q = (res.get('quality') or {}).get('score') or {}
    return {
        'context': [{'tokens': p.get('actual_prompt_tokens') or p['tokens'], 'label': p['label'],
                     'prefill_tps': p.get('prefill_tps'), 'decode_tps': p.get('decode_tps'), 'ttft_ms': p.get('ttft_ms'),
                     'peak_vram_mb': (p.get('memory') or {}).get('peak_vram_mb'),
                     'peak_ram_mb': (p.get('memory') or {}).get('peak_ram_used_mb'), 'passed': p.get('passed')}
                    for p in lc],
        'concurrency': [{'level': x['level'], 'aggregate_tps': x.get('aggregate_tps'),
                         'per_agent_tps': (x.get('per_agent_tps') or {}).get('median'),
                         'ttft_p95_ms': (x.get('ttft_ms') or {}).get('p95') or (x.get('ttft_ms') or {}).get('max')}
                        for x in cc],
        'quality': q.get('categories') or {},
        'cache_hit_ratio': (res.get('cache') or {}).get('cache_hit_ratio'),
        'stability': [{'t': round(p['t'] - st[0]['t'], 1), 'decode_tps': p.get('decode_tps')} for p in st],
        'energy_j_per_token': (c.get('summary') or {}).get('energy_j_per_token'),
    }


@bp.route('/compare', methods=['POST'])
def r_compare():
    b = request.get_json(silent=True) or {}
    recs = [store.load_any(i) for i in (b.get('ids') or [])]
    recs = [r for r in recs if r]
    if not recs:
        return jsonify({'success': False, 'message': 'pick runs of the Benchmark Center to compare'}), 400
    return jsonify({'success': True, **compare(recs, b.get('baseline'))})


# ---------------------------------------------------------------- apply

def _params_from(b, t):
    rec = store.load_run(b['run_id']) if store.valid_id(b.get('run_id') or '') else None
    params = b.get('params')
    if params is None and rec:
        c = next((c for c in rec.get('configs') or [] if c['id'] == b.get('config_id')), None)
        params = (c or {}).get('params')
    if params is None and b.get('profile_id'):
        prof = next((p for p in load_profiles() if p['id'] == b['profile_id']), None)
        params = (prof or {}).get('params')
    params = dict(params or {})
    sel = b.get('selected')
    if sel:
        params = {k: v for k, v in params.items() if k in sel}
    return params, rec


@bp.route('/preview', methods=['POST'])
def r_preview():
    b = request.get_json(silent=True) or {}
    t = get_target(b.get('target') or '')
    if not t:
        return jsonify({'success': False, 'message': 'unknown target'}), 404
    params, rec = _params_from(b, t)
    ad = _adapter(t)
    env_now = None
    if rec:
        env_now = {'hardware_fingerprint': telemetry.hardware_fingerprint(
            telemetry.snapshot(telemetry.GpuReader(_manager_url()))),
                   'backend': ad.info(t),
                   'model': {'fingerprint': telemetry.model_fingerprint(t['model_path']) if t.get('model_path') else None}}
    pv = applymod.preview(ad, t, params, rec=rec, env_now=env_now, running=t['running'],
                          limits=telemetry.clean_limits(b.get('limits')))
    busy = _busy_targets().get(t['id']) or applymod.lock_owner(t['id'])
    if busy:
        pv['warnings'].insert(0, {'level': 'danger', 'text': f'busy: {busy} is using this service'})
    return jsonify({'success': True, 'running': t['running'], **pv})


@bp.route('/apply', methods=['POST'])
def r_apply():
    b = request.get_json(silent=True) or {}
    t = get_target(b.get('target') or '')
    if not t:
        return jsonify({'success': False, 'message': 'unknown target'}), 404
    if not b.get('confirmed'):
        return jsonify({'success': False, 'message': 'confirm the change first (preview, then apply)'}), 400
    mode = b.get('mode') or 'save'
    if mode not in ('save', 'restart', 'validate'):
        return jsonify({'success': False, 'message': 'mode must be save, restart or validate'}), 400
    if _busy_targets().get(t['id']):
        return jsonify({'success': False, 'message': 'a benchmark is using this service'}), 409
    params, rec = _params_from(b, t)
    if not params:
        return jsonify({'success': False, 'message': 'no parameters to apply'}), 400
    ad = _adapter(t)
    job = applymod.new_job(t, mode)
    src = {'run': b.get('run_id'), 'config': b.get('config_id'), 'profile': b.get('profile_id')}
    threading.Thread(target=applymod.run_apply, args=(ad, t, params, mode, HttpControl(t), src, job),
                     daemon=True).start()
    return jsonify({'success': True, 'job': job['id']})


@bp.route('/apply/<jid>')
def r_apply_status(jid):
    job = applymod.APPLY_JOBS.get(jid)
    if not job:
        return jsonify({'success': False, 'message': 'unknown apply job'}), 404
    return jsonify({'success': True, 'job': job})


@bp.route('/apply-history')
def r_apply_history():
    return jsonify({'success': True, 'history': list(reversed(applymod.history(request.args.get('target'))))})


@bp.route('/restore', methods=['POST'])
def r_restore():
    b = request.get_json(silent=True) or {}
    t = get_target(b.get('target') or '')
    if not t:
        return jsonify({'success': False, 'message': 'unknown target'}), 404
    if not b.get('confirmed'):
        return jsonify({'success': False, 'message': 'confirm the rollback first'}), 400
    mode = b.get('mode') or 'save'
    ad = _adapter(t)
    job = applymod.new_job(t, mode)

    def go():
        j, err = applymod.restore_entry(ad, t, b.get('history_id'), mode, HttpControl(t))
        if err:
            job.update(status='failed', message=err)
        else:
            job.update({k: v for k, v in j.items() if k != 'id'})
            applymod.APPLY_JOBS.pop(j['id'], None)
    threading.Thread(target=go, daemon=True).start()
    return jsonify({'success': True, 'job': job['id']})


# ---------------------------------------------------------------- profiles

def _profiles_path():
    return store.root() / 'profiles.json'


def load_profiles():
    try:
        return json.loads(_profiles_path().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return []


@bp.route('/profiles', methods=['GET', 'POST'])
def r_profiles():
    if request.method == 'GET':
        tid = request.args.get('target')
        return jsonify({'success': True, 'profiles': [p for p in load_profiles() if not tid or p['target_id'] == tid]})
    b = request.get_json(silent=True) or {}
    t = get_target(b.get('target') or '')
    if not t:
        return jsonify({'success': False, 'message': 'unknown target'}), 404
    params, rec = _params_from(b, t)
    clean, err = _adapter(t).validate(t, params)
    if err:
        return jsonify({'success': False, 'message': err}), 400
    rows = load_profiles()
    p = {'id': secrets.token_hex(5), 'name': str(b.get('name') or 'profile')[:80], 'target_id': t['id'],
         'backend': t['backend'], 'params': clean, 'created': time.time(),
         'source': {'run': b.get('run_id'), 'config': b.get('config_id')}}
    rows.append(p)
    store.write_json_atomic(_profiles_path(), rows)
    return jsonify({'success': True, 'profile': p})
