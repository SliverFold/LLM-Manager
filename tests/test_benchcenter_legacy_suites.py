"""Older benchmark runners started from the Benchmark Center as adapter suites:
the manager's own endpoint runs the job, the Center follows it and turns the
archive it writes into a native record (listed once, not twice)."""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from benchcenter import api, legacy, legacy_suites as ls, store  # noqa: E402
from test_benchcenter_legacy import _guidellm  # noqa: E402

SERVICE = {'id': 'service:qwen', 'kind': 'service', 'service_key': 'qwen', 'name': 'Qwen', 'backend': 'llama_cpp',
           'model': 'Qwen4', 'running': True}
BASALT = {'id': 'media:basalt:qwen-a3b', 'kind': 'media', 'model_slug': 'qwen-a3b', 'name': 'Basalt · Qwen',
          'backend': 'basalt', 'model': None, 'running': False, 'gpu': 0}


class FakeInstaller:
    def __init__(self):
        self.JOBS = {}
        self.cancelled = []

    def cancel_job(self, job_id):
        self.cancelled.append(job_id)
        self.JOBS[job_id]['status'] = 'cancelled'


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv('BENCHCENTER_DIR', str(tmp_path / 'bc'))
    monkeypatch.setenv('BENCHCENTER_LEGACY_HOME', str(tmp_path / 'home'))
    api.CTX.clear()


@pytest.fixture
def manager(tmp_path, monkeypatch):
    """Records the manager calls; answers like /api/benchmarks/run does."""
    calls = []
    inst = FakeInstaller()
    out = tmp_path / 'home' / 'logs' / 'benchmarks' / 'qwen_20261214_120000.json'

    def post(url, path, body, timeout=60):
        calls.append((path, body))
        job = f'job-{len(calls)}'
        log = tmp_path / f'{job}.log'
        log.write_text('loading\nrunning level 1/2\n', encoding='utf-8')
        inst.JOBS[job] = {'status': 'running', 'log_file': str(log), 'result': '20261214-120000_qwen'}
        if path == '/api/basalt/bench':
            return 200, {'success': True, 'job': job}
        return 200, {'success': True, 'job': job, 'out_file': str(out)}
    monkeypatch.setattr(ls, '_post', post)
    return calls, inst, out


def test_suites_per_target_kind():
    assert ls.suites_for(SERVICE) == ['guidellm-quick', 'guidellm-full', 'brains', 'tools', 'livebench']
    assert ls.suites_for(BASALT) == ['basalt-quick', 'basalt-full']


def test_start_calls_the_manager_endpoint_and_writes_a_running_record(manager):
    calls, inst, out = manager
    rec, err = ls.start(SERVICE, 'guidellm-quick', 'http://m', inst)
    assert err is None
    assert calls == [('/api/benchmarks/run', {'service_key': 'qwen', 'suite': 'quick'})]
    saved = store.load_run(rec['id'])
    assert saved['status'] == 'running' and saved['kind'] == 'legacy-suite'
    assert saved['legacy'] == {'source': 'guidellm', 'suite': 'guidellm-quick', 'file': str(out), 'job': 'job-1'}
    assert store.load_progress(rec['id'])['job_id'] == 'job-1'


def test_basalt_suite_uses_the_basalt_endpoint_and_the_job_result_file(manager):
    calls, inst, _ = manager
    rec, err = ls.start(BASALT, 'basalt-full', 'http://m', inst)
    assert err is None
    assert calls == [('/api/basalt/bench', {'model': 'qwen-a3b', 'suite': 'full', 'gpu': 0})]
    assert rec['legacy']['file'] == str(legacy.dirs()[1] / '20261214-120000_qwen.json')


def test_refused_before_calling_the_manager(manager):
    calls, inst, _ = manager
    assert ls.start({**SERVICE, 'running': False}, 'brains', 'http://m', inst)[1].startswith('Qwen is not running')
    assert 'stop it first' in ls.start({**BASALT, 'running': True}, 'basalt-quick', 'http://m', inst)[1]
    assert 'does not apply' in ls.start(SERVICE, 'basalt-quick', 'http://m', inst)[1]
    assert calls == []


def test_manager_error_is_passed_on(monkeypatch):
    monkeypatch.setattr(ls, '_post', lambda *a, **k: (400, {'success': False, 'message': 'GuideLLM is not installed'}))
    assert ls.start(SERVICE, 'guidellm-full', 'http://m', FakeInstaller()) == (None, 'GuideLLM is not installed')


def test_finished_job_fills_the_record_and_the_archive_is_listed_once(tmp_path, manager):
    calls, inst, out = manager
    rec, _ = ls.start(SERVICE, 'guidellm-quick', 'http://m', inst)
    assert out.name == _guidellm(tmp_path, name=out.name).name   # the runner wrote its report
    inst.JOBS['job-1']['status'] = 'done'
    done = ls.follow(rec['id'], inst, poll_s=0)
    assert done['status'] == 'done'
    assert done['configs'][0]['summary']['decode_tps'] == 50.0
    assert done['legacy']['sources']['prefill_tps'] == 'estimated'
    rows = [r for r in store.list_runs() if (r.get('legacy') or {}).get('file') == str(out)]
    assert [r['id'] for r in rows] == [rec['id']]
    assert rows[0]['headline']['decode_tps'] == 50.0


def test_job_that_wrote_nothing_is_failed(manager):
    _, inst, _ = manager
    rec, _ = ls.start(SERVICE, 'guidellm-quick', 'http://m', inst)
    inst.JOBS['job-1']['status'] = 'done'
    assert ls.follow(rec['id'], inst, poll_s=0)['status'] == 'failed'
    assert store.load_progress(rec['id'])['status'] == 'failed'


def test_cancel_file_stops_the_job(manager):
    _, inst, _ = manager
    rec, _ = ls.start(SERVICE, 'brains', 'http://m', inst)
    store.cancel_path(rec['id']).write_text('1', encoding='utf-8')
    assert ls.follow(rec['id'], inst, poll_s=0)['status'] == 'cancelled'
    assert inst.cancelled == ['job-1']
    assert not store.cancel_path(rec['id']).exists()


def test_progress_stage_follows_the_job_log(manager, monkeypatch):
    _, inst, _ = manager
    rec, _ = ls.start(SERVICE, 'guidellm-full', 'http://m', inst)
    seen = []

    def sleep(_s):   # one live pass, then the job ends
        seen.append(store.load_progress(rec['id'])['stage'])
        inst.JOBS[rec['job_id']]['status'] = 'failed'
    monkeypatch.setattr(ls.time, 'sleep', sleep)
    assert ls.follow(rec['id'], inst, poll_s=0)['status'] == 'failed'
    assert seen == ['running level 1/2']


def test_route_starts_and_refuses_a_second_run(manager, monkeypatch):
    from flask import Flask
    _, inst, _ = manager
    app = Flask('t')
    api.init_app(app, {'services': {}, 'installer': inst, 'manager_url': 'http://m'})
    monkeypatch.setattr(api, 'get_target', lambda tid: SERVICE if tid == SERVICE['id'] else None)
    monkeypatch.setattr(ls, 'follow_in_background', lambda rid, i: None)
    monkeypatch.setattr(api, '_bind_pid', lambda job, rid: None)
    c = app.test_client()
    r = c.post('/api/benchcenter/legacy/run', json={'target': SERVICE['id'], 'suite': 'tools'})
    assert r.status_code == 200 and r.get_json()['success']
    r2 = c.post('/api/benchcenter/legacy/run', json={'target': SERVICE['id'], 'suite': 'brains'})
    assert r2.status_code == 409 and 'already running' in r2.get_json()['message']
    assert c.post('/api/benchcenter/legacy/run', json={'target': 'nope', 'suite': 'tools'}).status_code == 404
    suites = c.get('/api/benchcenter/legacy/suites').get_json()['suites']
    assert suites['basalt-quick']['target'] == 'basalt'
