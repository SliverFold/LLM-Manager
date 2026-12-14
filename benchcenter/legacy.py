"""Older benchmark archives as read-only Benchmark Center rows and records.

GuideLLM reports (~/logs/benchmarks/<service>_<ts>.json, also the intel
brains/tools reports there) and basalt-bench runs (~/logs/basalt-bench/*.json)
are mapped into the Center's summary keys so they can be listed, sorted and
compared next to native runs. The files are only read, never changed.

Units. The Center's decode/prefill/TTFT numbers are single-stream, so they are
taken only from a GuideLLM synchronous (concurrency 1) level:
  decode_tps  = 1000 / mean inter-token latency (ms)
  prefill_tps = mean prompt tokens / mean TTFT  (estimated: TTFT also holds
                queueing and the first decode step)
GuideLLM's output tok/s is aggregate throughput across concurrent requests;
it only feeds aggregate_tps_best / best_concurrency, the Center's throughput
lane. Intel reports carry quality scores on a different ruler: their
performance numbers stay empty."""
import json
import os
import re
from pathlib import Path

from . import schema

# path -> ((mtime_ns, size), parsed). Parsing a large report on every history
# refresh is slow, and the files rarely change.
_CACHE = {}

SOURCES = ('guidellm', 'intel', 'basalt')


def dirs():
    home = Path(os.environ.get('BENCHCENTER_LEGACY_HOME') or Path.home())
    return home / 'logs' / 'benchmarks', home / 'logs' / 'basalt-bench'


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _succ(m, key='mean'):
    s = (m or {}).get('successful') if isinstance(m, dict) else None
    if not isinstance(s, dict):
        return None
    if key in ('p50', 'p95'):
        return _num((s.get('percentiles') or {}).get(key))
    return _num(s.get(key))


def _concurrency(strategy):
    """Concurrent streams of a GuideLLM level; None for rate-based strategies
    (throughput, constant, poisson), whose concurrency is not fixed."""
    streams = strategy.get('streams') or strategy.get('max_concurrency')
    if streams:
        return int(streams)
    kind = strategy.get('type_') or strategy.get('type')
    return 1 if kind in (None, 'synchronous') else None


def _parse_guidellm(raw):
    levels = []
    for b in raw.get('benchmarks') or []:
        m = b.get('metrics') or {}
        rt = m.get('request_totals') or {}
        ok = _num(rt.get('successful')) or 0
        prompt = _succ(m.get('prompt_token_count'))
        if prompt is None and ok:
            total = _succ(m.get('prompt_token_count'), 'total_sum')
            prompt = total / ok if total is not None else None
        itl = _succ(m.get('inter_token_latency_ms'))
        tpot = _succ(m.get('time_per_output_token_ms'))
        lat = _succ(m.get('request_latency'))
        levels.append({
            'concurrency': _concurrency((b.get('config') or {}).get('strategy') or {}),
            'reqs': _num(rt.get('total')) or 0, 'ok': ok, 'err': _num(rt.get('errored')) or 0,
            'output_tps': _succ(m.get('output_tokens_per_second')),
            'ttft_ms': _succ(m.get('time_to_first_token_ms')),
            'ttft_ms_p95': _succ(m.get('time_to_first_token_ms'), 'p95'),
            'itl_ms': itl, 'tpot_ms': tpot if tpot is not None else itl,
            'prompt_tokens': prompt,
            'e2e_ms': lat * 1000 if lat is not None else None,
        })
    levels.sort(key=lambda lv: (lv['concurrency'] is None, lv['concurrency'] or 0))

    s = {k: None for k in schema.SUMMARY_KEYS}
    reqs = sum(lv['reqs'] for lv in levels)
    if reqs:
        s['error_rate'] = sum(lv['err'] for lv in levels) / reqs
    good = [lv for lv in levels if lv['ok'] > 0]
    c1 = next((lv for lv in good if lv['concurrency'] == 1), None)
    if c1:
        itl, ttft = c1['itl_ms'], c1['ttft_ms']
        s['decode_tps'] = round(1000.0 / itl, 2) if itl else None
        s['tpot_ms'] = c1['tpot_ms']
        s['ttft_ms'] = ttft
        s['e2e_ms'] = c1['e2e_ms']
        if ttft and c1['prompt_tokens']:
            s['prefill_tps'] = round(c1['prompt_tokens'] / (ttft / 1000.0), 1)
    agg = [lv for lv in good if lv['output_tps'] is not None]
    if agg:
        best = max(agg, key=lambda lv: lv['output_tps'])
        s['aggregate_tps_best'] = best['output_tps']
        s['best_concurrency'] = best['concurrency']
    model = (((raw.get('config') or {}).get('spec') or {}).get('backend') or {}).get('model')
    return {'summary': s, 'levels': good, 'model': model}


def _parse_basalt(raw):
    s = {k: None for k in schema.SUMMARY_KEYS}
    summ = raw.get('summary') or {}
    s['decode_tps'] = _num(summ.get('decode_tps'))
    # pp<N> tests are prompt processing at N tokens; the longest is the
    # closest to the Center's long-prompt prefill.
    pp = [(int(m.group(1)), _num(v)) for k, v in (summ.get('tests') or {}).items()
          if (m := re.fullmatch(r'pp(\d+)', str(k)))]
    pp = [x for x in pp if x[1] is not None]
    if pp:
        s['prefill_tps'] = max(pp)[1]
    return {'summary': s, 'levels': [], 'model': raw.get('model')}


def _parsed(f, kind):
    """(raw, parsed) for an archive file, parsed once per file version."""
    try:
        st = f.stat()
        raw = json.loads(f.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None, None
    if not isinstance(raw, dict):
        return None, None
    if kind == 'guidellm' and raw.get('kind') == 'intel':
        kind = 'intel'
    stamp = (st.st_mtime_ns, st.st_size, kind)
    hit = _CACHE.get(str(f))
    if hit and hit[0] == stamp:
        return raw, hit[1]
    if kind == 'intel':
        p = {'summary': {k: None for k in schema.SUMMARY_KEYS}, 'levels': [], 'model': raw.get('model')}
    elif kind == 'basalt':
        p = _parse_basalt(raw)
    else:
        p = _parse_guidellm(raw)
    p['kind'] = kind
    _CACHE[str(f)] = (stamp, p)
    return raw, p


_SOURCE_NOTES = {
    'guidellm': {'decode_tps': 'measured: 1000 / inter-token latency at concurrency 1',
                 'prefill_tps': 'estimated', 'ttft_ms': 'measured at concurrency 1',
                 'aggregate_tps_best': 'measured: output tok/s across concurrent requests'},
    'basalt': {'decode_tps': 'measured: basalt-bench tg tests', 'prefill_tps': 'measured: longest pp test'},
    'intel': {},
}


def _row(f, raw, p):
    kind = p['kind']
    mtime = f.stat().st_mtime
    src = 'basalt-bench' if kind == 'basalt' else kind
    if kind == 'basalt':
        name, model = raw.get('model'), raw.get('model')
        target = {'id': 'media:basalt', 'name': name, 'backend': 'basalt', 'model': model}
        preset, status = raw.get('suite'), raw.get('status') or 'done'
        created, finished = raw.get('started') or mtime, None
        extra = {'options': raw.get('options')}
    else:
        svc = f.stem.rsplit('_', 2)[0]
        target = {'id': f'service:{svc}', 'name': svc, 'backend': None, 'model': p['model']}
        name, preset, status, created, finished = svc, kind, 'done', mtime, mtime
        extra = {}
    return {
        'id': f'legacy-{kind}-{f.stem}', 'name': f'{src} · {name}', 'kind': 'legacy',
        'preset': preset, 'status': status, 'created': created, 'finished': finished,
        'tags': [], 'favorite': False, 'target': target,
        'configs': 1 if kind == 'basalt' else 0, 'recommendations': 0,
        'headline': dict(p['summary']),
        'legacy': {'source': src, 'file': str(f), 'sources': _SOURCE_NOTES[kind], **extra},
    }


def rows(limit=200):
    out = []
    gdir, bdir = dirs()
    for d, kind in ((gdir, 'guidellm'), (bdir, 'basalt')):
        if not d.is_dir():
            continue
        for f in sorted(d.glob('*.json'), reverse=True)[:limit]:
            raw, p = _parsed(f, kind)
            if p:
                out.append(_row(f, raw, p))
    return out


def load(rid):
    """A legacy archive as a read-only run record (for Comparison), or None."""
    m = re.fullmatch(r'legacy-(guidellm|intel|basalt)-([A-Za-z0-9_.-]{1,120})', str(rid or ''))
    if not m or '..' in m.group(2):
        return None
    kind, stem = m.groups()
    gdir, bdir = dirs()
    d = bdir if kind == 'basalt' else gdir
    # Pick the file among the archive's own files instead of building a path
    # from the request: nothing outside the folder can ever be opened.
    f = next((x for x in d.glob('*.json') if x.stem == stem), None) if d.is_dir() else None
    if f is None or not f.is_file():
        return None
    raw, p = _parsed(f, 'basalt' if kind == 'basalt' else 'guidellm')
    if not p or p['kind'] != kind:
        return None
    row = _row(f, raw, p)
    levels = [{'level': lv['concurrency'], 'status': 'ok', 'aggregate_tps': lv['output_tps'],
               'per_agent_tps': {'median': round(1000.0 / lv['itl_ms'], 2) if lv['itl_ms'] else None},
               'ttft_ms': {'p95': lv['ttft_ms_p95']}}
              for lv in p['levels'] if lv['concurrency'] is not None]
    return {
        'id': row['id'], 'name': row['name'], 'kind': 'legacy', 'status': row['status'],
        'created': row['created'], 'finished': row['finished'], 'preset': row['preset'],
        'target': row['target'], 'suite_version': f'legacy:{row["legacy"]["source"]}',
        'environment': {}, 'baseline_config': 'legacy', 'legacy': row['legacy'],
        'configs': [{'id': 'legacy', 'origin': 'baseline', 'params': None,
                     'summary': dict(p['summary']),
                     'results': {'concurrency': {'levels': levels}} if levels else {}}],
    }
