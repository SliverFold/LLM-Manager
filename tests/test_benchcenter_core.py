"""Benchmark Center core: metrics, workloads, sandbox, quality validators,
recommendations, tuning, adapters, apply/rollback, store. Unit tests plus
seeded property checks and a pairwise matrix (no extra dependencies)."""
import itertools
import json
import os
import random
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from benchcenter import (adapters, apply as applymod, presets, quality, recommend, sandbox, schema, stats,  # noqa: E402
                         store, telemetry, tuning, workloads)


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv('BENCHCENTER_DIR', str(tmp_path / 'bc'))
    monkeypatch.setenv('BENCHCENTER_LEGACY_HOME', str(tmp_path / 'home'))


# ---------------------------------------------------------------- stats

def test_summarize_and_percentiles():
    s = stats.summarize([1, 2, 3, 4, 5, 6, 7, 8, 9, 10])
    assert s['n'] == 10 and s['median'] == 5.5 and s['min'] == 1 and s['max'] == 10
    assert s['p95'] == pytest.approx(9.55)
    assert stats.summarize([3, 4])['p95'] is None          # too few samples for a p95
    assert stats.summarize([]) is None
    assert stats.summarize([None, float('nan'), 'x']) is None  # missing is never 0


def test_rate_pct_progress_eta():
    assert stats.rate(100, 2) == 50 and stats.rate(100, 0) is None and stats.rate(None, 1) is None
    assert stats.pct_change(120, 100) == 20 and stats.pct_change(1, 0) is None
    assert stats.progress(5, 0) is None
    assert stats.eta_seconds(10, 1, 10) is None            # one step is not enough data
    assert stats.eta_seconds(10, 2, 10) == pytest.approx(40)


def test_property_progress_always_within_0_100():
    rng = random.Random(7)
    for _ in range(2000):
        d, t = rng.randint(-50, 500), rng.randint(-5, 300)
        p = stats.progress(d, t)
        assert p is None or 0.0 <= p <= 100.0
        e = stats.eta_seconds(rng.random() * 1000, d, t)
        assert e is None or e >= 0


# ---------------------------------------------------------------- schema

def test_sanitize_keeps_measurements_drops_secrets():
    rec = {'api_key': 'x', 'token': 'y', 'max_tokens': 5, 'prompt_tokens': 7, 'nested': {'Authorization': 'Bearer z',
                                                                                         'hf_token': 'q', 'ok': 1},
           'list': [{'password': 'p', 'n': 2}], 'auth': 'Bearer abc'}
    s = schema.sanitize(rec)
    assert s == {'max_tokens': 5, 'prompt_tokens': 7, 'nested': {'ok': 1}, 'list': [{'n': 2}], 'auth': 'Bearer ***'}


def test_classify_error():
    assert schema.classify_error('CUDA error: out of memory') == 'gpu_oom'
    assert schema.classify_error('failed to allocate host buffer') == 'ram_exhausted'
    assert schema.classify_error('requested context size exceeds the available memory') == 'backend_memory_guard'
    assert schema.classify_error('TimeoutError: timed out') == 'api_timeout'
    assert schema.classify_error('Connection refused') == 'connection_error'
    assert schema.classify_error('teapot', 418) == 'http_error'


def test_config_hash_order_independent():
    assert schema.config_hash({'a': 1, 'b': 2}) == schema.config_hash({'b': 2, 'a': 1})
    assert schema.config_hash({'a': 1}) != schema.config_hash({'a': 2})


# ---------------------------------------------------------------- workloads

def test_ladder_reserves_output_and_respects_limits():
    rows = workloads.filter_ladder(32768, 512)
    run = [r for r in rows if not r['skip']]
    assert [r['tokens'] for r in run] == [1024, 4096, 8192, 16384, 32768]
    assert all(r['prompt_tokens'] + 512 <= r['tokens'] for r in run)
    assert all(r['skip'] for r in rows if r['tokens'] > 32768)
    # configured max off the ladder becomes a test point
    assert any(r['tokens'] == 20000 and not r['skip'] for r in workloads.filter_ladder(20000, 256))
    assert all(r['skip'] for r in workloads.filter_ladder(None, 256, user_max=4096) if r['tokens'] > 4096)


def test_property_ladder_never_overflows_context():
    rng = random.Random(3)
    for _ in range(500):
        mx = rng.randint(512, 1 << 21)
        out = rng.randint(1, 8192)
        for r in workloads.filter_ladder(mx, out):
            if not r['skip']:
                assert r['prompt_tokens'] + out <= r['tokens'] <= mx


def test_ctx_labels_binary():
    assert workloads.ctx_label(98304) == '96Ki' and workloads.ctx_label(1 << 20) == '1Mi'
    assert workloads.ctx_label(100000) == '100000'
    assert presets._ints('64k,64ki', None, 1, 1 << 30) == [64000, 65536]  # decimal vs binary kept apart


def test_context_prompt_needles_and_sentinel():
    b = workloads.build_context_prompt(4000, 4.0, kind='code', seed=1)
    text = b['messages'][0]['content']
    assert all(n['code'] in text for n in b['expected']['needles'])
    assert text.rstrip().endswith(b['expected']['sentinel'] + '.')
    # positions really are beginning / middle / end
    offs = [text.index(n['code']) / len(text) for n in b['expected']['needles']]
    assert offs[0] < 0.25 and 0.35 < offs[1] < 0.65 and offs[2] > 0.75
    good = '\n'.join(f'{n["name"]}: {n["code"]}' for n in b['expected']['needles']) + '\n' + b['expected']['sentinel']
    assert workloads.check_context_answer(good, b['expected'])['passed']
    lost_end = '\n'.join(f'{n["name"]}: {n["code"]}' for n in b['expected']['needles'])
    chk = workloads.check_context_answer(lost_end, b['expected'])
    assert not chk['passed'] and not chk['sentinel_ok'] and chk['retrieved'] == 3


def test_deterministic_workloads():
    a = workloads.build_context_prompt(3000, 4.0, seed=9)
    b = workloads.build_context_prompt(3000, 4.0, seed=9)
    assert a == b


def test_repetition_loop():
    assert workloads.repetition_loop('intro ' + 'the same sentence again. ' * 10)
    assert not workloads.repetition_loop('a normal answer with no loops at all in it, quite short.')


# ---------------------------------------------------------------- sandbox

@pytest.mark.parametrize('code', [
    'import os\ndef f(x):\n    return x',
    'def f(x):\n    return open("x").read()',
    'def f(x):\n    return x.__class__',
    'def f(x):\n    return eval("1")',
    'def f(x):\n    return __import__("os")',
    'class A:\n    pass',
    'def f(x):\n    return "{0.__class__}".format(x)',
])
def test_sandbox_rejects_dangerous_code(code):
    assert sandbox.check_code(code)


def test_sandbox_runs_cases_and_times_out():
    ok = sandbox.run_cases('def add(a, b):\n    return a + b\n', 'add', [[[1, 2], 3], [[2, 2], 4]])
    assert ok['ok'] and ok['passed'] == 2
    bad = sandbox.run_cases('def add(a, b):\n    return a - b\n', 'add', [[[1, 2], 3]])
    assert not bad['ok'] and bad['passed'] == 0
    loop = sandbox.run_cases('def f():\n    while True:\n        pass\n', 'f', [[[], 1]], timeout=2)
    assert loop['error'] == 'timeout'


# ---------------------------------------------------------------- quality

def _res(text='', tool_calls=None, ok=True, finish='stop'):
    return {'ok': ok, 'text': text, 'tool_calls': tool_calls or [], 'finish_reason': finish,
            'metrics': {'e2e_ms': 10}, 'error': None if ok else 'boom', 'reasoning_text': ''}


def _fx(i):
    return next(f for f in quality.FIXTURES if f['id'] == i)


def test_quality_validators():
    code = '```python\ndef is_palindrome(s):\n    t=[c.lower() for c in s if c.isalnum()]\n    return t==t[::-1]\n```'
    assert quality.validate(_fx('code.implement'), _res(code), 512)['passed']
    assert not quality.validate(_fx('code.implement'), _res('```python\ndef is_palindrome(s):\n    return True\n```'), 512)['passed']
    v = quality.validate(_fx('tool.select'), _res(tool_calls=[{'name': 'read_file', 'arguments': '{"path": "src/app.py"}'}]), 512)
    assert v['passed'] and v['tool_valid']
    v = quality.validate(_fx('tool.select'), _res(tool_calls=[{'name': 'cat_file', 'arguments': '{"path": "src/app.py"}'}]), 512)
    assert not v['passed'] and v['tool_valid'] is False  # fabricated tool name
    v = quality.validate(_fx('tool.select'), _res(tool_calls=[{'name': 'read_file', 'arguments': 'path=src'}]), 512)
    assert not v['passed'] and v['tool_valid'] is False
    j = json.dumps({'title': 'Fix login bug', 'priority': 'high', 'estimate_hours': 3, 'tags': ['auth', 'bug']})
    assert quality.validate(_fx('json.schema'), _res(j), 512)['strict']
    assert not quality.validate(_fx('json.schema'), _res(j.replace('"high"', '"urgent"')), 512)['passed']
    assert quality.validate(_fx('math.arith'), _res('396'), 512)['strict']
    assert not quality.validate(_fx('math.arith'), _res('395'), 512)['passed']
    e = quality.validate(_fx('exact.output'), _res(''), 512)
    assert e['empty'] and not e['passed']
    assert quality.validate(_fx('pl.word'), _res('Niebieski'), 512)['passed']
    tr = quality.validate(_fx('exact.output'), _res('OK-7781', finish='length'), 512)
    assert tr['truncated'] and not tr['strict']


def test_gen_tests_fixture():
    good = '```python\ndef test_cases():\n    return [(3, "Fizz"), (5, "Buzz"), (15, "FizzBuzz"), (7, "7"), (9, "Fizz")]\n```'
    assert quality.validate(_fx('code.tests'), _res(good), 512)['passed']
    wrong = good.replace('(7, "7")', '(7, "Fizz")')
    assert not quality.validate(_fx('code.tests'), _res(wrong), 512)['passed']


def test_quality_score_none_when_nothing_ran():
    s = quality.score([])
    assert s['overall'] is None and s['tool_call_validity'] is None


# ---------------------------------------------------------------- recommendations

def _cfg(cid, origin='candidate', status='validated', reps=3, **summary):
    return {'id': cid, 'label': cid, 'params': {'p': cid}, 'origin': origin, 'status': status,
            'summary': summary, 'failures': [], 'repetitions': reps}


BASE = dict(decode_tps=40.0, prefill_tps=2000.0, ttft_ms=500.0, quality_score=80.0, tool_call_validity=100.0,
            min_ram_avail_mb=8000.0, min_vram_avail_mb=1500.0, max_stable_ctx=32768, aggregate_tps_best=90.0,
            error_rate=0.0)


def test_unsafe_or_failed_never_recommended():
    cfgs = [_cfg('base', 'baseline', **BASE),
            _cfg('fast_oom', **{**BASE, 'decode_tps': 80.0, 'min_vram_avail_mb': 50.0}),
            _cfg('fast_dumb', **{**BASE, 'decode_tps': 90.0, 'quality_score': 50.0}),
            _cfg('failed', status='failed', **{**BASE, 'decode_tps': 99.0}),
            _cfg('ok', **{**BASE, 'decode_tps': 48.0})]
    out = recommend.recommend(cfgs)
    ids = {r['config_id'] for r in out['recommendations']}
    assert ids <= {'base', 'ok'}
    assert {r['id'] for r in out['rejected']} == {'fast_oom', 'fast_dumb', 'failed'}
    fastest = next(r for r in out['recommendations'] if r['goal'] == 'fastest')
    assert fastest['config_id'] == 'ok'
    assert 'improves generation speed by 20%' in fastest['explanation']
    assert fastest['changes']['decode_tps'] == pytest.approx(20.0)


def test_required_context_and_tool_regression_reject():
    cfgs = [_cfg('base', 'baseline', **BASE), _cfg('short', **{**BASE, 'max_stable_ctx': 8192, 'decode_tps': 60.0}),
            _cfg('notools', **{**BASE, 'tool_call_validity': 50.0, 'decode_tps': 60.0})]
    out = recommend.recommend(cfgs, req={'required_ctx': 16384})
    assert {r['id'] for r in out['rejected']} == {'short', 'notools'}


def test_missing_metrics_lower_confidence_not_perfect_score():
    partial = {k: v for k, v in BASE.items() if k != 'quality_score'}
    cfgs = [_cfg('base', 'baseline', **BASE), _cfg('noq', **{**partial, 'decode_tps': 60.0})]
    sc = recommend.score(cfgs, recommend.PROFILES['coding_agent']['weights'])
    assert 'quality' in sc['noq'][1]
    rec = next(r for r in recommend.recommend(cfgs)['recommendations'] if r['config_id'] == 'noq')
    assert rec['confidence'] in ('medium', 'low') and rec['validation_status'] == 'incomplete'


def test_pareto_front():
    a = _cfg('a', **{**BASE, 'decode_tps': 50.0, 'min_vram_avail_mb': 1000.0})
    b = _cfg('b', **{**BASE, 'decode_tps': 40.0, 'min_vram_avail_mb': 3000.0})
    c = _cfg('c', **{**BASE, 'decode_tps': 39.0, 'min_vram_avail_mb': 900.0})  # dominated by both
    assert set(recommend.pareto([a, b, c])) == {'a', 'b'}


def test_property_ranking_deterministic_and_valid_only():
    rng = random.Random(11)
    for trial in range(60):
        cfgs = [_cfg('base', 'baseline', **BASE)]
        for i in range(rng.randint(1, 8)):
            s = {k: (v * rng.uniform(0.5, 1.5) if isinstance(v, float) else v) for k, v in BASE.items()}
            if rng.random() < 0.2:
                s.pop(rng.choice(list(s)))
            cfgs.append(_cfg(f'c{i}', status=rng.choice(['validated', 'validated', 'failed', 'unstable', 'estimated']), **s))
        out1 = recommend.recommend(cfgs)
        out2 = recommend.recommend(list(reversed(cfgs)))
        assert [(r['goal'], r['config_id']) for r in out1['recommendations']] == \
            [(r['goal'], r['config_id']) for r in out2['recommendations']]
        bad = {c['id'] for c in cfgs if recommend.constraints(c, cfgs[0], recommend.DEFAULT_REQ)}
        assert not bad & {r['config_id'] for r in out1['recommendations']}


# ---------------------------------------------------------------- tuning

PARAMS = [{'id': 'kv', 'tune_values': ['int8', 'q4_0', 'fp8']}, {'id': 'spec', 'tune_values': [0, 4, 8]},
          {'id': 'workers', 'tune_values': [4, 8]}]


def test_individual_skips_baseline_values_and_respects_budget():
    base = {'kv': 'int8', 'spec': 4, 'workers': 8}
    c = tuning.individual(base, PARAMS, 100)
    assert len(c) == 2 + 2 + 1
    assert all(sum(1 for k in base if x['params'][k] != base[k]) == 1 for x in c)
    assert len(tuning.individual(base, PARAMS, 3)) == 3


def test_promising_and_pairwise_bounded():
    base = _cfg('b', 'baseline', **BASE)
    base['params'] = {'kv': 'int8', 'spec': 4, 'workers': 8}
    scr = []
    for k, v, d in (('kv', 'q4_0', 45.0), ('spec', 8, 44.0), ('workers', 4, 39.0)):
        c = _cfg(f'{k}{v}', **{**BASE, 'decode_tps': d})
        c['params'] = {**base['params'], k: v}
        scr.append(c)
    prom = tuning.promising(base, scr)
    assert [p[0] for p in prom] == ['kv', 'spec']
    combos = tuning.combinations(base['params'], prom, 10)
    assert len(combos) == 1 and combos[0]['params'] == {'kv': 'q4_0', 'spec': 8, 'workers': 8}
    assert tuning.should_stop(100, 50, 0, 10) and tuning.should_stop(1, 0, 10, 10) and not tuning.should_stop(1, 0, 1, 10)


# ---------------------------------------------------------------- adapters

class FakeBT:
    OPTION_SCHEMA = [dict(key='kv', type='select', options=['int8', 'q4_0']),
                     dict(key='spec', type='int', min=0, max=32),
                     dict(key='max-context', type='int', min=1024, max=1048576),
                     dict(key='pool-workers', type='int', min=1, max=256)]

    def __init__(self):
        self.store = {}

    def load_options(self, d, p):
        return dict(self.store.get(p, {}))

    def save_options(self, d, p, o):
        self.store[p] = dict(o)
        return dict(o), None


def _basalt(monkeypatch, help_text='--kv <fmt>\n--spec N\n--max-context N'):
    monkeypatch.setattr(adapters, '_help_text', lambda cmds, key: help_text)
    monkeypatch.setattr(adapters.BasaltAdapter, '_exe', lambda self, t: __import__('pathlib').Path(__file__))
    bt = FakeBT()
    ad = adapters.BasaltAdapter({'basalt_tools': bt})
    return ad, bt, {'id': 'media:basalt:x', 'dir': '.', 'pack_name': 'x.basalt', 'name': 'x'}


def test_basalt_capabilities_only_verified_are_tunable(monkeypatch):
    ad, _, t = _basalt(monkeypatch)
    caps = {p.id: p for p in ad.capabilities(t)}
    assert caps['kv'].verified is True and caps['pool-workers'].verified is False
    tun = {p.id for p in ad.tunable(t)}
    assert 'kv' in tun and 'spec' in tun and 'pool-workers' not in tun  # not in this build's --help
    ad2, _, t2 = _basalt(monkeypatch, help_text=None)
    monkeypatch.setattr(adapters, '_help_text', lambda cmds, key: None)
    assert ad2.tunable(t2) == []  # could not check: never auto-tuned


def test_validate_and_diff_touch_only_selected(monkeypatch):
    ad, bt, t = _basalt(monkeypatch)
    assert ad.validate(t, {'kv': 'bogus'})[1]
    assert ad.validate(t, {'nope': 1})[1]
    bt.store['x.basalt'] = {'kv': 'int8', 'spec': 4, 'max-context': 32768}
    ad.write(t, {'spec': 8})
    assert bt.store['x.basalt'] == {'kv': 'int8', 'spec': 8, 'max-context': 32768}
    rows = adapters.diff(ad.capabilities(t), ad.current(t), {'spec': 8, 'kv': 'q4_0'})
    assert {r['param']: r['changed'] for r in rows} == {'spec': False, 'kv': True}


def test_property_unsupported_values_never_validate(monkeypatch):
    ad, _, t = _basalt(monkeypatch)
    rng = random.Random(5)
    for _ in range(300):
        k = rng.choice(['kv', 'spec', 'max-context', 'pool-workers', 'ghost'])
        v = rng.choice(['int8', 'q4_0', 'fp64', -1, 0, 33, 4096, 10 ** 9, '', None])
        clean, err = ad.validate(t, {k: v})
        if err is None:
            for kk, vv in clean.items():
                spec = next(o for o in FakeBT.OPTION_SCHEMA if o['key'] == kk)
                if vv is None:
                    continue
                if spec['type'] == 'int':
                    assert spec['min'] <= vv <= spec['max']
                else:
                    assert vv in spec['options']


def test_llama_adapter_reads_and_writes_default_params(monkeypatch):
    monkeypatch.setattr(adapters, '_help_text', lambda cmds, key: '--ctx-size N\n--cache-type-k T\n--flash-attn on|off\n-ub N')
    monkeypatch.setattr(adapters.LlamaCppAdapter, '_binary', lambda self: __file__)
    saved = []
    svcs = {'s1': {'loader': 'llama_cpp', 'default_params': {'port': 8010, 'max_model_len': 8192, 'gpus': [0]}}}
    ad = adapters.LlamaCppAdapter({'services': svcs, 'save_services': lambda: saved.append(1)})
    t = {'id': 'service:s1', 'service_key': 's1', 'gpu_vendor': 'nvidia'}
    caps = {p.id: p for p in ad.capabilities(t)}
    assert caps['kv_cache_type'].verified and ['fa-on'] in caps['perf_preset'].tune_values
    ad.write(t, {'kv_cache_type': 'q8_0'})
    assert svcs['s1']['default_params'] == {'port': 8010, 'max_model_len': 8192, 'gpus': [0], 'kv_cache_type': 'q8_0'}
    assert saved


# ---------------------------------------------------------------- apply / rollback

class FakeControl:
    def __init__(self, running=False, start_ok=True, ready_ok=True, smoke_ok=True):
        self.running = running
        self.start_ok, self.ready_ok, self.smoke_ok = start_ok, ready_ok, smoke_ok
        self.calls = []

    def is_running(self):
        return self.running

    def stop(self):
        self.calls.append('stop')
        self.running = False
        return True, 'stopped'

    def start(self):
        self.calls.append('start')
        self.running = self.start_ok
        return self.start_ok, 'start'

    def wait_ready(self):
        self.calls.append('ready')
        return self.ready_ok, 'ready' if self.ready_ok else 'model failed to load'

    def smoke(self):
        return self.smoke_ok, 'ok' if self.smoke_ok else 'bad output'


def test_save_only_never_starts_a_stopped_service(monkeypatch):
    ad, bt, t = _basalt(monkeypatch)
    bt.store['x.basalt'] = {'kv': 'int8'}
    ctl = FakeControl(running=False)
    job = applymod.run_apply(ad, t, {'kv': 'q4_0'}, 'save', ctl)
    assert job['status'] == 'done' and ctl.calls == [] and not ctl.running
    assert bt.store['x.basalt'] == {'kv': 'q4_0'}
    h = applymod.history(t['id'])
    assert h[-1]['before'] == {'kv': 'int8'} and h[-1]['after'] == {'kv': 'q4_0'}


def test_failed_start_rolls_back_and_restarts_previous(monkeypatch):
    ad, bt, t = _basalt(monkeypatch)
    bt.store['x.basalt'] = {'kv': 'int8', 'spec': 4}
    ctl = FakeControl(running=True, ready_ok=False)
    job = applymod.run_apply(ad, t, {'kv': 'q4_0'}, 'restart', ctl)
    assert job['status'] == 'rolled_back'
    assert bt.store['x.basalt'] == {'kv': 'int8', 'spec': 4}
    assert ctl.calls[:3] == ['stop', 'start', 'ready'] and ctl.calls.count('start') == 2


def test_validate_failure_rolls_back(monkeypatch):
    ad, bt, t = _basalt(monkeypatch)
    bt.store['x.basalt'] = {'spec': 4}
    job = applymod.run_apply(ad, t, {'spec': 8}, 'validate', FakeControl(running=True, smoke_ok=False))
    assert job['status'] == 'rolled_back' and bt.store['x.basalt'] == {'spec': 4}


def test_unverified_flag_and_lock(monkeypatch):
    ad, bt, t = _basalt(monkeypatch)
    job = applymod.run_apply(ad, t, {'pool-workers': 8}, 'save', FakeControl())
    assert job['status'] == 'failed' and 'does not have' in job['message']
    applymod.lock(t['id'], 'someone')
    try:
        job = applymod.run_apply(ad, t, {'kv': 'q4_0'}, 'save', FakeControl())
        assert job['status'] == 'failed' and 'another job' in job['message']
    finally:
        applymod.unlock(t['id'], 'someone')


def test_restore_previous_configuration(monkeypatch):
    ad, bt, t = _basalt(monkeypatch)
    bt.store['x.basalt'] = {'kv': 'int8'}
    j = applymod.run_apply(ad, t, {'kv': 'q4_0', 'spec': 8}, 'save', FakeControl())
    j2, err = applymod.restore_entry(ad, t, j['history_id'], 'save', FakeControl())
    assert err is None and j2['status'] == 'done' and bt.store['x.basalt'] == {'kv': 'int8'}


def test_preview_warnings(monkeypatch):
    ad, bt, t = _basalt(monkeypatch)
    bt.store['x.basalt'] = {'kv': 'int8'}
    rec = {'finished': 0, 'environment': {'hardware_fingerprint': 'a', 'backend': {'version': '0.7'},
                                          'model': {'fingerprint': {'value': 'm1'}}}, 'configs': []}
    now = {'hardware_fingerprint': 'b', 'backend': {'version': '0.8'}, 'model': {'fingerprint': {'value': 'm2'}}}
    pv = applymod.preview(ad, t, {'kv': 'q4_0'}, rec=rec, env_now=now, running=True)
    texts = ' '.join(w['text'] for w in pv['warnings'])
    for part in ('restart', 'interrupts active requests', 'Hardware changed', 'model file changed',
                 'Backend version changed', 'outdated'):
        assert part in texts
    assert pv['rows'] == [{'param': 'kv', 'name': 'kv', 'current': 'int8', 'new': 'q4_0', 'changed': True,
                           'restart_required': True}]


# ---------------------------------------------------------------- pairwise matrix

def _pairwise(factors):
    """Greedy all-pairs covering set."""
    names = list(factors)
    need = {(a, va, b, vb) for a, b in itertools.combinations(names, 2) for va in factors[a] for vb in factors[b]}
    rows = []
    allrows = [dict(zip(names, combo)) for combo in itertools.product(*(factors[n] for n in names))]

    def cov(row):
        return {(a, row[a], b, row[b]) for a, b in itertools.combinations(names, 2)} & need
    while need:
        best = max(allrows, key=lambda r: len(cov(r)))
        rows.append(best)
        need -= cov(best)
    return rows


def test_pairwise_backend_matrix(monkeypatch):
    factors = {'backend': ['basalt', 'llama_cpp'], 'ctx': [4096, 32768, 262144], 'kv': ['int8', 'q4_0', 'bogus'],
               'concurrency': [1, 4], 'spec': [0, 8], 'mem_floor': [512, 16384], 'running': [True, False]}
    rows = _pairwise(factors)
    assert len(rows) < 40  # far below the 288-row Cartesian product
    for row in rows:
        ad, bt, t = _basalt(monkeypatch)
        params = {'kv': row['kv'], 'spec': row['spec'], 'max-context': row['ctx']}
        clean, err = ad.validate(t, params)
        assert (err is not None) == (row['kv'] == 'bogus')       # unsupported value never passes
        ladder = workloads.filter_ladder(row['ctx'], 256)
        assert all(r['tokens'] <= row['ctx'] for r in ladder if not r['skip'])
        cfg = _cfg('c', **{**BASE, 'min_ram_avail_mb': 4000.0, 'best_concurrency': row['concurrency']})
        why = recommend.constraints(cfg, None, {**recommend.DEFAULT_REQ, 'min_ram_avail_mb': row['mem_floor']})
        assert bool(why) == (row['mem_floor'] > 4000)
        if not err:
            ctl = FakeControl(running=row['running'])
            job = applymod.run_apply(ad, t, clean, 'save', ctl)
            assert job['status'] == 'done' and ctl.running == row['running']  # save never starts/stops


# ---------------------------------------------------------------- store

def test_store_roundtrip_filter_sort_meta_delete_csv():
    r1 = schema.new_run('benchmark', 'quick', {'id': 't1', 'name': 'One', 'backend': 'basalt'}, {'api_key': 'x'})
    c = schema.new_config({'kv': 'int8'}, 'base', origin='baseline')
    c['summary'] = {'decode_tps': 50.0}
    r1['configs'] = [c]
    r1['status'] = 'done'
    store.save_run(r1)
    r2 = schema.new_run('benchmark', 'deep', {'id': 't2', 'name': 'Two', 'backend': 'llama_cpp'}, {})
    r2['configs'] = [dict(schema.new_config({}, 'b', origin='baseline'), summary={'decode_tps': 70.0})]
    store.save_run(r2)
    assert 'api_key' not in store.load_run(r1['id'])['request']
    rows = store.list_runs(sort='decode_tps', include_legacy=False)
    assert [r['id'] for r in rows] == [r2['id'], r1['id']]
    assert [r['id'] for r in store.list_runs(backend='basalt', include_legacy=False)] == [r1['id']]
    store.update_meta(r1['id'], name='renamed', tags=['x', 'x', 'y'], favorite=True)
    assert [r['name'] for r in store.list_runs(favorite=True, include_legacy=False)] == ['renamed']
    assert store.list_runs(tag='y', include_legacy=False)[0]['tags'] == ['x', 'y']
    csv_text = store.export_csv(store.load_run(r1['id']))
    assert 'decode_tps' in csv_text.splitlines()[0] and '50.0' in csv_text
    assert store.delete_runs([r1['id'], '../etc']) == [r1['id']]
    assert store.load_run(r1['id']) is None


def test_legacy_archives_listed_read_only(tmp_path):
    g = tmp_path / 'home' / 'logs' / 'benchmarks'
    g.mkdir(parents=True)
    (g / 'svc_20260101_000000.json').write_text(json.dumps({'benchmarks': []}))
    b = tmp_path / 'home' / 'logs' / 'basalt-bench'
    b.mkdir(parents=True)
    (b / '20260101-x.json').write_text(json.dumps({'model': 'm.basalt', 'summary': {'decode_tps': 61.2}, 'status': 'done'}))
    rows = store.list_runs()
    kinds = {r['legacy']['source'] for r in rows}
    assert kinds == {'guidellm', 'basalt-bench'}
    assert next(r for r in rows if r['legacy']['source'] == 'basalt-bench')['headline']['decode_tps'] == 61.2
    assert store.delete_runs([r['id'] for r in rows]) == []  # legacy never deleted from here
    assert (g / 'svc_20260101_000000.json').exists()


# ---------------------------------------------------------------- telemetry & presets

def test_limits_unknown_never_trips():
    lim = telemetry.clean_limits({'min_ram_avail_mb': 4096})
    assert telemetry.check_limits({'ram_avail_mb': None, 'gpus': [{'memory_free_mb': None}]}, lim) is None
    assert telemetry.check_limits({'ram_avail_mb': 1000, 'gpus': []}, lim)[0] == 'ram_exhausted'
    assert telemetry.check_limits({'ram_avail_mb': 9000, 'gpus': [{'index': 0, 'memory_free_mb': 10}]}, lim)[0] == 'safety_abort'
    assert telemetry.check_limits({'ram_avail_mb': 9000, 'gpus': [{'index': 0, 'temperature_c': 99}]}, lim)


def test_normalize_gpu_missing_is_none():
    g = telemetry.normalize_gpu({'name': 'X', 'memory_total': 0, 'temperature': 0, 'power_draw': 'n/a'})
    assert g['memory_total_mb'] is None and g['temperature_c'] is None and g['power_w'] is None


def test_window_stats_and_energy():
    s = [{'t': 0, 'ram_avail_mb': 9000, 'ram_used_mb': 7000, 'swap_used_mb': 10, 'cpu_pct': 5, 'engine_rss_mb': None,
          'gpus': [{'memory_used_mb': 10000, 'memory_free_mb': 14000, 'temperature_c': 60, 'power_w': 100}]},
         {'t': 10, 'ram_avail_mb': 8000, 'ram_used_mb': 8000, 'swap_used_mb': 30, 'cpu_pct': 50, 'engine_rss_mb': None,
          'gpus': [{'memory_used_mb': 12000, 'memory_free_mb': 12000, 'temperature_c': 70, 'power_w': 300}]}]
    w = telemetry.window_stats(s)
    assert w['min_ram_avail_mb'] == 8000 and w['peak_vram_mb'] == 12000 and w['min_vram_avail_mb'] == 12000
    assert w['swap_growth_mb'] == 20 and w['peak_engine_rss_mb'] is None
    assert telemetry.energy_joules(s) == pytest.approx(2000)


def test_model_fingerprint_cached_and_invalidated(tmp_path):
    f = tmp_path / 'm.gguf'
    f.write_bytes(b'a' * 1000)
    fp1 = telemetry.model_fingerprint(str(f))
    assert telemetry.model_fingerprint(str(f)) == fp1
    f.write_bytes(b'b' * 1001)
    assert telemetry.model_fingerprint(str(f))['value'] != fp1['value']
    assert telemetry.model_quantization('Qwen4-35B-A3B-NVFP4.basalt') == 'NVFP4'
    assert telemetry.model_quantization('x-Q4_K_M.gguf') == 'Q4_K_M'


def test_presets_count_and_estimate():
    for p in ('quick', 'standard', 'deep'):
        plan = presets.build_plan(p)
        est = presets.estimate(plan, 32768)
        assert est['tests'] == presets.count_tests(plan, 32768) and est['requests'] > 0
        assert est['seconds_estimate'] is None  # no prior run -> no invented duration
    est = presets.estimate(presets.build_plan('quick'), 8192, prior={'prefill_tps': 1000, 'decode_tps': 50})
    assert est['seconds_estimate'] > 0 and est['seconds_source']
    plan = presets.build_plan('custom', {'prompt_sizes': '1k, 4Ki', 'reps': 99, 'concurrency_levels': [1, 2, 999],
                                         'quality_suites': ['coding', 'nope']})
    assert plan['perf']['prompt_sizes'] == [1000, 4096] and plan['perf']['reps'] == 50
    assert plan['concurrency']['levels'] == [1, 2] and plan['quality'] == ['coding']
