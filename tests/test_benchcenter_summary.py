"""/api/benchcenter/summary: the newest measured run per service across the
Center and the legacy archives, plus the runs going on now."""
import json
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from benchcenter import api, store  # noqa: E402
from test_benchcenter_legacy import _guidellm  # noqa: E402


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv('BENCHCENTER_DIR', str(tmp_path / 'bc'))
    monkeypatch.setenv('BENCHCENTER_LEGACY_HOME', str(tmp_path / 'home'))
    api.CTX.clear()


def _native(rid, svc, created, decode=None, status='done'):
    summ = {'decode_tps': decode} if decode is not None else {}
    store.save_run({'id': rid, 'name': rid, 'kind': 'quick', 'status': status, 'created': created,
                    'finished': created + 10,
                    'target': {'id': f'service:{svc}', 'name': svc, 'backend': 'llama_cpp', 'model': 'm'},
                    'baseline_config': 'c1',
                    'configs': [{'id': 'c1', 'origin': 'baseline', 'summary': summ}]})


def _basalt(tmp_path, name, model, started, decode):
    d = tmp_path / 'home' / 'logs' / 'basalt-bench'
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(json.dumps({'model': model, 'started': started, 'status': 'done',
                                      'summary': {'decode_tps': decode, 'tests': {'pp512': 900.0}}}),
                          encoding='utf-8')


def _intel(tmp_path, name):
    g = tmp_path / 'home' / 'logs' / 'benchmarks'
    g.mkdir(parents=True, exist_ok=True)
    (g / name).write_text(json.dumps({'kind': 'intel', 'model': 'x', 'scores': {'brains': 80}}),
                          encoding='utf-8')


def test_newest_measured_run_per_service_across_sources(tmp_path):
    f = _guidellm(tmp_path)                       # service "svc", legacy GuideLLM
    os.utime(f, (1000, 1000))
    _native('old', 'svc', 500, decode=30.0)       # older Center run of the same service
    _native('new', 'svc', 2000, decode=55.0)      # newest: Center
    _native('broken', 'svc', 3000, status='failed', decode=1.0)
    _native('empty', 'svc', 4000)                 # done but measured nothing
    _native('other', 'llm2', 1500, decode=12.0)

    out = api.summary()
    keys = [s['key'] for s in out['services']]
    assert keys == ['service:svc', 'service:llm2']   # newest first
    svc = out['services'][0]
    assert svc['latest']['id'] == 'new'
    assert svc['by_source']['benchcenter']['id'] == 'new'
    assert svc['by_source']['guidellm']['headline']['decode_tps'] == 50.0
    assert out['running'] == []


def test_basalt_models_kept_apart_and_intel_left_out(tmp_path):
    _basalt(tmp_path, 'a.json', 'qwen-a', 100, 20.0)
    _basalt(tmp_path, 'b.json', 'qwen-b', 200, 25.0)
    _intel(tmp_path, 'svc_20261201_120000.json')

    out = api.summary()
    keys = sorted(s['key'] for s in out['services'])
    assert keys == ['media:basalt|qwen-a', 'media:basalt|qwen-b']
    b = next(s for s in out['services'] if s['key'] == 'media:basalt|qwen-b')
    assert b['latest']['headline']['prefill_tps'] == 900.0
    assert set(b['by_source']) == {'basalt-bench'}


def test_running_runs_listed_with_their_target(monkeypatch):
    _native('live', 'svc', time.time(), status='running')
    store.write_json_atomic(store.progress_path('live'), {
        'run_id': 'live', 'status': 'running', 'stage': 'phase A: baseline', 'phase': 'A',
        'percent': 40, 'eta_s': 120, 'pid': os.getpid(), 'pid_create_time': None,
        'started': time.time(), 'kind': 'quick', 'target': 'svc'})
    monkeypatch.setattr(api, '_pid_alive', lambda pid, ct: True)

    run = api.summary()['running']
    assert len(run) == 1
    assert run[0]['run_id'] == 'live'
    assert run[0]['target']['id'] == 'service:svc'
    assert run[0]['percent'] == 40 and run[0]['stage'] == 'phase A: baseline'


def test_summary_route(tmp_path):
    from flask import Flask
    app = Flask('t')
    api.init_app(app, {'services': {}})
    _native('new', 'svc', 2000, decode=55.0)
    res = app.test_client().get('/api/benchcenter/summary')
    body = res.get_json()
    assert res.status_code == 200 and body['success']
    assert body['services'][0]['latest']['id'] == 'new'
