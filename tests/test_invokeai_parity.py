"""InvokeAI on Windows (parity plan section 5b-iii). Both shards.

The first *venv-shaped* Windows port, and it corrects a plan-doc assumption:
InvokeAI publishes no GitHub release assets on any platform, so there is nothing
to download -- the Windows job is the same git checkout + venv POSIX builds. What
actually changes is the venv layout (`Scripts/invokeai-web.exe`, not
`bin/invokeai-web`) and the torch stack probe, which globbed only
`lib/python*/site-packages` and would have reported "installed, no stack" on a
Windows venv (`Lib/site-packages`, no version dir).
"""
import os
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

import app as appmod
import installer
import platform_compat as pc


def _invokeai_dir(monkeypatch, tmp_path):
    d = tmp_path / 'invokeai'
    (d / '.venv').mkdir(parents=True)
    monkeypatch.setitem(installer.MEDIA_BACKENDS['invokeai'], 'dir', str(d))
    return d


def test_kind_is_windows_installable():
    assert 'invokeai' in installer.WIN_INSTALLER_KINDS
    assert installer._windows_job_cmd('invokeai', {}, 'install') is not None
    assert installer._windows_job_cmd('invokeai', {}, 'uninstall') is not None


def test_windows_job_cmd_points_at_scripts_that_exist():
    for op in ('install', 'uninstall'):
        cmd = installer._windows_job_cmd('invokeai', dict(dir='C:/x/invokeai'), op)
        script = cmd[-3]
        assert script.endswith(f'{op}_invokeai.ps1'), cmd
        assert os.path.isfile(script), script      # a typo here fails on Linux too
        assert cmd[-1] == 'C:/x/invokeai'


@pytest.mark.parametrize('windows,rel', [
    (False, os.path.join('.venv', 'bin', 'invokeai-web')),
    (True, os.path.join('.venv', 'Scripts', 'invokeai-web.exe')),
])
def test_tell_and_launch_agree_on_the_venv_layout(monkeypatch, tmp_path, windows, rel):
    monkeypatch.setattr(pc, 'IS_WINDOWS', windows)
    d = _invokeai_dir(monkeypatch, tmp_path)
    tell = d / rel
    tell.parent.mkdir(parents=True, exist_ok=True)
    tell.write_bytes(b'MZ')

    det = installer.detect_media_backend('invokeai')
    assert det['installed'] is True and det['detail'].endswith(os.path.basename(rel))

    built = appmod._media_backend_cmd('invokeai', d, 9090, None)
    assert built[0][0] == os.fspath(tell)
    # --root is what keeps the model store inside the managed dir, so uninstall
    # can remove one directory instead of hunting for a second one.
    assert built[0][1:] == ['--root', os.fspath(d), '--host', '127.0.0.1', '--port', '9090'], built[0]


def test_torch_stack_probe_covers_both_venv_layouts(tmp_path):
    """POSIX: lib/python3.12/site-packages. Windows: Lib/site-packages."""
    v = tmp_path / '.venv'
    posix = v / 'lib' / 'python3.12' / 'site-packages' / 'torch'
    posix.mkdir(parents=True)
    (posix / 'version.py').write_text('__version__ = "2.7.1+cu128"\n', encoding='utf-8')
    assert installer._torch_stack(v) == {'vendor': 'nvidia', 'stack': 'CUDA 12.8'}

    v2 = tmp_path / 'win' / '.venv'
    win = v2 / 'Lib' / 'site-packages' / 'torch'
    win.mkdir(parents=True)
    (win / 'version.py').write_text('__version__ = "2.7.1+cpu"\n', encoding='utf-8')
    assert installer._torch_stack(v2) == {'vendor': 'cpu', 'stack': 'CPU build'}


def test_installer_says_what_it_does_not_wire():
    """CPU torch on non-NVIDIA Windows is a decision, not an oversight -- the
    script has to say it, because POSIX wires AMD."""
    src = open(os.path.join(REPO, 'scripts', 'windows', 'install_invokeai.ps1'),
               encoding='utf-8').read()
    assert '--torch-backend=cpu' in src
    assert 'not configured by this Windows installer' in src
    assert 'Scripts\\invokeai-web.exe' in src
