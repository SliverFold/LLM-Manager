# Model-access tests (0.5.533): mint/revoke contracts + status wiring.
# The gateway admin API is always stubbed — tests never touch a live :4000.
import app as appmod
import os
import pytest


def test_keys_public_mapping_pure():
    raw = [{'token': 'tk1', 'key_alias': 'ana', 'models': ['svc-qwen', 'cloud-x'],
            'rpm_limit': 30, 'created_at': '2026-12-16T12:00:00Z',
            'key': 'sk-should-NEVER-surface'}, 'junk', {}]
    rows = appmod._ma_keys_public(raw)
    assert len(rows) == 2  # junk string dropped, empty dict kept as blanks
    assert rows[0]['token'] == 'tk1' and rows[0]['alias'] == 'ana'
    assert rows[0]['models'] == ['svc-qwen', 'cloud-x'] and rows[0]['rpm_limit'] == 30
    assert 'key' not in rows[0]  # never echoes secret fields through


def test_mint_requires_alias(monkeypatch):
    def boom(*a, **k):
        raise AssertionError('admin API must not be called')
    monkeypatch.setattr(appmod, '_litellm_admin_api', boom)
    r = appmod.app.test_client().post('/api/model-access/key', json={'models': ['x']})
    assert r.status_code == 400


def test_mint_returns_listed_token_hash(monkeypatch, tmp_path):
    # this LiteLLM build omits the hash in /key/generate; the UI addresses the
    # key by the listed hash, which is sha256 of the plaintext key
    import hashlib

    def fake(path, payload, method='POST'):
        assert path == '/key/generate'
        return {'key': 'sk-abc123', 'key_info': {'key_alias': 'pal'}}, ''
    monkeypatch.setattr(appmod, '_litellm_admin_api', fake)
    monkeypatch.setattr(appmod, 'MA_PAIR_FILE', tmp_path / 'pairing.json')
    monkeypatch.setattr(appmod, '_ts_state',
                        lambda force=False: {'installed': False, 'serve_possible': False, 'serve': []})
    j = appmod.app.test_client().post('/api/model-access/key',
                                      json={'alias': 'pal'}).get_json()
    assert j['key'] == 'sk-abc123'
    assert j['token'] == hashlib.sha256(b'sk-abc123').hexdigest()


def test_mint_payload_contract(monkeypatch, tmp_path):
    seen = {}

    def fake(path, payload):
        seen['path'], seen['payload'] = path, payload
        return {'key': 'sk-friend', 'key_info': {'token': 'tk9',
                'key_alias': payload['key_alias'], 'models': ['svc-qwen']}}, ''
    monkeypatch.setattr(appmod, '_litellm_admin_api', fake)
    monkeypatch.setattr(appmod, 'MA_PAIR_FILE', tmp_path / 'pairing.json')
    monkeypatch.setattr(appmod, '_ts_state',
                        lambda force=False: {'installed': False, 'serve_possible': False, 'serve': []})
    r = appmod.app.test_client().post('/api/model-access/key', json={
        'alias': ' ana ', 'models': ['svc-qwen'], 'rpm_limit': 20,
        'tpm_limit': -5, 'bogus': 'x'})
    j = r.get_json()
    assert r.status_code == 200 and j['key'] == 'sk-friend' and j['token'] == 'tk9'
    assert seen['path'] == '/key/generate'
    p = seen['payload']
    assert p['key_alias'] == 'ana' and p['rpm_limit'] == 20
    assert 'tpm_limit' not in p and 'bogus' not in p  # junk/negative dropped


def test_mint_gateway_down(monkeypatch):
    monkeypatch.setattr(appmod, '_litellm_admin_api',
                        lambda p, d: (None, 'LiteLLM gateway is not running — start it from the sidebar'))
    r = appmod.app.test_client().post('/api/model-access/key', json={'alias': 'x'})
    assert r.status_code == 409 and 'not running' in r.get_json()['message']


def test_delete_requires_token_and_uses_keys_list(monkeypatch):
    r = appmod.app.test_client().post('/api/model-access/key/delete', json={})
    assert r.status_code == 400
    seen = {}

    def fake(path, payload):
        seen.update(payload)
        return {'deleted_keys': [payload['keys'][0]]}, ''
    monkeypatch.setattr(appmod, '_litellm_admin_api', fake)
    r = appmod.app.test_client().post('/api/model-access/key/delete', json={'token': 'tk1'})
    assert r.status_code == 200 and r.get_json()['deleted'] == ['tk1']
    assert seen == {'keys': ['tk1']}


def test_status_shape_without_gateway(monkeypatch):
    monkeypatch.setattr(appmod, '_port_listening', lambda *a, **k: False)
    monkeypatch.setattr(appmod, '_ma_db_state', lambda: (False, False))
    monkeypatch.setattr(appmod, '_ts_state',
                        lambda force=False: {'installed': True, 'serve_possible': True,
                                             'serve': [{'port': '4000',
                                                        'url': 'https://box.ts.net:4000'}]})
    j = appmod.app.test_client().get('/api/model-access/status').get_json()
    assert j['success'] and j['gateway_running'] is False
    assert j['keys'] == []
    assert j['db'] == {'registered': False, 'running': False, 'port': 5434}
    assert j['serve_url'] == 'https://box.ts.net:4000'
    assert j['serve_possible'] is True


def test_status_with_gateway(monkeypatch):
    monkeypatch.setattr(appmod, '_port_listening', lambda *a, **k: True)
    monkeypatch.setattr(appmod, '_ma_db_state', lambda: (True, True))
    monkeypatch.setattr(appmod, '_ts_state',
                        lambda force=False: {'installed': False, 'serve_possible': False, 'serve': []})
    monkeypatch.setattr(appmod, '_litellm_admin_api',
                        lambda path, payload, method='POST': ({'keys': [{'token': 'tk', 'key_alias': 'a'}]}, ''))
    j = appmod.app.test_client().get('/api/model-access/status').get_json()
    assert j['gateway_running'] and j['keys'][0]['alias'] == 'a'
    assert j['db']['running'] is True
    assert j['serve_url'] == ''


def test_status_hydrates_string_key_list(monkeypatch):
    # newer LiteLLM /key/list returns bare token hashes, not objects — each
    # must be hydrated via /key/info so the UI shows alias/models
    def fake_api(path, payload, method='POST'):
        if path.startswith('/key/list'):
            return {'keys': ['h1', 'h2']}, ''
        if path.startswith('/key/info'):
            key = path.split('key=')[1]
            return {'info': {'key_alias': 'alias-' + key,
                             'models': ['svc-m'], 'rpm_limit': 5}}, ''
        return None, 'unexpected ' + path
    monkeypatch.setattr(appmod, '_port_listening', lambda *a, **k: True)
    monkeypatch.setattr(appmod, '_ma_db_state', lambda: (True, True))
    monkeypatch.setattr(appmod, 'MA_PAIR_FILE',
                        __import__('pathlib').Path('/nonexistent-pairing.json'))
    monkeypatch.setattr(appmod, '_ts_state',
                        lambda force=False: {'installed': False, 'serve_possible': False, 'serve': []})
    monkeypatch.setattr(appmod, '_litellm_admin_api', fake_api)
    j = appmod.app.test_client().get('/api/model-access/status').get_json()
    assert [(k['alias'], k['token'], k['models']) for k in j['keys']] == [
        ('alias-h1', 'h1', ['svc-m']), ('alias-h2', 'h2', ['svc-m'])]


def test_mint_stores_pairing_forever(monkeypatch, tmp_path):
    # the pairing record is written server-side at mint, survives revoke,
    # and status re-serves it as a copy/paste link
    import hashlib
    import json as _json
    import pathlib
    pair = tmp_path / 'pairing.json'
    monkeypatch.setattr(appmod, 'MA_PAIR_FILE', pair)

    def fake(path, payload, method='POST'):
        if path == '/key/generate':
            return {'key': 'sk-keepme',
                    'key_info': {'key_alias': 'ana', 'models': ['svc-m']}}, ''
        if path.startswith('/key/list'):
            return {'keys': [hashlib.sha256(b'sk-keepme').hexdigest()]}, ''
        if path.startswith('/key/info'):
            return {'info': {'key_alias': 'ana', 'models': ['svc-m']}}, ''
        if path.startswith('/key/delete'):
            return {'success': True}, ''
        return None, 'unexpected ' + path
    monkeypatch.setattr(appmod, '_litellm_admin_api', fake)
    monkeypatch.setattr(appmod, '_port_listening', lambda *a, **k: True)
    monkeypatch.setattr(appmod, '_ma_db_state', lambda: (True, True))
    port = appmod._ma_port()
    monkeypatch.setattr(appmod, '_ts_state', lambda force=False: {
        'installed': True, 'serve_possible': True,
        'serve': [{'port': str(port), 'target': f'http://127.0.0.1:{port}',
                   'url': 'https://box.tailnet.ts.net'}]})
    c = appmod.app.test_client()
    j = c.post('/api/model-access/key', json={'alias': 'ana', 'models': ['svc-m']}).get_json()
    assert j['pair_uri'].startswith('hermes://connect?url=https%3A%2F%2Fbox.tailnet.ts.net%2Fv1')
    rec = _json.loads(pair.read_text())
    assert rec[j['token']]['key'] == 'sk-keepme'
    st = c.get('/api/model-access/status').get_json()
    assert st['keys'][0]['pair_uri'] == j['pair_uri']
    # revoking the key never deletes the stored record
    d = c.post('/api/model-access/key/delete', json={'token': j['token']}).get_json()
    assert d['success']
    assert _json.loads(pair.read_text())[j['token']]['key'] == 'sk-keepme'
    if os.name != 'nt':  # NTFS has no mode bits — st_mode reports 0o666 there
        assert pair.stat().st_mode & 0o777 == 0o600
    assert pathlib.Path(pair).exists()


# --- key store container (LiteLLM >=1.80 needs Postgres for virtual keys) ---

def test_db_password_file(tmp_path):
    p1 = appmod._ma_db_password(tmp_path)
    assert len(p1) >= 20 and (tmp_path / 'db.key').exists()
    import stat
    if os.name != 'nt':  # NTFS has no mode bits — st_mode reports 0o666 there
        assert stat.S_IMODE((tmp_path / 'db.key').stat().st_mode) == 0o600
    assert appmod._ma_db_password(tmp_path) == p1  # stable, not re-rolled
    assert appmod._ma_db_password(tmp_path / 'other') != p1


def test_db_url_is_postgres_loopback(tmp_path, monkeypatch):
    monkeypatch.setattr(appmod.os.path, 'expanduser', lambda p: str(tmp_path))
    url = appmod._ma_db_url()
    assert url.startswith('postgresql://litellm:')
    assert url.endswith('@127.0.0.1:5434/litellm')


def test_db_up_env_gating(monkeypatch):
    monkeypatch.setattr(appmod, '_ma_db_state', lambda: (False, False))
    assert appmod._ma_db_up_env() == {}
    monkeypatch.setattr(appmod, '_ma_db_state', lambda: (True, True))
    monkeypatch.setattr(appmod, '_ma_db_url', lambda: 'postgresql://x@127.0.0.1:5434/litellm')
    assert appmod._ma_db_up_env() == {'DATABASE_URL': 'postgresql://x@127.0.0.1:5434/litellm'}
    # registered but unstartable: gateway still boots without the URL
    monkeypatch.setattr(appmod, '_ma_db_state', lambda: (False, True))
    monkeypatch.setattr(appmod, '_ma_db_ensure', lambda: (False, 'dead'))
    assert appmod._ma_db_up_env() == {}


def test_db_route_rejects_bad_actions(monkeypatch):
    client = appmod.app.test_client()
    assert client.post('/api/model-access/db', json={'action': 'drop-all'}).status_code == 400
    monkeypatch.setattr(appmod, '_ma_db_state', lambda: (False, False))
    assert client.post('/api/model-access/db', json={'action': 'stop'}).status_code == 400


def test_db_setup_refuses_without_docker(monkeypatch):
    monkeypatch.setattr(appmod.shutil, 'which', lambda exe: None)
    r = appmod.app.test_client().post('/api/model-access/db', json={'action': 'setup'})
    assert r.status_code == 400 and 'Docker' in r.get_json()['message']


def test_db_setup_argv_is_constant(monkeypatch, tmp_path):
    # CodeQL contract: no request data may enter docker argv. The only
    # request input is action=setup; every argv element must be a constant.
    seen = []
    monkeypatch.setattr(appmod.shutil, 'which', lambda exe: '/usr/bin/docker')
    monkeypatch.setattr(appmod, '_ma_db_state', lambda: (False, False))
    monkeypatch.setattr(appmod.os.path, 'expanduser', lambda p: str(tmp_path))
    monkeypatch.setattr(appmod.subprocess, 'run',
                        lambda cmd, **k: seen.append(cmd) or type('R', (), {
                            'returncode': 0, 'stdout': '', 'stderr': ''})())
    monkeypatch.setattr(appmod, '_ma_db_ensure', lambda: (True, ''))
    monkeypatch.setattr(appmod, '_ma_bounce_gateway', lambda **k: None)
    r = appmod.app.test_client().post('/api/model-access/db', json={'action': 'setup'})
    assert r.status_code == 200
    run = [c for c in seen if c and c[0:3] == ['docker', 'run', '-d']][0]
    assert 'llm-manager-keys' in run and 'postgres:16-alpine' in run
    assert any(a.startswith('127.0.0.1:5434:') for a in run)  # loopback bind
    joined = ' '.join(run)
    assert 'POSTGRES_PASSWORD_FILE' in joined and 'POSTGRES_PASSWORD=' not in joined


def test_friend_slug_and_serve_url():
    assert appmod._friend_slug('Demo Pal!!') == 'demo-pal'
    assert appmod._friend_slug('///') == ''
    ts = {'serve': [
        {'url': 'https://h.ts.net', 'target': 'http://127.0.0.1:4000', 'port': '443'},
        {'url': 'https://h.ts.net:19443', 'target': 'http://127.0.0.1:1935'},
    ]}
    # 443-style URL without a port still gets :8443 appended when the route says so
    assert appmod._serve_url(ts, 4000, '8443') == 'https://h.ts.net:8443'
    assert appmod._serve_url(ts, 1935, '19443') == 'https://h.ts.net:19443'
    assert appmod._serve_url(ts, 9999) == ''


def test_friend_script_bakes_values(monkeypatch):
    monkeypatch.setattr(appmod, '_ts_state', lambda: {'serve': [
        {'url': 'https://h.ts.net', 'target': 'http://127.0.0.1:4000', 'port': '8443'},
        {'url': 'https://h.ts.net:19443', 'target': 'http://127.0.0.1:1935'}]})
    f = {'name': 'Al', 'viking_user': 'al', 'secret': 'fk-x',
         'litellm_key': 'sk-x', 'models': ['svc-m']}
    s = appmod._friend_script_text(f, 'h')
    assert 'sk-x' in s and 'fk-x' in s
    assert 'https://h.ts.net:8443/v1' in s
    assert 'FM_VIKING_USER="al"' in s and 'FM_MODEL_NAME="svc-m"' in s


def test_gateway_binary_prefers_windows_venv_layout(tmp_path, monkeypatch):
    """Both shards: the gateway tell is venv/bin/litellm on POSIX and
    venv/Scripts/litellm.exe on Windows — a Windows venv has no bin/, so a
    hard-coded bin path silently meant 'not installed' and no Start button."""
    import installer
    (tmp_path / 'venv' / 'bin').mkdir(parents=True)
    (tmp_path / 'venv' / 'bin' / 'litellm').write_bytes(b'')
    scripts = tmp_path / 'venv' / 'Scripts'
    scripts.mkdir()
    (scripts / 'litellm.exe').write_bytes(b'')
    monkeypatch.setattr(installer.pc, 'IS_WINDOWS', False)
    got, vendored = installer.litellm_binary(tmp_path)
    assert vendored and got.name == 'litellm'
    monkeypatch.setattr(installer.pc, 'IS_WINDOWS', True)
    got, vendored = installer.litellm_binary(tmp_path)
    assert vendored and got.name == 'litellm.exe'
    # and an empty Windows dir discovers nothing (no fallback proxy installed)
    monkeypatch.setattr(installer.shutil, 'which', lambda n: None)
    none, vend = installer.litellm_binary(tmp_path / 'nothing')
    assert none is None and vend is False
