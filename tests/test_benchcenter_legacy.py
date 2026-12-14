"""Old GuideLLM / basalt-bench archives in the Benchmark Center: their numbers
in the Center's units (single-stream decode/prefill vs aggregate throughput
kept apart) and legacy rows selectable in Comparison, labelled by source."""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from benchcenter import api, legacy, store  # noqa: E402


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv('BENCHCENTER_DIR', str(tmp_path / 'bc'))
    monkeypatch.setenv('BENCHCENTER_LEGACY_HOME', str(tmp_path / 'home'))


def _stat(mean, p95=None, total=None):
    s = {'mean': mean, 'percentiles': {'p50': mean, 'p95': p95 if p95 is not None else mean}}
    if total is not None:
        s['total_sum'] = total
    return {'successful': s}


def _level(strategy, ok, err, out_tps, ttft_ms, itl_ms, prompt_mean, latency_s):
    return {
        'config': {'strategy': strategy},
        'duration': 30.0,
        'metrics': {
            'request_totals': {'total': ok + err, 'successful': ok, 'errored': err, 'incomplete': 0},
            'output_tokens_per_second': _stat(out_tps),
            'time_to_first_token_ms': _stat(ttft_ms, p95=ttft_ms * 2),
            'inter_token_latency_ms': _stat(itl_ms),
            'prompt_token_count': _stat(prompt_mean, total=prompt_mean * ok),
            'request_latency': _stat(latency_s),
        },
    }


def _guidellm(tmp_path, name='svc_20261201_120000.json', levels=None):
    g = tmp_path / 'home' / 'logs' / 'benchmarks'
    g.mkdir(parents=True, exist_ok=True)
    raw = {'config': {'spec': {'backend': {'model': 'Qwen4-35B'}}},
           'benchmarks': levels if levels is not None else [
               _level({'type_': 'synchronous'}, 10, 0, 48.0, 250.0, 20.0, 2000, 6.0),
               _level({'type_': 'concurrent', 'streams': 8}, 78, 2, 310.0, 900.0, 25.0, 2000, 9.0),
           ]}
    (g / name).write_text(json.dumps(raw), encoding='utf-8')
    return g / name


def test_guidellm_mapped_to_center_units(tmp_path):
    _guidellm(tmp_path)
    row = next(r for r in store.list_runs() if r['legacy']['source'] == 'guidellm')
    h = row['headline']
    assert h['decode_tps'] == 50.0          # single stream: 1000 / ITL 20 ms
    assert h['tpot_ms'] == 20.0
    assert h['ttft_ms'] == 250.0
    assert h['prefill_tps'] == 8000.0       # estimated: 2000 prompt tokens / 0.25 s TTFT
    assert h['e2e_ms'] == 6000.0
    assert h['aggregate_tps_best'] == 310.0  # aggregate throughput stays in its own key
    assert h['best_concurrency'] == 8
    assert h['error_rate'] == pytest.approx(2 / 90)
    assert h['quality_score'] is None
    assert row['target']['model'] == 'Qwen4-35B'
    assert row['legacy']['sources']['prefill_tps'] == 'estimated'


def test_guidellm_without_single_stream_level_has_no_single_stream_numbers(tmp_path):
    _guidellm(tmp_path, levels=[_level({'type_': 'concurrent', 'streams': 4}, 40, 0, 200.0, 500.0, 20.0, 1000, 5.0)])
    h = next(r for r in store.list_runs() if r['legacy']['source'] == 'guidellm')['headline']
    assert h['decode_tps'] is None and h['prefill_tps'] is None and h['ttft_ms'] is None
    assert h['aggregate_tps_best'] == 200.0 and h['best_concurrency'] == 4


def test_guidellm_rate_level_without_streams_is_not_single_stream(tmp_path):
    _guidellm(tmp_path, levels=[_level({'type_': 'throughput'}, 40, 0, 500.0, 800.0, 30.0, 1000, 5.0)])
    h = next(r for r in store.list_runs() if r['legacy']['source'] == 'guidellm')['headline']
    assert h['decode_tps'] is None
    assert h['aggregate_tps_best'] == 500.0 and h['best_concurrency'] is None


def test_failed_guidellm_run_has_no_numbers(tmp_path):
    _guidellm(tmp_path, levels=[_level({'type_': 'synchronous'}, 0, 5, 0.0, 0.0, 0.0, 0, 0.0)])
    h = dict(next(r for r in store.list_runs() if r['legacy']['source'] == 'guidellm')['headline'])
    assert h.pop('error_rate') == 1.0
    assert all(v is None for v in h.values())


def test_intel_report_keeps_scores_out_of_perf_lane(tmp_path):
    g = tmp_path / 'home' / 'logs' / 'benchmarks'
    g.mkdir(parents=True)
    (g / 'svc_20261201_130000.json').write_text(json.dumps({'kind': 'intel', 'suite': 'brains', 'scores': [{'name': 'x', 'score': 0.9}]}))
    row = next(r for r in store.list_runs() if r['legacy']['source'] == 'intel')
    assert all(v is None for v in row['headline'].values())


def test_basalt_bench_prefill_from_largest_pp_test(tmp_path):
    b = tmp_path / 'home' / 'logs' / 'basalt-bench'
    b.mkdir(parents=True)
    (b / '20261201-x.json').write_text(json.dumps({
        'model': 'm.basalt', 'status': 'done', 'started': 1796000000,
        'summary': {'decode_tps': 61.2, 'tests': {'tg conv': 60.0, 'pp512': 1500.0, 'pp16384': 900.0}}}))
    h = next(r for r in store.list_runs() if r['legacy']['source'] == 'basalt-bench')['headline']
    assert h['decode_tps'] == 61.2 and h['prefill_tps'] == 900.0


def test_parse_is_cached_until_file_changes(tmp_path, monkeypatch):
    f = _guidellm(tmp_path)
    calls = []
    real = legacy._parse_guidellm
    monkeypatch.setattr(legacy, '_parse_guidellm', lambda raw: calls.append(1) or real(raw))
    store.list_runs()
    store.list_runs()
    assert len(calls) == 1
    raw = json.loads(f.read_text())
    raw['benchmarks'] = raw['benchmarks'][:1]
    f.write_text(json.dumps(raw) + ' ')
    store.list_runs()
    assert len(calls) == 2


def test_legacy_runs_compare_with_center_runs(tmp_path):
    _guidellm(tmp_path)
    rid = 'legacy-guidellm-svc_20261201_120000'
    rec = store.load_any(rid)
    assert rec and rec['legacy']['source'] == 'guidellm'
    assert store.load_run(rid) is None      # never treated as an editable Center run
    native = {'id': 'r1', 'name': 'center', 'created': 1, 'baseline_config': 'c1',
              'configs': [{'id': 'c1', 'summary': {'decode_tps': 40.0, 'prefill_tps': 4000.0}}]}
    out = api.compare([native, rec], 'r1')
    row = next(r for r in out['rows'] if r['id'] == rid)
    assert row['source'] == 'guidellm'
    assert next(r for r in out['rows'] if r['id'] == 'r1')['source'] == 'benchcenter'
    assert row['diff']['decode_tps']['abs'] == 10.0
    assert not row['comparable']
    assert row['series']['concurrency'] == [
        {'level': 1, 'aggregate_tps': 48.0, 'per_agent_tps': 50.0, 'ttft_p95_ms': 500.0},
        {'level': 8, 'aggregate_tps': 310.0, 'per_agent_tps': 40.0, 'ttft_p95_ms': 1800.0}]


def test_load_any_rejects_unknown_and_missing_legacy_ids(tmp_path):
    assert store.load_any('legacy-guidellm-nothere') is None
    assert store.load_any('legacy-bogus-x') is None
    assert store.load_any('../x') is None
