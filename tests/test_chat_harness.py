"""Chat-harness unit tests: the LocalAI x OpenViking wiring.

These cover the pure config builders only — the live connector handshake
(connector test lists the OV tools) is verified by the smoke run on boot.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app


def _fake_home(tmp_path, monkeypatch, conf):
    d = tmp_path / '.openviking'
    d.mkdir()
    (d / 'ovcli.conf').write_text(json.dumps(conf))
    monkeypatch.setattr(Path, 'home', staticmethod(lambda: tmp_path))


def test_ov_mcp_conf_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, 'home', staticmethod(lambda: tmp_path))
    assert app._ov_mcp_conf() is None
    assert app._ov_mcp_for_localai() is None
    assert app._ov_mcp_connector_payload() is None


def test_ov_mcp_conf_keyless(tmp_path, monkeypatch):
    _fake_home(tmp_path, monkeypatch, {'url': 'http://127.0.0.1:1934'})
    assert app._ov_mcp_conf() is None


def test_ov_mcp_model_block_uses_query_auth(tmp_path, monkeypatch):
    _fake_home(tmp_path, monkeypatch, {
        'api_key': 'k1', 'url': 'http://127.0.0.1:1934/',
        'account': 'j', 'user': 'j'})
    block = app._ov_mcp_for_localai()
    assert block['auto'] is True
    servers = json.loads(block['remote'])['mcpServers']['openviking']
    assert servers['url'] == 'http://127.0.0.1:1934/mcp?account_id=j&user_id=j'
    assert servers['token'] == 'k1'


def test_ov_mcp_connector_payload_uses_headers(tmp_path, monkeypatch):
    # The 5.x chat app only takes MCP from this registry, and the bridge
    # only answers trusted mode with the account/user HEADERS.
    _fake_home(tmp_path, monkeypatch, {
        'root_api_key': 'k2', 'url': 'http://box:1934',
        'account': 'a1', 'user': 'u1'})
    p = app._ov_mcp_connector_payload()
    assert p['name'] == 'openviking'
    assert p['transport'] == 'http'
    assert p['url'] == 'http://box:1934/mcp'
    assert p['token'] == 'k2'
    assert p['headers'] == {'X-OpenViking-Account': 'a1', 'X-OpenViking-User': 'u1'}
    assert p['enabled'] is True
