"""Windows Hermes: the install tree lives under %LOCALAPPDATA%, and its Webapp
renderer has to exist before a Chat button can open one.

Found on the Windows test guest at 0.5.617 (route sweep, 2026-12-20): every
other route answered, and `/api/hermes/webapp-link` alone drifted from 400 to
500 once Hermes itself was installed. The body read:

    No webapp link found: ✗ --skip-build was passed but no Webapp renderer
    exists at C:\\Users\\mgrtest\\AppData\\Local\\hermes\\hermes-agent\\apps\\desktop\\dist-webapp

Two separate causes, one class — the code looked in the wrong place, and then
reported the miss as a crash:

1. `_hermes_win_built()` probed `Path.home()/.hermes/...`, which does not exist
   on a real Windows install (the home is %LOCALAPPDATA%\\hermes, per
   `hermes_root()`), so a box with Hermes looked like a box without it.
2. Nothing builds the Webapp renderer on Windows. scripts/install_hermes.sh
   runs `hermes webapp --build-only` on Linux; install.ps1 does not, and the
   route passed `--skip-build` regardless, so the CLI's refusal became a 500.
"""
import json
from pathlib import Path

import installer
import app as backend


def _answered(resp):
    body, code = (resp, resp.status_code) if not isinstance(resp, tuple) else resp
    return code, json.loads(body.get_data())


def _home(tmp_path, monkeypatch):
    """Resolve the Hermes home seam at a fixture root (never Path.home)."""
    monkeypatch.setattr(installer, 'hermes_root', lambda: tmp_path)
    return tmp_path


def test_install_tree_follows_the_home_seam(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    assert installer.hermes_install_tree() == tmp_path / 'hermes-agent'


def test_renderer_found_in_the_localappdata_layout(tmp_path, monkeypatch):
    """A Windows-style home (%LOCALAPPDATA%\\hermes) is a real renderer home."""
    root = _home(tmp_path, monkeypatch)
    renderer = (root / 'hermes-agent' / 'apps' / 'desktop' / 'dist-webapp')
    renderer.mkdir(parents=True)
    (renderer / 'index.html').write_text('<html></html>', encoding='utf-8')
    assert installer.hermes_webapp_renderer() == renderer


def test_renderer_absent_or_empty_is_none(tmp_path, monkeypatch):
    root = _home(tmp_path, monkeypatch)
    assert installer.hermes_webapp_renderer() is None
    # A directory that exists but holds nothing is not a built renderer.
    (root / 'hermes-agent' / 'apps' / 'desktop' / 'dist-webapp').mkdir(parents=True)
    assert installer.hermes_webapp_renderer() is None


def test_windows_desktop_build_is_seen_where_it_actually_lands(tmp_path, monkeypatch):
    root = _home(tmp_path, monkeypatch)
    monkeypatch.setattr(installer, '_hermes_msix_appid', lambda: '')
    assert installer._hermes_win_built() is False
    unpacked = root / 'hermes-agent' / 'apps' / 'desktop' / 'release' / 'win-unpacked'
    unpacked.mkdir(parents=True)
    (unpacked / 'Hermes.exe').write_text('', encoding='utf-8')
    assert installer._hermes_win_built() is True


def test_chat_link_says_build_instead_of_500(monkeypatch):
    """The route must name the state and its fix, and spawn nothing."""
    monkeypatch.setattr(backend.shutil, 'which',
                        lambda name, path=None, **kw: '/usr/bin/hermes'
                        if name == 'hermes' else None)
    monkeypatch.setattr(backend.installer, 'hermes_webapp_renderer', lambda: None)
    runs = []
    monkeypatch.setattr(backend.subprocess, 'run', lambda *a, **k: runs.append(a))
    with backend.app.test_request_context('/api/hermes/webapp-link'):
        code, body = _answered(backend.get_hermes_webapp_link())
    assert code == 503, code
    assert body['needs_build'] is True
    assert 'build-only' in body['message']
    assert runs == [], 'a box with no renderer must not spawn the CLI'


def test_chat_link_still_works_when_the_renderer_exists(monkeypatch):
    monkeypatch.setattr(backend.shutil, 'which',
                        lambda name, path=None, **kw: '/usr/bin/hermes'
                        if name == 'hermes' else None)
    monkeypatch.setattr(backend.installer, 'hermes_webapp_renderer',
                        lambda: Path('/opt/hermes/apps/desktop/dist-webapp'))

    class R:
        stdout = 'http://127.0.0.1:9120/webapp/launch#ticket=abc123\n'
        stderr = ''

    seen = {}

    def run(cmd, *a, **k):
        seen['cmd'] = cmd
        return R()

    monkeypatch.setattr(backend.subprocess, 'run', run)
    with backend.app.test_request_context('/api/hermes/webapp-link'):
        code, body = _answered(backend.get_hermes_webapp_link())
    assert code == 200 and body['success'] is True
    assert body['url'].endswith('launch#ticket=abc123')
    assert seen['cmd'] == ['hermes', 'webapp', '--no-open', '--skip-build']
