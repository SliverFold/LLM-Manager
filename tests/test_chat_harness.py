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


# --- LiteLLM gateway (media backend 'litellm', :4000) -----------------------

def _fake_router_state(monkeypatch, services=None, ports_up=(), cloud=None, models=None):
    monkeypatch.setattr(app, 'SERVICES', services if services is not None else {
        'k1': {'port': 8000, 'default_params': {'port': 8000}, 'model': 'm-A', 'api_key': ''},
    })
    monkeypatch.setattr(app.installer, '_port_listening', lambda p, ttl=0: p in ports_up)
    monkeypatch.setattr(app, '_litellm_served_models',
                        lambda port, api_key='': list((models or {}).get(port, [])))
    monkeypatch.setattr(app, '_cloud_load', lambda: cloud or {})


def test_litellm_router_local_only_no_fallbacks(tmp_path, monkeypatch):
    import yaml
    _fake_router_state(monkeypatch, ports_up={8000}, models={8000: ['model-A']})
    summary, err = app._litellm_write_router(tmp_path / 'gw')
    assert err is None
    cfg = yaml.safe_load((tmp_path / 'gw' / 'config.yaml').read_text())
    assert [m['model_name'] for m in cfg['model_list']] == ['svc-k1', 'm-a']
    # The card is published twice on purpose: the internal svc- name that keys
    # and Hermes profiles already spell, and a readable one derived from the
    # model string. Same engine, or the rename would be a repoint in disguise.
    by_name = {m['model_name']: m['litellm_params'] for m in cfg['model_list']}
    assert by_name['m-a'] == by_name['svc-k1']
    assert cfg['model_list'][0]['litellm_params']['model'] == 'openai/model-A'
    assert cfg['model_list'][0]['litellm_params']['api_base'] == 'http://127.0.0.1:8000/v1'
    assert 'router_settings' not in cfg  # no cloud saved -> no fallback chain
    assert cfg['general_settings']['master_key'].startswith('sk-mgr-')
    # Privacy contract for anyone else riding this gateway: the key store keeps
    # usage, never prompt bodies. Pinned in the GENERATED table on purpose, so a
    # LiteLLM upgrade flipping the default cannot start storing people's chats.
    assert cfg['general_settings']['store_prompts_in_spend_logs'] is False
    assert cfg['general_settings']['redact_tokens_in_spend_logs'] is True
    assert summary['local'] == ['svc-k1', 'm-a'] and not summary['cloud']
    # The summary carries its own legend: which quant, which served id (the
    # file name on a GGUF card), which port. Names alone are how a quant stops
    # meaning anything once it is a string in someone's chat client.
    legend = {r['name']: r for r in summary['routes']}
    assert legend['m-a']['model'] == 'm-A' and legend['m-a']['served'] == 'model-A'
    assert legend['m-a']['port'] == 8000 and legend['m-a']['alias_of'] == 'svc-k1'
    assert legend['svc-k1']['internal'] is True


def test_litellm_router_cloud_fallback_and_anthropic_prefix(tmp_path, monkeypatch):
    import yaml
    _fake_router_state(monkeypatch, ports_up={8000}, models={},
                       cloud={'e1': {'model': 'claude-sonnet-4-5',
                                     'base_url': 'https://api.anthropic.com/v1',
                                     'api_key': 'sk-ant-x'}})
    summary, err = app._litellm_write_router(tmp_path / 'gw')
    assert err is None
    cfg = yaml.safe_load((tmp_path / 'gw' / 'config.yaml').read_text())
    fb = [m for m in cfg['model_list'] if m['model_name'] == 'cloud-e1'][0]['litellm_params']
    assert fb['model'] == 'anthropic/claude-sonnet-4-5'
    assert not fb['api_base'].endswith('/v1')  # Anthropic SDK wants the bare host
    # Both names of the card fall back, or the readable one would be the route
    # that silently has no cloud behind it.
    assert cfg['router_settings']['fallbacks'] == [{'svc-k1': ['cloud-e1']},
                                                   {'m-a': ['cloud-e1']}]
    assert summary['fallbacks'] is True


def test_litellm_router_empty_state_refuses(tmp_path, monkeypatch):
    _fake_router_state(monkeypatch, ports_up=set(), cloud={})
    summary, err = app._litellm_write_router(tmp_path / 'gw')
    assert summary is None and 'Nothing to route' in err


def test_litellm_router_config_is_0600(tmp_path, monkeypatch):
    import os
    import stat
    if os.name == 'nt':
        return  # Windows has no POSIX mode bits; 0600 is a POSIX guarantee
    _fake_router_state(monkeypatch, ports_up={8000})
    app._litellm_write_router(tmp_path / 'gw')
    mode = stat.S_IMODE(os.stat(tmp_path / 'gw' / 'config.yaml').st_mode)
    assert mode == 0o600  # the file embeds every cloud API key


def test_litellm_harness_kind_and_loopback_cmd(tmp_path):
    import installer
    assert 'litellm' in app.CHAT_HARNESS_KINDS
    # The launcher is looked up on disk (installer.litellm_binary): give the
    # gateway dir a vendored venv so the test does not depend on the machine.
    # Windows venvs put launchers in Scripts\\ as .exe, not bin/ — the fixture
    # has to wear the layout the platform branch looks for, or the lookup
    # returns None and this unpacks a NoneType on the Windows shard.
    exe = 'litellm.exe' if installer.pc.IS_WINDOWS else 'litellm'
    launcher = tmp_path / 'venv' / ('Scripts' if installer.pc.IS_WINDOWS else 'bin') / exe
    launcher.parent.mkdir(parents=True)
    launcher.write_text('')
    cmd, cwd, env = app._media_backend_cmd('litellm', tmp_path, 4000)
    assert cmd[0] == str(launcher)
    assert '--host' in cmd and '127.0.0.1' in cmd  # never an open relay on the LAN
    assert env.get('HOST') == '127.0.0.1'


def test_litellm_cmd_is_none_when_not_installed(tmp_path, monkeypatch):
    import installer
    monkeypatch.setattr(installer.shutil, 'which', lambda name: None)
    monkeypatch.setattr(installer.os.path, 'expanduser', lambda p: str(tmp_path / 'nohome' / p.lstrip('~/')))
    assert app._media_backend_cmd('litellm', tmp_path, 4000) is None
