"""LocalAI on Windows (parity plan section 5, second single-binary port). Both shards.

Same shape as KoboldCpp: one release binary, the same CLI on both platforms, and
three names that must agree — the asset the installer downloads, the file
detection checks, the binary Start execs. LocalAI adds two wrinkles worth
pinning:

  - upstream is **mudler/LocalAI**, not LocalAI/LocalAI (that repo 404s, and the
    POSIX installer already resolves mudler/), and its Windows asset name is
    derived from the tag: local-ai-<tag>-windows-amd64.exe. Nothing installs,
    and nothing breaks, if someone pins a version string.
  - the version is read from a file the installer writes, never by running the
    binary. Running a 200 MB Go binary on every status poll to print --version
    is waste at best and a wedged status route if the child hangs.
"""
import os
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

import app as appmod
import installer
import platform_compat as pc


def _localai_dir(monkeypatch, tmp_path):
    d = tmp_path / 'localai'
    d.mkdir()
    monkeypatch.setitem(installer.MEDIA_BACKENDS['localai'], 'dir', str(d))
    return d


def test_kind_is_windows_installable():
    assert 'localai' in installer.WIN_INSTALLER_KINDS
    assert installer._windows_job_cmd('localai', {}, 'install') is not None
    assert installer._windows_job_cmd('localai', {}, 'uninstall') is not None


def test_windows_job_cmd_points_at_scripts_that_exist():
    for op in ('install', 'uninstall'):
        cmd = installer._windows_job_cmd('localai', dict(dir='C:/x/localai'), op)
        script = cmd[-3]
        assert script.endswith(f'{op}_localai.ps1'), cmd
        assert os.path.isfile(script), script      # a typo here fails on Linux too
        assert cmd[-1] == 'C:/x/localai'


@pytest.mark.parametrize('windows,exe', [(False, 'local-ai'), (True, 'local-ai.exe')])
def test_tell_launch_and_harness_agree_on_one_name(monkeypatch, tmp_path, windows, exe):
    monkeypatch.setattr(pc, 'IS_WINDOWS', windows)
    d = _localai_dir(monkeypatch, tmp_path)

    assert installer.detect_media_backend('localai')['installed'] is False

    f = d / exe
    f.write_bytes(b'MZ')
    os.chmod(f, 0o755)          # _harness_bin checks X_OK

    det = installer.detect_media_backend('localai')
    assert det['installed'] is True and det['detail'].endswith(exe)

    built = appmod._media_backend_cmd('localai', d, 8081, None)
    assert built[0] == [os.fspath(d / exe), '--address', '127.0.0.1:8081'], built[0]
    assert built[1] == os.fspath(d)
    assert built[2].get('LOCALAI_MODULES') == 'all'

    assert appmod._harness_bin('localai') == os.path.join(os.fspath(d), exe)


@pytest.mark.parametrize('windows', [False, True])
def test_windows_version_comes_from_the_stamp_not_from_running_it(monkeypatch, tmp_path, windows):
    monkeypatch.setattr(pc, 'IS_WINDOWS', windows)
    d = _localai_dir(monkeypatch, tmp_path)
    (d / ('local-ai.exe' if windows else 'local-ai')).write_bytes(b'MZ')
    (d / 'local-ai.version').write_text('v5.2.0', encoding='utf-8')

    det = installer.detect_media_backend('localai')
    assert det['installed'] is True
    # POSIX keeps its existing behaviour (no version for this slug); Windows
    # reads the tag the installer recorded.
    assert det['version'] == ('v5.2.0' if windows else None)


def test_no_pinned_localai_version_in_the_installer():
    """The asset name must follow the resolved tag, so an update cannot install
    a stale build while reporting the latest release."""
    src = open(os.path.join(REPO, 'scripts', 'windows', 'install_localai.ps1'),
               encoding='utf-8').read()
    assert 'local-ai-$($rel.tag_name)-windows-amd64.exe' in src
    assert 'mudler/LocalAI' in src
    assert 'checksum' in src.lower()
