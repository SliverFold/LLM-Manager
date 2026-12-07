"""OpenAI-compatible streaming client that measures what it sees.

Native engine telemetry (llama.cpp `timings`, usage.prompt_tokens_details
.cached_tokens) is used when the server sends it; otherwise prefill/decode
speeds are derived from client-side timings and labeled 'client'.
"""
import json
import time
import urllib.error
import urllib.request

from .schema import classify_error


class Cancelled(Exception):
    pass


def _req(url, body=None, api_key=None, timeout=30):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method='POST' if data is not None else 'GET')
    req.add_header('Content-Type', 'application/json')
    if api_key:
        req.add_header('Authorization', f'Bearer {api_key}')
    return urllib.request.urlopen(req, timeout=timeout)


def list_models(base_url, api_key=None, timeout=5):
    try:
        with _req(base_url.rstrip('/') + '/models', api_key=api_key, timeout=timeout) as r:
            data = json.load(r)
        return [m.get('id') for m in data.get('data', []) if m.get('id')]
    except Exception:
        return None


def tokenize(base_url, text, api_key=None, timeout=60):
    """Exact token count from a llama.cpp-style /tokenize endpoint; None if
    the server has none."""
    root = base_url.rstrip('/')
    if root.endswith('/v1'):
        root = root[:-3]
    try:
        with _req(root + '/tokenize', {'content': text}, api_key=api_key, timeout=timeout) as r:
            data = json.load(r)
        toks = data.get('tokens')
        return len(toks) if isinstance(toks, list) else None
    except Exception:
        return None


def chat(base_url, model, messages, max_tokens=128, api_key=None, timeout=600,
         temperature=0.0, tools=None, tool_choice=None, response_format=None,
         seed=None, cancel=None, stream=True, extra=None):
    """One request. Returns a result dict (never raises except Cancelled)."""
    body = {'model': model, 'messages': messages, 'max_tokens': int(max_tokens),
            'temperature': temperature, 'stream': stream}
    if stream:
        body['stream_options'] = {'include_usage': True}
    if seed is not None:
        body['seed'] = seed
    if tools:
        body['tools'] = tools
        if tool_choice:
            body['tool_choice'] = tool_choice
    if response_format:
        body['response_format'] = response_format
    if extra:
        body.update(extra)
    res = {'ok': False, 'error': None, 'error_class': None, 'status': None,
           'ttft_s': None, 'e2e_s': None, 'itl_s': [], 'text': '', 'reasoning_text': '',
           'tool_calls': [], 'finish_reason': None, 'usage': {}, 'timings': None,
           'chunks': 0, 'started': time.time()}
    t0 = time.perf_counter()
    tool_acc = {}
    try:
        with _req(base_url.rstrip('/') + '/chat/completions', body, api_key=api_key, timeout=timeout) as r:
            res['status'] = r.status
            if not stream:
                data = json.load(r)
                res['e2e_s'] = time.perf_counter() - t0
                _absorb_full(res, data)
                res['ok'] = True
                return _finish(res)
            last = None
            while True:
                if cancel is not None and cancel():
                    raise Cancelled()
                line = r.readline()
                if not line:
                    break
                line = line.strip()
                if not line.startswith(b'data:'):
                    continue
                payload = line[5:].strip()
                if payload == b'[DONE]':
                    break
                try:
                    ev = json.loads(payload)
                except ValueError:
                    continue
                if ev.get('error'):
                    raise RuntimeError(json.dumps(ev['error'])[:400])
                if ev.get('usage'):
                    res['usage'] = ev['usage']
                if ev.get('timings'):
                    res['timings'] = ev['timings']
                for ch in ev.get('choices') or []:
                    d = ch.get('delta') or {}
                    got = False
                    if d.get('content'):
                        res['text'] += d['content']
                        got = True
                    rc = d.get('reasoning_content') or d.get('reasoning')
                    if rc:
                        res['reasoning_text'] += rc
                        got = True
                    for tc in d.get('tool_calls') or []:
                        i = tc.get('index', 0)
                        acc = tool_acc.setdefault(i, {'name': '', 'arguments': ''})
                        fn = tc.get('function') or {}
                        if fn.get('name'):
                            acc['name'] += fn['name']
                        if fn.get('arguments'):
                            acc['arguments'] += fn['arguments']
                        got = True
                    if ch.get('finish_reason'):
                        res['finish_reason'] = ch['finish_reason']
                    if got:
                        now = time.perf_counter()
                        res['chunks'] += 1
                        if res['ttft_s'] is None:
                            res['ttft_s'] = now - t0
                        elif last is not None:
                            res['itl_s'].append(now - last)
                        last = now
            res['e2e_s'] = time.perf_counter() - t0
            res['tool_calls'] = [tool_acc[i] for i in sorted(tool_acc)]
            res['ok'] = True
    except Cancelled:
        raise
    except urllib.error.HTTPError as e:
        try:
            msg = e.read().decode('utf-8', 'replace')[:500]
        except Exception:
            msg = str(e)
        res['status'] = e.code
        res['error'] = f'HTTP {e.code}: {msg}'
        res['error_class'] = classify_error(msg, e.code)
    except Exception as e:  # timeout, connection reset, engine crash mid-stream
        res['error'] = f'{type(e).__name__}: {e}'
        res['error_class'] = classify_error(res['error'])
    res['e2e_s'] = res['e2e_s'] or (time.perf_counter() - t0)
    return _finish(res)


def _absorb_full(res, data):
    res['usage'] = data.get('usage') or {}
    res['timings'] = data.get('timings')
    ch = (data.get('choices') or [{}])[0]
    msg = ch.get('message') or {}
    res['text'] = msg.get('content') or ''
    res['reasoning_text'] = msg.get('reasoning_content') or msg.get('reasoning') or ''
    res['tool_calls'] = [{'name': (t.get('function') or {}).get('name') or '',
                          'arguments': (t.get('function') or {}).get('arguments') or ''}
                         for t in msg.get('tool_calls') or []]
    res['finish_reason'] = ch.get('finish_reason')


def _finish(res):
    """Derived metrics with their source labels."""
    u = res.get('usage') or {}
    pt = u.get('prompt_tokens')
    ct = u.get('completion_tokens')
    cached = ((u.get('prompt_tokens_details') or {}).get('cached_tokens'))
    tm = res.get('timings') or {}
    if cached is None and isinstance(tm.get('cache_n'), (int, float)):
        cached = int(tm['cache_n'])
    if pt is None and isinstance(tm.get('prompt_n'), (int, float)):
        pt = int(tm['prompt_n']) + int(cached or 0)
    if ct is None and isinstance(tm.get('predicted_n'), (int, float)):
        ct = int(tm['predicted_n'])
    reasoning = ((u.get('completion_tokens_details') or {}).get('reasoning_tokens'))
    m = {'prompt_tokens': pt, 'completion_tokens': ct, 'cached_tokens': cached,
         'reasoning_tokens': reasoning, 'tokens_source': 'engine' if pt is not None else None,
         'prefill_tps': None, 'decode_tps': None, 'speed_source': None,
         'ttft_ms': res['ttft_s'] * 1000 if res.get('ttft_s') is not None else None,
         'e2e_ms': res['e2e_s'] * 1000 if res.get('e2e_s') is not None else None,
         'tpot_ms': None, 'itl_ms_median': None}
    if isinstance(tm.get('prompt_per_second'), (int, float)) and tm.get('prompt_n'):
        m['prefill_tps'] = float(tm['prompt_per_second'])
        m['speed_source'] = 'engine'
    if isinstance(tm.get('predicted_per_second'), (int, float)) and tm.get('predicted_n'):
        m['decode_tps'] = float(tm['predicted_per_second'])
        m['speed_source'] = 'engine'
    ttft = res.get('ttft_s')
    gen_s = (res['e2e_s'] - ttft) if (res.get('e2e_s') is not None and ttft is not None) else None
    if m['prefill_tps'] is None and pt and ttft and ttft > 0:
        new = pt - (cached or 0)
        if new > 0:
            m['prefill_tps'] = new / ttft  # includes queue + network: client-side estimate
            m['speed_source'] = m['speed_source'] or 'client'
    if ct and ct > 1 and gen_s and gen_s > 0:
        m['tpot_ms'] = gen_s / (ct - 1) * 1000
        if m['decode_tps'] is None:
            m['decode_tps'] = (ct - 1) / gen_s
            m['speed_source'] = m['speed_source'] or 'client'
    if res['itl_s']:
        xs = sorted(res['itl_s'])
        m['itl_ms_median'] = xs[len(xs) // 2] * 1000
    res['metrics'] = m
    res.pop('itl_s', None)
    return res


def wait_ready(base_url, model, api_key=None, timeout=900, cancel=None, alive=None):
    """Readiness = /models answers AND a 1-token completion succeeds.
    alive() -> False aborts early (engine process died)."""
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        if cancel is not None and cancel():
            raise Cancelled()
        if alive is not None and not alive():
            return False, 'engine process exited during startup'
        ids = list_models(base_url, api_key, timeout=5)
        if ids:
            mid = model if model in ids else ids[0]
            r = chat(base_url, mid, [{'role': 'user', 'content': 'Say OK.'}], max_tokens=1,
                     api_key=api_key, timeout=120, stream=False)
            if r['ok']:
                return True, mid
            last = r['error']
        time.sleep(3)
    return False, last or 'timed out waiting for the model to become ready'
