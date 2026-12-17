"""llamafile on Windows (parity plan section 5b-ii). Both shards.

The interesting part of this port is that the GitHub asset is the SAME FILE
POSIX downloads. llamafile is a Cosmopolitan/APE polyglot: the identical bytes
carry an MZ header that Windows runs natively (upstream: "rename the file by
adding '.exe' on the end"), and the fat build bundles ggml-cuda.dll and
ggml-vulkan.dll for x86_64 Windows, so unlike KoboldCpp there is no CUDA-vs-CPU
asset choice to get wrong. It also inverts the Manager's own framing: the
backend is flagged `experimental` because of a LINUX problem (no binfmt APE
handler, so the kernel hands the binary to Wine), not a Windows one.
"""
import os
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

import app as appmod
import installer
import platform_compat as pc


def _llamafile_dir(monkeypatch, tmp_path):
    d = tmp_path / 'llamafile'
    d.mkdir()
    monkeypatch.setitem(installer.MEDIA_BACKENDS['llamafile'], 'dir', str(d))
    return d


def test_kind_is_windows_installable():
    assert 'llamafile' in installer.WIN_INSTALLER_KINDS
    assert installer._windows_job_cmd('llamafile', {}, 'install') is not None
    assert installer._windows_job_cmd('llamafile', {}, 'uninstall') is not None


def test_windows_job_cmd_points_at_scripts_that_exist():
    for op in ('install', 'uninstall'):
        cmd = installer._windows_job_cmd('llamafile', dict(dir='C:/x/llamafile'), op)
        script = cmd[-3]
        assert script.endswith(f'{op}_llamafile.ps1'), cmd
        assert os.path.isfile(script), script      # a typo here fails on Linux too
        assert cmd[-1] == 'C:/x/llamafile'


@pytest.mark.parametrize('windows,exe', [(False, 'llamafile'), (True, 'llamafile.exe')])
def test_tell_and_launch_agree_on_one_name(monkeypatch, tmp_path, windows, exe):
    monkeypatch.setattr(pc, 'IS_WINDOWS', windows)
    d = _llamafile_dir(monkeypatch, tmp_path)

    assert installer.detect_media_backend('llamafile')['installed'] is False

    (d / exe).write_bytes(b'MZ')
    det = installer.detect_media_backend('llamafile')
    assert det['installed'] is True and det['detail'].endswith(exe)

    built = appmod._media_backend_cmd('llamafile', d, 8090, str(d / 'm.gguf'))
    assert built[0][0] == os.fspath(d / exe)
    # llama.cpp: -p is the PROMPT. Port must be --port (real burn from a launch).
    assert built[0][1:] == ['-m', str(d / 'm.gguf'), '--port', '8090',
                            '-ngl', '999', '--host', '127.0.0.1'], built[0]


def test_installer_uses_the_posix_asset_renamed_not_an_exe_asset():
    """There is no llamafile-<tag>-windows-amd64.exe upstream; the asset is the
    APE binary, and the rename happens on our side."""
    src = open(os.path.join(REPO, 'scripts', 'windows', 'install_llamafile.ps1'),
               encoding='utf-8').read()
    assert '$asset = "llamafile-$($rel.tag_name)"' in src
    assert 'windows' not in src.split('$asset =')[1].split('\n')[0]
    assert "'llamafile.exe'" in src
    # No upstream checksums asset: the script must say so rather than imply a hash.
    assert 'no checksums asset' in src.lower()
