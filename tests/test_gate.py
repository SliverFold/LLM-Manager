# Security-gate model tests (0.5.518). The gate has four caller classes;
# this file pins every one of them, because a mis-set exemption either
# locks the owner out of their own dashboard (the 0.5.517 Phone-toggle
# bug) or opens the API to the LAN.
import pathlib
import re

import pytest

import app as appmod

TOK = 'mk-test-token'


@pytest.fixture(autouse=True)
def _hermes_cli_present(monkeypatch):
    """These tests fake what the Hermes CLI *prints*; the routes also ask whether
    it exists at all before running it (0.5.590), so without this the file is
    green on a dev box that has Hermes and red on a runner that does not. Other
    lookups go to the real implementation."""
    real = appmod.shutil.which

    def _which(name, path=None, **kw):
        if name == 'hermes':
            # Presence is what the route asks about; keep the bare name so the
            # argv assertions below still read as the command a user would type.
            return 'hermes'
        return real(name, path=path, **kw)

    monkeypatch.setattr(appmod.shutil, 'which', _which)


@pytest.fixture
def tok(monkeypatch, tmp_path):
    monkeypatch.setattr(appmod, 'MANAGER_TOKEN', TOK)
    # Free-form profile names are allow-listed against the real on-disk
    # profiles dir (CodeQL #262 fix); tests get a deterministic stand-in
    # with the one profile they reference.
    proot = tmp_path / 'profiles'
    proot.mkdir()
    (proot / 'strata-x').mkdir()
    monkeypatch.setattr(appmod, '_hermes_profiles_root', lambda: proot)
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


def test_wall_cookie_admits_media_loads(tok):
    # Media tags (<img>/<video>/<audio>) can't send X-Manager-Token; pairing
    # drops a mgr_wall cookie the browser attaches to those loads (0.5.599).
    tok.set_cookie('mgr_wall', TOK)
    r = tok.get('/api/services', headers={
        'X-Manager-Proxy': '1', 'X-Manager-Remote': '192.168.1.99'},
        environ_base={'REMOTE_ADDR': '192.168.1.99'})
    assert r.status_code == 200


def test_stale_wall_cookie_never_accumulates_throttle(tok):
    # A password rotation leaves every paired browser holding a stale cookie.
    # Those requests must 403 WITHOUT counting toward the wrong-token 429 —
    # otherwise a 40-thumbnail media grid DoSes the owner's own browser.
    tok.set_cookie('mgr_wall', 'stale-guess')
    for _ in range(15):
        r = tok.get('/api/services', headers={
            'X-Manager-Proxy': '1', 'X-Manager-Remote': '192.168.1.99'},
            environ_base={'REMOTE_ADDR': '192.168.1.99'})
        assert r.status_code == 403
    # Same browser, now with the fresh cookie, is admitted — no 429.
    tok.set_cookie('mgr_wall', TOK)
    r = tok.get('/api/services', headers={
        'X-Manager-Proxy': '1', 'X-Manager-Remote': '192.168.1.99'},
        environ_base={'REMOTE_ADDR': '192.168.1.99'})
    assert r.status_code == 200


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


def test_authorize_probe_local_passes(tok):
    # The probe the Next server uses for routes it answers itself (AppImage
    # autostart control, 0.5.591): the owner's own browser behind the proxy.
    r = tok.get('/api/authorize', headers={
        'X-Manager-Proxy': '1', 'X-Manager-Remote': '127.0.0.1'})
    assert r.status_code == 200 and r.get_json()['success']


def test_authorize_probe_lan_needs_token(tok):
    lan = {'X-Manager-Proxy': '1', 'X-Manager-Remote': '192.168.1.99'}
    r = tok.get('/api/authorize', headers=lan,
                environ_base={'REMOTE_ADDR': '192.168.1.99'})
    assert r.status_code == 403
    r = tok.get('/api/authorize', headers={**lan, 'X-Manager-Token': TOK},
                environ_base={'REMOTE_ADDR': '192.168.1.99'})
    assert r.status_code == 200


def test_dns_rebinding_from_local_socket_refused(tok):
    # Loopback socket but the Host header names an attacker domain.
    r = tok.get('/api/services', headers={'Host': 'evil.example.com'})
    assert r.status_code == 403
    assert 'rebinding' in r.get_json()['message']


def test_cross_site_browser_origin_refused(tok):
    r = tok.get('/api/services', headers={
        'Origin': 'http://evil.example.com'})
    assert r.status_code == 403


def test_firewall_commands_open_mdns_for_peer_discovery(monkeypatch):
    """The 'other Managers on the LAN' list is mDNS: inbound UDP 5353, scoped to
    the link. A TCP-only command list left the ports working and the peer list
    empty, which reads as a broken feature rather than a firewall policy - and on
    Windows it is the one thing turning Network Discovery off takes away. Each
    backend gets its own dialect."""
    class _NoFile:
        def __init__(self, *a): pass
        def read_text(self, *a, **k): raise OSError('probed away for the test')

    class _R:
        def __init__(self, out): self.stdout, self.stderr, self.returncode = out, '', 0

    def _fw(monkeypatch, *, windows, which_map, run_out):
        monkeypatch.setattr(appmod.pc, 'IS_WINDOWS', windows)
        monkeypatch.setattr(appmod, 'Path', _NoFile)
        monkeypatch.setattr(appmod.shutil, 'which', lambda n: which_map.get(n))
        monkeypatch.setattr(appmod.subprocess, 'run',
                            lambda cmd, **kw: _R(run_out.get(cmd[0], '')))
        monkeypatch.setattr(appmod, '_lan_subnet', lambda: '192.168.1.0/24')
        monkeypatch.setattr(appmod, '_FW_DATA', None)
        monkeypatch.setattr(appmod, '_FW_TS', 0)
        return appmod._firewall_info(9000)

    d = _fw(monkeypatch, windows=True, which_map={}, run_out={})
    assert d['kind'] == 'windows'
    mdns = [c for c in d['commands'] if '5353' in c]
    assert len(mdns) == 1, d['commands']
    assert 'protocol=UDP localport=5353' in mdns[0] and 'remoteip=LocalSubnet' in mdns[0]
    rule = [c for c in d['commands'] if 'LocalPort' in c]
    assert len(rule) == 1, d['commands']
    assert [p for p in (3000, 9000, 9120) if str(p) in rule[0]] == [3000, 9000, 9120], rule[0]
    assert 'RemoteAddress LocalSubnet' in rule[0], \
        'the pasted rule must be subnet-scoped; the old netsh lines opened each port to the world'

    d = _fw(monkeypatch, windows=False,
            which_map={'ufw': '/usr/sbin/ufw'}, run_out={'ufw': 'Status: active\n'})
    assert d['kind'] == 'ufw' and d['status'] == 'on'
    assert d['commands'][-1] == ('sudo ufw allow proto udp from 192.168.1.0/24 to any '
                                 'port 5353 comment "LLM-Manager peers"')
    assert all('192.168.1.0/24' in c for c in d['commands'])

    d = _fw(monkeypatch, windows=False,
            which_map={'firewall-cmd': '/usr/bin/firewall-cmd'}, run_out={'firewall-cmd': 'running\n'})
    assert d['kind'] == 'firewalld'
    udp = [c for c in d['commands'] if '5353' in c]
    assert len(udp) == 1 and "protocol=udp" in udp[0] and '192.168.1.0/24' in udp[0]
    assert d['commands'][-1] == 'sudo firewall-cmd --reload'  # the rule lands before the reload

    d = _fw(monkeypatch, windows=False, which_map={}, run_out={})
    assert d['kind'] == 'none' and d['commands'] == []   # nothing to advise, nothing invented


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
                 host_rc=0, host_out='', pw_out=''):
        self.calls, self.cfg, self.status = [], cfg or {}, status
        self.host_rc, self.host_out = host_rc, host_out
        self.pw_out = pw_out

    def __call__(self, argv, **kw):
        self.calls.append((list(argv), kw))

        class R:
            returncode, stderr, stdout = 0, '', ''
        r = R()
        s = ' '.join(argv)
        if 'webapp --status' in s:
            r.stdout = self.status + '\n'
        elif 'config get' in s:
            prof = ' '.join(argv[1:argv.index('config')])
            r.stdout = str(self.cfg.get((argv[-1], prof),
                                        self.cfg.get(argv[-1], ''))) + '\n'
        elif 'webapp password' in s:
            r.stdout = self.pw_out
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


def test_webapp_access_gate_reads_the_serving_home(tok, monkeypatch):
    # Host-gateway-served profiles keep the gate in the DEFAULT home's
    # config; the state finds it there. (Credentials in a home the serving
    # gateway ignores are NOT accepted — pinned below.)
    fake = _CliRun(cfg={'dashboard.basic_auth': "username: 'j'\npassword_hash: 'x'"})
    monkeypatch.setattr(appmod.subprocess, 'run', fake)
    r = tok.get('/api/hermes/webapp-access?profile=strata-x')
    d = r.get_json()
    assert d['password_set'] is True and d['username'] == 'j'
    assert d['gate_home'] == 'default' and d['dead_gate_home'] == ''


def test_webapp_access_rejects_bad_profile(tok, monkeypatch):
    monkeypatch.setattr(appmod.subprocess, 'run', _CliRun())
    r = tok.get('/api/hermes/webapp-access?profile=a/..b')
    assert r.status_code == 400
    # '..' passes the charset check but escapes the profiles dir — the
    # on-disk containment check must stop it (CodeQL #262).
    r = tok.get('/api/hermes/webapp-access?profile=..')
    assert r.status_code == 400
    r = tok.get('/api/hermes/webapp-access?profile=does-not-exist')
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
    # Backend restarted (in-memory pending lost), root config still says
    # LAN and NOTHING is listening on the LAN yet: the banner must come back.
    fake = _CliRun(status='Serving at http://127.0.0.1:9120',
                   cfg={'webapp.host': '0.0.0.0',
                        'dashboard.basic_auth': "password_hash: 'x'"})
    monkeypatch.setattr(appmod.subprocess, 'run', fake)
    monkeypatch.setattr(appmod, '_webapp_lan_reachable', lambda port: False)
    r = tok.get('/api/hermes/webapp-access?profile=strata-x')
    d = r.get_json()
    assert d['needs_restart'] is True
    assert d['pending_host'] == '0.0.0.0'
    assert d['restart_argv'] == ['hermes', '-p', 'default', 'gateway', 'restart']


def test_webapp_access_wildcard_bind_is_not_pending(tok, monkeypatch):
    # A 0.0.0.0 bind makes `webapp --status` print the LOOPBACK url with no
    # address marker, so the old config-vs-URL comparison reported a live
    # LAN bind as still pending — a restart banner that never cleared. The
    # socket probe is the answer: reachable means applied.
    fake = _CliRun(status='Serving at http://127.0.0.1:9120',
                   cfg={'webapp.host': '0.0.0.0',
                        'dashboard.basic_auth': "username: 'j'\npassword_hash: 'x'"})
    monkeypatch.setattr(appmod.subprocess, 'run', fake)
    monkeypatch.setattr(appmod, '_webapp_lan_reachable', lambda port: port == 9120)
    d = tok.get('/api/hermes/webapp-access?profile=strata-x').get_json()
    assert d['lan_serving'] is True and d['needs_restart'] is False


def test_credentials_land_in_the_serving_gateway_home(tok, monkeypatch):
    # The 0.5.526 outage: this profile is served by the DEFAULT root
    # gateway, whose sign-in lives in the root config. Writing the account
    # into the profile's config is dead config — the LAN bind then has no
    # auth provider, and Hermes refuses to serve the Webapp anywhere.
    fake = _CliRun()
    monkeypatch.setattr(appmod.subprocess, 'run', fake)
    r = tok.post('/api/hermes/webapp-access', json={
        'profile': 'strata-x', 'username': 'j', 'password': 'sup3r-s3cret'})
    assert r.status_code == 200 and r.get_json()['applied'] == ['credentials']
    pw = [c[0] for c in fake.calls if 'webapp password' in ' '.join(c[0])]
    assert pw == [['hermes', '-p', 'default', 'webapp', 'password',
                   '--username', 'j', '--password-stdin']]


def test_standalone_profile_keeps_its_own_gate(tok, monkeypatch):
    # A profile that authored gateway.standalone runs its own gateway, so
    # its own config is the one that signs people in.
    fake = _CliRun(cfg={'gateway.standalone': 'true'})
    monkeypatch.setattr(appmod.subprocess, 'run', fake)
    tok.post('/api/hermes/webapp-access', json={
        'profile': 'strata-x', 'username': 'j', 'password': 'sup3r-s3cret'})
    pw = [c[0] for c in fake.calls if 'webapp password' in ' '.join(c[0])]
    assert pw == [['hermes', '-p', 'strata-x', 'webapp', 'password',
                   '--username', 'j', '--password-stdin']]


def test_gate_in_a_host_served_profile_home_is_dead(tok, monkeypatch):
    # The half-state seen from the read side: an account exists, but only
    # in the profile the serving gateway ignores — so password_set is False
    # and the LAN bind still refuses to open the door.
    fake = _CliRun(cfg={('dashboard.basic_auth', '-p strata-x'):
                        "username: 'j'\npassword_hash: 'x'",
                        'dashboard.basic_auth': ''})
    monkeypatch.setattr(appmod.subprocess, 'run', fake)
    d = tok.get('/api/hermes/webapp-access?profile=strata-x').get_json()
    assert d['password_set'] is False and d['dead_gate_home'] == 'strata-x'
    r = tok.post('/api/hermes/webapp-access', json={'profile': 'strata-x', 'lan': True})
    assert r.status_code == 400
    assert 'strata-x' in r.get_json()['message']


def test_password_backstop_follows_the_cli_verdict(tok, monkeypatch):
    # A profile that CLAIMS gateway.standalone but is in fact served by the
    # host gateway: the CLI says the running gateway signs in from its own
    # launch home, so write the account there too instead of leaving the
    # half-state behind.
    fake = _CliRun(cfg={'gateway.standalone': 'true'},
                   pw_out='⚠ The running gateway serves this profile from '
                          "/home/j/.hermes and signs in with that home's "
                          'credentials, not these: change them with hermes '
                          '-p default webapp password.')
    monkeypatch.setattr(appmod.subprocess, 'run', fake)
    r = tok.post('/api/hermes/webapp-access', json={
        'profile': 'strata-x', 'username': 'j', 'password': 'sup3r-s3cret'})
    assert r.get_json()['applied'] == ['credentials', 'credentials@default']
    pw = [' '.join(c[0]) for c in fake.calls if 'webapp password' in ' '.join(c[0])]
    assert any('-p default' in p for p in pw)


def test_delete_gate_clears_the_serving_home_too(tok, monkeypatch):
    fake = _CliRun()
    monkeypatch.setattr(appmod.subprocess, 'run', fake)
    r = tok.post('/api/hermes/webapp-access',
                 json={'profile': 'strata-x', 'action': 'delete-gate'})
    assert r.status_code == 200
    sets = [' '.join(c[0]) for c in fake.calls
            if 'config set dashboard.basic_auth.password_hash' in ' '.join(c[0])]
    assert sets[0].startswith('hermes -p default') and any('strata-x' in s for s in sets)


def test_webapp_access_lan_client_needs_token(tok):
    r = tok.get('/api/hermes/webapp-access', headers={
        'X-Manager-Proxy': '1', 'X-Manager-Remote': '192.168.1.99'},
        environ_base={'REMOTE_ADDR': '192.168.1.99'})
    assert r.status_code == 403


# ---- interface table without the Linux `ip` command (Windows, 0.5.582) ----
# _local_addrs() shelled out to `ip -4 -o addr`, which does not exist on
# Windows: the call raised, a bare except swallowed it, the address set came
# back EMPTY, and _origin_ok then refused every non-loopback browser Origin.
# A paired phone/LAN dashboard could still GET (same-origin GETs carry no
# Origin header) but every POST/PUT came back 403 'browser Origin is not the
# Manager dashboard' — installs, service start/stop, the lot — measured on a
# real Windows install at 10.66.0.45:3000.
def _win_ifaces(monkeypatch):
    import socket as _sock
    from types import SimpleNamespace as NS
    import psutil as ps

    def addr(ip, mask, brd):
        return NS(family=_sock.AF_INET, address=ip, netmask=mask, broadcast=brd)

    ifs = {
        'Loopback Pseudo-Interface 1': [addr('127.0.0.1', '255.0.0.0', None)],
        'Ethernet': [addr('10.66.0.45', '255.255.255.0', '10.66.0.255')],
        'vEthernet (WSL) - Hyper-V External': [addr('172.28.10.1', '255.255.255.0', None)],
        'Tailscale': [addr('100.89.44.7', '255.255.255.255', None)],
    }
    monkeypatch.setattr(ps, 'net_if_addrs', lambda: ifs)
    monkeypatch.setattr(ps, 'net_if_stats',
                        lambda: {k: NS(isup=True, speed=1000, duplex='Full', mtu=1500)
                                 for k in ifs})

    def _no_ip(*a, **kw):
        raise FileNotFoundError(2, 'The system cannot find the file specified: ip')

    monkeypatch.setattr(appmod.subprocess, 'run', _no_ip)
    monkeypatch.setattr(appmod, '_local_addr_ts', 0.0)
    monkeypatch.setattr(appmod, '_local_addr_ips', set())


def test_interface_table_survives_the_missing_ip_command(monkeypatch):
    _win_ifaces(monkeypatch)
    assert '10.66.0.45' in appmod._local_addrs()
    # WSL's NAT adapter and the /32 tailnet endpoint must not be advertised
    # to a phone that could never route to them.
    assert appmod._lan_ip() == '10.66.0.45'
    assert appmod._lan_subnet() == '10.66.0.0/24'


def test_paired_lan_browser_write_is_allowed_on_windows(tok, monkeypatch):
    _win_ifaces(monkeypatch)
    hdrs = {'Origin': 'http://10.66.0.45:3000', 'X-Manager-Token': TOK,
            'X-Manager-Proxy': '1', 'X-Manager-Remote': '10.66.0.45'}
    r = tok.post('/api/services', headers=hdrs,
                 environ_base={'REMOTE_ADDR': '10.66.0.45'})
    # The gate must not be the one answering: /api/services has no POST, so a
    # passed gate is 405, a refused one 403.
    assert r.status_code == 405, r.get_json()
    # ...and a foreign Origin from the same socket is still refused.
    evil = tok.post('/api/services', headers={**hdrs, 'Origin': 'http://evil.example'},
                    environ_base={'REMOTE_ADDR': '10.66.0.45'})
    assert evil.status_code == 403


# ── 0.5.602: the own-browser pass is an OPTION ─────────────────────────────
# 'Should the AppImage on this box ask for the password?' used to be a design
# decision made for the user. MANAGER_WALL_LOCAL_BROWSER hands it over, and the
# whole point is that it moves ONE line: this machine's browsers. Everything
# below pins where the line sits — too far and local scripts die (the 0.5.517
# lockout shape), not far enough and the switch is a lie.

@pytest.fixture(autouse=True)
def _wlb_isolated(monkeypatch, tmp_path):
    """The flag reads the developer's REAL config/security.env otherwise, so a
    machine that happens to have it switched on would flip every exemption test
    above. Pin it off per test; the WLB tests then set it explicitly."""
    monkeypatch.delenv(appmod.WLB_KEY, raising=False)
    monkeypatch.setattr(appmod, 'SECURITY_ENV_FILE',
                        tmp_path / 'unused-security.env')
    yield


@pytest.fixture
def wlb(monkeypatch, tmp_path):
    """Password set, security.env isolated in tmp_path (the settings route
    writes it, so it must not touch the repo's)."""
    monkeypatch.setattr(appmod, 'MANAGER_TOKEN', TOK)
    monkeypatch.setattr(appmod, 'SECURITY_ENV_FILE',
                        tmp_path / 'security.env')
    monkeypatch.delenv(appmod.WLB_KEY, raising=False)
    return appmod.app.test_client()


OWN_BROWSER = {'X-Manager-Proxy': '1', 'X-Manager-Remote': '127.0.0.1'}


def test_wlb_off_keeps_the_owners_dashboard_free(wlb):
    assert wlb.get('/api/services', headers=OWN_BROWSER).status_code == 200


def test_wlb_on_asks_the_owners_dashboard(wlb, monkeypatch):
    monkeypatch.setenv(appmod.WLB_KEY, '1')
    r = wlb.get('/api/services', headers=OWN_BROWSER)
    assert r.status_code == 403, r.get_json()
    assert 'password' in r.get_json()['message'].lower()


def test_wlb_on_unlocks_with_the_token(wlb, monkeypatch):
    monkeypatch.setenv(appmod.WLB_KEY, '1')
    r = wlb.get('/api/services', headers={**OWN_BROWSER,
                                          'X-Manager-Token': TOK})
    assert r.status_code == 200


def test_wlb_on_unlocks_the_cookie_so_media_loads(wlb, monkeypatch):
    # The desktop gallery is <img> tags: after unlocking once, the pairing
    # cookie must carry those loads like it does on a phone.
    monkeypatch.setenv(appmod.WLB_KEY, '1')
    wlb.set_cookie('mgr_wall', TOK)
    assert wlb.get('/api/services', headers=OWN_BROWSER).status_code == 200


def test_wlb_on_never_asks_a_local_script(wlb, monkeypatch):
    # The deliberate line: direct loopback calls (CLI, manager.sh, self-calls)
    # stay free. A process running as the owner can already read security.env,
    # so gating it is friction with no boundary — and 0.5.517 is the reminder
    # of what happens when this line is drawn in the wrong place.
    monkeypatch.setenv(appmod.WLB_KEY, '1')
    assert wlb.get('/api/services').status_code == 200


def test_wlb_on_asks_a_browser_at_the_api_port_too(wlb, monkeypatch):
    # Closing the dashboard path but leaving http://127.0.0.1:9000/ open in a
    # browser would make the switch decorative. Sec-Fetch-* is the tell:
    # browsers always send it, curl/urllib never do.
    monkeypatch.setenv(appmod.WLB_KEY, '1')
    r = wlb.get('/api/services', headers={'Sec-Fetch-Mode': 'navigate'})
    assert r.status_code == 403, r.get_json()


def test_wlb_settings_route_roundtrip(wlb):
    # The UI's switch: writes the key, applies on the next request without a
    # restart, and removes it again.
    r = wlb.post('/api/auth/wall-local', json={'enabled': True})
    assert r.status_code == 200, r.get_json()
    assert 'MANAGER_WALL_LOCAL_BROWSER=1' in \
        appmod.SECURITY_ENV_FILE.read_text()
    assert wlb.get('/api/services', headers=OWN_BROWSER).status_code == 403
    r = wlb.post('/api/auth/wall-local', json={'enabled': False})
    assert r.status_code == 200, r.get_json()
    assert 'MANAGER_WALL_LOCAL_BROWSER' not in \
        appmod.SECURITY_ENV_FILE.read_text()
    assert wlb.get('/api/services', headers=OWN_BROWSER).status_code == 200


def test_wlb_refuses_to_lock_everyone_out_with_no_password(wlb, monkeypatch):
    # On with no credential anywhere = every browser 403s with nothing to
    # type into the unlock card. Refuse the combination instead.
    monkeypatch.setattr(appmod, 'MANAGER_TOKEN', '')
    monkeypatch.setattr(appmod, '_auth_hash', lambda: '')
    r = wlb.post('/api/auth/wall-local', json={'enabled': True})
    assert r.status_code == 409, r.get_json()
    assert 'no manager password' in r.get_json()['message'].lower()
    assert wlb.get('/api/services', headers=OWN_BROWSER).status_code == 200


# --- 0.5.626: X-Forwarded-For cannot buy locality ---------------------------
# Live finding on the dev box: from the LAN, 'X-Forwarded-For: 127.0.0.1' to the
# dashboard port returned the full service list with no password, because both
# the Next wrapper and this gate read the FIRST XFF entry — which is written by
# the client — as the caller's address. The proxy hop's socket is always
# loopback, so nothing but the wrapper's own-socket stamp can say 'local'.

def test_forged_xff_through_proxy_cannot_claim_local(tok):
    # The exact attack shape: proxy hop (loopback socket), attacker writes
    # XFF=127.0.0.1, wrapper stamps its TRUE peer (the LAN address).
    r = tok.get('/api/services', headers={
        'X-Manager-Proxy': '1', 'X-Manager-Remote': '192.168.1.99',
        'X-Forwarded-For': '127.0.0.1'})
    assert r.status_code == 403
    assert 'token' in r.get_json()['message'].lower()


def test_xff_chain_with_a_real_hop_is_remote(tok):
    # A proxy that appends to a forged first hop still cannot hide the real one.
    r = tok.get('/api/services', headers={
        'X-Manager-Proxy': '1', 'X-Manager-Remote': '192.168.1.99',
        'X-Forwarded-For': '127.0.0.1, 192.168.1.99'})
    assert r.status_code == 403


def test_tailscale_serve_shape_still_needs_the_token(tok, monkeypatch):
    # Serve writes XFF authoritatively on a loopback socket: that marks the
    # tailnet peer REMOTE (as before), it does not smuggle it inside.
    monkeypatch.setattr(appmod, '_ts_host', lambda: 'box.tail0.ts.net')
    r = tok.get('/api/services', headers={
        'X-Manager-Proxy': '1', 'X-Manager-Remote': '100.64.1.2',
        'X-Forwarded-For': '100.64.1.2'})
    assert r.status_code == 403
    assert tok.get('/api/services', headers={
        'X-Manager-Proxy': '1', 'X-Manager-Remote': '100.64.1.2',
        'X-Forwarded-For': '100.64.1.2', 'X-Manager-Token': TOK,
        'Origin': 'https://box.tail0.ts.net'}).status_code == 200


def test_owners_browser_through_proxy_stays_free(tok):
    # THE REGRESSION THIS FIX MUST NOT CAUSE: local browser -> :3000 -> us,
    # Next appending its own loopback XFF entry. No pairing asked.
    assert tok.get('/api/services', headers={
        'X-Manager-Proxy': '1', 'X-Manager-Remote': '127.0.0.1',
        'X-Forwarded-For': '127.0.0.1'}).status_code == 200


def test_local_direct_call_with_loopback_xff_stays_free(tok):
    # Scripts/CLI on the box, and anything a local wrapper put XFF noise on.
    assert tok.get('/api/services', headers={
        'X-Forwarded-For': '127.0.0.1'}).status_code == 200


def test_wrapper_stamps_from_its_own_socket_not_the_clients_xff():
    # frontend/manager-server.js is the only thing that can vouch for locality
    # on the dashboard port, so pin the rule: XFF is trusted only when the
    # socket that connected to the proxy is itself loopback (Tailscale Serve).
    src = (pathlib.Path(__file__).resolve().parents[1]
           / 'frontend' / 'manager-server.js').read_text(encoding='utf-8')
    assert 'req.socket.remoteAddress' in src
    assert re.search(r'isLoopback\(peer\)\s*&&\s*xff', src), \
        'wrapper no longer gates XFF trust on a loopback socket'
    assert not re.search(r"'x-manager-remote'\]?\s*=\s*\n?\s*xff \|\|", src), \
        'wrapper fell back to client-supplied XFF again'


def test_waitress_does_not_earn_the_gate_its_eyes(tok):
    """The test client is not the server: installed Managers serve through
    waitress, which by default DELETES X-Forwarded-For from untrusted callers —
    and the gate reads that header to mark a caller remote, so with it deleted
    a LAN/tailnet caller reached through the dashboard relay looked like this
    machine and walked straight in. Dev runs on app.run keep the header, so
    every client-side test stayed green while production was open.

    Pinned through a real waitress server so the WSGI layer is actually in the
    path: with a network password set, a relayed caller whose XFF names a
    non-local address and who presents no token must be refused.
    """
    import socket
    import threading
    import time
    import urllib.error
    import urllib.request

    from waitress import create_server

    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        port = probe.getsockname()[1]

    srv = create_server(appmod.app, **appmod._wsgi_serve_kwargs('127.0.0.1', port))
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    try:
        for _ in range(60):
            try:
                with socket.create_connection(('127.0.0.1', port), timeout=1):
                    break
            except OSError:
                time.sleep(0.25)
        else:
            pytest.skip('waitress did not come up for the locality leg')

        def code(headers):
            req = urllib.request.Request(f'http://127.0.0.1:{port}/api/services',
                                         headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    return resp.status
            except urllib.error.HTTPError as e:
                return e.code

        relay = {'X-Manager-Proxy': '1', 'X-Manager-Remote': '192.168.1.99'}
        # A relayed LAN caller: the socket is the relay (loopback), so only the
        # chain XFF names the real peer. Refused without the password.
        assert code({**relay, 'X-Forwarded-For': '192.168.1.99'}) == 403
        # Same caller, password presented: in.
        assert code({**relay, 'X-Forwarded-For': '192.168.1.99',
                     'X-Manager-Token': TOK}) == 200
        # The owner's own browser through the relay: both stamps say loopback.
        assert code({'X-Manager-Proxy': '1', 'X-Manager-Remote': '127.0.0.1',
                     'X-Forwarded-For': '127.0.0.1'}) == 200
    finally:
        srv.close()
