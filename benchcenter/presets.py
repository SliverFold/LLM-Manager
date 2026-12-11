"""What each benchmark preset runs, how many tests that is, and the
config summary every recommendation and comparison reads."""
from . import quality, stats, workloads

PRESETS = {
    'quick': {
        'label': 'Quick', 'calibrate': True,
        'perf': {'prompt_sizes': [512], 'output_tokens': [128], 'reps': 3, 'warmup': 1},
        'quality': ['basic'],
    },
    'standard': {
        'label': 'Standard', 'calibrate': True,
        'perf': {'prompt_sizes': [512, 4096], 'output_tokens': [128, 512], 'reps': 3, 'warmup': 1},
        'long_context': {'points': [4096, 8192, 16384, 32768], 'output_tokens': 256},
        'cache': {'prefix_tokens': 2048},
        'concurrency': {'levels': [1, 2, 4], 'rounds': 1, 'history_tokens': 1024},
        'quality': ['basic', 'agent'],
    },
    'deep': {
        'label': 'Deep', 'calibrate': True,
        'perf': {'prompt_sizes': [512, 2048, 8192], 'output_tokens': [128, 512], 'reps': 5, 'warmup': 2},
        'long_context': {'points': None, 'output_tokens': 512},
        'cache': {'prefix_tokens': 4096},
        'concurrency': {'levels': [1, 2, 3, 4, 6, 8], 'rounds': 2, 'history_tokens': 2048},
        'quality': ['all'],
        'stability': {'seconds': 300},
    },
    # per-candidate screening suite used by auto-tuning (short on purpose)
    'screen': {
        'label': 'Screening', 'calibrate': False,
        'perf': {'prompt_sizes': [2048], 'output_tokens': [256], 'reps': 2, 'warmup': 1},
        'quality': ['basic'],
    },
}

CACHE_SCENARIOS = 12


def build_plan(preset, custom=None):
    """Preset dict, with Custom overrides validated and clamped."""
    if preset == 'custom':
        c = custom or {}
        plan = {'label': 'Custom', 'calibrate': True}
        if c.get('perf', True):
            plan['perf'] = {
                'prompt_sizes': _ints(c.get('prompt_sizes'), [512, 2048], 16, 1 << 20),
                'output_tokens': _ints(c.get('output_tokens'), [128], 1, 32768),
                'reps': _clamp(c.get('reps'), 3, 1, 50),
                'warmup': _clamp(c.get('warmup'), 1, 0, 10),
            }
        if c.get('context_points'):
            plan['long_context'] = {'points': _ints(c.get('context_points'), None, 512, 1 << 22),
                                    'output_tokens': _clamp(c.get('long_output_tokens'), 256, 16, 8192)}
        if c.get('cache'):
            plan['cache'] = {'prefix_tokens': _clamp(c.get('cache_prefix_tokens'), 2048, 128, 1 << 20)}
        if c.get('concurrency_levels'):
            plan['concurrency'] = {'levels': _ints(c.get('concurrency_levels'), [1, 2], 1, 64),
                                   'rounds': _clamp(c.get('concurrency_rounds'), 1, 1, 20),
                                   'history_tokens': _clamp(c.get('history_tokens'), 1024, 64, 1 << 20)}
        qs = [s for s in (c.get('quality_suites') or []) if s in quality.SUITES]
        if qs:
            plan['quality'] = qs
        if c.get('stability_seconds'):
            plan['stability'] = {'seconds': _clamp(c.get('stability_seconds'), 120, 10, 7200)}
        return plan
    if preset not in PRESETS:
        raise ValueError(f'unknown preset {preset}')
    import copy
    return copy.deepcopy(PRESETS[preset])


def _clamp(v, default, lo, hi):
    try:
        n = int(v)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def _ints(v, default, lo, hi):
    if not v:
        return default
    if isinstance(v, str):
        v = [x for x in v.replace(';', ',').split(',') if x.strip()]
    out = []
    for x in v:
        try:
            n = int(str(x).strip().lower().replace('k', '000')) if not str(x).strip().lower().endswith('ki') \
                else int(str(x).strip()[:-2]) * 1024
        except ValueError:
            continue
        if lo <= n <= hi:
            out.append(n)
    return sorted(set(out)) or default


def count_tests(plan, max_ctx=None):
    n = 1 if plan.get('calibrate') else 0
    p = plan.get('perf')
    if p:
        n += len(p['prompt_sizes']) * len(p['output_tokens']) * p['reps']
    lc = plan.get('long_context')
    if lc:
        n += len(workloads.filter_ladder(max_ctx, lc['output_tokens'], user_points=lc.get('points')))
    if plan.get('cache'):
        n += CACHE_SCENARIOS
    cc = plan.get('concurrency')
    if cc:
        n += len(set(cc['levels']))
    if plan.get('quality'):
        n += len(quality.fixtures_for(plan['quality']))
    if plan.get('stability'):
        n += 1
    return n


def estimate(plan, max_ctx=None, prior=None):
    """Requests and tokens the plan will send; time only from a prior run
    of the same target (else None — no invented durations)."""
    req = 0
    ptoks = 0
    otoks = 0
    p = plan.get('perf')
    if p:
        for ps in p['prompt_sizes']:
            for o in p['output_tokens']:
                k = p['reps'] + p['warmup']
                req += k
                ptoks += ps * k
                otoks += o * k
    lc = plan.get('long_context')
    if lc:
        for row in workloads.filter_ladder(max_ctx, lc['output_tokens'], user_points=lc.get('points')):
            if not row['skip']:
                req += 1
                ptoks += row['prompt_tokens']
                otoks += lc['output_tokens']
    if plan.get('cache'):
        req += CACHE_SCENARIOS
        ptoks += CACHE_SCENARIOS * plan['cache']['prefix_tokens']
        otoks += CACHE_SCENARIOS * 32
    cc = plan.get('concurrency')
    if cc:
        k = sum(cc['levels']) * cc['rounds']
        req += k
        ptoks += k * cc['history_tokens'] * 2
        otoks += k * 128
    if plan.get('quality'):
        n = len(quality.fixtures_for(plan['quality']))
        req += n
        ptoks += n * 300
        otoks += n * 400
    secs = None
    if prior and prior.get('prefill_tps') and prior.get('decode_tps'):
        secs = ptoks / prior['prefill_tps'] + otoks / prior['decode_tps']
        if plan.get('stability'):
            secs += plan['stability']['seconds']
    return {'requests': req, 'prompt_tokens': ptoks, 'output_tokens': otoks,
            'tests': count_tests(plan, max_ctx), 'seconds_estimate': secs,
            'seconds_source': 'previous run of this target' if secs else None}


def summarize_config(results, limits=None):
    """Flatten suite results into SUMMARY_KEYS. Missing stays None."""
    s = {}
    perf = (results.get('perf') or {}).get('groups') or []
    if perf:
        first = perf[0]
        big = max(perf, key=lambda g: g['prompt_target'])
        s['decode_tps'] = (first.get('decode_tps') or {}).get('median')
        s['ttft_ms'] = (first.get('ttft_ms') or {}).get('median')
        s['tpot_ms'] = (first.get('tpot_ms') or {}).get('median')
        s['e2e_ms'] = (first.get('e2e_ms') or {}).get('median')
        s['prefill_tps'] = (big.get('prefill_tps') or {}).get('median')
        tot = sum(g['n'] for g in perf)
        s['error_rate'] = (sum(g['n'] - g['ok'] for g in perf) / tot) if tot else None
        s['speed_source'] = perf[0].get('speed_source')
    lc = results.get('long_context')
    if lc:
        lim = lc.get('limits') or {}
        s['max_stable_ctx'] = lim.get('max_stable_ctx')
        s['max_generate_ctx'] = lim.get('max_generate_ctx')
        s['max_quality_ctx'] = lim.get('max_quality_ctx')
        s['recommended_ctx'] = lim.get('recommended_ctx')
    q = results.get('quality')
    if q:
        s['quality_score'] = q['score'].get('overall')
        s['tool_call_validity'] = q['score'].get('tool_call_validity')
        s['unit_test_pass_rate'] = q['score'].get('unit_test_pass_rate')
    cc = results.get('concurrency')
    if cc:
        s['best_concurrency'] = (cc.get('recommendation') or {}).get('optimal')
        s['interactive_concurrency'] = (cc.get('recommendation') or {}).get('interactive')
        aggs = [r.get('aggregate_tps') for r in cc.get('levels') or [] if r.get('aggregate_tps')]
        s['aggregate_tps_best'] = max(aggs) if aggs else None
    ca = results.get('cache')
    if ca:
        s['cache_ttft_gain_pct'] = ca.get('ttft_gain_pct')
        s['cache_hit_ratio'] = ca.get('cache_hit_ratio')
    st = results.get('stability')
    if st:
        s['stability_ok'] = st.get('stability_ok')
        if st.get('energy_j') and st.get('completion_tokens'):
            s['energy_j_per_token'] = st['energy_j'] / st['completion_tokens']
    # memory over every measured window
    wins = []
    for g in perf:
        wins.append(g.get('memory') or {})
    for r in (lc or {}).get('points') or []:
        wins.append(r.get('memory') or {})
    for r in (cc or {}).get('levels') or []:
        wins.append(r.get('memory') or {})
    if st:
        wins.append(st.get('memory') or {})
    if results.get('memory'):
        wins.append(results['memory'])

    def mn(k):
        v = [w.get(k) for w in wins if w.get(k) is not None]
        return min(v) if v else None

    def mx(k):
        v = [w.get(k) for w in wins if w.get(k) is not None]
        return max(v) if v else None
    s['min_ram_avail_mb'] = mn('min_ram_avail_mb')
    s['min_vram_avail_mb'] = mn('min_vram_avail_mb')
    s['peak_vram_mb'] = mx('peak_vram_mb')
    s['peak_ram_used_mb'] = mx('peak_ram_used_mb')
    s['max_gpu_temp_c'] = mx('max_gpu_temp_c')
    return {k: v for k, v in s.items()}


def progress_view(done, total, started, now):
    el = max(0.0, now - started) if started else None
    return {'done': done, 'total': total, 'percent': stats.progress(done, total),
            'elapsed_s': el, 'eta_s': stats.eta_seconds(el, done, total)}
