"""A restart nobody checked is not a restart.

Observed on the Windows guest: ``/api/updater/rollback`` moved HEAD
(``9cccc4c -> ed651e6``), answered "Rolled back — the UI is reloading.", and the
process listening on :9000 was the same pid 60 seconds later. The restart arm was
``Popen(..., stdout=DEVNULL, stderr=DEVNULL)`` inside ``try/except: pass``, so a
restart command that died immediately -- wrong script path, no ``.venv`` beside
the checkout, unknown systemd unit -- was indistinguishable from one that worked,
and the message asserted the optimistic reading either way.

The backend cannot watch its own replacement, so the honest contract is: issue
the restart detached, wait briefly, and report which of the two happened. These
tests pin both arms plus the wording that used to lie.
"""
import subprocess
import sys

import pytest

import app as appmod
from app import app as flask_app


def _git(cwd, *args):
    return subprocess.run(['git'] + list(args), cwd=str(cwd),
                          capture_output=True, text=True, check=True).stdout.strip()


def _dies_at_once(argv_exit, argv_text=None):
    """A child that exits now, optionally writing its reason where the caller
    sends the restart log. The interpreter is the child, never `sh`: on
    windows-latest `sh` only exists through Git's bin, and creating that process
    on a loaded runner can take longer than RESTART_CONFIRM_SECS, which is how
    this file went red on a tag run while the same commit passed on main."""
    code = "import sys; "
    if argv_text:
        code += "sys.stderr.write(%r); " % (argv_text + "\n")
    code += "sys.exit(%d)" % argv_exit
    return code


def _restart_dies_at_once(component='backend', delay=1, log_file=None):
    """Stands in for pc.restart_manager_windows: a child that fails immediately
    and writes its reason to log_file, which is what a missing script or a
    checkout with no .venv beside it looks like on a Windows install."""
    fh = open(log_file, 'w', encoding='utf-8') if log_file else subprocess.DEVNULL
    return subprocess.Popen([sys.executable, '-c',
                             _dies_at_once(4, 'manager.ps1: no .venv next to this checkout')],
                            stdout=fh, stderr=subprocess.STDOUT)


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    """Throwaway two-commit checkout with one tracked config file, so the
    rollback route can be driven for real without touching this repo."""
    repo = tmp_path / 'repo'
    (repo / 'config').mkdir(parents=True)
    (repo / 'frontend').mkdir()
    (repo / 'VERSION').write_text('0.5.0\n2026-01-01\n')
    (repo / 'config' / 'platform.json').write_text('{"base": true}\n')
    (repo / 'a.txt').write_text('one\n')
    _git(repo, 'init', '-q', '-b', 'main')
    _git(repo, 'config', 'user.email', 'probe@example.com')
    _git(repo, 'config', 'user.name', 'probe')
    _git(repo, 'add', '-A')
    _git(repo, 'commit', '-qm', 'first')
    old_sha = _git(repo, 'rev-parse', 'HEAD')
    (repo / 'a.txt').write_text('two\n')
    _git(repo, 'add', '-A')
    _git(repo, 'commit', '-qm', 'second')

    monkeypatch.setattr(appmod, 'REPO_DIR', repo)
    monkeypatch.setattr(appmod, 'CONFIG_DIR', repo / 'config')
    monkeypatch.setattr(appmod, 'UPDATE_HISTORY_FILE', repo / 'config' / 'update_history.json')
    monkeypatch.setattr(appmod, 'VERSION_FILE', repo / 'VERSION')
    # A unit that cannot exist: the restart must fail fast, visibly, here rather
    # than bounce whatever is running the tests.
    monkeypatch.setattr(appmod, '_unit_names', lambda *a, **k: ('probe-nonexistent.service',))
    monkeypatch.setattr(appmod, '_prune_stack_backups', lambda *a, **k: None)
    # Wide on purpose: the loop returns the moment the child exits, so the only
    # cost is one poll, while a 1 s window loses to process-creation latency on
    # a loaded windows-latest runner.
    monkeypatch.setattr(appmod, 'RESTART_CONFIRM_SECS', 10.0)
    (repo / 'config' / 'update_history.json').write_text(
        '[{"sha": "%s", "version": "0.4.9", "date": "2026-01-01T00:00:00"}]' % old_sha)
    if appmod.pc.IS_WINDOWS:
        # A nonexistent systemd unit is not a Windows failure mode, and the route
        # would call the real restart helper there. Stand in with a child that
        # dies at once with output: same contract, the platform's own shape.
        monkeypatch.setattr(appmod.pc, 'restart_manager_windows', _restart_dies_at_once)
        (repo / 'frontend' / 'build.ps1').write_text('exit 0\n')
    else:
        (repo / 'frontend' / 'build.sh').write_text('#!/bin/sh\nexit 0\n')
    return {'repo': repo, 'old_sha': old_sha, 'client': flask_app.test_client()}


def test_a_fast_restart_failure_is_reported_not_swallowed(monkeypatch, tmp_path):
    """Windows shape: manager.ps1 dies at once (missing venv beside the
    checkout). The detail must reach the caller with its exit code and output."""
    monkeypatch.setattr(appmod.pc, 'IS_WINDOWS', True)
    monkeypatch.setattr(appmod, 'CONFIG_DIR', tmp_path)
    monkeypatch.setattr(appmod, 'RESTART_CONFIRM_SECS', 10.0)

    def fake_restart(component='backend', delay=1, log_file=None):
        """Mirrors restart_manager_windows: the child's output goes to log_file."""
        fh = open(log_file, 'w', encoding='utf-8') if log_file else subprocess.DEVNULL
        return subprocess.Popen(
            [sys.executable, '-c', _dies_at_once(4, 'no .venv next to this checkout')],
            stdout=fh, stderr=subprocess.STDOUT)

    monkeypatch.setattr(appmod.pc, 'restart_manager_windows', fake_restart)
    out = appmod._request_backend_restart()
    assert out['failed'] is True and out['requested'] is False
    assert 'exit 4' in out['detail']
    assert 'no .venv next to this checkout' in out['detail']
    assert 'manager.ps1' in out['command']
    assert 'BACKEND RESTART FAILED' in appmod._restart_warning('Rolled back.', out)


def test_a_restart_that_fails_silently_still_says_so(monkeypatch, tmp_path):
    """An exit code with no output must not read like a reason."""
    monkeypatch.setattr(appmod.pc, 'IS_WINDOWS', True)
    monkeypatch.setattr(appmod, 'CONFIG_DIR', tmp_path)
    monkeypatch.setattr(appmod, 'RESTART_CONFIRM_SECS', 10.0)
    monkeypatch.setattr(appmod.pc, 'restart_manager_windows',
                        lambda *a, **k: subprocess.Popen(
                            [sys.executable, '-c', _dies_at_once(7)]))
    out = appmod._request_backend_restart()
    assert out['failed'] is True
    assert out['detail'] == 'exit 7 (no output captured)'


def test_a_restart_helper_that_returns_nothing_is_a_failure(monkeypatch, tmp_path):
    """The old signature returned None; a caller that gets that must not report
    a restart."""
    monkeypatch.setattr(appmod.pc, 'IS_WINDOWS', True)
    monkeypatch.setattr(appmod, 'CONFIG_DIR', tmp_path)
    monkeypatch.setattr(appmod.pc, 'restart_manager_windows', lambda *a, **k: None)
    out = appmod._request_backend_restart()
    assert out['failed'] is True and 'no process' in out['detail']


def test_a_cleanly_finished_restart_is_called_confirmed(monkeypatch, tmp_path):
    monkeypatch.setattr(appmod.pc, 'IS_WINDOWS', True)
    monkeypatch.setattr(appmod, 'CONFIG_DIR', tmp_path)
    monkeypatch.setattr(appmod, 'RESTART_CONFIRM_SECS', 10.0)
    monkeypatch.setattr(appmod.pc, 'restart_manager_windows',
                        lambda *a, **k: subprocess.Popen([sys.executable, '-c', _dies_at_once(0)]))
    out = appmod._request_backend_restart()
    assert out['failed'] is False and out['requested'] is True
    assert 'cleanly' in out['detail']


def test_a_still_running_restart_is_only_claimed_as_issued(monkeypatch, tmp_path):
    """The real Windows case: the script sleeps, then kills us. We can never see
    the end, so it must be reported as issued-but-unconfirmed, not as done."""
    monkeypatch.setattr(appmod.pc, 'IS_WINDOWS', True)
    monkeypatch.setattr(appmod, 'CONFIG_DIR', tmp_path)
    monkeypatch.setattr(appmod, 'RESTART_CONFIRM_SECS', 0.6)
    proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
    monkeypatch.setattr(appmod.pc, 'restart_manager_windows', lambda *a, **k: proc)
    try:
        out = appmod._request_backend_restart()
    finally:
        proc.kill()
    assert out['failed'] is False and out['requested'] is True
    assert 'not confirmed' in out['detail']


def test_rollback_does_not_promise_a_reload_it_did_not_do(checkout):
    repo, old_sha, client = checkout['repo'], checkout['old_sha'], checkout['client']
    r = client.post('/api/updater/rollback')
    assert r.status_code == 200, r.get_data(as_text=True)
    body = r.get_json()

    # The git half really happened...
    assert _git(repo, 'rev-parse', 'HEAD') == old_sha
    assert body['to_commit'] == old_sha[:8]
    # ...and the payload now says the service half did not.
    assert body['restart']['failed'] is True
    assert 'BACKEND RESTART FAILED' in body['message']
    # The POSIX arm names the unit it could not find; the Windows arm names the
    # helper it could not get running, carrying that child's exit code.
    expected = 'manager.ps1' if appmod.pc.IS_WINDOWS else 'probe-nonexistent.service'
    assert expected in body['message']
    if appmod.pc.IS_WINDOWS:
        assert 'exit 4' in body['restart']['detail']
    assert (repo / 'config' / 'last_restart.log').exists()
