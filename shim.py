#!/usr/bin/env python3
"""metrics shim — a universal OpenAI-compatible proxy that measures the
throughput-card metrics for backends whose own telemetry is silent.

One process listens on a public port per enrolled service, forwards
byte-transparent to the engine, and derives from REAL traffic:
  decode tok/s (usage counts over the decode window), TTFT min/avg/max,
  client-observed prefill rate, prompt/gen token totals, in-flight
  connections, and CACHE HIT ONLY WHEN THE BACKEND'S OWN usage NAMES IT
  (prompt_tokens_details.cached_tokens / cached_tokens /
  cache_read_input_tokens). A backend that never names a cache bucket is
  reported cache_reported=False: the card shows "not reported" and the
  number is excluded from every average — never a diluted zero.

Request bodies are nudged minimally: stream_options.include_usage is
injected into streaming chat/completions calls when the client omitted it,
so a final usage object exists to read. Responses are never modified.
If usage never arrives, the token TOTALS go uncounted and tok/s falls back
to delta-chunk timing only — no fabricated numbers.

Stats are served as JSON on the admin port: GET /stats -> {key: payload}
(the payload keys match what _vllm_metrics_payload produces, so the card
consumes them unchanged). Stdlib only; runs detached under the backend.

Config JSON: [{"key": "...", "public_port": 46987, "upstream_host":
"127.0.0.1", "upstream_port": 45987}, ...]
"""
import argparse
import http.client
import json
import os
import signal
import socket
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ADMIN_PORT_DEFAULT = 9010
HOP_BY_HOP = {'transfer-encoding', 'connection', 'keep-alive',
              'content-length', 'content-type'}  # content-type is re-sent
STREAM_PATHS = ('/v1/chat/completions', '/v1/completions')
LIVE_WINDOW_S = 60.0
SAMPLE_CAP = 500  # per-service rolling window for rates/extremes


def _usage_from_obj(obj):
    """Pull (prompt, completion, cached_or_None, cached_named) from a usage
    dict however the backend spells it. cached_named=False means the backend
    did not name a cache bucket at all (None != 0)."""
    if not isinstance(obj, dict):
        return None
    pt = obj.get('prompt_tokens', obj.get('input_tokens'))
    ct = obj.get('completion_tokens', obj.get('output_tokens'))
    details = obj.get('prompt_tokens_details') or obj.get('input_tokens_details') or {}
    cached = None
    if isinstance(details, dict) and details.get('cached_tokens') is not None:
        cached = int(details.get('cached_tokens') or 0)
    elif obj.get('cached_tokens') is not None:
        cached = int(obj.get('cached_tokens') or 0)
    elif obj.get('cache_read_input_tokens') is not None:
        cached = int(obj.get('cache_read_input_tokens') or 0)
    if pt is None and ct is None and cached is None:
        return None
    return (int(pt or 0), int(ct or 0), cached, cached is not None)


def _scan_json_for_usage(raw):
    """Best-effort: find a usage object anywhere in a JSON body/line."""
    try:
        obj = json.loads(raw)
    except Exception:
        return None
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            if 'usage' in cur:
                u = _usage_from_obj(cur['usage'])
                if u:
                    return u
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)
    return None


class ShimStats:
    def __init__(self, key, public_port, upstream_port):
        self.key, self.public_port, self.upstream_port = key, public_port, upstream_port
        self.upstream_host = '127.0.0.1'
        self.lock = threading.Lock()
        self.samples = deque(maxlen=SAMPLE_CAP)  # (ts, ttft, decode_dur, gen, prompt, cached, cached_named)
        self.prompt_total = 0
        self.gen_total = 0
        self.req_total = 0
        self.running = 0
        self.cache_named_seen = False  # any response named a cache bucket
        self.last_done_ts = 0.0
        self.last_rate = 0.0

    def record(self, ttft, decode_dur, gen, prompt, cached, cached_named):
        with self.lock:
            self.samples.append((time.time(), ttft, decode_dur, gen, prompt, cached, cached_named))
            if prompt:
                self.prompt_total += prompt
            if gen:
                self.gen_total += gen
            if cached_named:
                self.cache_named_seen = True
            if decode_dur and gen:
                self.last_rate = gen / decode_dur
                self.last_done_ts = time.time()

    def begin(self):
        with self.lock:
            self.running += 1
            self.req_total += 1

    def end(self):
        with self.lock:
            self.running -= 1

    def payload(self):
        with self.lock:
            s = list(self.samples)
            prompt_total, gen_total = self.prompt_total, self.gen_total
            req_total = self.req_total
            running, named = self.running, self.cache_named_seen
            live = self.last_rate if (time.time() - self.last_done_ts) < LIVE_WINDOW_S else 0.0
        out = {'loader': 'shim', 'service': self.key}
        ttfts = [x[1] for x in s if x[1]]
        decodes = [(x[3], x[2]) for x in s if x[2] and x[3]]
        prefills = []
        for x in s:
            # client-observed prefill: FRESH prompt tokens over time-to-first-
            # token. Cached prompt tokens were not prefilled, so they must be
            # excluded when the engine names them (same lesson as the vLLM
            # prefix-cache bug: cached-inclusive prefill read 52K vs a real
            # 2K). Engines that stay silent about cache give an upper bound
            # (and also include any engine-side queueing the shim can't see).
            prompt, cached = x[4], x[5]
            if prompt and x[1] and prompt - (cached or 0) > 0:
                prefills.append((prompt - (cached or 0)) / max(x[1], 1e-6))
        if decodes:
            gen_sum = sum(g for g, _ in decodes)
            dur_sum = sum(d for _, d in decodes)
            out['avg_tokens_per_sec'] = round(gen_sum / dur_sum, 1) if dur_sum else None
        out['live_tokens_per_sec'] = round(live, 1)
        if ttfts:
            out['ttft_min_s'] = round(min(ttfts), 2)
            out['ttft_avg_s'] = round(sum(ttfts) / len(ttfts), 2)
            out['ttft_max_s'] = round(max(ttfts), 2)
        if prefills:
            out['prefill_min'] = round(min(prefills), 1)
            out['prefill_avg'] = round(sum(prefills) / len(prefills), 1)
            out['prefill_max'] = round(max(prefills), 1)
            out['prefill_last'] = round(prefills[-1], 1)
        out['prompt_tokens'] = prompt_total
        out['generation_tokens'] = gen_total
        out['requests_running'] = running
        out['total_requests'] = req_total
        # CACHE: backend-named only. Never divide by a denominator that
        # includes unreported responses — a silent backend is a labeled
        # absence, not a 0% hit.
        rep = [x for x in s if x[6]]
        if rep:
            pc = sum(x[4] for x in rep)
            cc = sum(x[5] or 0 for x in rep)
            if pc:
                out['cache_hit_pct'] = round(cc / pc * 100, 1)
                out['cache_hit_avg_pct'] = out['cache_hit_pct']
                out['cache_read'] = cc
        out['cache_reported'] = bool(named)
        out['sources'] = {'throughput': 'shim',
                          'cache': 'backend-usage' if named else 'none',
                          'queue': 'connections'}
        out['shim'] = {'public_port': self.public_port,
                       'upstream': f'{self.upstream_port}'}
        return out


class _Server(ThreadingHTTPServer):
    """A listener that OWNS its port, the way the Rust shim's does.

    http.server sets SO_REUSEADDR, which on Windows is the permissive flag: a
    second socket may then bind a port someone already holds (Windows has no
    wildcard/specific overlap rule either), so two shims can end up
    split-serving one public port while /stats reports both as healthy.
    SO_EXCLUSIVEADDRUSE is the flag that means "this listener owns the port",
    and SO_REUSEADDR must not be set alongside it — setting that one cancels
    exclusivity. POSIX keeps the stock behaviour: SO_REUSEADDR there is about
    TIME_WAIT, and the kernel refuses the overlap by itself.
    """

    if os.name == 'nt':
        allow_reuse_address = False

        def server_bind(self):
            try:
                self.socket.setsockopt(socket.SOL_SOCKET,
                                       socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                # A stack that refuses the option keeps the stock bind rather
                # than losing the listener outright.
                pass
            super().server_bind()


class Shim:
    def __init__(self, config):
        self.stats = {}
        self.servers = []
        self.failed = []      # (key, public_port) listeners that never bound
        for entry in config:
            st = ShimStats(entry['key'], int(entry['public_port']),
                           int(entry.get('upstream_port') or 0))
            st.upstream_host = entry.get('upstream_host') or '127.0.0.1'
            self.stats[st.key] = st
            try:
                self._serve(st, st.upstream_host)
            except OSError:
                # A restart overlap can hold the port for a few hundred ms —
                # give it a couple of tries before giving up on this card.
                for _ in range(4):
                    time.sleep(0.5)
                    try:
                        self._serve(st, st.upstream_host)
                        break
                    except OSError:
                        continue
                else:
                    # One bad listener (port taken by another card's shim, a
                    # stale engine) must not sink the whole shim — the admin
                    # port and every other service keep measuring. But it must
                    # not keep being *reported* as serving that card either:
                    # /stats is how the manager decides the shim is up to date
                    # (set(alive) == want in _ensure_shim), so a listener that
                    # never bound still counted as healthy and the manager
                    # never tried again. Drop it from the payload so the
                    # mismatch triggers a real restart. (Dec 7: chat was
                    # pointed at 46987 by a shim that had outlived its own
                    # pidfile, and nothing could reap it.)
                    print(f'shim: listener {st.public_port} failed after retries '
                          f'({st.key})', flush=True)
                    self.failed.append((st.key, st.public_port))
                    self.stats.pop(st.key, None)

    def _serve(self, stats, upstream_host):
        shim = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, format, *a):
                pass

            def _proxy(self):
                body = b''
                cl = int(self.headers.get('Content-Length') or 0)
                if cl:
                    body = self.rfile.read(cl)
                # nudge: streaming chat calls must end with a usage object.
                # And a NON-streaming chat client still gets full metrics:
                # we stream to the engine (it loses nothing — the client
                # waits for the whole completion anyway) and reassemble a
                # single JSON response back in the shape the client asked
                # for. Legacy /v1/completions stays byte-passthrough.
                client_stream = True
                reassemble = False
                if (self.command == 'POST' and body
                        and self.path.split('?')[0] in STREAM_PATHS):
                    try:
                        req = json.loads(body)
                        if req.get('stream'):
                            if not req.get('stream_options'):
                                req['stream_options'] = {'include_usage': True}
                                body = json.dumps(req).encode()
                        elif self.path.split('?')[0] == '/v1/chat/completions':
                            req['stream'] = True
                            req['stream_options'] = {'include_usage': True}
                            body = json.dumps(req).encode()
                            client_stream = False
                            reassemble = True
                    except Exception:
                        pass
                stats.begin()
                t0 = time.time()
                conn = None
                try:
                    conn = http.client.HTTPConnection(stats.upstream_host,
                                                      stats.upstream_port,
                                                      timeout=600)
                    headers = {k: v for k, v in self.headers.items()
                               if k.lower() not in ('host', 'content-length')}
                    headers['Host'] = f'{upstream_host}:{stats.upstream_port}'
                    headers['Content-Length'] = str(len(body))
                    conn.request(self.command, self.path, body, headers)
                    resp = conn.getresponse()
                    ctype_orig = resp.getheader('Content-Type')
                    ctype = (ctype_orig or '').lower()
                    streaming = 'text/event-stream' in ctype
                    if reassemble and streaming and resp.status == 200:
                        # Client asked for JSON: consume the SSE ourselves,
                        # measure it, reply with one reassembled completion.
                        # Must happen BEFORE any response headers go out.
                        payload = self._collect_sse(resp, t0)
                        raw = json.dumps(payload).encode()
                        self.send_response(200, 'OK')
                        self.send_header('Content-Type', 'application/json')
                        self.send_header('Content-Length', str(len(raw)))
                        self.end_headers()
                        self.wfile.write(raw)
                        return
                    self.send_response(resp.status, resp.reason)
                    for k, v in resp.getheaders():
                        if k.lower() in HOP_BY_HOP:
                            continue
                        # CodeQL py/http-response-splitting: never relay a
                        # header value containing CR/LF — that is how a bogus
                        # upstream smuggles extra response lines to the client.
                        if any(c in k or c in v for c in '\r\n'):
                            continue
                        self.send_header(k, v)
                    if ctype_orig:
                        self.send_header('Content-Type', ctype_orig)
                    if not streaming:
                        self.send_header('Content-Length', str(resp.length
                                       if resp.length is not None else 0))
                    self.end_headers()
                    if streaming:
                        self._pump_sse(resp, t0)
                    else:
                        raw = resp.read()
                        self.wfile.write(raw)
                        u = _scan_json_for_usage(raw.decode('utf-8', 'ignore')) if raw else None
                        if u:
                            pt, ct_, cached, named = u
                            stats.record(time.time() - t0, 0.0, ct_, pt, cached, named)
                except (ConnectionRefusedError, http.client.HTTPException, OSError):
                    try:
                        self.send_error(502, 'shim: upstream unavailable')
                    except Exception:
                        pass
                finally:
                    stats.end()
                    if conn:
                        try:
                            conn.close()
                        except Exception:
                            pass

            def _collect_sse(self, resp, t0):
                """Consume an SSE chat stream without forwarding it; record
                timings/usage; rebuild the standard non-streaming
                chat.completion object (content, tool_calls, finish_reason,
                usage) exactly as deltas would have assembled client-side."""
                first_delta = None
                last_data = None
                usage = None
                meta = {'id': 'chatcmpl-shim', 'created': int(t0),
                        'model': None}
                choices = {}   # index -> {'content': [], 'tool_calls': {}, 'finish': None}
                while True:
                    line = resp.readline()
                    if not line:
                        break
                    ls = line.strip()
                    if not ls.startswith(b'data:'):
                        continue
                    payload = ls[5:].strip()
                    if payload == b'[DONE]':
                        break
                    now = time.time()
                    last_data = now
                    try:
                        obj = json.loads(payload)
                    except Exception:
                        continue
                    for key in ('id', 'created', 'model'):
                        if obj.get(key) is not None:
                            meta[key] = obj[key]
                    if obj.get('usage'):
                        usage = obj['usage']
                    for ch in obj.get('choices') or []:
                        idx = ch.get('index') or 0
                        c = choices.setdefault(idx, {'content': [], 'tool_calls': {}, 'finish': None})
                        d = ch.get('delta') or {}
                        if d.get('content'):
                            if first_delta is None:
                                first_delta = now
                            c['content'].append(d['content'])
                        for tc in d.get('tool_calls') or []:
                            if first_delta is None:
                                first_delta = now
                            slot = c['tool_calls'].setdefault(
                                tc.get('index') or 0,
                                {'id': None, 'type': 'function',
                                 'function': {'name': '', 'arguments': ''}})
                            if tc.get('id'):
                                slot['id'] = tc['id']
                            fn = tc.get('function') or {}
                            if fn.get('name'):
                                slot['function']['name'] += fn['name']
                            if fn.get('arguments'):
                                slot['function']['arguments'] += fn['arguments']
                        if ch.get('finish_reason'):
                            c['finish'] = ch['finish_reason']
                ttft = (first_delta - t0) if first_delta else (time.time() - t0)
                decode = ((last_data - first_delta)
                          if first_delta and last_data and last_data > first_delta
                          else 0.0)
                if usage:
                    u = _usage_from_obj(usage)
                    if u:
                        pt, ct_, cached, named = u
                        stats.record(ttft, decode or 0.0, ct_, pt, cached, named)
                elif first_delta:
                    stats.record(ttft, decode, 0, 0, None, False)
                out_choices = []
                for idx in sorted(choices):
                    c = choices[idx]
                    msg = {'role': 'assistant'}
                    text = ''.join(c['content'])
                    tcs = [c['tool_calls'][i] for i in sorted(c['tool_calls'])]
                    if tcs:
                        msg['tool_calls'] = tcs
                        msg['content'] = text or None
                    else:
                        msg['content'] = text
                    out_choices.append({'index': idx, 'message': msg,
                                        'finish_reason': c['finish']})
                return {'id': meta['id'], 'object': 'chat.completion',
                        'created': meta['created'], 'model': meta['model'],
                        'choices': out_choices,
                        'usage': usage or {}}

            def _pump_sse(self, resp, t0):
                """Byte-transparent chunked pump; inspects lines for timing
                and the final usage object without buffering the response."""
                first_delta = None
                last_data = None
                usage = None
                while True:
                    line = resp.readline()
                    if not line:
                        break
                    self.wfile.write(line)
                    self.wfile.flush()
                    ls = line.strip()
                    if not ls.startswith(b'data:'):
                        continue
                    payload = ls[5:].strip()
                    if payload == b'[DONE]':
                        break
                    last_data = time.time()
                    if first_delta is None and b'content' in payload:
                        first_delta = time.time()
                    u = _scan_json_for_usage(payload.decode('utf-8', 'ignore'))
                    if u:
                        usage = u
                ttft = (first_delta - t0) if first_delta else (time.time() - t0)
                decode = (last_data - first_delta) if (first_delta and last_data and last_data > first_delta) else 0.0
                if usage:
                    pt, ct_, cached, named = usage
                    stats.record(ttft, decode or 0.0, ct_, pt, cached, named)
                elif first_delta:
                    # No usage object at all: record timing only — tokens
                    # stay uncounted rather than estimated.
                    stats.record(ttft, decode, 0, 0, None, False)

            do_GET = do_POST = do_PUT = do_DELETE = do_OPTIONS = _proxy

        srv = _Server(('0.0.0.0', stats.public_port), Handler)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.servers.append(srv)

    def stats_payload(self):
        return {k: st.payload() for k, st in self.stats.items()}


class Admin(BaseHTTPRequestHandler):
    shim: 'Shim | None' = None

    def log_message(self, format, *a):
        pass

    def do_GET(self):
        if self.path.split('?')[0] in ('/stats', '/health'):
            if self.shim is None:
                self.send_error(503)
                return
            data = json.dumps(self.shim.stats_payload()).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        else:
            self.send_error(404)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--config', required=True)
    ap.add_argument('--admin', type=int, default=ADMIN_PORT_DEFAULT)
    ap.add_argument('--pidfile', default=os.path.expanduser('~/LLM-Manager/shim.pid'))
    args = ap.parse_args()
    with open(args.config) as f:
        cfg = json.load(f)
    shim = Shim(cfg)
    Admin.shim = shim
    if not shim.servers:
        # Every public port failed to bind: something else (almost always an
        # older shim, since shim.pid pointed at a process that was already
        # dead and _ensure_shim therefore never killed the real holder) owns
        # them. A process that serves nothing but writes its own pid into
        # shim.pid is worse than no process: the manager then kills *this* one
        # and the actual holder keeps steering chat clients at a dead upstream
        # (Dec 7: ~/logs/metrics_shim.log shows two 'Address already in use'
        # death spirals while the chat page stayed silent).
        print('shim: no listener bound (ports already held), exiting', flush=True)
        sys.exit(1)

    admin_up = threading.Event()

    def _admin_serve():
        for _ in range(20):  # old shim may still hold the admin port briefly
            try:
                srv = _Server(('127.0.0.1', args.admin), Admin)
            except OSError:
                time.sleep(0.3)
                continue
            admin_up.set()
            srv.serve_forever()
            return
        print(f'shim: admin port {args.admin} never bound', flush=True)

    threading.Thread(target=_admin_serve, daemon=True).start()
    # /stats on the admin port is how the manager decides this shim is alive
    # (_shim_stats). A shim that answers nothing there still holds the public
    # ports and keeps chat clients pointed at it, while being invisible to
    # every restart/reap path — that is exactly the half-dead state that made
    # chat go silent. Refuse to exist instead, and give the ports back.
    if not admin_up.wait(7.0):
        print(f'shim: giving up public ports {shim.failed or [s.server_address[1] for s in shim.servers]}',
              flush=True)
        for s in shim.servers:
            s.shutdown()
        sys.exit(1)
    with open(args.pidfile, 'w') as f:
        f.write(str(os.getpid()))

    def _stop(*_):
        for s in shim.servers:
            s.shutdown()
        sys.exit(0)
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    while True:
        time.sleep(3600)


if __name__ == '__main__':
    main()
