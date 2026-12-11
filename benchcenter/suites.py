"""Measurement suites. Each suite takes a RunCtx (endpoint, sampler, limits,
progress, cancel) and returns plain dicts; nothing is invented when a
request fails — the failure is recorded with its class instead."""
import concurrent.futures as cf
import threading
import time
import uuid

from . import client, quality, stats, telemetry, workloads
from .schema import add_failure


class SafetyAbort(Exception):
    def __init__(self, cls, msg):
        super().__init__(msg)
        self.cls = cls


class RunCtx:
    def __init__(self, base_url, model, api_key=None, sampler=None, limits=None, cancel=None,
                 log=None, progress=None, seed=1234, alive=None, request_timeout=None,
                 vram_baseline=None):
        self.base_url = base_url
        self.model = model
        self.api_key = api_key
        self.sampler = sampler
        self.limits = limits or telemetry.clean_limits({})
        self.cancel = cancel or (lambda: False)
        self.log = log or (lambda *a: None)
        self.progress = progress or (lambda **kw: None)
        self.seed = seed
        self.alive = alive
        self.request_timeout = request_timeout or self.limits.get('max_request_seconds', 600)
        self.chars_per_token = 4.0
        self.cpt_source = 'estimated'
        self.swap_baseline = None
        self.vram_baseline = vram_baseline
        self.counts = {'passed': 0, 'failed': 0, 'skipped': 0}

    # -- guards
    def guard(self):
        if self.cancel():
            raise client.Cancelled()
        if self.alive is not None and not self.alive():
            raise SafetyAbort('process_crash', 'the engine process is gone')
        if self.sampler:
            v = telemetry.check_limits(self.sampler.latest(), self.limits, self.swap_baseline,
                                       self.vram_baseline)
            if v:
                raise SafetyAbort(*v)

    def chat(self, messages, max_tokens, **kw):
        self.guard()
        r = client.chat(self.base_url, self.model, messages, max_tokens=max_tokens, api_key=self.api_key,
                        timeout=self.request_timeout, seed=self.seed, cancel=self.cancel, **kw)
        m = r.get('metrics') or {}
        self.progress(live={'prefill_tps': m.get('prefill_tps'), 'decode_tps': m.get('decode_tps'),
                            'ttft_ms': m.get('ttft_ms')})
        if not r['ok'] and r.get('error_class') == 'connection_error' and self.alive is not None and not self.alive():
            raise SafetyAbort('process_crash', 'the engine process exited during a request')
        return r

    def tally(self, ok):
        self.counts['passed' if ok else 'failed'] += 1
        self.progress(counts=dict(self.counts))

    def skip(self, n=1):
        self.counts['skipped'] += n
        self.progress(counts=dict(self.counts))


def _window(ctx, idx):
    return telemetry.window_stats(ctx.sampler.since(idx)) if ctx.sampler else telemetry.window_stats([])


def _agg(results, key):
    return stats.summarize([(r.get('metrics') or {}).get(key) for r in results if r.get('ok')])


def _src(results):
    s = {(r.get('metrics') or {}).get('speed_source') for r in results if r.get('ok')}
    s.discard(None)
    return 'engine' if s == {'engine'} else ('client' if s else None)


# ---------------------------------------------------------------- calibration

def calibrate(ctx):
    """chars per token from the engine's own prompt-token count (exact via
    /tokenize when the server has it)."""
    import random
    text = workloads.code_corpus(random.Random(ctx.seed), 6000) + workloads.prose(random.Random(ctx.seed), 6000)
    n = client.tokenize(ctx.base_url, text, ctx.api_key)
    if n:
        ctx.chars_per_token, ctx.cpt_source = len(text) / n, 'tokenizer'
        return {'chars_per_token': ctx.chars_per_token, 'source': 'tokenizer'}
    small = ctx.chat([{'role': 'user', 'content': 'Hi'}], 1)
    big = ctx.chat([{'role': 'user', 'content': 'Hi' + text}], 1)
    a = (small.get('metrics') or {}).get('prompt_tokens')
    b = (big.get('metrics') or {}).get('prompt_tokens')
    if a is not None and b is not None and b > a:
        ctx.chars_per_token, ctx.cpt_source = len(text) / (b - a), 'engine usage'
    return {'chars_per_token': ctx.chars_per_token, 'source': ctx.cpt_source,
            'error': None if ctx.cpt_source != 'estimated' else (big.get('error') or 'server reports no token usage')}


# ---------------------------------------------------------------- performance

def perf(ctx, prompt_sizes=(512, 2048), output_tokens=(128,), reps=3, warmup=1):
    groups = []
    for p in prompt_sizes:
        for o in output_tokens:
            ctx.progress(stage=f'performance: prompt {p}, output {o}')
            msgs = workloads.plain_prompt(p, ctx.chars_per_token, seed=ctx.seed)
            for _ in range(warmup):
                ctx.chat(msgs, o)
            mark = ctx.sampler.mark() if ctx.sampler else 0
            t0 = time.time()
            res = []
            for i in range(reps):
                # a per-rep nonce at the start keeps every measured request cold
                m2 = [{'role': 'user', 'content': f'[{uuid.uuid4().hex[:8]}] ' + msgs[0]['content']}]
                r = ctx.chat(m2, o)
                res.append(r)
                ctx.tally(r['ok'])
            wall = time.time() - t0
            ok = [r for r in res if r['ok']]
            groups.append({
                'prompt_target': p, 'output_target': o, 'n': len(res), 'ok': len(ok),
                'errors': [{'class': r['error_class'], 'message': r['error']} for r in res if not r['ok']],
                'prompt_tokens': _agg(res, 'prompt_tokens'), 'completion_tokens': _agg(res, 'completion_tokens'),
                'reasoning_tokens': _agg(res, 'reasoning_tokens'),
                'prefill_tps': _agg(res, 'prefill_tps'), 'decode_tps': _agg(res, 'decode_tps'),
                'ttft_ms': _agg(res, 'ttft_ms'), 'tpot_ms': _agg(res, 'tpot_ms'),
                'itl_ms': _agg(res, 'itl_ms_median'), 'e2e_ms': _agg(res, 'e2e_ms'),
                'requests_per_min': (len(ok) / wall * 60) if wall > 0 and ok else None,
                'speed_source': _src(res), 'memory': _window(ctx, mark),
                'finish': [r.get('finish_reason') for r in res],
            })
    return {'groups': groups}


# ---------------------------------------------------------------- long context

def long_context(ctx, max_ctx, output_tokens=256, user_max=None, points=None, kinds=('code', 'docs', 'prose'),
                 max_ttft_ms=None):
    def mem_ok(tokens):
        return True, None  # live limits are enforced per request by ctx.guard()

    ladder = workloads.filter_ladder(max_ctx, output_tokens, user_max=user_max, user_points=points, mem_ok=mem_ok)
    rows = []
    stop_reason = None
    for i, pt in enumerate(ladder):
        if pt['skip'] or stop_reason:
            rows.append({**pt, 'status': 'skipped', 'reason': pt['skip'] or stop_reason})
            ctx.skip()
            continue
        kind = kinds[i % len(kinds)]
        ctx.progress(stage=f'long context: {pt["label"]} ({kind})')
        built = workloads.build_context_prompt(pt['prompt_tokens'], ctx.chars_per_token, kind=kind, seed=ctx.seed)
        mark = ctx.sampler.mark() if ctx.sampler else 0
        try:
            r = ctx.chat(built['messages'], output_tokens)
        except SafetyAbort as e:
            rows.append({**pt, 'kind': kind, 'status': 'failed', 'failure': e.cls, 'reason': str(e),
                         'memory': _window(ctx, mark)})
            ctx.tally(False)
            stop_reason = f'stopped after {pt["label"]}: {e}'
            continue
        m = r.get('metrics') or {}
        chk = workloads.check_context_answer(r.get('text'), built['expected']) if r['ok'] else None
        actual = m.get('prompt_tokens')
        truncated = bool(actual and actual < 0.8 * pt['prompt_tokens'])
        row = {**pt, 'kind': kind, 'status': 'ok' if r['ok'] else 'failed',
               'actual_prompt_tokens': actual, 'tokens_source': m.get('tokens_source') or ctx.cpt_source,
               'completion_tokens': m.get('completion_tokens'), 'prefill_tps': m.get('prefill_tps'),
               'decode_tps': m.get('decode_tps'), 'ttft_ms': m.get('ttft_ms'), 'e2e_ms': m.get('e2e_ms'),
               'speed_source': m.get('speed_source'), 'check': chk, 'silent_truncation': truncated,
               'failure': r.get('error_class'), 'reason': r.get('error'),
               'repetition': workloads.repetition_loop(r.get('text')), 'memory': _window(ctx, mark)}
        row['passed'] = bool(r['ok'] and chk and chk['passed'] and not truncated)
        rows.append(row)
        ctx.tally(row['passed'])
        if not r['ok'] and r.get('error_class') in ('gpu_oom', 'ram_exhausted', 'backend_memory_guard', 'api_timeout'):
            stop_reason = f'larger sizes skipped: {pt["label"]} failed ({r.get("error_class")})'
    return {'points': rows, 'limits': derive_context_limits(rows, max_ctx, ctx.limits, max_ttft_ms)}


def derive_context_limits(rows, max_ctx, limits, max_ttft_ms=None):
    """Four different numbers, never conflated."""
    gen = [r for r in rows if r.get('status') == 'ok' and (r.get('completion_tokens') or 0) > 0]
    qual = [r for r in gen if r.get('passed')]

    def headroom_ok(r):
        m = r.get('memory') or {}
        ra, va = m.get('min_ram_avail_mb'), m.get('min_vram_avail_mb')
        return (ra is None or ra >= limits['min_ram_avail_mb']) and (va is None or va >= limits['min_vram_avail_mb'])

    stable = [r for r in qual if headroom_ok(r) and not r.get('repetition')]
    daily = [r for r in stable if max_ttft_ms is None or (r.get('ttft_ms') or 0) <= max_ttft_ms]
    top = lambda xs: max((r['tokens'] for r in xs), default=None)  # noqa: E731
    return {
        'max_load_ctx': max_ctx,  # the engine is serving with this configured window
        'max_generate_ctx': top(gen),
        'max_quality_ctx': top(qual),
        'max_stable_ctx': top(stable),
        'recommended_ctx': top(daily),
        'max_ttft_ms_rule': max_ttft_ms,
    }


# ---------------------------------------------------------------- prompt cache

def cache(ctx, prefix_tokens=2048, output_tokens=32):
    """Cold vs warm and multi-session reuse. Cold requests start with a
    fresh random nonce, so no earlier prefix can match; the engine's cache
    is never cleared (not every backend can), which is reported."""
    cpt = ctx.chars_per_token
    base = workloads.shared_system(ctx.seed, prefix_tokens, cpt)

    def one(msgs, label):
        r = ctx.chat(msgs, output_tokens)
        ctx.tally(r['ok'])
        m = r.get('metrics') or {}
        return {'label': label, 'ok': r['ok'], 'ttft_ms': m.get('ttft_ms'), 'prompt_tokens': m.get('prompt_tokens'),
                'cached_tokens': m.get('cached_tokens'), 'prefill_tps': m.get('prefill_tps'), 'error': r.get('error')}

    out = {'scenarios': [], 'limitations': ['engine cache is not cleared; cold = never-seen prefix']}
    nonce = uuid.uuid4().hex
    sys_msg = {'role': 'system', 'content': f'[{nonce}]\n' + base}
    ctx.progress(stage='cache: cold vs warm')
    cold = one([sys_msg, {'role': 'user', 'content': 'Name one function defined above.'}], 'cold')
    warm = one([sys_msg, {'role': 'user', 'content': 'Name one function defined above.'}], 'warm (identical)')
    shared = [one([sys_msg, {'role': 'user', 'content': f'Name function number {i} defined above.'}], f'shared system #{i}')
              for i in range(2)]
    ctx.progress(stage='cache: growing conversation')
    conv = [sys_msg]
    grow = []
    for turn in range(3):
        conv = conv + [{'role': 'user', 'content': f'Turn {turn}: summarize module_{turn} in one line.'}]
        g = one(conv, f'conversation turn {turn}')
        grow.append(g)
        conv = conv + [{'role': 'assistant', 'content': f'module_{turn} holds helpers.'}]
    ctx.progress(stage='cache: alternating sessions')
    other = {'role': 'system', 'content': f'[{uuid.uuid4().hex}]\n' + base}
    alt = []
    for i in range(4):
        s = sys_msg if i % 2 == 0 else other
        alt.append(one([s, {'role': 'user', 'content': f'Alternating request {i}.'}], f'alternating {"A" if i % 2 == 0 else "B"}{i // 2}'))
    partial = one([{'role': 'system', 'content': sys_msg['content'][: len(sys_msg['content']) // 2] + '\n# edited tail\n'},
                   {'role': 'user', 'content': 'Name one function.'}], 'partial prefix')
    out['scenarios'] = [cold, warm] + shared + grow + alt + [partial]
    reused = [s for s in out['scenarios'] if s.get('cached_tokens') is not None and s.get('prompt_tokens')]
    out['cache_hit_ratio'] = (sum(s['cached_tokens'] for s in reused) / sum(s['prompt_tokens'] for s in reused)
                              if reused else None)
    out['cache_reporting'] = 'engine' if reused else 'not reported by the engine (only TTFT comparison)'
    if cold.get('ttft_ms') and warm.get('ttft_ms'):
        out['ttft_gain_pct'] = (cold['ttft_ms'] - warm['ttft_ms']) / cold['ttft_ms'] * 100
    else:
        out['ttft_gain_pct'] = None
    return out


# ---------------------------------------------------------------- concurrency

def concurrency(ctx, levels=(1, 2, 4), rounds=2, history_tokens=1024, output_tokens=128, shared_prefix=True,
                max_level=None):
    rows = []
    single = None
    shared = workloads.shared_system(ctx.seed, history_tokens, ctx.chars_per_token) if shared_prefix else None
    for n in sorted(set(int(x) for x in levels if int(x) >= 1)):
        if max_level and n > max_level:
            rows.append({'level': n, 'status': 'skipped', 'reason': f'above max {max_level}'})
            ctx.skip()
            continue
        ctx.progress(stage=f'concurrency: {n} agents × {rounds} rounds')
        mark = ctx.sampler.mark() if ctx.sampler else 0
        per_agent = {i: [] for i in range(n)}
        lock = threading.Lock()
        t0 = time.time()
        abort = []

        def agent(i):
            for rd in range(rounds):
                msgs = workloads.agent_session(ctx.seed + rd, i, history_tokens, ctx.chars_per_token, shared=shared)
                try:
                    r = ctx.chat(msgs, output_tokens)
                except SafetyAbort as e:
                    abort.append(e)
                    return
                with lock:
                    per_agent[i].append(r)

        with cf.ThreadPoolExecutor(max_workers=n) as ex:
            list(ex.map(agent, range(n)))
        wall = time.time() - t0
        allr = [r for rs in per_agent.values() for r in rs]
        ok = [r for r in allr if r['ok']]
        ctoks = sum((r['metrics'].get('completion_tokens') or 0) for r in ok)
        agent_tps = []
        for rs in per_agent.values():
            t = [r['metrics'].get('decode_tps') for r in rs if r['ok'] and r['metrics'].get('decode_tps')]
            if t:
                agent_tps.append(sum(t) / len(t))
        jain = (sum(agent_tps) ** 2 / (len(agent_tps) * sum(x * x for x in agent_tps))) if agent_tps else None
        row = {'level': n, 'status': 'failed' if abort else 'ok', 'requests': len(allr), 'ok': len(ok),
               'error_rate': (1 - len(ok) / len(allr)) if allr else None,
               'aggregate_tps': ctoks / wall if wall > 0 and ok else None,
               'per_agent_tps': stats.summarize(agent_tps),
               'ttft_ms': _agg(allr, 'ttft_ms'), 'e2e_ms': _agg(allr, 'e2e_ms'),
               'fairness': jain, 'memory': _window(ctx, mark),
               'errors': [{'class': r['error_class'], 'message': r['error']} for r in allr if not r['ok']][:5]}
        if abort:
            row['failure'] = abort[0].cls
            row['reason'] = str(abort[0])
        if n == 1 or single is None:
            single = row if row['status'] == 'ok' else single
        if single and row is not single and single.get('aggregate_tps') and row.get('per_agent_tps'):
            st = (single.get('per_agent_tps') or {}).get('median')
            row['per_agent_vs_single_pct'] = stats.pct_change(row['per_agent_tps']['median'], st)
        rows.append(row)
        ctx.tally(row['status'] == 'ok' and (row['error_rate'] or 0) == 0)
        if abort or (row['error_rate'] or 0) > 0.25:
            for m in levels:
                if int(m) > n:
                    rows.append({'level': int(m), 'status': 'skipped', 'reason': f'level {n} failed'})
                    ctx.skip()
            break
    return {'levels': rows, 'recommendation': recommend_concurrency(rows)}


def recommend_concurrency(rows, knee_gain=0.10):
    ok = [r for r in rows if r.get('status') == 'ok' and (r.get('error_rate') or 0) == 0 and r.get('aggregate_tps')]
    if not ok:
        return {'optimal': None, 'max_stable': None, 'interactive': None, 'batch': None}
    ok.sort(key=lambda r: r['level'])
    optimal = ok[0]['level']
    for prev, cur in zip(ok, ok[1:]):
        if cur['aggregate_tps'] >= prev['aggregate_tps'] * (1 + knee_gain):
            optimal = cur['level']
        else:
            break
    base = ok[0]
    b_ttft = (base.get('ttft_ms') or {}).get('median')
    b_agent = (base.get('per_agent_tps') or {}).get('median')
    inter = base['level']
    for r in ok:
        t95 = (r.get('ttft_ms') or {}).get('p95') or (r.get('ttft_ms') or {}).get('max')
        pa = (r.get('per_agent_tps') or {}).get('median')
        if b_ttft and t95 and t95 <= 2.5 * b_ttft and b_agent and pa and pa >= 0.5 * b_agent:
            inter = r['level']
    return {'optimal': optimal, 'max_stable': ok[-1]['level'], 'interactive': inter,
            'batch': max(ok, key=lambda r: r['aggregate_tps'])['level']}


# ---------------------------------------------------------------- quality

def quality_suite(ctx, suites=('basic',), max_tokens=1024):
    results = []
    for fx in quality.fixtures_for(suites):
        ctx.progress(stage=f'quality: {fx["id"]}')
        msgs, kw = quality.request_for(fx)
        r = ctx.chat(msgs, max_tokens, **kw)
        v = quality.validate(fx, r, max_tokens)
        results.append(v)
        ctx.tally(v['passed'])
    return {'results': results, 'score': quality.score(results)}


# ---------------------------------------------------------------- stability

def stability(ctx, seconds=120, prompt_tokens=1024, output_tokens=256):
    ctx.progress(stage=f'stability: sustained load {seconds}s')
    mark = ctx.sampler.mark() if ctx.sampler else 0
    t_end = time.time() + seconds
    series = []
    errors = []
    i = 0
    while time.time() < t_end:
        msgs = workloads.plain_prompt(prompt_tokens, ctx.chars_per_token, seed=ctx.seed + i)
        msgs[0]['content'] = f'[{uuid.uuid4().hex[:8]}] ' + msgs[0]['content']
        r = ctx.chat(msgs, output_tokens)
        m = r.get('metrics') or {}
        series.append({'t': time.time(), 'ok': r['ok'], 'decode_tps': m.get('decode_tps'), 'ttft_ms': m.get('ttft_ms'),
                       'completion_tokens': m.get('completion_tokens')})
        if not r['ok']:
            errors.append({'class': r['error_class'], 'message': r['error']})
        i += 1
    ctx.tally(not errors)
    samples = ctx.sampler.since(mark) if ctx.sampler else []
    # the engine's own RSS is the leak signal; system-wide RAM also moves with
    # every other program (downloads, IDEs), so it is reported, not judged
    rss = [s['engine_rss_mb'] for s in samples if s.get('engine_rss_mb') is not None]
    ram = [s['ram_used_mb'] for s in samples if s.get('ram_used_mb') is not None]
    vram = [sum(g['memory_used_mb'] for g in s['gpus'] if g.get('memory_used_mb') is not None) for s in samples
            if any(g.get('memory_used_mb') is not None for g in s['gpus'])]
    d = [p['decode_tps'] for p in series if p['decode_tps']]
    third = max(1, len(d) // 3)
    drift = stats.pct_change(sum(d[-third:]) / third, sum(d[:third]) / third) if len(d) >= 3 else None
    out = {'requests': len(series), 'errors': errors, 'series': series,
           'engine_rss_growth_mb': (rss[-1] - rss[0]) if len(rss) >= 2 else None,
           'system_ram_growth_mb': (ram[-1] - ram[0]) if len(ram) >= 2 else None,
           'vram_growth_mb': (vram[-1] - vram[0]) if len(vram) >= 2 else None,
           'decode_drift_pct': drift, 'memory': telemetry.window_stats(samples),
           'energy_j': telemetry.energy_joules(samples),
           'completion_tokens': sum(p['completion_tokens'] or 0 for p in series) or None}
    out['stability_ok'] = (not errors and (drift is None or drift > -15)
                           and (out['engine_rss_growth_mb'] is None or out['engine_rss_growth_mb'] < 1024)
                           and (out['vram_growth_mb'] is None or out['vram_growth_mb'] < 512))
    return out


def failure_from(ctx, cfg, exc, stage):
    if isinstance(exc, SafetyAbort):
        return add_failure(cfg, exc.cls, str(exc), stage)
    return add_failure(cfg, 'invalid_output', f'{type(exc).__name__}: {exc}', stage)
