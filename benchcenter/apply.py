"""Preview, apply and roll back runtime settings through the target's
adapter (which writes the manager's own storage: services.json
default_params, basalt_models.json). Nothing is applied without an explicit
call; a stopped service is never started by "save only".
"""
import json
import threading
import time
import uuid

from . import adapters, schema, store

OUTDATED_DAYS = 14
_LOCKS = {}            # target id -> owner (run id or apply job id)
_LOCKS_GUARD = threading.Lock()
APPLY_JOBS = {}


def lock(target_id, owner):
    with _LOCKS_GUARD:
        cur = _LOCKS.get(target_id)
        if cur and cur != owner:
            return cur
        _LOCKS[target_id] = owner
        return None


def unlock(target_id, owner):
    with _LOCKS_GUARD:
        if _LOCKS.get(target_id) == owner:
            _LOCKS.pop(target_id, None)


def lock_owner(target_id):
    with _LOCKS_GUARD:
        return _LOCKS.get(target_id)


# ---------------------------------------------------------------- history

def _hist_path():
    return store.root() / 'apply-history.json'


def history(target_id=None):
    try:
        rows = json.loads(_hist_path().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        rows = []
    if target_id:
        rows = [r for r in rows if r.get('target_id') == target_id]
    return rows


def _record(entry):
    rows = history()
    rows.append(schema.sanitize(entry))
    store.write_json_atomic(_hist_path(), rows[-500:])


# ---------------------------------------------------------------- preview

def preview(adapter, target, params, rec=None, env_now=None, running=False, limits=None):
    caps = adapter.capabilities(target)
    clean, err = adapter.validate(target, params)
    current = adapter.current(target)
    rows = adapters.diff(caps, current, clean or params or {})
    warnings = []
    changed = [r for r in rows if r['changed']]
    if not changed:
        warnings.append({'level': 'info', 'text': 'Nothing changes: the current configuration already has these values.'})
    if any(r['restart_required'] for r in changed):
        warnings.append({'level': 'warn', 'text': 'The backend must restart for these settings to take effect.'})
        if running:
            warnings.append({'level': 'warn', 'text': 'The service is running: a restart interrupts active requests.'})
    unverified = [p.id for p in caps if p.id in (clean or {}) and p.verified is not True]
    if unverified:
        warnings.append({'level': 'warn', 'text': 'Not confirmed by this engine build\'s --help: ' + ', '.join(unverified)})
    if rec:
        env = rec.get('environment') or {}
        if env_now:
            if env.get('hardware_fingerprint') and env_now.get('hardware_fingerprint') and \
                    env['hardware_fingerprint'] != env_now['hardware_fingerprint']:
                warnings.append({'level': 'warn', 'text': 'Hardware changed since this benchmark.'})
            fp_a = ((env.get('model') or {}).get('fingerprint') or {}).get('value')
            fp_b = ((env_now.get('model') or {}).get('fingerprint') or {}).get('value')
            if fp_a and fp_b and fp_a != fp_b:
                warnings.append({'level': 'warn', 'text': 'The model file changed (new revision) since this benchmark.'})
            va = (env.get('backend') or {}).get('version')
            vb = (env_now.get('backend') or {}).get('version')
            if va and vb and va != vb:
                warnings.append({'level': 'warn', 'text': f'Backend version changed ({va} → {vb}).'})
        when = rec.get('finished') if rec.get('finished') is not None else rec.get('created')
        age = (time.time() - (when if when is not None else time.time())) / 86400
        if age > OUTDATED_DAYS:
            warnings.append({'level': 'warn', 'text': f'The recommendation is {age:.0f} days old (outdated).'})
    if limits and rec:
        cfg = None
        for c in rec.get('configs') or []:
            if schema.config_hash(c.get('params')) == schema.config_hash({**current, **(clean or {})}):
                cfg = c
        s = (cfg or {}).get('summary') or {}
        if s.get('min_ram_avail_mb') is not None and s['min_ram_avail_mb'] < limits.get('min_ram_avail_mb', 0):
            warnings.append({'level': 'danger', 'text': 'Measured free RAM with these settings is under your safety threshold.'})
        if s.get('min_vram_avail_mb') is not None and s['min_vram_avail_mb'] < limits.get('min_vram_avail_mb', 0):
            warnings.append({'level': 'danger', 'text': 'Measured free VRAM with these settings is under your safety threshold.'})
    return {'rows': rows, 'warnings': warnings, 'valid': err is None, 'error': err,
            'restart_required': any(r['restart_required'] for r in changed), 'current': current,
            'proposed': clean}


# ---------------------------------------------------------------- apply workflow

def run_apply(adapter, target, params, mode, control, source=None, job=None):
    """mode: 'save' | 'restart' | 'validate'. control: object with
    is_running(), stop(), start(), wait_ready(), smoke() for this target.
    Returns the job dict (also kept in APPLY_JOBS)."""
    job = job or new_job(target, mode)
    steps = job['steps']

    def step(name, ok=True, detail=None):
        steps.append({'step': name, 'ok': ok, 'detail': detail, 'ts': time.time()})

    owner = job['id']
    held = lock(target['id'], owner)
    if held:
        job.update(status='failed', message=f'another job ({held}) is changing this service')
        return job
    backup = None
    was_running = False
    try:
        if mode != 'save' and not adapter.supports_restart(target):
            step('verify service and model', False, 'this backend cannot be restarted by the manager')
            job.update(status='failed', message='use "Apply settings only" for this backend')
            return job
        step('verify service and model', True, target.get('name'))
        caps = {p.id: p for p in adapter.capabilities(target)}
        unknown = [k for k in params if k not in caps]
        if unknown:
            step('check compatibility', False, f'unknown parameters: {unknown}')
            job.update(status='failed', message=f'not supported by this backend: {unknown}')
            return job
        bad = [k for k in params if caps[k].verified is False]
        if bad:
            step('check compatibility', False, f'not in this engine build: {bad}')
            job.update(status='failed', message=f'this engine build does not have: {bad}')
            return job
        step('check compatibility', True)
        clean, err = adapter.validate(target, params)
        if err:
            step('validate values', False, err)
            job.update(status='failed', message=err)
            return job
        step('validate values', True)
        backup = adapter.current(target)
        backup_id = uuid.uuid4().hex[:10]
        step('back up current configuration', True, backup)
        staged = {**backup, **clean}
        _, err = adapter.validate(target, {k: v for k, v in staged.items() if k in caps})
        if err:
            step('validate staged configuration', False, err)
            job.update(status='failed', message=err)
            return job
        step('stage + validate configuration', True, staged)
        was_running = control.is_running()
        adapter.write(target, clean)
        step('write configuration', True)
        result_msg = 'saved; used at the next start'
        if mode in ('restart', 'validate'):
            if was_running:
                ok, msg = control.stop()
                step('stop service', ok, msg)
                if not ok:
                    raise RuntimeError(f'stop failed: {msg}')
            ok, msg = control.start()
            step('start service', ok, msg)
            if not ok:
                raise RuntimeError(f'start failed: {msg}')
            ok, msg = control.wait_ready()
            step('wait for readiness', ok, msg)
            if not ok:
                raise RuntimeError(f'not ready: {msg}')
            result_msg = 'applied and running'
            if mode == 'validate':
                ok, msg = control.smoke()
                step('validation benchmark', ok, msg)
                if not ok:
                    raise RuntimeError(f'validation failed: {msg}')
                result_msg = f'applied and validated ({msg})'
        # History first, then 'done': a client that sees the job finish must
        # already find its entry in /apply-history (and its Restore button).
        _record({'id': backup_id, 'ts': time.time(), 'target_id': target['id'], 'action': 'apply', 'mode': mode,
                 'before': backup, 'after': adapter.current(target), 'source': source, 'result': 'ok'})
        job['history_id'] = backup_id
        job.update(status='done', message=result_msg)
    except Exception as e:
        # The final status is set last, once the rollback and its history entry
        # are done, so a client never sees 'rolled_back' mid-rollback.
        final = 'rolled_back' if backup is not None else 'failed'
        job['message'] = str(e)
        if backup is not None:
            try:
                restore_params = {k: backup.get(k) for k in params}
                adapter.write(target, restore_params)
                step('roll back configuration', True, backup)
                if mode in ('restart', 'validate'):
                    control.stop()
                    if was_running:
                        ok, msg = control.start()
                        ok2, msg2 = control.wait_ready() if ok else (False, msg)
                        step('restart previous configuration', ok and ok2, msg2)
            except Exception as e2:
                step('roll back configuration', False, str(e2))
                final = 'failed'
                job['message'] += f'; rollback failed: {e2}'
            _record({'id': uuid.uuid4().hex[:10], 'ts': time.time(), 'target_id': target['id'], 'action': 'apply',
                     'mode': mode, 'before': backup, 'after': adapter.current(target), 'source': source,
                     'result': 'rolled back', 'message': str(e)})
        job['status'] = final
    finally:
        unlock(target['id'], owner)
        job['finished'] = time.time()
    return job


def new_job(target, mode):
    jid = f'apply-{int(time.time())}-{uuid.uuid4().hex[:4]}'
    job = {'id': jid, 'target_id': target['id'], 'mode': mode, 'status': 'running', 'steps': [],
           'started': time.time(), 'finished': None, 'message': None}
    APPLY_JOBS[jid] = job
    return job


def restore_entry(adapter, target, hist_id, mode, control):
    """Roll back to the 'before' of a history entry (a fresh apply job, so it
    is itself backed up and can be undone)."""
    entry = next((h for h in history(target['id']) if h.get('id') == hist_id), None)
    if not entry:
        return None, 'unknown history entry'
    before = entry.get('before') or {}
    caps = {p.id for p in adapter.capabilities(target)}
    params = {k: before.get(k) for k in set(before) | set(entry.get('after') or {}) if k in caps}
    return run_apply(adapter, target, params, mode, control, source={'restore_of': hist_id}), None
