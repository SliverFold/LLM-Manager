"""Explainable recommendations from measured configurations.

Order of operations: hard constraints first (anything failing one is
rejected with its reason), then normalized multi-objective scoring over the
survivors, a Pareto front, and per-goal picks. Every sentence of an
explanation is generated from measured numbers.
"""
import time

from . import stats

PROFILES = {
    'coding_agent': {'label': 'Coding Agent', 'weights': {'decode': 25, 'long_ctx': 20, 'quality': 20,
                                                          'headroom': 15, 'ttft': 10, 'multi': 10}},
    'max_performance': {'label': 'Maximum Performance', 'weights': {'decode': 50, 'ttft': 20, 'prefill': 20, 'quality': 10}},
    'balanced': {'label': 'Balanced', 'weights': {'decode': 25, 'prefill': 15, 'ttft': 10, 'quality': 20,
                                                  'headroom': 20, 'long_ctx': 10}},
    'low_memory': {'label': 'Low Memory', 'weights': {'headroom': 45, 'decode': 20, 'quality': 20, 'ttft': 15}},
    'long_context': {'label': 'Long Context', 'weights': {'long_ctx': 40, 'prefill': 25, 'headroom': 15, 'quality': 20}},
    'multi_agent': {'label': 'Multi-Agent', 'weights': {'multi': 40, 'decode': 15, 'quality': 20, 'headroom': 15, 'ttft': 10}},
    'background_dev': {'label': 'Background Development', 'weights': {'headroom': 35, 'decode': 25, 'quality': 25, 'ttft': 15}},
    'gaming': {'label': 'Gaming / GPU Application', 'weights': {'headroom': 50, 'decode': 20, 'quality': 20, 'ttft': 10}},
    'custom': {'label': 'Custom', 'weights': {}},
}

# objective -> (summary key, higher is better)
OBJECTIVES = {
    'decode': ('decode_tps', True),
    'prefill': ('prefill_tps', True),
    'ttft': ('ttft_ms', False),
    'quality': ('quality_score', True),
    'long_ctx': ('max_stable_ctx', True),
    'multi': ('aggregate_tps_best', True),
    'headroom': (None, True),  # derived: RAM and VRAM headroom
    'energy': ('energy_j_per_token', False),
}

DEFAULT_REQ = {
    'required_ctx': None,
    'min_quality': None,
    'quality_tolerance': 10.0,      # points below baseline before a candidate is rejected
    'tool_tolerance': 10.0,
    'max_error_rate': 0.05,
    'min_ram_avail_mb': 2048,
    'min_vram_avail_mb': 256,
    'max_gpu_temp_c': 90,
}


def _headroom(s):
    vals = [v for v in (s.get('min_ram_avail_mb'), s.get('min_vram_avail_mb')) if v is not None]
    return None if not vals else (s.get('min_ram_avail_mb'), s.get('min_vram_avail_mb'))


def metric(s, obj):
    key, _ = OBJECTIVES[obj]
    if obj == 'headroom':
        return _headroom(s)
    return s.get(key)


def constraints(cfg, baseline, req):
    """Reasons the config may not be recommended ([] = passes)."""
    s = cfg.get('summary') or {}
    b = (baseline or {}).get('summary') or {}
    why = []
    if cfg.get('status') not in ('validated',):
        why.append(f'status {cfg.get("status")}')
    if cfg.get('failures'):
        why.append('failed: ' + ', '.join(sorted({f['class'] for f in cfg['failures']})))
    er = s.get('error_rate')
    if er is not None and er > req['max_error_rate']:
        why.append(f'error rate {er * 100:.0f}%')
    if s.get('min_ram_avail_mb') is not None and s['min_ram_avail_mb'] < req['min_ram_avail_mb']:
        why.append(f'free RAM fell to {s["min_ram_avail_mb"]:.0f} MiB (needs {req["min_ram_avail_mb"]:.0f})')
    if s.get('min_vram_avail_mb') is not None and s['min_vram_avail_mb'] < req['min_vram_avail_mb']:
        why.append(f'free VRAM fell to {s["min_vram_avail_mb"]:.0f} MiB (needs {req["min_vram_avail_mb"]:.0f})')
    if s.get('max_gpu_temp_c') is not None and s['max_gpu_temp_c'] > req['max_gpu_temp_c']:
        why.append(f'GPU reached {s["max_gpu_temp_c"]:.0f} °C')
    if req.get('required_ctx') and s.get('max_stable_ctx') is not None and s['max_stable_ctx'] < req['required_ctx']:
        why.append(f'stable context {s["max_stable_ctx"]} < required {req["required_ctx"]}')
    q, bq = s.get('quality_score'), b.get('quality_score')
    if q is not None and req.get('min_quality') is not None and q < req['min_quality']:
        why.append(f'quality {q:.0f} < minimum {req["min_quality"]:.0f}')
    if q is not None and bq is not None and q < bq - req['quality_tolerance']:
        why.append(f'quality dropped {bq:.0f} → {q:.0f}')
    t, bt = s.get('tool_call_validity'), b.get('tool_call_validity')
    if t is not None and bt is not None and t < bt - req['tool_tolerance']:
        why.append(f'tool-call validity dropped {bt:.0f}% → {t:.0f}%')
    if s.get('stability_ok') is False:
        why.append('unstable under sustained load')
    return why


def _norm_table(cands, objs):
    """Per objective: candidate id -> 0..1 (None when not measured)."""
    out = {}
    for o in objs:
        hi = OBJECTIVES[o][1]
        vals = {}
        for c in cands:
            v = metric(c['summary'], o)
            if o == 'headroom' and v is not None:
                ra, va = v
                vals[c['id']] = v  # normalized separately below
            elif v is not None:
                vals[c['id']] = float(v)
        if o == 'headroom':
            ras = [v[0] for v in vals.values() if v[0] is not None]
            vas = [v[1] for v in vals.values() if v[1] is not None]
            n = {}
            for cid, (ra, va) in vals.items():
                parts = []
                if ra is not None and ras:
                    parts.append(_mm(ra, min(ras), max(ras), True))
                if va is not None and vas:
                    parts.append(_mm(va, min(vas), max(vas), True))
                n[cid] = min(parts) if parts else None
            out[o] = n
            continue
        if not vals:
            out[o] = {}
            continue
        lo, hi_v = min(vals.values()), max(vals.values())
        out[o] = {cid: _mm(v, lo, hi_v, hi) for cid, v in vals.items()}
    return out


def _mm(v, lo, hi, higher_better):
    if hi == lo:
        return 1.0
    x = (v - lo) / (hi - lo)
    return x if higher_better else 1.0 - x


def score(cands, weights):
    """{id: (score 0..100, missing objectives)} — missing measurements add
    nothing (never a free perfect score)."""
    w = {k: float(v) for k, v in (weights or {}).items() if k in OBJECTIVES and float(v) > 0}
    tot = sum(w.values()) or 1.0
    table = _norm_table(cands, list(w))
    out = {}
    for c in cands:
        sc = 0.0
        missing = []
        for o, wt in w.items():
            v = table.get(o, {}).get(c['id'])
            if v is None:
                missing.append(o)
                continue
            sc += wt * v
        out[c['id']] = (round(sc / tot * 100, 1), missing)
    return out


def pareto(cands, objs=('decode', 'ttft', 'quality', 'headroom', 'long_ctx')):
    """Ids not dominated on the objectives every compared candidate measured."""
    table = _norm_table(cands, list(objs))
    ids = [c['id'] for c in cands]
    front = []
    for a in ids:
        dominated = False
        for b in ids:
            if a == b:
                continue
            common = [o for o in objs if table[o].get(a) is not None and table[o].get(b) is not None]
            if not common:
                continue
            if all(table[o][b] >= table[o][a] for o in common) and any(table[o][b] > table[o][a] for o in common):
                dominated = True
                break
        if not dominated:
            front.append(a)
    return front


def _fmt(v, unit=''):
    if v is None:
        return 'n/a'
    if isinstance(v, float):
        return f'{v:.1f}{unit}'
    return f'{v}{unit}'


def explain(c, base, req):
    s, b = c['summary'], (base or {}).get('summary') or {}
    parts = []
    for key, name, unit, hi in (('decode_tps', 'generation speed', ' tok/s', True),
                                ('prefill_tps', 'prompt processing', ' tok/s', True),
                                ('ttft_ms', 'time to first token', ' ms', False),
                                ('aggregate_tps_best', 'multi-agent throughput', ' tok/s', True)):
        d = stats.pct_change(s.get(key), b.get(key))
        if d is None or abs(d) < 3:
            continue
        better = (d > 0) == hi
        parts.append(f'{"improves" if better else "worsens"} {name} by {abs(d):.0f}% '
                     f'({_fmt(b.get(key))} → {_fmt(s.get(key), unit)})')
    q, bq = s.get('quality_score'), b.get('quality_score')
    if q is not None and bq is not None:
        parts.append('preserves the quality score' if abs(q - bq) < 1 else f'quality {bq:.0f} → {q:.0f}')
    if s.get('max_stable_ctx'):
        parts.append(f'is stable up to {s["max_stable_ctx"]} tokens of context')
        if req.get('required_ctx'):
            parts[-1] += f' (required {req["required_ctx"]})'
    ra, va = s.get('min_ram_avail_mb'), s.get('min_vram_avail_mb')
    if ra is not None or va is not None:
        parts.append('leaves at least ' + ' and '.join(x for x in (
            f'{ra:.0f} MiB RAM' if ra is not None else None,
            f'{va:.0f} MiB VRAM' if va is not None else None) if x) + ' free during the tests')
    if c.get('origin') == 'baseline':
        return 'Your current configuration: ' + ('; '.join(parts) if parts else 'measured as the reference.') + '.'
    return ('This configuration ' + ', '.join(parts) + '.') if parts else 'Measured, no material difference from the baseline.'


def tradeoffs(c, base):
    s, b = c['summary'], (base or {}).get('summary') or {}
    out = []
    for key, name, hi in (('decode_tps', 'generation speed', True), ('prefill_tps', 'prompt processing', True),
                          ('ttft_ms', 'TTFT', False), ('min_ram_avail_mb', 'free RAM', True),
                          ('min_vram_avail_mb', 'free VRAM', True), ('quality_score', 'quality', True),
                          ('max_stable_ctx', 'stable context', True)):
        d = stats.pct_change(s.get(key), b.get(key))
        if d is not None and ((d < -5) if hi else (d > 5)):
            out.append(f'{name} {d:+.0f}%')
    return out


def confidence(c, missing):
    reps = c.get('repetitions') or 0
    if c.get('status') != 'validated':
        return 'low'
    if missing:
        return 'medium' if len(missing) == 1 else 'low'
    return 'high' if reps >= 3 else 'medium'


GOALS = [
    ('fastest', 'Fastest Generation', lambda s: s.get('decode_tps'), True),
    ('coding', 'Best Coding Experience', None, True),
    ('balanced', 'Best Balanced Configuration', None, True),
    ('low_memory', 'Lowest Memory Usage', lambda s: s.get('min_vram_avail_mb') if s.get('min_vram_avail_mb') is not None else s.get('min_ram_avail_mb'), True),
    ('long_ctx', 'Longest Stable Context', lambda s: s.get('max_stable_ctx'), True),
    ('multi_agent', 'Best Multi-Agent Configuration', lambda s: s.get('aggregate_tps_best'), True),
    ('energy', 'Best Energy Efficiency', lambda s: s.get('energy_j_per_token'), False),
]


def recommend(configs, baseline_id=None, req=None, profile='coding_agent', weights=None, env=None):
    """Returns {recommendations, rejected, pareto, scores, profile}."""
    r = dict(DEFAULT_REQ)
    r.update({k: v for k, v in (req or {}).items() if v is not None})
    base = next((c for c in configs if c['id'] == baseline_id), None) or \
        next((c for c in configs if c.get('origin') == 'baseline'), None)
    rejected = []
    valid = []
    # stable order: ties are broken by config id, never by input order
    for c in sorted(configs, key=lambda c: str(c['id'])):
        why = constraints(c, base, r)
        if why:
            rejected.append({'id': c['id'], 'label': c.get('label'), 'reasons': why})
        else:
            valid.append(c)
    prof = PROFILES.get(profile) or PROFILES['coding_agent']
    w = weights or prof['weights']
    sc = score(valid, w)
    front = pareto(valid)
    picks = {}
    for gid, label, fn, hi in GOALS:
        if fn is None:
            ww = PROFILES['coding_agent' if gid == 'coding' else 'balanced']['weights']
            s2 = score(valid, ww)
            best = max(valid, key=lambda c: s2[c['id']][0], default=None)
            if best is not None:
                picks[gid] = (label, best, s2[best['id']])
            continue
        vals = [(fn(c['summary']), c) for c in valid if fn(c['summary']) is not None]
        if not vals:
            continue
        v, best = (max if hi else min)(vals, key=lambda t: t[0])
        picks[gid] = (label, best, sc.get(best['id'], (None, [])))
    profile_best = max(valid, key=lambda c: sc[c['id']][0], default=None)
    recs = []
    now = time.time()
    order = ([('profile', f'Best for {prof["label"]}', profile_best, sc.get(profile_best['id']))] if profile_best else []) + \
        [(g, lbl, c, s) for g, (lbl, c, s) in picks.items()]
    for gid, label, c, (scv, missing) in order:
        recs.append({
            'goal': gid, 'name': label, 'config_id': c['id'], 'config_label': c.get('label'),
            'score': scv, 'params': c.get('params'), 'baseline_params': (base or {}).get('params'),
            'is_baseline': c is base,
            'changes': {k: stats.pct_change((c['summary'] or {}).get(k), ((base or {}).get('summary') or {}).get(k))
                        for k in ('decode_tps', 'prefill_tps', 'ttft_ms', 'quality_score', 'min_ram_avail_mb',
                                  'min_vram_avail_mb', 'max_stable_ctx', 'aggregate_tps_best')},
            'summary': c.get('summary'),
            'stable_ctx': (c['summary'] or {}).get('max_stable_ctx'),
            'recommended_concurrency': (c['summary'] or {}).get('interactive_concurrency') or (c['summary'] or {}).get('best_concurrency'),
            'tradeoffs': tradeoffs(c, base),
            'missing': missing,
            'confidence': confidence(c, missing),
            'repetitions': c.get('repetitions'),
            'validation_status': 'validated' if c.get('status') == 'validated' and not missing else
                                 ('incomplete' if c.get('status') == 'validated' else c.get('status')),
            'pareto': c['id'] in front,
            'date': c.get('finished') or now,
            'hardware_fingerprint': (env or {}).get('hardware_fingerprint'),
            'model_fingerprint': (((env or {}).get('model') or {}).get('fingerprint') or {}).get('value'),
            'backend_version': ((env or {}).get('backend') or {}).get('version'),
            'explanation': explain(c, base, r),
        })
    return {'recommendations': recs, 'rejected': rejected, 'pareto': front,
            'scores': {cid: v[0] for cid, v in sc.items()}, 'profile': profile, 'weights': w,
            'requirements': r}
