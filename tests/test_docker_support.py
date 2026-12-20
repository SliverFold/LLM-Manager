"""Docker: detection on both shards, and an install path on both.

Docker used to be a prerequisite the Manager could only report. The probe also
answered four different situations with one sentence ('docker client present,
daemon not reachable'), and on Windows a PATH-only lookup called a real Docker
Desktop install 'docker not found' because the CLI only reaches PATH after the
desktop app has run once. These tests hold the distinction and the resolution.
"""
import os
import subprocess
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

import platform_compat as pc
import installer


def _fake_docker(tmp_path, body):
    """A docker CLI that prints/exits as the body says, on a PATH of its own."""
    script = tmp_path / 'docker'
    script.write_text('#!/bin/sh\n' + body + '\n')
    script.chmod(0o755)
    return script


def test_docker_cli_path_finds_the_desktop_folder(tmp_path, monkeypatch):
    """Windows: docker.exe in Docker Desktop's own folder, PATH without it.

    The install exists; a shutil.which-only probe reports it missing, which is how
    the Paiton card ended up showing a red Docker badge on a machine running
    Docker."""
    bin_dir = tmp_path / 'pf' / 'Docker' / 'Docker' / 'resources' / 'bin'
    bin_dir.mkdir(parents=True)
    exe = bin_dir / 'docker.exe'
    exe.write_text('')
    monkeypatch.setattr(pc, 'IS_WINDOWS', True)
    monkeypatch.setenv('PROGRAMFILES', str(tmp_path / 'pf'))
    monkeypatch.setenv('PATH', str(tmp_path))          # nothing resolvable
    assert pc.docker_cli_path() == str(exe)


def test_docker_cli_path_is_none_when_there_is_really_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(pc, 'IS_WINDOWS', True)
    monkeypatch.setenv('PROGRAMFILES', str(tmp_path / 'nope'))
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path / 'nope'))
    monkeypatch.delenv('PROGRAMFILES(X86)', raising=False)
    monkeypatch.setenv('PATH', str(tmp_path))
    assert pc.docker_cli_path() is None


def test_ensure_docker_on_path_fixes_the_process_once(tmp_path, monkeypatch):
    """The by-name docker calls (loaders, service control, ~40 sites) get one fix
    at import instead of a resolver at every call site."""
    bin_dir = tmp_path / 'pf' / 'Docker' / 'Docker' / 'resources' / 'bin'
    bin_dir.mkdir(parents=True)
    (bin_dir / 'docker.exe').write_text('')
    monkeypatch.setattr(pc, 'IS_WINDOWS', True)
    monkeypatch.setenv('PROGRAMFILES', str(tmp_path / 'pf'))
    monkeypatch.setenv('PATH', '')
    assert pc.ensure_docker_on_path() == str(bin_dir)
    assert os.environ['PATH'].endswith(os.pathsep + str(bin_dir))
    # Second call: the folder is already on PATH, so it is not appended again
    # (here which() still cannot see docker.exe, which is exactly the case the
    # PATH check -- not which() -- has to catch).
    assert pc.ensure_docker_on_path() == ''
    assert os.environ['PATH'].count(str(bin_dir)) == 1


def test_ensure_docker_on_path_leaves_posix_alone(tmp_path, monkeypatch):
    """Linux must stay byte-identical: the package manager puts docker on PATH."""
    before = os.environ['PATH']
    monkeypatch.setattr(pc, 'IS_WINDOWS', False)
    assert pc.ensure_docker_on_path() == ''
    assert pc.docker_bin_dirs() == []
    assert os.environ['PATH'] == before


@pytest.mark.skipif(pc.IS_WINDOWS, reason='the stand-in CLI is a POSIX script')
def test_detect_docker_names_each_state(tmp_path, monkeypatch):
    """Four states, four sentences: the fix differs for each, and the install
    button is only offered where an install is the fix.

    POSIX-only because the stand-in CLI is a POSIX script: Windows PATH resolution
    (PATHEXT, a .cmd shim CreateProcess will not launch by name) is a shell problem,
    not the state machine under test. The Windows 'nothing installed' sentence has
    its own test below, and the Windows state script is executed there.
    """
    monkeypatch.setenv('PATH', str(tmp_path))
    out = installer.detect_docker()
    assert out == {'installed': False, 'running': False, 'cli': '',
                   'detail': 'docker not found'}

    _fake_docker(tmp_path, "echo 'Cannot connect to the Docker daemon at unix:///var/run/docker.sock.' >&2; exit 1")
    monkeypatch.setenv('PATH', str(tmp_path))
    out = installer.detect_docker()
    assert out['installed'] is True and out['running'] is False
    assert 'no daemon answering' in out['detail']

    _fake_docker(tmp_path, "echo 'permission denied while trying to connect to the Docker daemon socket' >&2; exit 1")
    out = installer.detect_docker()
    assert out['running'] is False
    assert 'docker group' in out['detail']

    _fake_docker(tmp_path, "echo 29.10.2")
    out = installer.detect_docker()
    assert out['installed'] and out['running']
    assert out['detail'] == 'server 29.10.2'
    assert out['cli'] == str(tmp_path / 'docker')


def test_detect_docker_says_desktop_when_windows_sees_nothing(tmp_path, monkeypatch):
    """'docker not found' is not the sentence a Windows user needs; they need to
    know Docker Desktop is the thing that is missing."""
    monkeypatch.setattr(pc, 'IS_WINDOWS', True)
    monkeypatch.setenv('PROGRAMFILES', str(tmp_path / 'nope'))
    monkeypatch.delenv('PROGRAMFILES(X86)', raising=False)
    monkeypatch.delenv('LOCALAPPDATA', raising=False)
    monkeypatch.setenv('PATH', str(tmp_path))
    out = installer.detect_docker()
    assert out['installed'] is False
    assert 'Docker Desktop' in out['detail']


def test_docker_is_installable_on_both_shards():
    """Both halves of the wiring: the job builder names a script that exists and
    parses, and Windows no longer refuses the kind."""
    assert 'docker' in installer.WIN_INSTALLER_KINDS
    assert installer.windows_install_note('docker') == ''
    cmd = installer._build_install_cmd('docker', {})
    assert any(str(c).endswith('install_docker.sh') or str(c).endswith('install_docker.ps1')
               for c in cmd), cmd
    script = os.path.join(REPO, 'scripts', 'install_docker.sh')
    assert os.path.isfile(script) and os.access(script, os.X_OK)
    # A bash syntax check belongs to the shard that runs the script. On Windows the
    # same file is only ever read by a human (or by WSL/Git Bash), so what matters
    # there is that the bytes survived checkout: a CRLF install_docker.sh fails at
    # its first 'do' inside WSL, with a message that names no line anyone wrote.
    with open(script, 'rb') as fh:
        assert b'\r\n' not in fh.read(), 'install_docker.sh has CRLF line endings'
    if not pc.IS_WINDOWS:
        assert subprocess.run(['bash', '-n', script]).returncode == 0
    assert os.path.isfile(os.path.join(REPO, 'scripts', 'windows', 'install_docker.ps1'))


@pytest.mark.skipif(not pc.IS_WINDOWS, reason='Windows only')
def test_windows_job_cmd_points_at_the_docker_script():
    cmd = installer._windows_job_cmd('docker', {}, 'install')
    assert cmd and cmd[0] and cmd[-1].endswith('install_docker.ps1')
    assert '-Uninstall' not in cmd
    assert '-Uninstall' in installer._windows_job_cmd('docker', {}, 'uninstall')


@pytest.mark.skipif(pc.IS_WINDOWS, reason='runs the Linux shard script')
def test_docker_check_job_changes_nothing_and_reports(tmp_path):
    """--check is the safe half of the script: it prints the state a user can read
    (cli, daemon, service, group) and writes nothing.

    The Linux shard only. Under Git Bash on Windows this script looks for a package
    manager, finds none, and its advice calls wsl.exe, which answers about
    distributions instead. The Windows half of --check is executed for real in the
    test below.
    """
    log = tmp_path / 'out.txt'
    r = subprocess.run(['bash', os.path.join(REPO, 'scripts', 'install_docker.sh'), '--check'],
                       capture_output=True, text=True, timeout=120)
    log.write_text(r.stdout + r.stderr)
    assert r.returncode == 0, log.read_text()
    assert 'Docker state' in r.stdout
    for token in ('cli:', 'daemon:', 'group:'):
        assert token in r.stdout


@pytest.mark.skipif(not pc.IS_WINDOWS, reason='runs the PowerShell script')
def test_check_mode_reports_state_without_probe_noise():
    """The guest run of this script put its own diagnosis inside PowerShell's
    ErrorRecord decoration ('+ CategoryInfo : NotSpecified ...'), which is how a
    readable 'WSL2 is not installed' became three lines nobody can act on."""
    r = subprocess.run(['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass',
                        '-File', os.path.join(REPO, 'scripts', 'windows', 'install_docker.ps1'),
                        '-Check'],
                       capture_output=True, text=True, timeout=300)
    out = r.stdout
    assert r.returncode == 0, out + r.stderr
    for line in ('== Docker state ==', 'cli:', 'engine:', 'prereq: OS build', 'prereq: wsl (rc='):
        assert line in out, f'{line!r} missing from: {out}'
    # The last line of the state block follows the engine, and so must the test.
    # GitHub's windows-latest runner ships Docker Desktop with an answering engine,
    # where the script correctly says 'nothing to do' and plans nothing; the test
    # guest has no Docker at all, where 'would run:' is the point. Asserting the
    # plan unconditionally failed on a machine the script was reading correctly.
    if 'engine: not reachable' in out:
        assert 'would run:' in out, f'no engine, so where is the plan? {out}'
    else:
        assert 'nothing to do.' in out, f'engine answered, so where is the no-op? {out}'
    assert 'CategoryInfo' not in out and 'NativeCommandError' not in out
    # wsl.exe answers in UTF-16LE, which PS 5.1 decodes with a NUL between every
    # character: invisible on screen, garbage in the job log the card renders.
    assert '\x00' not in out, 'a native probe leaked UTF-16 NULs into the output'


def test_route_exists_for_the_dashboard_button():
    """The card's Install button posts to /api/installer/docker and startInstall
    builds that path from the kind, so the route name is the contract."""
    import app as app_mod
    rules = [r.rule for r in app_mod.app.url_map.iter_rules()]
    assert '/api/installer/docker' in rules


def test_dashboard_offers_the_install_and_the_reason():
    src = open(os.path.join(REPO, 'frontend', 'components', 'dashboard',
                            'installer-section.tsx'), encoding='utf-8').read()
    assert 'function DockerGate' in src
    assert src.count('<DockerGate ') >= 2, 'Paiton and Strata both need the gate'
    assert "startInstall('docker')" in src
    i18n = open(os.path.join(REPO, 'frontend', 'lib', 'i18n.tsx'), encoding='utf-8').read()
    for key in ('inst.dockerInstall', 'inst.dockerInstalling'):
        assert i18n.count(f"'{key}'") == 10, f'{key} missing in some locale'
