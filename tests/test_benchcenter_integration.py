"""Benchmark Center against a mock OpenAI-compatible engine: suites, the
runner job (progress, cancel, interrupted), the HTTP API (run, reconnect,
history, compare, preview/apply without starting a stopped service) and a
small end-to-end auto-tuning run with restore. No GPU, no model."""
import json
import os
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import bench_mock  # noqa: E402
from benchcenter import adapters, client, runner, schema, store, suites, telemetry  # noqa: E402


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv('BENCHCENTER_DIR', str(tmp_path / 'bc'))
    monkeypatch.setenv('BENCHCENTER_LEGACY_HOME', str(tmp_path / 'home'))


@pytest.fixture
def mock():
    srv, st, url = bench_mock.start()
    yield st, url
    srv.shutdown()


def _ctx(url, **kw):
    kw.setdefault('sampler', None)
    return suites.RunCtx(url + '/v1', 'mock-model', **kw)


# ---------------------------------------------------------------- client + suites

def test_client_streaming_metrics_engine_vs_client(mock):
    st, url = mock
    r = client.chat(url + '/v1', 'mock-model', [{'role': 'user', 'content': 'x' * 4000}], max_tokens=8)
    m = r['metrics']
    assert r['ok'] and m['prompt_tokens'] == 1008 and m['completion_tokens'] == 8
    assert m['speed_source'] == 'engine' and m['decode_tps'] == 100.0 and m['prefill_tps'] == 5000.0
    assert m['ttft_ms'] is not None and m['tpot_ms'] is not None
    st.native_timings = False
    r = client.chat(url + '/v1', 'mock-model', [{'role': 'user', 'content': 'y' * 4000}], max_tokens=8)
    assert r['metrics']['speed_source'] == 'client' and r['metrics']['decode_tps'] > 0


def test_client_errors_are_classified(mock):
    st, url = mock
    st.oom_above = 100
    r = client.chat(url + '/v1', 'mock-model', [{'role': 'user', 'content': 'z' * 4000}], max_tokens=8)
    assert not r['ok'] and r['error_class'] == 'gpu_oom' and r['metrics']['decode_tps'] is None
    r = client.chat('http://127.0.0.1:9/v1', 'm', [{'role': 'user', 'content': 'a'}], max_tokens=1, timeout=2)
    assert not r['ok'] and r['error_class'] in ('connection_error', 'api_timeout')


def test_tool_call_stream_reassembled(mock):
    _, url = mock
    r = client.chat(url + '/v1', 'mock-model', [{'role': 'user', 'content': 'weather in Krakow?'}], max_tokens=64,
                    tools=[{'type': 'function', 'function': {'name': 'get_weather', 'parameters': {}}}])
    assert r['tool_calls'] == [{'name': 'get_weather', 'arguments': '{"city": "Krakow", "unit": "celsius"}'}]


def test_perf_suite_with_warmup_and_stats(mock):
    st, url = mock
    ctx = _ctx(url)
    suites.calibrate(ctx)
    assert ctx.cpt_source == 'tokenizer'
    before = st.requests
    out = suites.perf(ctx, prompt_sizes=[256], output_tokens=[16], reps=3, warmup=2)
    g = out['groups'][0]
    assert st.requests - before == 5 and g['n'] == 3 and g['ok'] == 3
    assert g['decode_tps']['median'] == 100.0 and g['speed_source'] == 'engine'
    assert g['completion_tokens']['median'] == 16


def test_long_context_stops_at_oom_and_derives_limits(mock):
    st, url = mock
    ctx = _ctx(url)
    suites.calibrate(ctx)
    st.oom_above = 10000
    out = suites.long_context(ctx, 65536, output_tokens=128, points=[2048, 8192, 16384, 32768])
    by = {p['tokens']: p for p in out['points']}
    assert by[2048]['passed'] and by[8192]['passed'] and by[8192]['check']['retrieved'] == 3
    assert by[16384]['status'] == 'failed' and by[16384]['failure'] == 'gpu_oom'
    assert by[32768]['status'] == 'skipped'
    lim = out['limits']
    assert lim['max_generate_ctx'] == 8192 and lim['max_quality_ctx'] == 8192 and lim['max_stable_ctx'] == 8192
    assert lim['max_load_ctx'] == 65536  # loading != generating: kept apart
    assert abs(by[8192]['actual_prompt_tokens'] - by[8192]['prompt_tokens']) / by[8192]['prompt_tokens'] < 0.1


def test_cache_suite_reports_reuse(mock):
    _, url = mock
    ctx = _ctx(url)
    out = suites.cache(ctx, prefix_tokens=512)
    sc = {s['label']: s for s in out['scenarios']}
    assert sc['cold']['cached_tokens'] == 0 and sc['warm (identical)']['cached_tokens'] > 0
    assert out['cache_hit_ratio'] > 0 and out['cache_reporting'] == 'engine'
    assert out['limitations']


def test_concurrency_suite_recommendation(mock):
    _, url = mock
    ctx = _ctx(url)
    out = suites.concurrency(ctx, levels=[1, 2, 4], rounds=1, history_tokens=128, output_tokens=16)
    lv = {r['level']: r for r in out['levels']}
    assert all(lv[n]['status'] == 'ok' for n in (1, 2, 4))
    assert lv[4]['requests'] == 4 and lv[4]['fairness'] is not None
    rec = out['recommendation']
    assert rec['max_stable'] == 4 and rec['optimal'] in (1, 2, 4)


def test_quality_suite_on_mock(mock):
    _, url = mock
    out = suites.quality_suite(_ctx(url), ['basic'])
    res = {r['id']: r['passed'] for r in out['results']}
    assert res == {'code.implement': True, 'tool.select': True, 'json.schema': True, 'exact.output': True,
                   'math.arith': True}
    assert out['score']['overall'] == 100.0 and out['score']['tool_call_validity'] == 100.0


def test_safety_abort_on_limits(mock):
    _, url = mock

    class S:
        def latest(self):
            return {'ram_avail_mb': 100, 'gpus': []}

        def mark(self):
            return 0

        def since(self, i):
            return []
    ctx = _ctx(url, sampler=S(), limits=telemetry.clean_limits({}))
    with pytest.raises(suites.SafetyAbort) as e:
        ctx.chat([{'role': 'user', 'content': 'hi'}], 4)
    assert e.value.cls == 'ram_exhausted'


# ---------------------------------------------------------------- runner

def _mk_request(url, kind='benchmark', preset='quick', extra=None):
    t = {'id': 'service:mock', 'name': 'Mock', 'backend': 'mock', 'port': int(url.rsplit(':', 1)[1]),
         'base_url': url + '/v1', 'model': 'mock-model', 'max_ctx': 16384}
    rec = schema.new_run(kind, preset, t, {})
    store.save_run(rec)
    req = {'run_id': rec['id'], 'kind': kind, 'token': 't', 'manager_url': url, 'target': t,
           'limits': {'min_ram_avail_mb': 0, 'min_vram_avail_mb': 0}, 'baseline_params': {'a': 1},
           'backend_info': {'name': 'mock', 'version': '1.0'}, 'sample_interval': 0.2}
    req.update(extra or {})
    return rec, req


def test_runner_quick_end_to_end(mock):
    st, url = mock
    rec, req = _mk_request(url)
    runner.Runner(req).run()
    out = store.load_run(rec['id'])
    assert out['status'] == 'done', out['failures']
    c = out['configs'][0]
    assert c['status'] == 'validated' and c['origin'] == 'baseline'
    s = c['summary']
    assert s['decode_tps'] == 100.0 and s['quality_score'] == 100.0
    assert out['environment']['gpus'][0]['name'] == 'Mock GPU' and out['environment']['gpu_source'] == 'manager'
    assert out['environment']['backend']['version'] == '1.0'
    p = store.load_progress(rec['id'])
    assert p['status'] == 'done' and p['percent'] == 100.0 and p['counts']['failed'] == 0
    assert p['done'] == p['total']
    assert out['recommendations'] and out['recommendations'][0]['is_baseline']
    assert out['memory_samples']


def test_runner_standard_custom_suites(mock):
    st, url = mock
    custom = {'prompt_sizes': [256], 'output_tokens': [16], 'reps': 2, 'context_points': [1024, 4096],
              'cache': True, 'cache_prefix_tokens': 256, 'concurrency_levels': [1, 2], 'quality_suites': ['agent'],
              'stability_seconds': 10}
    rec, req = _mk_request(url, preset='custom', extra={'custom': custom})
    runner.Runner(req).run()
    out = store.load_run(rec['id'])
    s = out['configs'][0]['summary']
    assert out['status'] == 'done'
    # 1Ki, 4Ki and the configured maximum (16Ki) are all populated and pass
    assert s['max_stable_ctx'] == 16384 and s['best_concurrency'] in (1, 2) and s['stability_ok'] is True
    assert s['cache_ttft_gain_pct'] is not None
    assert s['min_vram_avail_mb'] == 16000


def test_runner_cancel(mock):
    st, url = mock
    st.delay = 0.05
    rec, req = _mk_request(url, preset='custom', extra={'custom': {'prompt_sizes': [256], 'output_tokens': [64], 'reps': 30}})
    r = runner.Runner(req)
    th = threading.Thread(target=r.run)
    th.start()
    time.sleep(1.5)
    store.cancel_path(rec['id']).write_text('x')
    th.join(60)
    out = store.load_run(rec['id'])
    assert out['status'] == 'cancelled' and out['failures'][-1]['class'] == 'user_cancelled'
    assert store.load_progress(rec['id'])['status'] == 'cancelled'


def test_runner_fails_cleanly_when_service_down():
    rec, req = _mk_request('http://127.0.0.1:9', extra={'ready_timeout': 2})
    runner.Runner(req).run()
    out = store.load_run(rec['id'])
    assert out['status'] == 'failed'
    assert out['configs'][0]['status'] == 'failed' and out['recommendations'] == []


# ---------------------------------------------------------------- HTTP API

class FakeInstaller:
    """Enough of installer for the api: the real job worker runs the runner."""
    def __init__(self, tmp):
        import installer as real
        self.JOBS = real.JOBS
        self.JOBS_LOCK = real.JOBS_LOCK
        self._job_worker = real._job_worker
        self.cancel_job = real.cancel_job
        from pathlib import Path
        self.LOG_DIR = Path(tmp)

    def detect_media_backend(self, slug):
        return {'installed': False}


@pytest.fixture
def api(mock, tmp_path, monkeypatch):
    from flask import Flask, jsonify
    from werkzeug.serving import make_server
    import benchcenter.api as bapi
    st, url = mock
    port = int(url.rsplit(':', 1)[1])
    services = {'mock': {'name': 'Mock llama', 'loader': 'llama_cpp', 'model': 'mock-model',
                         'default_params': {'port': port, 'max_model_len': 8192, 'kv_cache_type': 'f16'}}}
    saves = []
    app = Flask('t')

    @app.route('/api/gpu')
    def gpu():
        return jsonify(st.gpus)
    srv = make_server('127.0.0.1', 0, app, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    murl = f'http://127.0.0.1:{srv.server_port}'
    bapi.CTX.clear()
    bapi.init_app(app, {'services': services, 'save_services': lambda: saves.append(1),
                        'installer': FakeInstaller(tmp_path), 'manager_url': murl})
    monkeypatch.setattr(adapters, '_help_text', lambda cmds, key: '--ctx-size N\n--cache-type-k T\n--flash-attn on')
    monkeypatch.setattr(adapters.LlamaCppAdapter, '_binary', lambda self: __file__)
    calls = []

    class Ctl:
        def __init__(self, t):
            self.t = t

        def is_running(self):
            return True

        def stop(self):
            calls.append('stop')
            return True, 'ok'

        def start(self):
            calls.append('start')
            return True, 'ok'

        def wait_ready(self, timeout=10):
            return True, 'ready'

        def smoke(self):
            return True, 'ok'
    monkeypatch.setattr(bapi, 'HttpControl', Ctl)
    yield app.test_client(), services, calls, saves, st
    srv.shutdown()


def _wait(c, rid, timeout=120):
    end = time.time() + timeout
    while time.time() < end:
        body = c.get(f'/api/benchcenter/progress/{rid}').get_json() or {}
        p = body.get('progress')
        if p is None:  # run row not visible yet on slow runners - keep polling
            time.sleep(0.3)
            continue
        if p['status'] != 'running':
            return p
        time.sleep(0.3)
    raise AssertionError('run did not finish')


def test_api_run_reconnect_history_compare(api):
    c, services, calls, saves, st = api
    t = c.get('/api/benchcenter/targets').get_json()['targets']
    assert t[0]['id'] == 'service:mock' and t[0]['running']
    est = c.post('/api/benchcenter/estimate', json={'target': 'service:mock', 'preset': 'quick'}).get_json()
    assert est['estimate']['tests'] > 0 and est['estimate']['seconds_estimate'] is None
    r = c.post('/api/benchcenter/run', json={'target': 'service:mock', 'preset': 'quick',
                                             'limits': {'min_ram_avail_mb': 0}}).get_json()
    assert r['success'], r
    rid = r['run_id']
    # a reloaded page finds the job again
    act = c.get('/api/benchcenter/active').get_json()['runs']
    assert [a['run_id'] for a in act] == [rid]
    busy = c.post('/api/benchcenter/run', json={'target': 'service:mock', 'preset': 'quick'})
    assert busy.status_code == 409
    p = _wait(c, rid)
    assert p['status'] == 'done', c.get(f'/api/benchcenter/log/{rid}').get_json()
    r2 = c.post('/api/benchcenter/run', json={'target': 'service:mock', 'preset': 'quick',
                                              'limits': {'min_ram_avail_mb': 0}}).get_json()
    _wait(c, r2['run_id'])
    runs = c.get('/api/benchcenter/runs?legacy=0').get_json()['runs']
    assert {x['id'] for x in runs} == {rid, r2['run_id']}
    cmp_ = c.post('/api/benchcenter/compare', json={'ids': [rid, r2['run_id']], 'baseline': rid}).get_json()
    other = next(x for x in cmp_['rows'] if not x['is_baseline'])
    assert other['comparable'] and other['changed_factors'] == []
    assert other['diff']['decode_tps']['pct'] == 0
    assert c.get(f'/api/benchcenter/runs/{rid}/export?fmt=csv').data.startswith(b'run_id')
    exp = json.loads(c.get(f'/api/benchcenter/runs/{rid}/export').data)
    assert exp['id'] == rid and 'key_file' not in json.dumps(exp)
    assert c.post(f'/api/benchcenter/runs/{rid}/meta', json={'name': 'n', 'tags': ['a']}).get_json()['run']['name'] == 'n'
    assert c.post('/api/benchcenter/runs/delete', json={'ids': [r2['run_id']]}).get_json()['deleted'] == [r2['run_id']]


def test_api_cancel_and_interrupted(api):
    c, services, calls, saves, st = api
    st.delay = 0.05
    r = c.post('/api/benchcenter/run', json={'target': 'service:mock', 'preset': 'custom', 'limits': {'min_ram_avail_mb': 0},
                                             'custom': {'prompt_sizes': [256], 'output_tokens': [64], 'reps': 40}}).get_json()
    rid = r['run_id']
    time.sleep(3)
    assert c.post('/api/benchcenter/cancel', json={'run_id': rid}).get_json()['success']
    p = _wait(c, rid)
    assert p['status'] == 'cancelled'
    # a run whose process vanished AND has gone quiet is reported as
    # interrupted, not running forever. The quiet part matters: a runner that is
    # still writing progress is alive whatever the pid check says, and a
    # three-second-old row must not be reconciled away under a polling client.
    p2 = dict(p, run_id='ghost', status='running', pid=999999, pid_create_time=1.0,
              updated=time.time() - 120)
    rec = schema.new_run('benchmark', 'quick', {'id': 'x'}, {})
    rec['id'] = 'ghost'
    rec['status'] = 'running'
    store.save_run(rec)
    store.write_json_atomic(store.progress_path('ghost'), p2)
    assert c.get('/api/benchcenter/active').get_json()['runs'] == []
    assert store.load_run('ghost')['status'] == 'interrupted'


def test_a_live_runner_is_never_reconciled_to_interrupted(api):
    """A progress row that keeps being written means the runner is alive.

    The windows shard once ended a healthy three-second-old run — empty log,
    status 'running' — because _pid_alive decided its runner pid had vanished,
    and the API test's next poll saw 'interrupted'. That reconciliation cannot
    trust a single pid verdict on a row that is still reporting; it waits for
    silence instead, and then the same 60 s grace the missing-pid path uses ends
    a genuinely crashed run."""
    c, services, calls, saves, st = api
    rec = schema.new_run('benchmark', 'quick', {'id': 'x'}, {})
    rec['id'] = 'live'
    rec['status'] = 'running'
    store.save_run(rec)
    row = {'run_id': 'live', 'status': 'running', 'stage': 'running', 'done': 1, 'total': 8,
           'counts': {'passed': 1, 'failed': 0, 'skipped': 0}, 'pid': 999999,
           'pid_create_time': 1.0, 'started': time.time(), 'updated': time.time(),
           'kind': 'quick', 'target': 'mock'}
    store.write_json_atomic(store.progress_path('live'), row)
    ids = [p['run_id'] for p in c.get('/api/benchcenter/active').get_json()['runs']]
    assert 'live' in ids
    assert store.load_run('live')['status'] == 'running'
    # same row, now gone quiet: the grace expires and it is reconciled
    store.write_json_atomic(store.progress_path('live'), dict(row, updated=time.time() - 120))
    assert c.get('/api/benchcenter/active').get_json()['runs'] == []
    assert store.load_run('live')['status'] == 'interrupted'


def test_api_preview_and_apply_save_only(api):
    c, services, calls, saves, st = api
    pv = c.post('/api/benchcenter/preview', json={'target': 'service:mock', 'params': {'kv_cache_type': 'q8_0'}}).get_json()
    assert pv['rows'][0]['current'] == 'f16' and pv['rows'][0]['new'] == 'q8_0' and pv['restart_required']
    assert c.post('/api/benchcenter/apply', json={'target': 'service:mock', 'params': {'kv_cache_type': 'q8_0'}}).status_code == 400
    j = c.post('/api/benchcenter/apply', json={'target': 'service:mock', 'params': {'kv_cache_type': 'q8_0'},
                                               'mode': 'save', 'confirmed': True}).get_json()
    for _ in range(50):
        job = c.get(f'/api/benchcenter/apply/{j["job"]}').get_json()['job']
        if job['status'] != 'running':
            break
        time.sleep(0.1)
    assert job['status'] == 'done' and calls == []          # saved; nothing started or stopped
    assert services['mock']['default_params']['kv_cache_type'] == 'q8_0' and saves
    assert services['mock']['default_params']['max_model_len'] == 8192   # unrelated settings untouched
    hist = c.get('/api/benchcenter/apply-history?target=service:mock').get_json()['history']
    j2 = c.post('/api/benchcenter/restore', json={'target': 'service:mock', 'history_id': hist[0]['id'],
                                                  'confirmed': True}).get_json()
    for _ in range(50):
        job = c.get(f'/api/benchcenter/apply/{j2["job"]}').get_json()['job']
        if job['status'] != 'running':
            break
        time.sleep(0.1)
    assert job['status'] == 'done' and services['mock']['default_params']['kv_cache_type'] == 'f16'


def test_api_autotune_end_to_end_restores(api):
    c, services, calls, saves, st = api
    assert c.post('/api/benchcenter/autotune', json={'target': 'service:mock'}).status_code == 400  # needs consent
    bad = c.post('/api/benchcenter/autotune', json={'target': 'service:mock', 'allow_restart': True,
                                                    'params': ['max_model_len']})
    assert bad.status_code == 400  # not tunable: no candidate values
    r = c.post('/api/benchcenter/autotune', json={
        'target': 'service:mock', 'allow_restart': True, 'params': ['kv_cache_type'], 'max_configs': 2,
        'phases': ['A', 'C', 'D', 'E', 'G', 'H'], 'context_points': [1024, 2048], 'stability_seconds': 2,
        'limits': {'min_ram_avail_mb': 0, 'min_vram_avail_mb': 0}}).get_json()
    assert r['success'], r
    p = _wait(c, r['run_id'], timeout=300)
    rec = store.load_run(r['run_id'])
    assert p['status'] == 'done', (rec['failures'], c.get(f'/api/benchcenter/log/{r["run_id"]}').get_json())
    labels = {x['label']: x for x in rec['configs']}
    assert 'baseline (current)' in labels and len(rec['configs']) == 3
    assert all(x['status'] == 'validated' for x in rec['configs'])
    assert labels['baseline (current)']['summary'].get('max_stable_ctx') == 8192  # configured max is a test point
    assert rec['recommendations']
    # restored: original value back, engine restarted (it was running)
    assert services['mock']['default_params']['kv_cache_type'] == 'f16'
    assert 'start' in calls
