# Tailscale remote-access tests (0.5.531). The status/serve plumbing shells out
# to the tailscale CLI, so what is deterministic without a tailscale install (CI
# ubuntu + windows shards) are the pure parsers and the route validation paths.
import os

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


# --- Windows rail (parity plan section 2) -----------------------------------
# Runs on both shards by flipping the platform flag: on Windows there is no
# systemd unit to ask about tailscaled, so the CLI reaching its own service is
# the daemon-state signal. Getting this wrong made a running Tailscale read as
# "daemon inactive" - and the panel then never asked `serve status` at all.

def _state_with(monkeypatch, windows, exe, rc, out):
    monkeypatch.setattr(appmod.pc, 'IS_WINDOWS', windows)
    monkeypatch.setattr(appmod, '_ts_exe', lambda: exe)
    monkeypatch.setattr(appmod, '_ts_run', lambda args, timeout=8.0: (rc, out))
    saved = dict(appmod._ts_cache)
    try:
        return appmod._ts_state(force=True)
    finally:
        appmod._ts_cache.clear()
        appmod._ts_cache.update(saved)


def test_state_windows_daemon_from_cli_answer(monkeypatch):
    d = _state_with(monkeypatch, True, r'C:\Program Files\Tailscale\tailscale.exe', 0, STATUS_JSON)
    assert d['installed'] is True
    assert d['daemon'] == 'active'
    assert d['logged_in'] is True
    assert d['tailnet_host'] == 'playground.example.ts.net'
    assert d['serve_possible'] is True


def test_state_windows_cli_reached_but_logged_out(monkeypatch):
    # rc 0 with no Running backend: the service answered, the tailnet did not.
    out = '{"Version":"1.80.0","BackendState":"NeedsLogin"}'
    d = _state_with(monkeypatch, True, r'C:\Program Files\Tailscale\tailscale.exe', 0, out)
    assert d['daemon'] == 'active'
    assert d['logged_in'] is False
    assert d['serve_possible'] is False


def test_state_windows_cli_cannot_reach_service(monkeypatch):
    d = _state_with(monkeypatch, True, r'C:\Program Files\Tailscale\tailscale.exe', 1,
                    "failed to connect to local IPN service: The service has not been started.")
    assert d['installed'] is True
    assert d['daemon'] == 'inactive'
    assert d['logged_in'] is False


def test_state_posix_daemon_still_from_systemd(monkeypatch):
    # The POSIX half of the branch must not quietly change: unit state drives it.
    monkeypatch.setattr(appmod, '_ts_service_active', lambda name: False)
    d = _state_with(monkeypatch, False, '/usr/bin/tailscale', 0, STATUS_JSON)
    assert d['daemon'] == 'inactive'
    monkeypatch.setattr(appmod, '_ts_service_active', lambda name: True)
    d = _state_with(monkeypatch, False, '/usr/bin/tailscale', 0, STATUS_JSON)
    assert d['daemon'] == 'active'


def test_setup_commands_per_platform(monkeypatch):
    monkeypatch.setattr(appmod.pc, 'IS_WINDOWS', True)
    cmds = appmod._ts_setup_commands()
    assert any('winget install --id Tailscale.Tailscale' in c for c in cmds), cmds
    assert not any('| sh' in c for c in cmds), cmds
    monkeypatch.setattr(appmod.pc, 'IS_WINDOWS', False)
    cmds = appmod._ts_setup_commands()
    assert any('tailscale' in c for c in cmds) and any('curl' in c or 'pacman' in c for c in cmds)


def test_ts_exe_falls_back_to_programfiles(monkeypatch, tmp_path):
    # The Windows installer (and certainly the Store build) can leave the CLI off
    # PATH; %PROGRAMFILES%\Tailscale\tailscale.exe is the documented location.
    monkeypatch.setattr(appmod.pc, 'IS_WINDOWS', True)
    monkeypatch.setattr(appmod.shutil, 'which', lambda name: None)
    d = tmp_path / 'Tailscale'
    d.mkdir()
    (d / 'tailscale.exe').write_bytes(b'')
    monkeypatch.delenv('PROGRAMFILES', raising=False)
    monkeypatch.delenv('PROGRAMFILES(X86)', raising=False)
    assert appmod._ts_exe() == ''            # nothing invented when it is absent
    monkeypatch.setenv('PROGRAMFILES', str(tmp_path))
    assert appmod._ts_exe().endswith(os.path.join('Tailscale', 'tailscale.exe'))
    # PATH still wins when it resolves
    monkeypatch.setattr(appmod.shutil, 'which', lambda name: r'C:\tools\tailscale.exe')
    assert appmod._ts_exe() == r'C:\tools\tailscale.exe'


def test_ts_exe_posix_has_no_windows_fallback(monkeypatch, tmp_path):
    monkeypatch.setattr(appmod.pc, 'IS_WINDOWS', False)
    monkeypatch.setattr(appmod.shutil, 'which', lambda name: None)
    monkeypatch.setenv('PROGRAMFILES', str(tmp_path))
    assert appmod._ts_exe() == ''
