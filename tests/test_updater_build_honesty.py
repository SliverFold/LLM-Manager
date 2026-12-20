"""The updater must not call a failed dashboard build a success.

Observed on a Windows git checkout with no ``frontend\\node_modules``:
``/api/updater/apply`` fast-forwarded the code, ``frontend/build.ps1`` died with
"Could not find the Next.js package", and the route answered "Update applied —
the UI is reloading." because the build ran in a ``try`` that only caught
exceptions — the exit code was read by nobody. The rollback route had the same
shape. The user is left with a backend on one commit and a stale (or blank)
dashboard from another, plus a success toast.

These tests drive the real routes against a throwaway git checkout and a stubbed
build whose exit code is the variable, so both arms are pinned.
"""
import subprocess
import tarfile
from pathlib import Path

import pytest

import app as appmod
from app import app as flask_app


def _git(cwd, *args):
    return subprocess.run(['git'] + list(args), cwd=str(cwd),
                          capture_output=True, text=True, check=True).stdout.strip()


def _stub_build(repo, rc):
    """Put a fake build script in the checkout: whichever one THIS platform runs
    (pc.run_script takes frontend\\build.ps1 on Windows, bash takes build.sh on
    Linux), exit code chosen by the test. Writing only build.sh on a Windows
    runner left build.ps1 missing, so the rc=0 arm also read as a failed build
    and the stub's own output never reached the message."""
    fe = repo / 'frontend'
    fe.mkdir(exist_ok=True)
    if appmod.pc.IS_WINDOWS:
        (fe / 'build.ps1').write_text("Write-Output 'next build says hello'\nexit %d\n" % rc)
    else:
        (fe / 'build.sh').write_text(f'#!/bin/sh\necho "next build says hello"\nexit {rc}\n')


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    """A real two-commit git checkout with one tracked config file."""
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
    # Never restart the services this test process belongs to, and never let the
    # backup pruner walk the real config/backups of the machine running tests.
    monkeypatch.setattr(appmod, '_unit_names', lambda *a, **k: ('probe-nonexistent.service',))
    monkeypatch.setattr(appmod, '_prune_stack_backups', lambda *a, **k: None)
    monkeypatch.setattr(appmod.pc, 'restart_manager_windows', lambda *a, **k: None)

    # Snapshot arm: a real tar whose member names are relative to the repo,
    # which is what the route's restore step extracts from.
    snap = tmp_path / 'snap.tar.gz'

    def fake_backup(tag='manual'):
        with tarfile.open(snap, 'w:gz') as tf:
            tf.add(str(repo / 'config' / 'platform.json'), arcname='config/platform.json')
        return snap

    monkeypatch.setattr(appmod, 'make_stack_backup', fake_backup)
    (repo / 'config' / 'update_history.json').write_text(
        '[{"sha": "%s", "version": "0.4.9", "date": "2026-01-01T00:00:00"}]' % old_sha)
    return {'repo': repo, 'old_sha': old_sha, 'client': flask_app.test_client()}


@pytest.mark.parametrize('build_rc,expect_failed', [(0, False), (1, True)])
def test_rollback_reports_a_failed_dashboard_build(checkout, monkeypatch, build_rc, expect_failed):
    repo, old_sha, client = checkout['repo'], checkout['old_sha'], checkout['client']
    # Dirt we expect the rollback to behave differently about: a change to
    # tracked code is reverted, a change to tracked settings is kept (restored
    # from the snapshot the route takes first).
    (repo / 'a.txt').write_text('probe-dirty-code\n')
    (repo / 'config' / 'platform.json').write_text('{"kept": true}\n')

    _stub_build(repo, build_rc)
    r = client.post('/api/updater/rollback')
    assert r.status_code == 200, r.get_data(as_text=True)
    body = r.get_json()

    assert body['build_failed'] is expect_failed
    assert body['to_commit'] == old_sha[:8]
    assert ('the UI is reloading' in body['message']) is (not expect_failed)
    if expect_failed:
        assert 'dashboard build failed' in body['message']
        assert 'next build says hello' in body['message']  # the reason is visible

    # The rollback itself did what it claims, build or no build.
    assert _git(repo, 'rev-parse', 'HEAD') == old_sha
    assert not (repo / 'app.py').exists()
    assert 'kept' in (repo / 'config' / 'platform.json').read_text()


@pytest.mark.parametrize('build_rc,expect_failed', [(0, False), (1, True)])
def test_apply_reports_a_failed_dashboard_build(checkout, monkeypatch, build_rc, expect_failed):
    repo, client = checkout['repo'], checkout['client']
    # apply fast-forwards from origin/main; give the checkout an origin to pull.
    remote = repo.parent / 'origin.git'
    _git(repo.parent, 'clone', '-q', '--bare', str(repo), str(remote))
    _git(repo, 'remote', 'add', 'origin', str(remote))
    _git(repo, 'fetch', '-q', 'origin')

    _stub_build(repo, build_rc)
    # The restart arm Popen's a systemctl --user restart; the fixture already
    # redirects _unit_names to a unit that does not exist, so it is a no-op
    # there. (Do NOT stub subprocess.Popen to test this: subprocess.run is
    # built on `with Popen(...)`, so stubbing it disables every git call too.)
    r = client.post('/api/updater/apply')
    assert r.status_code == 200, r.get_data(as_text=True)
    body = r.get_json()

    assert body['build_failed'] is expect_failed
    assert ('the UI is reloading' in body['message']) is (not expect_failed)
    if expect_failed:
        assert 'dashboard build failed' in body['message']
    assert body['version']  # version bump happened regardless


def test_rebuild_frontend_reads_the_exit_code(checkout, monkeypatch):
    """The helper, not just the message: rc 0 and rc 1 must differ."""
    repo = checkout['repo']
    _stub_build(repo, 0)
    assert appmod._rebuild_frontend()[0] is True
    _stub_build(repo, 1)
    ok, out = appmod._rebuild_frontend()
    assert ok is False and 'next build says hello' in out
