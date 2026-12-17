# Tailscale remote-access tests (0.5.531). The status/serve plumbing shells out
# to the tailscale CLI, so what is deterministic without a tailscale install (CI
# ubuntu + windows shards) are the pure parsers and the route validation paths.
import app as appmod

STATUS_JSON = (
    '{"Version":"1.80.0","BackendState":"Running",'
    '"Self":{"HostName":"playground","DNSName":"playground.example.ts.net."},'
    '"TailscaleIPs":["100.101.102.103"],"CertDomains":["playground.example.ts.net"]}'
)


def test_parse_status_running():
    st = appmod._ts_parse_status(STATUS_JSON)
    assert st['backend'] == 'Running'
    assert st['tailnet_host'] == 'playground.example.ts.net'
    assert st['tailscale_ips'] == ['100.101.102.103']


def test_parse_status_junk_is_empty():
    assert appmod._ts_parse_status('not json') == {}
    assert appmod._ts_parse_status('[1, 2]') == {}


SERVE_OUT = """# tailscale serve configuration:

https://playground.example.ts.net:9120
    proxies http://127.0.0.1:9120
        enabled by: tailscale serve --bg 9120

https://playground.example.ts.net:9121
    proxies tcp/8080
"""


def test_parse_serve_routes():
    routes = appmod._ts_parse_serve(SERVE_OUT)
    assert len(routes) == 2
    assert routes[0]['port'] == '9120'
    assert routes[0]['target'] == 'http://127.0.0.1:9120'
    # tcp/<port> targets (proxy-to-another-port form) still yield a route
    assert routes[1]['port'] == '9121'
    assert routes[1]['target'] == '8080'


def test_parse_serve_empty():
    assert appmod._ts_parse_serve('') == []
    assert appmod._ts_parse_serve('no serve config here') == []


SERVE_OUT_190 = """https://compute2.example.ts.net (tailnet only)
|-- / proxy http://127.0.0.1:4000
"""


def test_parse_serve_190_tree_form():
    # Tailscale 1.9x prints the bare host with a '(tailnet only)' annotation
    # and tree-branch '-- proxy <target>' lines; the URL has no :port when
    # serving 443, so callers must match on the proxy target instead.
    routes = appmod._ts_parse_serve(SERVE_OUT_190)
    assert len(routes) == 1
    assert routes[0]['url'] == 'https://compute2.example.ts.net'
    assert routes[0]['port'] == ''
    assert routes[0]['target'] == 'http://127.0.0.1:4000'


def test_status_endpoint_shape():
    client = appmod.app.test_client()
    r = client.get('/api/tailscale/status')
    assert r.status_code == 200
    d = r.get_json()
    assert d['success'] is True
    for key in ('installed', 'daemon', 'logged_in', 'serve', 'serve_possible',
                'setup_commands', 'fw_rules', 'tailnet_host', 'tailscale_ips'):
        assert key in d
    assert isinstance(d['serve'], list)


def test_serve_post_validation():
    client = appmod.app.test_client()
    for bad in ({}, {'port': 'abc'}, {'port': 0}, {'port': 70000}):
        r = client.post('/api/tailscale/serve', json=bad)
        assert r.status_code == 400, bad


def test_serve_post_refused_without_binary(monkeypatch):
    # Deterministic on every CI shard regardless of tailscale presence:
    # no binary -> 409, and nothing was ever handed to serve.
    monkeypatch.setattr(appmod.shutil, 'which', lambda name: None)
    client = appmod.app.test_client()
    r = client.post('/api/tailscale/serve', json={'port': 9120, 'enabled': True})
    assert r.status_code == 409
    assert 'not installed' in r.get_json()['message']
