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


def test_hermes_get_parses_cli_output(monkeypatch):
    table = {
        'compression.threshold': '0.93',
        'compression.enabled': 'True',
        'compression.threshold_tokens': 'null',
    }
    monkeypatch.setattr(F, '_hermes_config', lambda p, k: table.get(k))
    st = F.hermes_get('x')
    assert st['threshold'] == 0.93
    assert st['enabled'] is True
    assert st['threshold_tokens'] is None  # token counter absent = ratio rules


def test_hermes_get_defaults_when_everything_unset(monkeypatch):
    monkeypatch.setattr(F, '_hermes_config', lambda p, k: None)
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
    monkeypatch.setattr(F, '_hermes_config',
                        lambda p, k: 'vcc' if k == 'context.engine' else None)
    st = F.vcc_get('x')
    assert st['active'] is True
    assert st['idle_compaction'] is False  # plugin default


def test_frontend_present(tmp_path, monkeypatch):
    monkeypatch.setitem(F.FRONTEND_CONFIG_PATHS, 'aider', tmp_path / 'nope.yml')
    assert F.frontend_present('aider') is False
    (tmp_path / 'nope.yml').write_text('')
    assert F.frontend_present('aider') is True
