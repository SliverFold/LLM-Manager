"""Tests for frontends.py — the per-frontend compaction layer.

Subprocess is faked: we test the parsing/decision logic, not the Hermes CLI.
"""
import frontends as F


def test_is_unset_covers_cli_spellings():
    # `hermes config get` prints these for absent keys.
    for v in (None, '', 'null', 'None', '  '):
        assert F._is_unset(v), v
    for v in ('0.93', '0', 'true', '120000'):
        assert not F._is_unset(v), v


def test_hermes_get_parses_profile_yaml(monkeypatch):
    monkeypatch.setattr(F, '_hermes_yaml', lambda p: {'compression': {
        'threshold': 0.93, 'enabled': True, 'threshold_tokens': None}})
    st = F.hermes_get('x')
    assert st['threshold'] == 0.93
    assert st['enabled'] is True
    assert st['threshold_tokens'] is None  # token counter absent = ratio rules

def test_hermes_get_parses_string_and_int_values(monkeypatch):
    # YAML may hold real ints or quoted strings; both must parse.
    monkeypatch.setattr(F, '_hermes_yaml', lambda p: {'compression': {
        'threshold': '0.75', 'enabled': 'false', 'threshold_tokens': 120000}})
    st = F.hermes_get('x')
    assert st['threshold'] == 0.75
    assert st['enabled'] is False
    assert st['threshold_tokens'] == 120000

def test_hermes_get_defaults_when_everything_unset(monkeypatch):
    monkeypatch.setattr(F, '_hermes_yaml', lambda p: {})
    st = F.hermes_get('x')
    assert st['threshold'] == st['default_threshold'] == 0.50
    assert st['enabled'] is True
    assert st['threshold_tokens'] is None


def test_hermes_set_clamps_threshold_and_unsets_counters(monkeypatch):
    calls = []
    monkeypatch.setattr(F, '_hermes_set',
                        lambda p, k, v: (calls.append((p, k, v)), (True, ''))[1])
    monkeypatch.setattr(F, '_hermes_unset',
                        lambda p, k: (calls.append((p, 'unset:' + k, None)), (True, ''))[1])
    r = F.hermes_set('p1', threshold=1.5, enabled=False)
    assert r['success']
    assert ('p1', 'compression.threshold', 0.95) in calls  # clamped to ceiling
    assert ('p1', 'compression.enabled', 'false') in calls
    assert ('p1', 'unset:compression.threshold_tokens', None) in calls
    assert ('p1', 'unset:compression.threshold_tokens_cap', None) in calls


def test_vcc_get_engine_active(monkeypatch):
    monkeypatch.setattr(F, '_hermes_yaml', lambda p: {'context': {'engine': 'vcc'}})
    st = F.vcc_get('x')
    assert st['active'] is True
    assert st['idle_compaction'] is False  # plugin default


def test_aider_set_is_comment_preserving(tmp_path, monkeypatch):
    cfg = tmp_path / 'aider.conf.yml'
    cfg.write_text('# keep me\nmodel: claude-3\n')
    monkeypatch.setitem(F.FRONTEND_CONFIG_PATHS, 'aider', cfg)
    r = F.aider_set({'threshold': 0.9, 'context_length': 100000})
    assert r['success'] and r['aider_tokens'] == 90000
    txt = cfg.read_text()
    assert '# keep me' in txt and 'max-chat-history-tokens: 90000' in txt
    # second write replaces, never duplicates
    F.aider_set({'threshold': 0.7, 'context_length': 100000})
    txt2 = cfg.read_text()
    assert txt2.count('max-chat-history-tokens') == 1 and '70000' in txt2


def test_codex_set_clamps_to_ninety_and_keeps_sections(tmp_path, monkeypatch):
    cfg = tmp_path / 'config.toml'
    cfg.write_text('model = "gpt-5"\n\n[model_providers.local]\nbase_url = "http://x"\n')
    monkeypatch.setitem(F.FRONTEND_CONFIG_PATHS, 'codex', cfg)
    r = F.codex_set({'threshold': 0.95, 'context_length': 200000})
    assert r['auto_compact_limit'] == 180000  # Codex ignores >90%; we clamp
    txt = cfg.read_text()
    assert txt.index('model_auto_compact_token_limit') < txt.index('[model_providers')
    assert F.codex_get()['auto_compact_limit'] == 180000


def test_openclaw_set_creates_nested_block(tmp_path, monkeypatch):
    cfg = tmp_path / 'openclaw.json'
    cfg.write_text('{\"gateway\": {\"port\": 8080}}')
    monkeypatch.setitem(F.FRONTEND_CONFIG_PATHS, 'openclaw', cfg)
    r = F.openclaw_set({'enabled': False})
    assert r['success']
    st = F.openclaw_get()
    assert st['enabled'] is False
    import json as _j
    assert _j.loads(cfg.read_text())['gateway']['port'] == 8080  # untouched siblings


def test_opencode_set_buffer_and_disable(tmp_path, monkeypatch):
    cfg = tmp_path / 'opencode.json'
    monkeypatch.setitem(F.FRONTEND_CONFIG_PATHS, 'opencode', cfg)
    r = F.opencode_set({'threshold': 0.9, 'enabled': True})
    assert r['buffer'] == '10%'
    st = F.opencode_get()
    assert st['enabled'] is True and st['keep_recent_tokens'] == 15000
    F.opencode_set({'enabled': False})
    assert F.opencode_get()['enabled'] is False


def test_codex_backfills_capability_in_provider_section(tmp_path, monkeypatch):
    cfg = tmp_path / 'config.toml'
    cfg.write_text('model = "m"\n\n[model_providers.llm-manager]\nname = "x"\nwire_api = "responses"\n\n[other]\nx = 1\n')
    monkeypatch.setitem(F.FRONTEND_CONFIG_PATHS, 'codex', cfg)
    F.codex_set({'threshold': 0.9, 'context_length': 100000})
    txt = cfg.read_text()
    assert 'capabilities = { remote_compaction = "unsupported" }' in txt
    assert txt.index('remote_compaction') < txt.index('[other]')
    assert txt.index('remote_compaction') > txt.index('[model_providers.llm-manager]')
    # idempotent: second run does not duplicate
    F.codex_set({'threshold': 0.9, 'context_length': 100000})
    assert cfg.read_text().count('remote_compaction') == 1


def test_frontend_present(tmp_path, monkeypatch):
    monkeypatch.setitem(F.FRONTEND_CONFIG_PATHS, 'aider', tmp_path / 'nope.yml')
    assert F.frontend_present('aider') is False
    (tmp_path / 'nope.yml').write_text('')
    assert F.frontend_present('aider') is True
