"""Search wiring: a Manager-created Hermes profile must search through the local
SearXNG, not through Hermes' keyless scraping fallback.

Why this suite exists: the SearXNG card deployed green and the chat harness kept
searching elsewhere — nothing had ever written SEARXNG_URL / web.search_backend
into the generated profiles (2026-12-21). The same day's end-to-end probe
(raw SearXNG JSON -> what the harness's own formatter shows -> the agent's real
web_search call) also showed the deploy template's engine set handing back 20 of
25 results as unusable relative /go/v1 redirect links, so the engine and URL
choices the probe settled on are pinned here too. What is NOT pinned: which
engine wins a given query — that is upstream's to decide.
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

import app  # noqa: E402
import installer  # noqa: E402

UP = {'installed': True, 'running': True, 'api_ok': True}
DOWN = {'installed': False, 'running': False, 'api_ok': False}


def _record_writes(monkeypatch):
    """Capture what the wiring would write without touching real profiles:
    _apply_profile_settings shells out to the hermes CLI."""
    calls: list = []

    def _env(pdir, key, value):
        calls.append(('env', key, value))

    def _settings(profile, pdir, settings, env, force=False):
        calls.append(('settings', profile, tuple(settings)))
        return 0

    monkeypatch.setattr(app, '_write_profile_env', _env)
    monkeypatch.setattr(app, '_apply_profile_settings', _settings)
    return calls


def test_running_searxng_wires_a_new_profile(monkeypatch):
    calls = _record_writes(monkeypatch)
    monkeypatch.setattr(installer, 'detect_searxng', lambda *a, **k: dict(UP))
    app._apply_searxng_auto('svc_test', Path('/tmp/does-not-matter'), {})
    assert ('env', 'SEARXNG_URL', f'http://127.0.0.1:{installer.SEARXNG_PORT}') in calls
    assert ('settings', 'svc_test', (('web.search_backend', 'searxng'),)) in calls


def test_no_container_leaves_the_profile_alone(monkeypatch):
    calls = _record_writes(monkeypatch)
    monkeypatch.setattr(installer, 'detect_searxng', lambda *a, **k: dict(DOWN))
    app._apply_searxng_auto('svc_test', Path('/tmp/does-not-matter'), {})
    assert calls == []


def test_half_up_container_is_not_wired(monkeypatch):
    # 'installed' but not answering: pointing a chat at a dead search backend is
    # worse than leaving Hermes on its own default.
    calls = _record_writes(monkeypatch)
    monkeypatch.setattr(installer, 'detect_searxng',
                        lambda *a, **k: {'installed': True, 'running': True, 'api_ok': False})
    app._apply_searxng_auto('svc_test', Path('/tmp/does-not-matter'), {})
    assert calls == []


def test_detection_failure_cannot_break_a_chat(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError('docker is having a day')
    monkeypatch.setattr(installer, 'detect_searxng', boom)
    app._apply_searxng_auto('svc_test', Path('/tmp/does-not-matter'), {})


def test_every_profile_creation_path_wires_search():
    """All four ensure_* profile helpers must call the wiring next to the other
    auto-wires, or a card type silently keeps the scraping fallback."""
    src = (REPO / 'app.py').read_text(encoding='utf-8')
    pair = "_apply_vcc_auto(profile)\n        _apply_ov_auto(profile)\n        _apply_searxng_auto(profile, pdir, env)"
    wired = src.count(pair)
    unpaired = src.count('_apply_ov_auto(profile)') - src.count('def _apply_ov_auto')
    assert wired == unpaired, (
        f'{unpaired} profile-creation sites auto-wire vcc/openviking but only '
        f'{wired} wire search')


def test_deploy_template_ships_the_probe_chosen_settings():
    """scripts/install_searxng.sh: the engines the probe found usable stay on,
    the ones it found unusable stay off, and the URL fixes stay in place."""
    script = (REPO / 'scripts' / 'install_searxng.sh').read_text(encoding='utf-8')

    def disabled(name):
        block = f"- name: {name}\n    disabled: true"
        return block in script

    def enabled(name):
        return f"- name: {name}\n    disabled: false" in script

    assert enabled('bing') and enabled('yahoo'), 'responsive engines must be on'
    for bad in ('brave', 'duckduckgo', 'google cse', 'qwant'):
        assert disabled(bad), f'{bad} was disabled by probe: redirect links or 403'
    # Without base_url SearXNG builds links with an empty host ('http:///go/…');
    # without general.contact_url wikipedia/wikidata fail to register at all.
    assert 'base_url: http://127.0.0.1:${PORT}/' in script
    assert 'contact_url:' in script
