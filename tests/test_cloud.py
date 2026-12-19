#!/usr/bin/env python3
"""Cloud endpoints card (0.5.382) — regression tests, stdlib only.

Covers the guarantees the Cloud card depends on:
  1. The API key NEVER leaves the backend: /api/cloud/add and /api/cloud
     responses must not contain the raw key, only a masked hint.
  2. base_url validation + normalization to .../v1.
  3. Probe (GET {base}/v1/models) forwards the Bearer key and reports the
     advertised model ids; a bad key surfaces as ok=False 'HTTP 401'.
  4. Chat is proxied server-side: key forwarded, provider error passthrough,
     history trimmed to the last 32 messages.
  5. Remove works, second remove 404s, and the 12-endpoint cap holds.
  6. ?cloud= chat links: unknown id 400, dead endpoint 503 pre-flight,
     live endpoint mints a ticket with the endpoint's model, force=1 opens anyway.
  7. LAZY probing (boot-hitch fix, 0.5.408): /api/cloud never probes, and a
     provider that hangs (VPN not up yet) surfaces as a bounded 'timed out'
     instead of pinning the request.

The cloud store is redirected to a temp file (app.CLOUD_FILE) so the live
config/cloud.json is never touched, and the provider is a local fake
OpenAI-compatible server on an ephemeral port.

Run: python3 tests/test_cloud.py   (also collected by plain pytest)
"""
import json
import os
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import app  # noqa: E402  (module-level only: Flask app + routes, no threads)

GOOD_KEY = 'test-key-123456'
FAILS = []


def check(cond, what):
    print(('  ok  ' if cond else ' FAIL ') + what)
    if not cond:
        FAILS.append(what)


class FakeProvider(BaseHTTPRequestHandler):
    """OpenAI-compatible stub: /v1/models + /v1/chat/completions, Bearer-gated."""

    def log_message(self, format, *a):  # noqa: A002 — matches base signature
        pass

    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authed(self):
        return self.headers.get('Authorization', '') == 'Bearer ' + GOOD_KEY

    def do_GET(self):
        if self.path.endswith('/v1/models'):
            if '/slow' in self.path:  # hung-network stand-in (VPN down at boot)
                time.sleep(30)
            if not self._authed():
                return self._json(401, {'error': 'bad key'})
            return self._json(200, {'object': 'list', 'data': [
                {'id': 'model-b'}, {'id': 'model-a'}, {'id': 'model-a'}]})
        self._json(404, {'error': 'nope'})

    def do_POST(self):
        n = int(self.headers.get('Content-Length') or 0)
        try:
            body = json.loads(self.rfile.read(n))
        except Exception:
            body = {}
        if self.path == '/v1/chat/completions':
            if not self._authed():
                return self._json(401, {'error': 'bad key'})
            msgs = body.get('messages') or []
            last = (msgs[-1].get('content') if msgs else '') or ''
            reply = str(len(msgs)) if last == 'COUNT' else 'echo:' + last
            return self._json(200, {'model': body.get('model'), 'usage': {'total_tokens': 7},
                                    'choices': [{'message': {'role': 'assistant',
                                                             'content': reply},
                                                 'finish_reason': 'stop'}]})
        self._json(404, {'error': 'nope'})


def setup():
    """Temp cloud.json + fake provider. Returns (client, base_url)."""
    tmp = Path(tempfile.mkdtemp(prefix='llm_mgr_cloud_'))
    app.CLOUD_FILE = tmp / 'cloud.json'
    app._CLOUD_PROBE_CACHE.clear()
    srv = ThreadingHTTPServer(('127.0.0.1', 0), FakeProvider)
    srv.daemon_threads = True  # the /slow handler sleeps 30 s; don't stall exit
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f'http://127.0.0.1:{srv.server_address[1]}'
    return app.app.test_client(), base


def _add(client, base, **over):
    payload = {'name': 'prov', 'base_url': base, 'api_key': GOOD_KEY, 'model': 'model-a'}
    payload.update(over)
    return client.post('/api/cloud/add', json=payload)


def test_add_validation_and_masking():
    print('test_add_validation_and_masking')
    client, base = setup()
    r = client.post('/api/cloud/add', json={'name': '', 'base_url': base})
    check(r.status_code == 400, 'missing name -> 400')
    r = client.post('/api/cloud/add', json={'name': 'x', 'base_url': 'ftp://evil.example'})
    check(r.status_code == 400, 'non-http scheme -> 400')
    r = client.post('/api/cloud/add', json={'name': 'x', 'base_url': 'not a url'})
    check(r.status_code == 400, 'garbage base_url -> 400')
    r = _add(client, base + '/v1/')
    d = r.get_json()
    check(r.status_code == 200 and d['success'], 'valid add -> 200')
    check(d['endpoint']['base_url'] == base + '/v1', 'trailing slash normalized to /v1')
    check(GOOD_KEY not in r.get_data(as_text=True), 'raw key absent from add response')
    check(d['endpoint']['key_hint'] == '…3456', 'key masked to last 4')
    r = client.get('/api/cloud')
    check(GOOD_KEY not in r.get_data(as_text=True), 'raw key absent from list response')
    d = r.get_json()
    check(len(d['endpoints']) == 1 and d['endpoints'][0]['has_key'], 'list shows 1 keyed endpoint')


def test_normalize():
    print('test_normalize')
    setup()
    check(app._cloud_norm_base('https://api.openai.com') == 'https://api.openai.com/v1',
          'bare host gets /v1')
    check(app._cloud_norm_base('https://x.dev/v1/') == 'https://x.dev/v1', 'slash form stable')
    check(app._cloud_norm_base('http://box:8000/v1') == 'http://box:8000/v1', 'explicit /v1 kept')


def test_curate_google_models():
    print('test_curate_google_models')
    ids = ['models/gemini-2.5-flash', 'models/gemini-2.5-flash-lite',
           'models/gemini-3.5-flash', 'models/gemini-3.5-flash-lite',
           'models/gemini-3.5-flash-lite-tts', 'models/gemini-3.8-live',
           'models/gemini-4-carbon', 'models/gemini-4-hydrogen',
           'models/gemini-omni-1.1-flash',
           'models/deep-research-preview-04-2026',
           'models/gemini-2.5-flash-native-audio-preview-09-2025',
           'models/gemma-4-31b-it', 'models/gemini-flash-latest',
           'models/gemini-embedding-2', 'models/lyria-3.5']
    g = 'https://generativelanguage.googleapis.com/v1beta/openai/v1'
    kept, tiers, limits = app._cloud_curate_models('google', g, ids)
    check(kept == ['models/gemini-3.5-flash', 'models/gemini-3.5-flash-lite',
                   'models/gemini-4-carbon', 'models/gemini-4-hydrogen',
                   'models/gemini-omni-1.1-flash',
                   'models/gemma-4-31b-it', 'models/gemini-flash-latest'],
          'google curation keeps only current-gen chat models')
    check(tiers['models/gemini-3.5-flash-lite'] == 'free'
          and tiers['models/gemma-4-31b-it'] == 'free'
          and tiers['models/gemini-flash-latest'] == 'free'
          and tiers['models/gemini-4-hydrogen'] == 'free',
          'flash families + gemma + hydrogen labeled free')
    check(tiers['models/gemini-4-carbon'] == 'paid'
          and tiers['models/gemini-omni-1.1-flash'] == 'paid',
          'frontier/omni default to paid')
    check(limits['models/gemini-3.5-flash-lite'] == {'rpm': 10, 'rpd': 500}
          and limits['models/gemini-flash-latest'] == {'rpm': 5, 'rpd': 20},
          'free quotas attached where published')
    check('models/gemma-4-31b-it' not in limits,
          'no quota invented where none published')
    kept2, tiers2, limits2 = app._cloud_curate_models(
        'custom', 'http://127.0.0.1:1234/v1', ['a', 'b'])
    check(kept2 == ['a', 'b'] and tiers2 == {} and limits2 == {},
          'non-Google providers untouched')


def test_provider_presets():
    print('test_provider_presets')
    client, base = setup()
    r = client.post('/api/cloud/add', json={'provider': 'anthropic', 'api_key': GOOD_KEY})
    check(r.status_code == 200, 'preset add with only a key -> 200')
    d = r.get_json()
    check(d['endpoint']['base_url'] == 'https://api.anthropic.com/v1',
          'preset base_url applied')
    check(d['endpoint']['name'] == 'Anthropic (Claude)', 'preset label used as name')
    lst = client.get('/api/cloud').get_json()
    check(lst['endpoints'][0]['provider'] == 'anthropic', 'provider echoed in list')
    check(any(p['id'] == 'openai' for p in lst['providers']), 'presets listed')
    eid = _add(client, base).get_json()['id']
    eps = client.get('/api/cloud').get_json()['endpoints']
    check(next(e for e in eps if e['id'] == eid)['provider'] == 'custom',
          'unknown host detected as custom')
    kept, tiers, _ = app._cloud_curate_models(
        'openai', 'https://api.openai.com/v1',
        ['gpt-5.2', 'whisper-1', 'tts-1-hd', 'text-embedding-3-large',
         'dall-e-3', 'gpt-5.2-audio-preview', 'omni-moderation-latest'])
    check(kept == ['gpt-5.2'], 'non-chat families stripped from provider lists')
    kept, tiers, _ = app._cloud_curate_models(
        'openrouter', 'https://openrouter.ai/api/v1',
        ['openai/gpt-5.2', 'meta-llama/llama-3.3-70b:free'])
    check(tiers['meta-llama/llama-3.3-70b:free'] == 'free'
          and tiers['openai/gpt-5.2'] == 'paid', 'openrouter :free suffix labeled free')


def test_probe_and_chat():
    print('test_probe_and_chat')
    client, base = setup()
    eid = _add(client, base).get_json()['id']
    r = client.get(f'/api/cloud/probe/{eid}').get_json()
    check(r['ok'] and r['models'] == ['model-a', 'model-b'], 'probe lists sorted unique models')
    check(isinstance(r['latency_ms'], int), 'probe reports latency')
    r = client.get('/api/cloud/probe/nope')
    check(r.status_code == 404, 'probe unknown id -> 404')

    r = client.post('/api/cloud/chat', json={'id': eid, 'messages': [{'role': 'user', 'content': 'hi'}]})
    d = r.get_json()
    check(r.status_code == 200 and d['content'] == 'echo:hi', 'chat proxied with endpoint default model')
    check(d['usage'].get('total_tokens') == 7, 'usage forwarded')

    r = client.post('/api/cloud/chat', json={'id': eid, 'model': 'model-b',
                                             'messages': [{'role': 'user', 'content': 'COUNT'}]})
    check(r.get_json()['content'] == '1', 'model override forwarded')

    many = [{'role': 'user', 'content': f'm{i}'} for i in range(40)] + \
           [{'role': 'user', 'content': 'COUNT'}]
    r = client.post('/api/cloud/chat', json={'id': eid, 'messages': many})
    check(r.get_json()['content'] == '32', 'history trimmed to last 32')

    r = client.post('/api/cloud/chat', json={'id': 'ghost', 'messages': [{'content': 'x'}]})
    check(r.status_code == 404, 'chat unknown endpoint -> 404')
    r = client.post('/api/cloud/chat', json={'id': eid, 'messages': []})
    check(r.status_code == 400, 'empty messages -> 400')
    r = client.post('/api/cloud/chat', json={'id': _add(client, base, api_key='wrong-key').get_json()['id'],
                                             'messages': [{'content': 'hi'}]})
    check(r.status_code == 502 and '401' in r.get_json()['message'],
          'provider auth error surfaced as 502 with provider code')

    eid_bad = client.post('/api/cloud/add', json={'name': 'bad', 'base_url': base,
                                                  'api_key': 'wrong'}).get_json()['id']
    p = client.get(f'/api/cloud/probe/{eid_bad}?force=1').get_json()
    check(not p['ok'] and p['error'] == 'HTTP 401', 'probe auth failure surfaced')


def test_remove_and_cap():
    print('test_remove_and_cap')
    client, base = setup()
    eid = _add(client, base).get_json()['id']
    r = client.post('/api/cloud/remove', json={'id': eid})
    check(r.status_code == 200 and r.get_json()['success'], 'remove works')
    check(client.post('/api/cloud/remove', json={'id': eid}).status_code == 404,
          'second remove -> 404')
    ids = []
    for i in range(app.CLOUD_MAX_ENDPOINTS):
        ids.append(_add(client, base, name=f'p{i}').get_json()['id'])
    r = _add(client, base, name='one-too-many')
    check(r.status_code == 400 and 'limit' in r.get_json()['message'], 'endpoint cap enforced')
    # removals must leave a valid json file the next load re-reads
    data = json.loads(app.CLOUD_FILE.read_text())
    check(len(data) == app.CLOUD_MAX_ENDPOINTS, 'cap count persisted in cloud.json')


def _pin_cli_present():
    """The webapp routes ask whether the Hermes CLI exists before running it
    (0.5.590) — a box without it gets 'Hermes is not installed', not a 500. CI
    runners have no Hermes installed and these tests fake the CLI's output, so
    pin the lookup rather than depending on what the host happens to have.
    Returns the original `which` for the caller to restore."""
    orig = app.shutil.which

    def _which(name, path=None, **kw):
        return '/usr/local/bin/hermes' if name == 'hermes' else orig(name, path=path, **kw)

    app.shutil.which = _which  # type: ignore[assignment]
    return orig


def test_webapp_link_cloud():
    print('test_webapp_link_cloud')
    client, base = setup()
    r = client.get('/api/hermes/webapp-link?cloud=ghost')
    check(r.status_code == 400, 'unknown cloud id -> 400')

    eid = _add(client, base).get_json()['id']
    eid_dead = _add(client, base, name='dead', api_key='wrong-key').get_json()['id']
    r = client.get(f'/api/hermes/webapp-link?cloud={eid_dead}')
    check(r.status_code == 503, 'dead endpoint -> 503 pre-flight (no hermes spawned)')
    check('probe failed' in r.get_json()['message'], '503 message names the probe failure')

    # Stub the heavy half (hermes profile create / webapp spawn) and verify the
    # branch wires model + profile through correctly.
    seen = {}
    orig_ensure, orig_run = app._ensure_cloud_hermes_profile, app.subprocess.run
    orig_which = _pin_cli_present()
    def fake_ensure(e, ep, model):
        seen.update(eid=e, base=ep.get('base_url'), model=model)
        return 'cloud-fake'
    def fake_run(cmd, **kw):
        seen['cmd'] = cmd
        class R:
            returncode, stdout, stderr = 0, 'http://127.0.0.1:9120/webapp/launch#ticket=abc123', ''
        return R()
    try:
        app._ensure_cloud_hermes_profile = fake_ensure
        app.subprocess.run = fake_run
        r = client.get(f'/api/hermes/webapp-link?cloud={eid}')
        d = r.get_json()
        check(r.status_code == 200 and d.get('url', '').endswith('launch#ticket=abc123'),
              'live endpoint -> launch ticket minted')
        check(seen.get('model') == 'model-a' and seen.get('base') == base + '/v1',
              'endpoint default model + base_url reach the profile layer')
        check(' '.join(seen.get('cmd', [])) == 'hermes -p cloud-fake webapp --no-open --skip-build',
              'webapp spawned with the cloud chat profile')
        r = client.get(f'/api/hermes/webapp-link?cloud={eid}&model=model-b')
        check(seen.get('model') == 'model-b', 'model= override forwarded')
        r = client.get(f'/api/hermes/webapp-link?cloud={eid_dead}&force=1')
        check(r.status_code == 200, 'force=1 bypasses the failed pre-flight')
    finally:
        app._ensure_cloud_hermes_profile, app.subprocess.run = orig_ensure, orig_run
        app.shutil.which = orig_which


def test_webapp_link_host_rewrite():
    print('test_webapp_link_host_rewrite')
    client, base = setup()
    eid = _add(client, base).get_json()['id']

    orig_ensure, orig_run, orig_lan = (app._ensure_cloud_hermes_profile,
                                       app.subprocess.run, app._lan_ip)
    orig_which = _pin_cli_present()
    try:
        app._ensure_cloud_hermes_profile = lambda e, ep, model: 'lan-fake'
        app._lan_ip = lambda: '10.9.8.7'

        def fake_run(cmd, **kw):
            class R:
                returncode, stdout, stderr = 0, \
                    'http://127.0.0.1:9120/webapp/launch#ticket=tok123&query=%3Fprofile%3Dp', ''
            return R()
        app.subprocess.run = fake_run
        r = client.get(f'/api/hermes/webapp-link?cloud={eid}')
        u = r.get_json().get('url', '')
        check(u.startswith('http://127.0.0.1:9120/'), 'loopback caller keeps 127.0.0.1')
        r = client.get(f'/api/hermes/webapp-link?cloud={eid}',
                       headers={'X-Manager-Remote': '192.168.1.146'})
        u = r.get_json().get('url', '')
        check(u.startswith('http://10.9.8.7:9120/'), 'LAN-stamped caller gets the LAN host')
        check('#ticket=tok123' in u, 'one-use ticket survives the rewrite')
    finally:
        app._ensure_cloud_hermes_profile, app.subprocess.run, app._lan_ip = (
            orig_ensure, orig_run, orig_lan)
        app.shutil.which = orig_which


def test_set_and_frontend_choice():
    print('test_set_and_frontend_choice')
    client, base = setup()
    eid = _add(client, base).get_json()['id']

    check(client.post('/api/cloud/set', json={'id': 'ghost', 'model': 'm'}).status_code == 404,
          'set on unknown id -> 404')
    r = client.post('/api/cloud/set', json={'id': eid, 'model': 'model-b'})
    check(r.status_code == 200 and (r.get_json().get('endpoint') or {}).get('model') == 'model-b',
          'set model updates the default')
    check(json.loads(app.CLOUD_FILE.read_text())[eid]['model'] == 'model-b',
          'model persisted to cloud.json')
    r = client.post('/api/cloud/set', json={'id': eid, 'model': 'models/model-b2'})
    check((r.get_json().get('endpoint') or {}).get('model') == 'model-b2',
          "Google's 'models/<name>' prefix normalized on set")
    check(client.post('/api/cloud/set', json={'id': eid, 'harness': 'bogus'}).status_code == 400,
          'unknown harness -> 400')
    r = client.post('/api/cloud/set', json={'id': eid, 'harness': 'opencode'})
    check((r.get_json().get('endpoint') or {}).get('chat_harness') == 'opencode',
          'set frontend echoes back')
    check(json.loads(app.CLOUD_FILE.read_text())[eid]['chat_harness'] == 'opencode',
          'chat_harness persisted to cloud.json')
    listed = client.get('/api/cloud').get_json()['endpoints']
    check(any(e['id'] == eid and e.get('chat_harness') == 'opencode' for e in listed),
          '/api/cloud echoes chat_harness')

    # Harness dispatch: webapp-link must hand _start_harness the provider URL,
    # key and chosen model under a 'cloud-<id>' key (stubbed here so the test
    # never touches real binaries).
    seen = {}
    orig = app._start_harness

    def fake_start(kind, key, service):
        seen.update(kind=kind, key=key, service=service)
        return 'http://127.0.0.1:4761'
    app._start_harness = fake_start
    try:
        r = client.get(f'/api/hermes/webapp-link?cloud={eid}&model=model-c')
        d = r.get_json()
        check(r.status_code == 200 and d.get('url') == 'http://127.0.0.1:4761'
              and d.get('harness') == 'opencode', 'harness card returns the harness URL')
        check(seen.get('key') == f'cloud-{eid}', 'harness process keyed per cloud card')
        svc = seen.get('service') or {}
        check(svc.get('chat_base_url') == base + '/v1' and svc.get('api_key') == GOOD_KEY
              and svc.get('model') == 'model-c',
              'pseudo-service carries provider url + key + chosen model')
    finally:
        app._start_harness = orig

    r = client.post('/api/cloud/set', json={'id': eid, 'harness': 'hermes'})
    check((r.get_json().get('endpoint') or {}).get('chat_harness') == 'hermes',
          'back to Hermes echoes hermes')
    check('chat_harness' not in json.loads(app.CLOUD_FILE.read_text())[eid],
          'hermes leaves no chat_harness residue in cloud.json')


def test_lazy_probing_and_timeout():
    print('test_lazy_probing_and_timeout')
    client, base = setup()

    # A dashboard load must never touch the providers: make any probe fatal,
    # then drive the routes the card hits on mount (/api/cloud, add).
    orig_probe = app._cloud_probe
    def exploding(eid, force=False):
        raise AssertionError('GET /api/cloud must not probe')
    app._cloud_probe = exploding
    try:
        eid = _add(client, base).get_json()['id']
        r = client.get('/api/cloud')
        check(r.status_code == 200, 'add + list work with probing exploded')
        check(r.get_json()['probes'].get(eid) is None,
              'no probe reported until the user asks')
    finally:
        app._cloud_probe = orig_probe

    # Hung provider (the VPN-down-at-boot case): the probe is bounded by
    # CLOUD_PROBE_TIMEOUT, not by whatever the network/DNS stalls on.
    eid_slow = _add(client, base + '/slow', name='slow').get_json()['id']
    check(app._cloud_load()[eid_slow]['base_url'] == base + '/slow/v1',
          'slow path survives base normalization')
    orig_to = app.CLOUD_PROBE_TIMEOUT
    app.CLOUD_PROBE_TIMEOUT = 1.0
    try:
        t0 = time.monotonic()
        d = client.get(f'/api/cloud/probe/{eid_slow}').get_json()
        dt = time.monotonic() - t0
        check(not d['ok'] and 'timed out' in d['error'],
              'hung provider -> bounded timeout error, not a hang')
        check(dt < 4, f'probe answered in {dt:.1f}s (< 4s bound)')
        check(not app._CLOUD_PROBE_RUNNING, 'no probe left marked running')
        # While a probe thread is still hung out there, a second force call
        # must reuse the last known state — no stacking threads per button
        # mash. Fire one, then call again 0.2 s later while it's in flight.
        results = {}
        def first():
            results['a'] = client.get(f'/api/cloud/probe/{eid_slow}?force=1').get_json()
        th2 = threading.Thread(target=first)
        th2.start()
        time.sleep(0.2)
        d2 = client.get(f'/api/cloud/probe/{eid_slow}?force=1').get_json()
        th2.join(15)
        check(not d2['ok'] and 'timed out' in d2['error'],
              'in-flight probe dedupes to the cached state')
    finally:
        app.CLOUD_PROBE_TIMEOUT = orig_to


if __name__ == '__main__':
    for fn in [test_add_validation_and_masking, test_normalize,
               test_curate_google_models, test_provider_presets,
               test_probe_and_chat, test_remove_and_cap,
               test_webapp_link_cloud, test_set_and_frontend_choice,
               test_lazy_probing_and_timeout]:
        fn()
    print()
    if FAILS:
        print(f'{len(FAILS)} FAILURE(S):')
        for f in FAILS:
            print(' -', f)
        sys.exit(1)
    print('ALL CLOUD TESTS PASSED')
