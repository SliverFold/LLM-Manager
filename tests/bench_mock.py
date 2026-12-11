"""A small OpenAI-compatible mock engine for Benchmark Center tests.

Deterministic answers, SSE streaming with usage, llama.cpp-style timings,
prefix cache (cached_tokens), simulated OOM above a prompt size, tool calls,
/tokenize, and a fake manager /api/gpu."""
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class MockState:
    def __init__(self):
        self.oom_above = None          # prompt tokens above which the engine "runs out of memory"
        self.native_timings = True
        self.seen_prefixes = set()
        self.delay = 0.002
        self.requests = 0
        self.fail_all = False
        self.gpus = [dict(index=0, name='Mock GPU', vendor='nvidia', memory_used=8000, memory_total=24000,
                          temperature=55, power_draw=200, utilization=50)]
        self.lock = threading.Lock()


def _answer(body):
    msgs = body.get('messages') or []
    text = '\n'.join(str(m.get('content') or '') for m in msgs)
    last = str((msgs[-1] or {}).get('content') or '') if msgs else ''
    if body.get('tools'):
        if 'weather' in text.lower():
            return None, [('get_weather', {'city': 'Krakow', 'unit': 'celsius'})]
        if 'src/app.py' in text:
            return None, [('read_file', {'path': 'src/app.py'})]
        if 'config.yaml' in text:
            return None, [('read_file', {'path': 'config.yaml'})]
        if 'katalogu tests' in text:
            return None, [('list_dir', {'path': 'tests'})]
        return 'I will not use a tool.', []
    if 'TASK: list the access code' in last:
        codes = re.findall(r'vault (\S+) is (\S+)\.', last)
        sent = re.search(r'write exactly (DONE-\d+)', last).group(1)
        return '\n'.join(f'{v}: {c}' for v, c in codes) + '\n' + sent, []
    if 'is_palindrome' in last:
        return ('```python\ndef is_palindrome(s):\n    t = [c.lower() for c in s if c.isalnum()]\n'
                '    return t == t[::-1]\n```'), []
    if 'exactly this text' in last:
        return 'OK-7781', []
    if '17 * 23 + 5' in last:
        return '396', []
    if 'Return only a JSON object' in last:
        return json.dumps({'title': 'Fix login bug', 'priority': 'high', 'estimate_hours': 3,
                           'tags': ['auth', 'bug']}), []
    return 'mock answer ' + ' '.join(['word'] * 40), []


class Handler(BaseHTTPRequestHandler):
    state = None

    def log_message(self, *a):
        pass

    def _json(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.startswith('/v1/models'):
            return self._json(200, {'data': [{'id': 'mock-model'}]})
        if self.path.startswith('/api/gpu'):
            return self._json(200, self.state.gpus)
        self._json(404, {})

    def do_POST(self):
        n = int(self.headers.get('Content-Length') or 0)
        body = json.loads(self.rfile.read(n) or b'{}')
        st = self.state
        if self.path == '/tokenize':
            return self._json(200, {'tokens': list(range(len(body.get('content', '')) // 4))})
        if self.path != '/v1/chat/completions':
            return self._json(404, {})
        with st.lock:
            st.requests += 1
        if st.fail_all:
            return self._json(500, {'error': {'message': 'internal error'}})
        chars = sum(len(str(m.get('content') or '')) for m in body.get('messages') or [])
        pt = chars // 4 + 8
        if st.oom_above and pt > st.oom_above:
            return self._json(500, {'error': {'message': 'CUDA error: out of memory while allocating KV cache'}})
        first = str((body.get('messages') or [{}])[0].get('content') or '')[:300]
        with st.lock:
            cached = int(pt * 0.8) if first in st.seen_prefixes else 0
            st.seen_prefixes.add(first)
        text, tools = _answer(body)
        maxt = int(body.get('max_tokens') or 16)
        words = (text or '').split(' ') if text else []
        finish = 'stop'
        if len(words) > maxt:
            words = words[:maxt]
            finish = 'length'
        ct = max(1, len(words)) if text else 1
        prefill_s = (pt - cached) / 5000.0
        usage = {'prompt_tokens': pt, 'completion_tokens': ct, 'total_tokens': pt + ct,
                 'prompt_tokens_details': {'cached_tokens': cached}}
        timings = {'prompt_n': pt - cached, 'prompt_per_second': 5000.0, 'predicted_n': ct,
                   'predicted_per_second': 100.0, 'cache_n': cached} if st.native_timings else None
        if not body.get('stream'):
            msg = {'role': 'assistant', 'content': text}
            if tools:
                msg['tool_calls'] = [{'id': f'c{i}', 'type': 'function',
                                      'function': {'name': n_, 'arguments': json.dumps(a)}} for i, (n_, a) in enumerate(tools)]
            out = {'choices': [{'message': msg, 'finish_reason': 'tool_calls' if tools else finish}], 'usage': usage}
            if timings:
                out['timings'] = timings
            return self._json(200, out)
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.end_headers()
        time.sleep(min(prefill_s, 0.2))

        def send(obj):
            self.wfile.write(b'data: ' + json.dumps(obj).encode() + b'\n\n')
            self.wfile.flush()
        for i, (name, args) in enumerate(tools):
            send({'choices': [{'index': 0, 'delta': {'tool_calls': [
                {'index': i, 'id': f'c{i}', 'type': 'function', 'function': {'name': name, 'arguments': ''}}]}}]})
            a = json.dumps(args)
            for j in range(0, len(a), 8):
                send({'choices': [{'index': 0, 'delta': {'tool_calls': [{'index': i, 'function': {'arguments': a[j:j + 8]}}]}}]})
        for i, w in enumerate(words):
            send({'choices': [{'index': 0, 'delta': {'content': (w if i == 0 else ' ' + w)}}]})
            time.sleep(st.delay)
        send({'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'tool_calls' if tools else finish}]})
        final = {'choices': [], 'usage': usage}
        if timings:
            final['timings'] = timings
        send(final)
        self.wfile.write(b'data: [DONE]\n\n')


def start():
    st = MockState()
    handler = type('H', (Handler,), {'state': st})
    srv = ThreadingHTTPServer(('127.0.0.1', 0), handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, st, f'http://127.0.0.1:{srv.server_address[1]}'
