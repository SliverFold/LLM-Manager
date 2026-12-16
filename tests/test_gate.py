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
