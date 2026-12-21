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


# ---------------------------------------------------------------------------
# 2026-12-20, Linux: 'the Hermes Chat won't launch from the Manager'. The
# backend user unit started 18 s BEFORE Plasma exported the session env
# (16:44:20 vs graphical-session.target 16:44:38), so the spawned Electron had
# no DISPLAY/WAYLAND_DISPLAY and died at 'Missing X server or $DISPLAY' while
# its output went to DEVNULL — a button that looked like it did nothing, with
# detection still reporting built=true. Three layers, all asserted here: the
# child env is completed from the user manager, its output is kept, and a fast
# exit is explained instead of reported as success.


class _FakeCtl:
    """Stand-in for `systemctl --user show-environment`."""

    def __init__(self, stdout='', returncode=0, raise_exc=None):
        self._out = stdout
        self._rc = returncode
        self._raise = raise_exc

    def __call__(self, cmd, **kw):
        if self._raise:
            raise self._raise
        return type('R', (), {'stdout': self._out, 'returncode': self._rc})


def test_unquote_unit_value():
    assert installer._unquote_unit_value('/run/user/1000/xauth_AaBbCc') == \
        '/run/user/1000/xauth_AaBbCc'
    assert installer._unquote_unit_value('"plain"') == 'plain'
    assert installer._unquote_unit_value('"/run/key with \\$literal"') == \
        '/run/key with $literal'


@pytest.mark.skipif(installer.pc.IS_WINDOWS, reason='POSIX session env')
def test_session_environment_fills_the_display(monkeypatch):
    out = ('DISPLAY=:0\nXAUTHORITY="/run/user/1000/xauth_AaBbCc"\n'
           'WAYLAND_DISPLAY=wayland-1\nSOME_UNRELATED=keep-me-out\n')
    monkeypatch.setattr(installer.subprocess, 'run', _FakeCtl(stdout=out))
    env = installer._session_environment({'PATH': '/usr/bin', 'DISPLAY': ''})
    assert env['DISPLAY'] == ':0'                     # empty counts as missing
    assert env['WAYLAND_DISPLAY'] == 'wayland-1'
    assert env['XAUTHORITY'] == '/run/user/1000/xauth_AaBbCc'
    assert 'SOME_UNRELATED' not in env                # allow-list only


@pytest.mark.skipif(installer.pc.IS_WINDOWS, reason='POSIX session env')
def test_session_environment_never_overrides_never_raises(monkeypatch):
    monkeypatch.setattr(installer.subprocess, 'run', _FakeCtl(stdout='DISPLAY=:9\n'))
    assert installer._session_environment({'DISPLAY': ':3'})['DISPLAY'] == ':3'
    monkeypatch.setattr(installer.subprocess, 'run',
                        _FakeCtl(raise_exc=FileNotFoundError('no systemctl')))
    assert installer._session_environment({'DISPLAY': ':3'}) == {'DISPLAY': ':3'}
    monkeypatch.setattr(installer.subprocess, 'run', _FakeCtl(stdout='', returncode=1))
    assert installer._session_environment({'DISPLAY': ':3'}) == {'DISPLAY': ':3'}


@pytest.mark.skipif(installer.pc.IS_WINDOWS, reason='POSIX session env')
def test_session_environment_asks_nothing_on_windows(monkeypatch):
    monkeypatch.setattr(installer.pc, 'IS_WINDOWS', True)
    asked = []
    monkeypatch.setattr(installer.subprocess, 'run',
                        lambda *a, **k: asked.append(a))
    assert installer._session_environment({'A': '1'}) == {'A': '1'}
    assert not asked


def test_desktop_death_reason_reads_the_real_signatures():
    # A second launch focusing an open window is NOT a failure.
    assert installer._desktop_death_reason(
        '[hermes] another Hermes Desktop instance holds the single-instance '
        'lock; exiting', 0) == ''
    reason = installer._desktop_death_reason(
        '[307844:1220/164617.452136:ERROR:ui/ozone/platform_x11/'
        'ozone_platform_x11.cc:285] Missing X server or $DISPLAY\n'
        '[307844:1220/164617.452357:ERROR:ui/aura/env.cc:200] The platform '
        'failed to initialize.  Exiting.]', 1)
    assert 'display' in reason.lower() and 'vllm-manager-backend' in reason
    assert 'display' in installer._desktop_death_reason(
        'Unable to connect to Wayland display wayland-1', 1).lower()
    assert 'exited at once' in installer._desktop_death_reason(
        'Fontconfig warning: cache generated by a newer version', 3)
    assert installer._desktop_death_reason('', 0) == ''


@pytest.mark.skipif(installer.pc.IS_WINDOWS, reason='POSIX launch path')
def test_launch_hands_the_child_a_display_and_its_own_log(tmp_path, monkeypatch):
    seen = {}

    class _Proc:
        pid = 4242

        def __init__(self):
            self._n = 0

        def poll(self):
            self._n += 1
            if self._n == 1:
                return None
            (tmp_path / 'hermes-desktop-launch.log').write_text(
                'ERROR:ui/ozone/platform_x11/ozone_platform_x11.cc:285] '
                'Missing X server or $DISPLAY\n', encoding='utf-8')
            return 1

    def fake_popen(cmd, **kw):
        seen['cmd'] = cmd
        seen['env'] = kw.get('env')
        seen['stdout'] = kw.get('stdout')
        seen['stderr'] = kw.get('stderr')
        return _Proc()

    monkeypatch.setattr(installer.subprocess, 'Popen', fake_popen)
    monkeypatch.setattr(installer.subprocess, 'run',
                        _FakeCtl(stdout='DISPLAY=:0\nWAYLAND_DISPLAY=wayland-1\n'))
    monkeypatch.setattr(installer, 'LOG_DIR', tmp_path)
    monkeypatch.setattr(installer, 'detect_hermes_desktop',
                        lambda: {'supported': True, 'hermes_bin': '/usr/bin/hermes',
                                 'built': True, 'bundle_install': False,
                                 'desktop_entry': False, 'entry_exec': '',
                                 'running': True})
    pid, err = installer.launch_hermes_desktop()
    assert seen['env'].get('DISPLAY') == ':0'
    assert seen['env'].get('WAYLAND_DISPLAY') == 'wayland-1'
    assert seen['stdout'] is not installer.subprocess.DEVNULL
    assert seen['stderr'] is not installer.subprocess.DEVNULL
    assert pid is None and 'display' in (err or '').lower()
