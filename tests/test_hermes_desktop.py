# Hermes Desktop detect/build/launch tests (0.5.532). CI shards have no Hermes
# Desktop, so deterministic coverage = the pure parsers plus wired paths with
# detection stubbed. Never start a real build or spawn a window in tests.
import installer
import app as appmod
import pytest


def test_parse_entry_exec():
    txt = ("[Desktop Entry]\nName=Hermes\n"
           "Exec=/home/u/.local/bin/hermes desktop --skip-build\nIcon=hermes\n")
    assert installer._parse_entry_exec(txt) == '/home/u/.local/bin/hermes desktop --skip-build'
    assert installer._parse_entry_exec('[Desktop Entry]\nName=X') == ''
    assert installer._parse_entry_exec('') == ''


def test_match_running():
    assert installer._match_running(['/bin/sh -c hermes desktop --skip-build'])
    assert installer._match_running(['node /x/apps/desktop/dist/electron-main.mjs'])
    assert installer._match_running(['hermes-desktop --flag'])
    assert installer._match_running(
        ['/home/u/.hermes/hermes-agent/apps/desktop/release/linux-unpacked'
         '/Hermes --disable-setuid-sandbox'])
    assert not installer._match_running(['ps -eo args', 'hermes gateway start',
                                         'Hermes Helper', ''])


def test_status_endpoint_shape():
    r = appmod.app.test_client().get('/api/hermes/desktop')
    assert r.status_code == 200
    j = r.get_json()
    assert j['success'] is True
    for k in ('supported', 'hermes_bin', 'built', 'bundle_install',
              'desktop_entry', 'entry_exec', 'running'):
        assert k in j
    # a machine with no Hermes CLI must say so rather than guess
    if j['hermes_bin'] is None:
        assert j['built'] is False and j['running'] is False


def test_launch_refused_without_cli(monkeypatch):
    monkeypatch.setattr(
        installer, 'detect_hermes_desktop',
        lambda: {'supported': True, 'hermes_bin': None, 'built': False,
                 'bundle_install': False, 'desktop_entry': False,
                 'entry_exec': '', 'running': False})
    r = appmod.app.test_client().post('/api/hermes/desktop/launch')
    assert r.status_code == 409
    assert r.get_json()['message']


def test_launch_refused_when_not_built(monkeypatch):
    if installer.pc.IS_WINDOWS:
        # Windows launches Hermes Desktop for real (0.5.562): with no package
        # registered and no CLI, the refusal points at the actual installers
        # instead of the old "POSIX-only" shrug.
        monkeypatch.setattr(installer, '_hermes_msix_appid', lambda: '')
        monkeypatch.setattr(installer, '_hermes_bin', lambda: None)
        must_say = ('Microsoft Store', 'install.ps1')
    else:
        monkeypatch.setattr(
            installer, 'detect_hermes_desktop',
            lambda: {'supported': True, 'hermes_bin': '/usr/bin/hermes', 'built': False,
                     'bundle_install': False, 'desktop_entry': False,
                     'entry_exec': '', 'running': False})
        must_say = ('Build',)
    r = appmod.app.test_client().post('/api/hermes/desktop/launch')
    assert r.status_code == 409
    msg = r.get_json()['message']
    assert 'POSIX-only' not in msg
    for needle in must_say:
        assert needle in msg


@pytest.mark.skipif(installer.pc.IS_WINDOWS, reason='POSIX command builder')
def test_build_job_cmd_uses_cli(monkeypatch):
    monkeypatch.setattr(installer, '_hermes_bin', lambda: '/usr/bin/hermes')
    assert installer._build_install_cmd('hermes-desktop', {}) == \
        ['/usr/bin/hermes', 'desktop', '--build-only']
    monkeypatch.setattr(installer, '_hermes_bin', lambda: None)
    assert installer._build_install_cmd('hermes-desktop', {}) is None
