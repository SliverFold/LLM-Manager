# Model-access tests (0.5.533): mint/revoke contracts + status wiring.
# The gateway admin API is always stubbed — tests never touch a live :4000.
import app as appmod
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


def test_mint_payload_contract(monkeypatch):
    seen = {}

    def fake(path, payload):
        seen['path'], seen['payload'] = path, payload
        return {'key': 'sk-friend', 'key_info': {'token': 'tk9',
                'key_alias': payload['key_alias'], 'models': ['svc-qwen']}}, ''
    monkeypatch.setattr(appmod, '_litellm_admin_api', fake)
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
    monkeypatch.setattr(appmod, '_ts_state',
                        lambda force=False: {'installed': True, 'serve_possible': True,
                                             'serve': [{'port': '4000',
                                                        'url': 'https://box.ts.net:4000'}]})
    j = appmod.app.test_client().get('/api/model-access/status').get_json()
    assert j['success'] and j['gateway_running'] is False
    assert j['keys'] == []
    assert j['serve_url'] == 'https://box.ts.net:4000'
    assert j['serve_possible'] is True


def test_status_with_gateway(monkeypatch):
    monkeypatch.setattr(appmod, '_port_listening', lambda *a, **k: True)
    monkeypatch.setattr(appmod, '_ts_state',
                        lambda force=False: {'installed': False, 'serve_possible': False, 'serve': []})
    monkeypatch.setattr(appmod, '_litellm_admin_api',
                        lambda path, payload: ({'keys': [{'token': 'tk', 'key_alias': 'a'}]}, ''))
    j = appmod.app.test_client().get('/api/model-access/status').get_json()
    assert j['gateway_running'] and j['keys'][0]['alias'] == 'a'
    assert j['serve_url'] == ''
