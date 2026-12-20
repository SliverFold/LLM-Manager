r"""Where npm-installed CLIs get resolved, on either OS.

The measurement these encode was taken on the Windows test VM (npm 11, node 26,
a shim at %APPDATA%\npm\probe-cli.cmd run from the manager's own venv):
shutil.which finds the .cmd, os.access(X_OK) is True for it, Popen on the full
path works with no 'cmd /c' wrapper, and Popen on the bare name raises
FileNotFoundError (WinError 2) because CreateProcess applies neither PATH nor
PATHEXT to a name without a suffix. So the contract is: hand callers a full
path, and never let them fall back to the bare command.
"""
import json
import os
import stat
import sys

import pytest

import installer
import platform_compat as pc

POSIX_ONLY = pytest.mark.skipif(sys.platform == 'win32',
                                reason='executable-bit semantics do not exist on Windows')


@pytest.fixture
def fake_posix_home(tmp_path, monkeypatch):
    """HOME pointing at a temp tree, with PATH emptied of the real npm bins.

    USERPROFILE is set too because a Windows runner resolves '~' through it, not
    HOME — without that the 'POSIX shape' tests there measured the runner's real
    home and pinned a path that only existed on Linux.
    """
    home = tmp_path / 'home'
    (home / '.npm-global' / 'bin').mkdir(parents=True)
    monkeypatch.setattr(pc, 'IS_WINDOWS', False)
    monkeypatch.delenv('NPM_CONFIG_PREFIX', raising=False)
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('USERPROFILE', str(home))
    monkeypatch.setenv('PATH', str(tmp_path / 'empty-path'))
    return home


@pytest.fixture
def fake_windows_shape(tmp_path, monkeypatch):
    """IS_WINDOWS switched on with APPDATA aimed at a temp tree.

    Nothing here runs Windows exec semantics; it pins the paths the resolver
    would offer there, which is the part that was POSIX-only before.
    """
    appdata = tmp_path / 'AppData' / 'Roaming'
    (appdata / 'npm').mkdir(parents=True)
    monkeypatch.setattr(pc, 'IS_WINDOWS', True)
    monkeypatch.delenv('NPM_CONFIG_PREFIX', raising=False)
    monkeypatch.setenv('APPDATA', str(appdata))
    monkeypatch.setenv('PATH', str(tmp_path / 'empty-path'))
    return appdata


def test_posix_bin_dir_is_the_user_local_npm_prefix(fake_posix_home):
    assert pc.npm_bin_dirs() == [str(fake_posix_home / '.npm-global' / 'bin')]


def test_windows_bin_dir_is_appdata_npm(fake_windows_shape):
    dirs = pc.npm_bin_dirs()
    assert dirs == [str(fake_windows_shape / 'npm')]
    assert not any('.npm-global' in d for d in dirs)


def test_npm_config_prefix_is_honoured_differently_per_os(tmp_path, monkeypatch):
    prefix = tmp_path / 'prefix'
    monkeypatch.delenv('NPM_CONFIG_PREFIX', raising=False)
    monkeypatch.setenv('NPM_CONFIG_PREFIX', str(prefix))
    monkeypatch.setattr(pc, 'IS_WINDOWS', False)
    assert pc.npm_bin_dirs()[0] == str(prefix / 'bin')
    monkeypatch.setattr(pc, 'IS_WINDOWS', True)
    # npm's prefix IS the bin directory on Windows; its parent on POSIX.
    assert pc.npm_bin_dirs()[0] == str(prefix)


def test_global_modules_roots_posix(fake_posix_home):
    roots = pc.npm_global_modules_dirs()
    assert str(fake_posix_home / '.npm-global' / 'lib' / 'node_modules') in roots
    assert '/usr/local/lib/node_modules' in roots


def test_global_modules_roots_windows_shape(fake_windows_shape):
    roots = pc.npm_global_modules_dirs()
    assert roots == [str(fake_windows_shape / 'npm' / 'node_modules')]


def test_cli_path_finds_the_cmd_shim_off_path(fake_windows_shape):
    """The npm global bin is usually on PATH, but detection must not depend on it."""
    shim = fake_windows_shape / 'npm' / 'codex.cmd'
    shim.write_text('@ECHO OFF\r\nECHO codex 0.1.0\r\n')
    got = pc.npm_cli_path('codex')
    assert got == str(shim)
    # A bare name is the shape Popen rejects on Windows; this must never be it.
    assert os.path.isabs(got)


def test_cli_path_prefers_what_path_already_resolves(tmp_path, monkeypatch):
    """PATH wins over the npm directories, and it resolves to the same file on
    either system. The NAME follows the platform (CreateProcess matches only
    suffixes listed in PATHEXT, so a bare extension-less 'opencode' is a
    Linux-only shape there), and the CASE follows the OS: shutil.which echoes
    PATHEXT's own spelling - 'opencode.CMD' here, 'codex.CMD' on the installed
    guest - which executes identically. So pin the file with normcase, never the
    spelling the OS chose to print."""
    bindir = tmp_path / 'bin'
    bindir.mkdir()
    if sys.platform == 'win32':
        real = bindir / 'opencode.cmd'
        real.write_text('@ECHO OFF\r\nECHO hi\r\n')
    else:
        real = bindir / 'opencode'
        real.write_text('#!/bin/sh\necho hi\n')
        real.chmod(0o755)
    monkeypatch.delenv('NPM_CONFIG_PREFIX', raising=False)
    monkeypatch.setenv('PATH', str(bindir))
    got = pc.npm_cli_path('opencode')
    assert got and os.path.normcase(got) == os.path.normcase(str(real))


@POSIX_ONLY
def test_posix_fallback_needs_the_exec_bit(fake_posix_home):
    bindir = fake_posix_home / '.npm-global' / 'bin'
    dead = bindir / 'openclaw'
    dead.write_text('not executable')
    assert pc.npm_cli_path('openclaw') is None
    dead.chmod(dead.stat().st_mode | stat.S_IXUSR)
    assert pc.npm_cli_path('openclaw') == str(dead)


@POSIX_ONLY
def test_detect_npm_harness_finds_a_manager_installed_cli(fake_posix_home):
    """A CLI the manager installed itself (not on PATH) still detects, and its
    version comes from --version."""
    shim = fake_posix_home / '.npm-global' / 'bin' / 'probe-harness'
    shim.write_text('#!/bin/sh\necho probe-harness 1.2.3\n')
    shim.chmod(0o755)
    out = installer._detect_npm_harness('probe-harness-pkg', 'probe-harness')
    assert out['installed'] is True
    assert out['version'] == 'probe-harness 1.2.3'


def test_detect_npm_harness_reports_where_it_lost_the_launcher(fake_posix_home, tmp_path,
                                                               monkeypatch):
    root = tmp_path / 'global-root'
    (root / 'probe-harness-pkg').mkdir(parents=True)
    (root / 'probe-harness-pkg' / 'package.json').write_text(json.dumps({'version': '4.5.6'}))
    monkeypatch.setattr(pc, 'npm_global_modules_dirs', lambda: [str(root)])
    out = installer._detect_npm_harness('probe-harness-pkg', 'probe-harness')
    assert out['installed'] is True
    assert out['version'] == '4.5.6'
    # The detail names the directories that were searched, not one hardcoded path.
    assert 'PATH' in out['detail']
    assert str(fake_posix_home / '.npm-global' / 'bin') in out['detail']
