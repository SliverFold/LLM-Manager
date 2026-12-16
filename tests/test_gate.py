# Security-gate model tests (0.5.518). The gate has four caller classes;
# this file pins every one of them, because a mis-set exemption either
# locks the owner out of their own dashboard (the 0.5.517 Phone-toggle
# bug) or opens the API to the LAN.
import pytest

import app as appmod

TOK = 'mk-test-token'


@pytest.fixture
def tok(monkeypatch):
    monkeypatch.setattr(appmod, 'MANAGER_TOKEN', TOK)
    return appmod.app.test_client()


def test_direct_loopback_stays_token_free(tok):
    # CLI / scripts / self-calls on the Manager machine.
    assert tok.get('/api/services').status_code == 200


def test_proxied_local_browser_is_exempt(tok):
    # The owner's own dashboard: browser -> :3000 proxy -> us. The proxy
    # stamped the (loopback) client socket, so no pairing token is asked.
    r = tok.get('/api/services', headers={
        'X-Manager-Proxy': '1', 'X-Manager-Remote': '127.0.0.1'})
    assert r.status_code == 200


def test_proxied_lan_client_without_token_refused(tok):
    r = tok.get('/api/services', headers={
        'X-Manager-Proxy': '1', 'X-Manager-Remote': '192.168.1.99'},
        environ_base={'REMOTE_ADDR': '192.168.1.99'})
    assert r.status_code == 403
    assert 'token' in r.get_json()['message'].lower()


def test_proxied_lan_client_with_token_ok(tok):
    r = tok.get('/api/services', headers={
        'X-Manager-Proxy': '1', 'X-Manager-Remote': '192.168.1.99',
        'X-Manager-Token': TOK},
        environ_base={'REMOTE_ADDR': '192.168.1.99'})
    assert r.status_code == 200


def test_lan_attacker_forging_proxy_headers_refused(tok):
    # A raw LAN caller cannot promote itself by stamping its own headers:
    # the exemption additionally requires the SOCKET peer to be loopback.
    r = tok.get('/api/services', headers={
        'X-Manager-Proxy': '1', 'X-Manager-Remote': '127.0.0.1'},
        environ_base={'REMOTE_ADDR': '192.168.1.99'})
    assert r.status_code == 403


def test_dns_rebinding_from_local_socket_refused(tok):
    # Loopback socket but the Host header names an attacker domain.
    r = tok.get('/api/services', headers={'Host': 'evil.example.com'})
    assert r.status_code == 403
    assert 'rebinding' in r.get_json()['message']


def test_cross_site_browser_origin_refused(tok):
    r = tok.get('/api/services', headers={
        'Origin': 'http://evil.example.com'})
    assert r.status_code == 403


def test_network_info_shape(tok, monkeypatch):
    # The access-info bundle: live key, pairing URL, ports, firewall block.
    monkeypatch.setattr(appmod, '_phone_state', lambda: ({}, [], TOK, True))
    monkeypatch.setattr(appmod, '_lan_ip', lambda: '192.168.1.50')
    r = tok.get('/api/network-info')
    assert r.status_code == 200
    d = r.get_json()
    assert d['success'] and d['token'] == TOK
    assert d['pairing_url'] == 'http://192.168.1.50:3000/?token=' + TOK
    assert d['lan_ip'] == '192.168.1.50'
    assert [p['port'] for p in d['ports']] == [3000, 9000, 9120]
    fw = d['firewall']
    assert fw['kind'] in ('ufw', 'firewalld', 'windows', 'none')
    assert isinstance(fw['commands'], list)
    if fw['kind'] == 'ufw':
        assert all('192.168.1.0/24' in c for c in fw['commands'])


def test_network_info_lan_client_needs_token(tok):
    r = tok.get('/api/network-info', headers={
        'X-Manager-Proxy': '1', 'X-Manager-Remote': '192.168.1.99'},
        environ_base={'REMOTE_ADDR': '192.168.1.99'})
    assert r.status_code == 403


# --- webapp-access: phone sign-in integration (0.5.524) -----------------------
# The endpoint delegates to the hermes CLI (which owns profile->gateway-home
# resolution), so the tests pin the delegation contract: which argv gets
# built, where the password rides, and how a blocked restart comes back.

class _CliRun:
    """Stand-in for subprocess.run of the hermes CLI; records every call."""

    def __init__(self, cfg=None, status='Serving at http://127.0.0.1:9120',
                 host_rc=0, host_out=''):
        self.calls, self.cfg, self.status = [], cfg or {}, status
        self.host_rc, self.host_out = host_rc, host_out

    def __call__(self, argv, **kw):
        self.calls.append((list(argv), kw))

        class R:
            returncode, stderr, stdout = 0, '', ''
        r = R()
        s = ' '.join(argv)
        if 'webapp --status' in s:
            r.stdout = self.status + '\n'
        elif 'config get' in s:
            r.stdout = str(self.cfg.get(argv[-1], '')) + '\n'
        elif 'webapp --host' in s:
            r.returncode, r.stdout = self.host_rc, self.host_out
        elif 'gateway restart' in s:
            r.stdout = 'ok'
        return r


def test_webapp_access_shape(tok, monkeypatch):
    fake = _CliRun(status='Serving at http://192.168.1.50:9120 (this machine uses http://127.0.0.1:9120)',
                   cfg={'dashboard.basic_auth': "username: 'j'\npassword_hash: 'x'"})
    monkeypatch.setattr(appmod.subprocess, 'run', fake)
    r = tok.get('/api/hermes/webapp-access?profile=strata-x')
    assert r.status_code == 200
    d = r.get_json()
    assert d['success'] and d['serving'] and d['lan_serving']
    assert d['username'] == 'j' and d['password_set'] is True
    assert d['needs_restart'] is False


def test_webapp_access_gate_reads_either_home(tok, monkeypatch):
    # Host-gateway-served profiles keep the gate in the DEFAULT home's
    # config; the state must find it there, not only in the profile.
    fake = _CliRun(cfg={'dashboard.basic_auth': "username: 'j'\npassword_hash: 'x'"})
    monkeypatch.setattr(appmod.subprocess, 'run', fake)
    r = tok.get('/api/hermes/webapp-access?profile=strata-x')
    d = r.get_json()
    assert d['password_set'] is True and d['username'] == 'j'


def test_webapp_access_rejects_bad_profile(tok, monkeypatch):
    monkeypatch.setattr(appmod.subprocess, 'run', _CliRun())
    r = tok.get('/api/hermes/webapp-access?profile=a/..b')
    assert r.status_code == 400
    r = tok.get('/api/hermes/webapp-access?service=nope')
    assert r.status_code == 400


def test_webapp_access_password_never_on_argv(tok, monkeypatch):
    fake = _CliRun()
    monkeypatch.setattr(appmod.subprocess, 'run', fake)
    r = tok.post('/api/hermes/webapp-access', json={
        'profile': 'strata-x', 'username': 'j', 'password': 'sup3r-s3cret'})
    assert r.status_code == 200
    assert r.get_json()['applied'] == ['credentials']
    pw_calls = [c for c in fake.calls if 'webapp password' in ' '.join(c[0])]
    assert pw_calls and 'sup3r-s3cret' not in pw_calls[0][0]
    assert pw_calls[0][1].get('input') == 'sup3r-s3cret'
    assert '--password-stdin' in pw_calls[0][0]


def test_webapp_access_lan_without_gate_refused(tok, monkeypatch):
    fake = _CliRun(cfg={'dashboard.basic_auth': ''})
    monkeypatch.setattr(appmod.subprocess, 'run', fake)
    r = tok.post('/api/hermes/webapp-access', json={'profile': 'strata-x', 'lan': True})
    assert r.status_code == 400
    assert 'username and password' in r.get_json()['message']
    assert not [c for c in fake.calls if 'webapp --host' in ' '.join(c[0])]


def test_webapp_access_lan_delegates_and_captures_restart_hint(tok, monkeypatch):
    # The live-session case: the CLI saved webapp.host but would not force
    # a restart; the payload must carry the CLI's OWN restart command.
    hint = ('The gateway reads webapp.host and webapp.port when it starts. '
            'Restarting it to apply them...\nThe restart failed (live sessions). '
            'Run hermes -p default gateway restart to serve the Webapp at the new address.')
    fake = _CliRun(host_rc=1, host_out=hint,
                   cfg={'dashboard.basic_auth': "username: 'j'\npassword_hash: 'x'"})
    monkeypatch.setattr(appmod.subprocess, 'run', fake)
    r = tok.post('/api/hermes/webapp-access', json={'profile': 'strata-x', 'lan': True})
    assert r.status_code == 200
    d = r.get_json()
    assert d['applied'] == ['host'] and d['needs_restart'] is True
    assert d['restart_argv'] == ['hermes', '-p', 'default', 'gateway', 'restart']
    host_calls = [c for c in fake.calls if 'webapp --host' in ' '.join(c[0])]
    assert host_calls and '0.0.0.0' in host_calls[0][0]


def test_webapp_access_restart_uses_captured_argv_plus_force(tok, monkeypatch):
    fake = _CliRun(host_rc=1,
                   host_out='Run hermes -p default gateway restart to serve the Webapp.',
                   cfg={'dashboard.basic_auth': "password_hash: 'x'"})
    monkeypatch.setattr(appmod.subprocess, 'run', fake)
    tok.post('/api/hermes/webapp-access', json={'profile': 'strata-x', 'lan': True})
    fake.calls.clear()
    r = tok.post('/api/hermes/webapp-access', json={'profile': 'strata-x',
                                                    'action': 'restart', 'force': True})
    assert r.status_code == 200 and r.get_json()['success']
    rc = [c for c in fake.calls if 'gateway restart' in ' '.join(c[0])]
    assert rc and rc[0][0] == ['hermes', '-p', 'default', 'gateway', 'restart', '--yes']


def test_webapp_access_delete_gate_clears_and_repulls_bind(tok, monkeypatch):
    fake = _CliRun(cfg={'dashboard.basic_auth': "username: 'j'\npassword_hash: 'x'"})
    monkeypatch.setattr(appmod.subprocess, 'run', fake)
    r = tok.post('/api/hermes/webapp-access', json={'profile': 'strata-x',
                                                    'action': 'delete-gate'})
    assert r.status_code == 200
    assert r.get_json()['applied'] == ['gate-cleared']
    sets = [c for c in fake.calls if 'config set' in ' '.join(c[0])]
    assert sets and sets[0][0][-2:] == ['dashboard.basic_auth.password_hash', '']
    host = [c for c in fake.calls if 'webapp --host' in ' '.join(c[0])]
    assert host and '127.0.0.1' in host[0][0]


def test_webapp_access_rename_requires_password(tok, monkeypatch):
    fake = _CliRun(cfg={'dashboard.basic_auth': "username: 'j'\npassword_hash: 'x'"})
    monkeypatch.setattr(appmod.subprocess, 'run', fake)
    r = tok.post('/api/hermes/webapp-access', json={'profile': 'strata-x',
                                                    'username': 'jjj'})
    assert r.status_code == 400
    assert 'new password' in r.get_json()['message']
    assert not [c for c in fake.calls if 'webapp password' in ' '.join(c[0])]


def test_webapp_access_recovers_armed_lan_from_root_config(tok, monkeypatch):
    # Backend restarted (in-memory pending lost) but root config still says
    # LAN while the gateway serves loopback: the banner must come back.
    fake = _CliRun(status='Serving at http://127.0.0.1:9120',
                   cfg={'webapp.host': '0.0.0.0',
                        'dashboard.basic_auth': "password_hash: 'x'"})
    monkeypatch.setattr(appmod.subprocess, 'run', fake)
    r = tok.get('/api/hermes/webapp-access?profile=strata-x')
    d = r.get_json()
    assert d['needs_restart'] is True
    assert d['pending_host'] == '0.0.0.0'
    assert d['restart_argv'] == ['hermes', '-p', 'default', 'gateway', 'restart']


def test_webapp_access_lan_client_needs_token(tok):
    r = tok.get('/api/hermes/webapp-access', headers={
        'X-Manager-Proxy': '1', 'X-Manager-Remote': '192.168.1.99'},
        environ_base={'REMOTE_ADDR': '192.168.1.99'})
    assert r.status_code == 403
