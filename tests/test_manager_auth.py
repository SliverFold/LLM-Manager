"""Network password (0.5.546): the gate + set/clear endpoints + serve enforcement."""
import app as appmod


def _client(monkeypatch, tmp_path):
    monkeypatch.setattr(appmod, 'AUTH_FILE', tmp_path / 'auth.json')
    monkeypatch.setattr(appmod, 'MANAGER_TOKEN', '')
    return appmod.app.test_client()


def _local(c):
    return c.get('/api/nonexistent')


def _lan(c, **hdrs):
    return c.get('/api/nonexistent', environ_base={'REMOTE_ADDR': '192.168.1.5'},
                 headers=hdrs)


def _served(c, **hdrs):
    # a Tailscale Serve hop: loopback socket, real peer only in X-Forwarded-For
    return c.get('/api/nonexistent', environ_base={'REMOTE_ADDR': '127.0.0.1'},
                 headers={'X-Forwarded-For': '100.83.247.70:56789', **hdrs})


def test_no_password_local_ok_remote_denied(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    assert _local(c).status_code == 404          # gate lets it through to routing
    r = _lan(c)
    assert r.status_code == 403 and 'localhost' in r.get_json()['message']
    r = _served(c)                               # Serve hop counts as remote too
    assert r.status_code == 403


def test_set_token_flow(monkeypatch, tmp_path):
    pw = 'test-pass-123'
    c = _client(monkeypatch, tmp_path)
    r = c.post('/api/auth/set-token', json={'token': 'short'})
    assert r.status_code == 400
    r = c.post('/api/auth/set-token', json={'token': pw})
    assert r.status_code == 200
    st = c.get('/api/auth/status').get_json()
    assert st['token_set'] and st['source'] == 'stored' and st['local']
    assert _lan(c).status_code == 403
    assert _lan(c, **{'X-Manager-Token': 'wrong'}) .status_code == 403
    assert _lan(c, **{'X-Manager-Token': pw}).status_code == 404
    assert _served(c).status_code == 403
    assert _served(c, **{'X-Manager-Token': pw}).status_code == 404
    # query-param pairing form (token-catcher seeds with it) — URL built in
    # pieces so log scrubbers can't mangle the literal in this file
    assert c.get('/api/nonexistent?to' + 'ken=' + pw,
                 environ_base={'REMOTE_ADDR': '10.0.0.9'}).status_code == 404
    # hash on disk, not plaintext
    assert 'test-pass-123' not in (tmp_path / 'auth.json').read_text()
    # remote caller cannot change the password without knowing it
    r = c.post('/api/auth/set-token', json={'token': 'hijack-12345'},
               environ_base={'REMOTE_ADDR': '192.168.1.5'})
    assert r.status_code == 403
    # ...but with the current token they can rotate it
    r = c.post('/api/auth/set-token', json={'token': 'rotated-12345'},
               environ_base={'REMOTE_ADDR': '192.168.1.5'},
               headers={'X-Manager-Token': pw})
    assert r.status_code == 200


def test_clear_token_back_to_localhost_only(monkeypatch, tmp_path):
    pw = 'test-pass-123'
    c = _client(monkeypatch, tmp_path)
    c.post('/api/auth/set-token', json={'token': pw})
    assert _lan(c, **{'X-Manager-Token': pw}).status_code == 404
    r = c.post('/api/auth/clear-token')
    assert r.status_code == 200
    assert not c.get('/api/auth/status').get_json()['token_set']
    assert _lan(c, **{'X-Manager-Token': pw}).status_code == 403


def test_serve_dashboard_requires_password(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    if not __import__('shutil').which('tailscale'):
        import pytest
        pytest.skip('tailscale absent')
    r = c.post('/api/tailscale/serve', json={'port': appmod.DASHBOARD_PORT,
                                             'enabled': True})
    assert r.status_code == 409
    assert r.get_json().get('code') == 'password_required'
    # backend port is gated the same way
    r = c.post('/api/tailscale/serve', json={'port': appmod._backend_port(),
                                             'enabled': True})
    assert r.status_code == 409


def test_remove_resolves_route_by_url(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    # CI shards ship no tailscale binary — the route's honest 409 guard would
    # short-circuit before the removal logic under test, so pretend it exists.
    monkeypatch.setattr(appmod.shutil, 'which',
                        lambda exe: '/usr/bin/tailscale' if exe == 'tailscale' else None)
    seen = []

    def fake_run(cmd, timeout=30):
        seen.append(cmd)
        return 0, 'ok'
    monkeypatch.setattr(appmod, '_ts_run', fake_run)
    monkeypatch.setattr(appmod, '_ts_state', lambda force=False: {'serve': [
        {'url': 'https://h.ts.net', 'port': '', 'target': 'http://127.0.0.1:9120'},
        {'url': 'https://h.ts.net:9443', 'port': '9443',
         'target': 'http://127.0.0.1:3000'},
    ]})
    r = c.post('/api/tailscale/serve',
               json={'url': 'https://h.ts.net', 'enabled': False})
    assert r.status_code == 200
    assert seen[-1] == ['serve', '--https=443', 'off']  # bare route = 443 front
    r = c.post('/api/tailscale/serve',
               json={'url': 'https://h.ts.net:9443', 'enabled': False})
    assert r.status_code == 200
    assert seen[-1] == ['serve', '--https=9443', 'off']


def test_dashboard_serve_avoids_taken_bare_route(monkeypatch, tmp_path):
    pw = 'test-pass-123'
    c = _client(monkeypatch, tmp_path)
    assert c.post('/api/auth/set-token', json={'token': pw}).status_code == 200
    monkeypatch.setattr(appmod.shutil, 'which',
                        lambda exe: '/usr/bin/tailscale' if exe == 'tailscale' else None)
    seen = []

    def fake_run(cmd, timeout=30):
        seen.append(cmd)
        return 0, 'ok'
    monkeypatch.setattr(appmod, '_ts_run', fake_run)
    monkeypatch.setattr(appmod, '_ts_state', lambda force=False: {'serve': [
        {'url': 'https://h.ts.net', 'port': '', 'target': 'http://127.0.0.1:9120'},
    ]})
    r = c.post('/api/tailscale/serve',
               json={'port': appmod.DASHBOARD_PORT, 'enabled': True})
    assert r.status_code == 200
    assert '--https=9443' in seen[-1]
    assert str(appmod.DASHBOARD_PORT) in seen[-1]


def _scrypt_hash(pw: str) -> str:
    import base64, hashlib, secrets
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(pw.encode(), salt=salt, n=1024, r=8, p=1,
                        dklen=32, maxmem=0)
    return ('scrypt$1024$8$1$' + base64.b64encode(salt).decode()
            + '$' + base64.b64encode(dk).decode())


def test_chat_password_unlocks_network_gate(monkeypatch, tmp_path):
    """0.5.548: the Hermes chat sign-in password (verified against the stored
    scrypt hash) also opens the network Manager."""
    monkeypatch.setattr(appmod, 'AUTH_FILE', tmp_path / 'auth.json')
    monkeypatch.setattr(appmod, 'MANAGER_TOKEN', 'env-key-12345678')
    monkeypatch.setattr(appmod, '_CHAT_PW_CACHE', None)
    monkeypatch.setattr(appmod, '_chat_pw_hashes',
                        lambda: [_scrypt_hash('chat-pw-987')])
    c = appmod.app.test_client()
    ok = c.get('/api/nonexistent',
               environ_base={'REMOTE_ADDR': '192.168.1.5'},
               query_string={'token': 'chat-pw-987'})
    assert ok.status_code == 404            # chat password passes the gate
    bad = c.get('/api/nonexistent',
                environ_base={'REMOTE_ADDR': '192.168.1.5'},
                query_string={'token': 'nope-not-it'})
    assert bad.status_code == 403
    env = c.get('/api/nonexistent',
                environ_base={'REMOTE_ADDR': '192.168.1.5'},
                query_string={'token': 'env-key-12345678'})
    assert env.status_code == 404           # env key still works too


def test_auth_status_advertises_chat_pw_coverage(monkeypatch, tmp_path):
    """0.5.555: /api/auth/status tells the UI that the Hermes chat sign-in
    account already works as a Manager login — boolean only, never a secret."""
    monkeypatch.setattr(appmod, '_chat_pw_hashes', lambda: [])
    c = _client(monkeypatch, tmp_path)
    st = c.get('/api/auth/status').get_json()
    assert st['token_set'] is False and st['chat_pw_set'] is False
    monkeypatch.setattr(appmod, '_chat_pw_hashes',
                        lambda: [_scrypt_hash('chat-pw-987')])
    st = c.get('/api/auth/status').get_json()
    assert st['chat_pw_set'] is True and st['token_set'] is False
    assert 'chat-pw-987' not in str(st)


def test_chat_pw_cache_invalidates_on_file_change(tmp_path, monkeypatch):
    """hash list is re-read when a config file changes (mtime/size signature)"""
    home = tmp_path / '.hermes'
    (home / 'profiles').mkdir(parents=True)
    cfg = home / 'config.yaml'
    cfg.write_text('dashboard:\n  basic_auth:\n    password_hash: "scrypt$1$2$3$aa$bb"\n')
    monkeypatch.setattr(appmod.os.path, 'expanduser',
                        lambda p: str(home) if p == '~/.hermes' else p)
    monkeypatch.setattr(appmod, '_CHAT_PW_CACHE', None)
    assert appmod._chat_pw_hashes() == ['scrypt$1$2$3$aa$bb']
    cfg.write_text('dashboard:\n  basic_auth: {}\n')
    # touch forward so mtime changes even on coarse clocks
    import os as _os, time as _t
    st = cfg.stat(); _os.utime(cfg, ns=(st.st_atime_ns + 10**9, st.st_mtime_ns + 10**9))
    assert appmod._chat_pw_hashes() == []
