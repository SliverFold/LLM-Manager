"""The benchmark/tuning job process (started by the api as a manager job).

Writes <run>.json (the record), <run>.progress.json (live state the UI
polls; survives a page reload or a manager restart) and <run>.log.
Cancellation: the api drops <run>.cancel; the runner notices between
requests, restores what it changed and exits. Restarts of the engine go
through the manager's own HTTP endpoints, never by killing processes here.
"""
import json
import os
import threading
import time
import traceback
import urllib.error
import urllib.request

from . import client, presets, recommend, schema, store, suites, telemetry, tuning

try:
    import psutil
except ImportError:  # pragma: no cover
    psutil = None


class Cancel(Exception):
    pass


def pids_on_port(port):
    """[(pid, create_time)] of processes listening on a local TCP port."""
    if not psutil or not port:
        return []
    out = []
    try:
        for c in psutil.net_connections(kind='tcp'):
            if c.laddr and c.laddr.port == int(port) and c.status == psutil.CONN_LISTEN and c.pid:
                try:
                    out.append((c.pid, psutil.Process(c.pid).create_time()))
                except psutil.Error:
                    pass
    except (psutil.Error, OSError):
        return []
    return sorted(set(out))


def alive_fn(owned):
    """True while every owned (pid, create_time) is the same process
    (PID reuse safe). Unknown owners -> None (no liveness check)."""
    if not owned or not psutil:
        return None

    def alive():
        for pid, ct in owned:
            try:
                if psutil.Process(pid).create_time() != ct:
                    return False
            except psutil.Error:
                return False
        return True
    return alive


class Runner:
    def __init__(self, req):
        self.req = req
        self.rid = req['run_id']
        self.rec = store.load_run(self.rid)
        self.t0 = time.time()
        self.lock = threading.Lock()
        self.prog = {'run_id': self.rid, 'status': 'running', 'stage': 'starting', 'phase': None,
                     'done': 0, 'total': 0, 'counts': {'passed': 0, 'failed': 0, 'skipped': 0},
                     'current_config': None, 'live': {}, 'memory': None, 'pid': os.getpid(),
                     'pid_create_time': psutil.Process().create_time() if psutil else None,
                     'started': self.t0, 'kind': req.get('kind'), 'target': (req.get('target') or {}).get('name')}
        self._last_write = 0
        self.limits = telemetry.clean_limits(req.get('limits'))
        self.target = req['target']
        self.api_key = None
        kf = self.target.get('key_file')
        if kf:
            try:
                with open(kf, encoding='utf-8') as fh:
                    self.api_key = fh.read().strip() or None
                os.remove(kf)  # the key lives only in this process from now on
            except OSError:
                pass
        self.gpu_reader = telemetry.GpuReader(req.get('manager_url'))
        self.sampler = None
        self.base_done = 0

    # ------------------------------------------------------------ io
    def log(self, msg):
        line = f'[{time.strftime("%H:%M:%S")}] {msg}'
        with self.lock:
            with open(store.log_path(self.rid), 'a', encoding='utf-8') as f:
                f.write(line + '\n')

    def cancelled(self):
        return store.cancel_path(self.rid).exists()

    def progress(self, stage=None, live=None, counts=None, step=None, total=None, phase=None, config=None,
                 force=False):
        with self.lock:
            p = self.prog
            if stage:
                if stage != p['stage']:
                    self._log_unlocked(stage)
                p['stage'] = stage
            if phase is not None:
                p['phase'] = phase
            if config is not None:
                p['current_config'] = config
            if live:
                p['live'].update({k: v for k, v in live.items() if v is not None})
            if counts:
                p['counts'] = {k: counts[k] + self.base_counts.get(k, 0) for k in counts}
            if step:
                self.extra_steps += step
            p['done'] = sum(p['counts'].values()) + self.extra_steps
            if total is not None:
                p['total'] = total
            if p['total'] and p['done'] > p['total']:
                p['total'] = p['done']  # plans can grow (finalists); never show >100%
            if self.sampler:
                s = self.sampler.latest()
                if s:
                    p['memory'] = {'ram_avail_mb': s.get('ram_avail_mb'), 'swap_used_mb': s.get('swap_used_mb'),
                                   'engine_rss_mb': s.get('engine_rss_mb'), 'gpus': s.get('gpus')}
            now = time.time()
            p.update(presets.progress_view(p['done'], p['total'], self.t0, now))
            p['updated'] = now
            if force or now - self._last_write > 0.5:
                self._last_write = now
                store.write_json_atomic(store.progress_path(self.rid), p)

    base_counts = {}
    extra_steps = 0

    def _log_unlocked(self, msg):
        with open(store.log_path(self.rid), 'a', encoding='utf-8') as f:
            f.write(f'[{time.strftime("%H:%M:%S")}] {msg}\n')

    def save(self):
        if self.sampler:
            self.rec['memory_samples'] = self.sampler.downsampled()
        store.save_run(self.rec)

    # ------------------------------------------------------------ manager calls
    def manager(self, path, body, timeout=1800):
        url = self.req['manager_url'].rstrip('/') + path
        data = json.dumps({**body, 'run_id': self.rid, 'token': self.req.get('token')}).encode()
        r = urllib.request.Request(url, data=data, method='POST', headers={'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(r, timeout=timeout) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            try:
                return json.loads(e.read().decode())
            except Exception:
                return {'success': False, 'message': f'HTTP {e.code}'}
        except Exception as e:
            return {'success': False, 'message': f'{type(e).__name__}: {e}'}

    def switch_config(self, params, label):
        """Persist params and restart the engine via the manager, then wait
        for real readiness. Returns (ok, failure class, message)."""
        self.progress(stage=f'restarting engine: {label}', config=label, force=True)
        r = self.manager('/api/benchcenter/internal/apply', {'target_id': self.target['id'], 'params': params,
                                                            'restart': True})
        if not r.get('success'):
            msg = r.get('message') or 'restart failed'
            cls = 'unsupported_config' if 'unknown' in msg.lower() or 'not a parameter' in msg.lower() else 'startup_failed'
            return False, cls, msg
        return self.wait_ready()

    def wait_ready(self, timeout=None):
        owned = pids_on_port(self.target.get('port'))
        try:
            ok, info = client.wait_ready(self.target['base_url'], self.target.get('model'), self.api_key,
                                         timeout=timeout or self.req.get('startup_timeout', 900),
                                         cancel=self.cancelled)
        except client.Cancelled:
            raise Cancel()
        if not ok:
            return False, schema.classify_error(info) if info and 'memory' in str(info).lower() else 'startup_failed', info
        self.model_id = info
        self.owned = pids_on_port(self.target.get('port')) or owned
        if self.sampler:
            self.sampler.engine_pids = tuple(p for p, _ in self.owned)
        return True, None, None

    # ------------------------------------------------------------ evaluation
    def evaluate(self, cfg, plan, keep_results=True):
        """Run a plan against the engine as it is now; fills cfg in place."""
        cfg['status'] = 'running'
        cfg['started'] = cfg.get('started') or time.time()
        self.progress(config=cfg['label'], force=True)
        before = dict(self.prog['counts'])
        self.base_counts = before
        ctx = suites.RunCtx(self.target['base_url'], getattr(self, 'model_id', self.target.get('model')),
                            api_key=self.api_key, sampler=self.sampler, limits=self.limits, cancel=self.cancelled,
                            log=self.log, progress=self.progress, seed=self.rec.get('seed') or 1234,
                            alive=alive_fn(getattr(self, 'owned', None)))
        ctx.swap_baseline = (self.sampler.latest() or {}).get('swap_used_mb') if self.sampler else None
        # Free VRAM at config start (post-restart for autotune arms). A GPU
        # already under the safety floor here — the target service's own
        # resident model — must not trip the guard on the service's account.
        if self.sampler:
            ctx.vram_baseline = {g.get('index'): g['memory_free_mb']
                                 for g in ((self.sampler.latest() or {}).get('gpus') or [])
                                 if g.get('memory_free_mb') is not None} or None
        res = cfg.setdefault('results', {})
        mark = self.sampler.mark() if self.sampler else 0
        steps = [
            ('calibrate', lambda: suites.calibrate(ctx)),
            ('perf', lambda: suites.perf(ctx, **plan['perf'])),
            ('long_context', lambda: suites.long_context(ctx, self.configured_ctx(cfg), user_max=self.req.get('max_ctx'),
                                                         max_ttft_ms=self.req.get('max_ttft_ms'), **plan['long_context'])),
            ('cache', lambda: suites.cache(ctx, **plan['cache'])),
            ('concurrency', lambda: suites.concurrency(ctx, max_level=self.req.get('max_concurrency'), **plan['concurrency'])),
            ('quality', lambda: suites.quality_suite(ctx, plan['quality'])),
            ('stability', lambda: suites.stability(ctx, **plan['stability'])),
        ]
        for name, fn in steps:
            if name == 'calibrate':
                if not plan.get('calibrate') and getattr(self, 'cpt', None):
                    ctx.chars_per_token, ctx.cpt_source = self.cpt
                    continue
                if not plan.get('calibrate') and not getattr(self, 'cpt', None):
                    pass
            elif not plan.get(name):
                continue
            if self.cancelled():
                raise Cancel()
            try:
                out = fn()
                if name == 'calibrate':
                    self.cpt = (ctx.chars_per_token, ctx.cpt_source)
                    ctx.tally(True)
                if keep_results and name in res and name == 'perf':
                    res[name]['groups'] = (res[name].get('groups') or []) + out['groups']
                else:
                    res[name] = out
            except client.Cancelled:
                raise Cancel()
            except suites.SafetyAbort as e:
                suites.failure_from(ctx, cfg, e, name)
                self.log(f'{name}: {e.cls}: {e}')
                if e.cls in ('process_crash', 'ram_exhausted', 'safety_abort'):
                    break
            except Exception as e:  # a bug or an unexpected engine answer: record, continue
                schema.add_failure(cfg, 'invalid_output', f'{type(e).__name__}: {e}', name)
                self.log(f'{name}: error {traceback.format_exc(limit=3)}')
            self.save()
        res['memory'] = telemetry.window_stats(self.sampler.since(mark)) if self.sampler else None
        cfg['summary'] = presets.summarize_config(res, self.limits)
        perf_n = sum(g['n'] for g in (res.get('perf') or {}).get('groups') or [])
        cfg['repetitions'] = perf_n
        failed_req = (cfg['summary'].get('error_rate') or 0) > 0.5
        measured = any(cfg['summary'].get(k) is not None for k in ('decode_tps', 'quality_score', 'prefill_tps'))
        if cfg.get('failures') or failed_req or not measured:
            cfg['status'] = 'failed'
        elif cfg['summary'].get('stability_ok') is False:
            cfg['status'] = 'unstable'
        else:
            cfg['status'] = 'validated'
        cfg['evidence'] = 'measured'
        cfg['finished'] = time.time()
        self.save()
        return cfg

    def configured_ctx(self, cfg):
        key = self.target.get('ctx_param')
        if key and (cfg.get('params') or {}).get(key):
            try:
                return int(cfg['params'][key])
            except (TypeError, ValueError):
                pass
        return self.target.get('max_ctx')

    # ------------------------------------------------------------ flows
    def run(self):
        rec = self.rec
        rec['status'] = 'running'
        rec['started'] = time.time()
        self.save()
        self.progress(stage='capturing environment', force=True)
        rec['environment'] = telemetry.snapshot(
            self.gpu_reader, model_path=self.target.get('model_path'), backend=self.req.get('backend_info'),
            runtime_config=self.req.get('baseline_params'), model_id=self.target.get('model'),
            configured_ctx=self.target.get('max_ctx'), exclude_pids=())
        rec['environment']['workload_profile'] = self.req.get('workload_label')
        self.sampler = telemetry.Sampler(self.gpu_reader, interval=self.req.get('sample_interval', 1.0)).start()
        status = 'done'
        try:
            if rec['kind'] == 'autotune':
                self.autotune()
            else:
                self.benchmark()
        except Cancel:
            status = 'cancelled'
            schema.add_failure(rec, 'user_cancelled', 'cancelled by the user')
            for c in rec['configs']:
                if c.get('status') == 'running':
                    c['status'] = 'skipped'
        except Exception as e:
            status = 'failed'
            schema.add_failure(rec, 'invalid_output', f'{type(e).__name__}: {e}')
            self.log(traceback.format_exc())
        finally:
            if rec['kind'] == 'autotune':
                self.restore()
            self.sampler.stop()
            try:
                env = rec.get('environment') or {}
                out = recommend.recommend(rec['configs'], req=self.req.get('requirements'),
                                          profile=self.req.get('profile') or 'coding_agent',
                                          weights=self.req.get('weights'), env=env)
                rec['recommendations'] = out['recommendations']
                rec['rejected'] = out['rejected']
                rec['pareto'] = out['pareto']
                rec['scores'] = out['scores']
            except Exception as e:
                self.log(f'recommendation failed: {e}')
            if status == 'done' and not any(c.get('status') in ('validated', 'unstable')
                                            for c in rec.get('configs') or []):
                # Every config aborted/failed before measuring anything —
                # 'done' here reads as success in the UI and is misleading.
                status = 'failed'
                schema.add_failure(rec, 'aborted', 'the run measured nothing; see the configuration failures')
            rec['status'] = status
            rec['finished'] = time.time()
            self.save()
            self.prog['status'] = status
            self.progress(stage=f'finished: {status}', force=True)
            try:
                store.cancel_path(self.rid).unlink()
            except OSError:
                pass

    def benchmark(self):
        plan = presets.build_plan(self.rec['preset'], self.req.get('custom'))
        self.progress(stage='checking the model is ready', total=presets.count_tests(plan, self.target.get('max_ctx')),
                      force=True)
        ok, cls, msg = self.wait_ready(timeout=self.req.get('ready_timeout', 60))
        cfg = schema.new_config(self.req.get('baseline_params') or {}, 'current configuration', origin='baseline', phase='A')
        self.rec['configs'] = [cfg]
        self.rec['baseline_config'] = cfg['id']
        if not ok:
            schema.add_failure(cfg, cls or 'startup_failed', f'the service is not ready: {msg} — start it first')
            cfg['status'] = 'failed'
            raise RuntimeError(f'service not ready: {msg}')
        self.evaluate(cfg, plan)

    def autotune(self):
        t = self.req['tuning']
        rec = self.rec
        params = t['params']
        baseline = dict(t['baseline'])
        max_cfg = int(t.get('max_configs') or 12)
        budget_s = float(t.get('max_seconds') or 0)
        screen = presets.build_plan('screen')
        screen['calibrate'] = True
        per = presets.count_tests(screen) + 1
        # estimated total: baseline + candidates + finalists' validation; updated as plans change
        self.progress(stage='planning', phase='A', total=per * (1 + max_cfg) + 40, force=True)
        done_ids = {c['id']: c for c in rec['configs'] if c.get('status') in ('validated', 'failed', 'unstable', 'unsupported')}

        def run_cfg(cfg, plan, restart=True):
            if cfg['id'] in done_ids and plan is screen:
                return done_ids[cfg['id']]
            if cfg not in rec['configs']:
                rec['configs'].append(cfg)
            self.save()
            if restart:
                ok, cls, msg = self.switch_config(cfg['params'], cfg['label'])
                if not ok:
                    cfg['status'] = 'unsupported' if cls == 'unsupported_config' else 'failed'
                    schema.add_failure(cfg, cls, msg, 'startup')
                    self.progress(step=per)
                    self.save()
                    return cfg
            return self.evaluate(cfg, plan)

        # A: baseline (as configured now). Restart only if it is not running.
        self.progress(stage='phase A: baseline', phase='A')
        base = next((c for c in rec['configs'] if c.get('origin') == 'baseline'), None) or \
            schema.new_config(baseline, 'baseline (current)', origin='baseline', phase='A')
        rec['baseline_config'] = base['id']
        ok, _, _ = self.wait_ready(timeout=30) if self.req.get('was_running') else (False, None, None)
        run_cfg(base, screen, restart=not ok)
        if base['status'] != 'validated':
            raise RuntimeError('the baseline configuration did not pass; tuning stopped')
        # C: individual parameters
        self.progress(stage='phase C: individual parameters', phase='C')
        cands = tuning.individual(baseline, params, max_cfg)
        evaluated = 0
        for c in cands:
            why = tuning.should_stop(time.time() - self.t0, budget_s, evaluated, max_cfg)
            if why:
                self.log(f'early stop: {why}')
                c['status'] = 'skipped'
                rec['configs'].append(c)
                continue
            run_cfg(c, screen)
            evaluated += 1
        # D: combinations of promising values
        prom = tuning.promising(base, [c for c in rec['configs'] if c.get('phase') == 'C'])
        self.log('promising: ' + (', '.join(f'{k}={v} (+{g:.0f}%)' for k, v, g in prom) or 'none'))
        left = max(0, max_cfg - evaluated)
        if prom and left:
            self.progress(stage='phase D: combinations', phase='D')
            for c in tuning.combinations(baseline, prom, left, [x['id'] for x in rec['configs']]):
                if tuning.should_stop(time.time() - self.t0, budget_s, evaluated, max_cfg):
                    break
                run_cfg(c, screen)
                evaluated += 1
        # E-G: validate finalists (and the baseline, for a fair comparison)
        fin = tuning.finalists(rec['configs'], self.req.get('profile') or 'coding_agent',
                               int(t.get('finalists') or 2), self.req.get('requirements'))
        val_plan = {'calibrate': False}
        ph = t.get('phases') or tuning.PHASES
        if 'E' in ph:
            val_plan['long_context'] = {'points': t.get('context_points'), 'output_tokens': 256}
        if 'F' in ph:
            val_plan['concurrency'] = {'levels': t.get('concurrency_levels') or [1, 2, 4], 'rounds': 1, 'history_tokens': 1024}
        if 'G' in ph:
            val_plan['quality'] = ['coding', 'agent']
            val_plan['stability'] = {'seconds': int(t.get('stability_seconds') or 60)}
        for c in [base] + fin:
            if self.cancelled():
                raise Cancel()
            self.progress(stage=f'phases E–G: validating {c["label"]}', phase='E')
            c['phase'] = (c.get('phase') or '') + '+EFG'
            run_cfg(c, val_plan, restart=True)
        # H: confirm best finalists against the baseline, alternating
        if 'H' in ph and fin:
            self.progress(stage='phase H: final confirmation', phase='H')
            confirm = {'calibrate': False, 'perf': screen['perf']}
            for c in [fin[0], base] + fin[1:2]:
                run_cfg(c, confirm, restart=True)

    def restore(self):
        """Put the service back: original parameters, original running state."""
        t = self.req.get('tuning') or {}
        if not t:
            return
        self.progress(stage='restoring the original configuration', force=True)
        r = self.manager('/api/benchcenter/internal/apply', {
            'target_id': self.target['id'], 'params': t.get('baseline') or {},
            'restart': bool(self.req.get('was_running')), 'stop': not self.req.get('was_running')})
        if not r.get('success'):
            schema.add_failure(self.rec, 'startup_failed', f'restoring the original configuration failed: {r.get("message")}')
        elif self.req.get('was_running'):
            ok, cls, msg = self.wait_ready()
            if not ok:
                schema.add_failure(self.rec, cls or 'startup_failed', f'original configuration did not come back: {msg}')
        self.log('original configuration restored' if r.get('success') else f'restore failed: {r.get("message")}')


def main(req_path):
    with open(req_path, encoding='utf-8') as f:
        req = json.load(f)
    Runner(req).run()
