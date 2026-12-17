"""KoboldCpp on Windows (parity plan section 5, first port). Both shards.

KoboldCpp is the cheapest Windows media backend: upstream ships a single
release binary per platform and the CLI is the same on both. That makes it the
test case for the pattern every later single-binary backend will follow - three
names have to agree (the installer's asset, the installed tell, the launch
command) and a mistake in any one of them shows up here instead of on a user's
box as "Installed: no" next to a binary that is sitting right there.

Upstream spellings matter and differ from what you would guess: koboldcpp.exe /
koboldcpp-nocuda.exe (hyphen, not underscore) on Windows.
"""
import os
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

import app as appmod
import installer
import platform_compat as pc


def _kobold_dir(monkeypatch, tmp_path):
    d = tmp_path / 'koboldcpp'
    d.mkdir()
    monkeypatch.setitem(installer.MEDIA_BACKENDS['koboldcpp'], 'dir', str(d))
    return d


def test_kind_is_windows_installable():
    # The dashboard hides installer cards outside this tuple, so the card only
    # appears on Windows once a real Windows command exists.
    assert 'koboldcpp' in installer.WIN_INSTALLER_KINDS
    assert installer._windows_job_cmd('koboldcpp', {}, 'install') is not None
    assert installer._windows_job_cmd('koboldcpp', {}, 'uninstall') is not None


def test_windows_job_cmd_points_at_scripts_that_exist():
    for op in ('install', 'uninstall'):
        cmd = installer._windows_job_cmd('koboldcpp', dict(dir='C:/x/koboldcpp'), op)
        script = cmd[-3]
        assert script.endswith(f'{op}_koboldcpp.ps1'), cmd
        assert os.path.isfile(script), script          # a typo here fails on Linux too
        assert cmd[-1] == 'C:/x/koboldcpp'


@pytest.mark.parametrize('windows,cuda,cpu', [
    (False, 'koboldcpp', 'koboldcpp-nocuda'),
    (True, 'koboldcpp.exe', 'koboldcpp-nocuda.exe'),
])
def test_tell_and_launch_agree_on_the_same_name(monkeypatch, tmp_path, windows, cuda, cpu):
    """Detection and the Start command must look at the file the installer wrote."""
    monkeypatch.setattr(pc, 'IS_WINDOWS', windows)
    d = _kobold_dir(monkeypatch, tmp_path)

    assert installer.detect_media_backend('koboldcpp')['installed'] is False

    # CUDA build present: installed, and Start runs it without --usevulkan.
    (d / cuda).write_bytes(b'MZ')
    det = installer.detect_media_backend('koboldcpp')
    assert det['installed'] is True and det['detail'].endswith(cuda)
    built = appmod._media_backend_cmd('koboldcpp', d, 5001, str(d / 'm.gguf'))
    assert built[0][0] == os.fspath(d / cuda)
    assert '--usevulkan' not in built[0]
    assert built[0][-4:] == ['--model', str(d / 'm.gguf'), '--port', '5001'], built[0]

    # Only the CPU/Vulkan build: still installed, and Start adds --usevulkan.
    (d / cuda).unlink()
    (d / cpu).write_bytes(b'MZ')
    assert installer.detect_media_backend('koboldcpp')['installed'] is True
    built = appmod._media_backend_cmd('koboldcpp', d, 5001, str(d / 'm.gguf'))
    assert built[0][0] == os.fspath(d / cpu) and '--usevulkan' in built[0]


def test_process_tell_covers_both_builds():
    # Matching is against the joined cmdline, so the CUDA tell substring also
    # covers 'koboldcpp-nocuda.exe'; the point of the test is that nobody
    # re-spells it with an underscore and silently loses the Running chip.
    assert 'koboldcpp' in installer.MEDIA_PROCESS_TELL['koboldcpp']
