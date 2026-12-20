"""Secret files must be unreadable by other accounts from the first byte.

CodeQL alert 278 pointed at `_write_profile_env`, which was the only secret writer
in the app that neither created its file privately nor chmod-ed afterwards: a
Hermes profile's endpoint key was written at the umask's mode (0644 on a typical
box), so every other account on the machine could read it. The fix is one write
helper plus a boot sweep that repairs files an older build already left open.

POSIX only: on Windows the mode bit maps to the read-only flag and the real
protection is the per-user %USERPROFILE% ACL.
"""
import os

import pytest

import app
import platform_compat as pc

needs_posix = pytest.mark.skipif(
    pc.IS_WINDOWS, reason='the mode bit is the protection only on POSIX')


@needs_posix
def test_a_new_profile_env_is_private(tmp_path):
    app._write_profile_env(tmp_path, 'API_KEY', 'sk-secret-value')
    env = tmp_path / '.env'
    assert 'sk-secret-value' in env.read_text()
    assert env.stat().st_mode & 0o077 == 0, 'other accounts can read the key'


@needs_posix
def test_re_writing_an_env_closes_one_an_older_build_left_open(tmp_path):
    env = tmp_path / '.env'
    env.write_text('API_KEY=old\n')
    os.chmod(env, 0o644)
    app._write_profile_env(tmp_path, 'API_KEY', 'sk-new')
    assert env.stat().st_mode & 0o077 == 0
    assert 'sk-new' in env.read_text() and 'old' not in env.read_text()


@needs_posix
def test_the_key_is_replaced_not_appended(tmp_path):
    app._write_profile_env(tmp_path, 'API_KEY', 'one')
    app._write_profile_env(tmp_path, 'API_KEY', 'two')
    assert (tmp_path / '.env').read_text().count('API_KEY=') == 1


@needs_posix
def test_the_boot_sweep_repairs_every_profile_home(tmp_path, monkeypatch):
    home = tmp_path / '.hermes'
    prof = home / 'profiles' / 'p1'
    prof.mkdir(parents=True)
    files = [home / '.env', home / 'config.yaml', prof / '.env']
    for f in files:
        f.write_text('API_KEY=leaked\n')
        os.chmod(f, 0o644)
    monkeypatch.setattr(app, '_hermes_profile_homes', lambda: [home, prof])
    monkeypatch.setattr(app, 'log_issue', lambda *a, **k: None)
    assert len(app._tighten_secret_files()) == len(files)
    for f in files:
        assert f.stat().st_mode & 0o077 == 0


@needs_posix
def test_the_sweep_does_not_report_when_there_is_nothing_to_fix(tmp_path, monkeypatch):
    home = tmp_path / '.hermes'
    home.mkdir()
    f = home / '.env'
    f.write_text('API_KEY=fine\n')
    os.chmod(f, 0o600)
    monkeypatch.setattr(app, '_hermes_profile_homes', lambda: [home])

    def _boom(*a, **k):
        raise AssertionError('an alert was raised for a clean box')

    monkeypatch.setattr(app, 'log_issue', _boom)
    assert app._tighten_secret_files() == []


@needs_posix
def test_the_openviking_env_append_creates_the_file_private(tmp_path):
    """CodeQL #334: the OpenViking wiring wrote OPENVIKING_API_KEY with
    envf.open('a'), which creates a missing .env at the umask mode — the key sat
    world-readable from the first write until the next boot's sweep. The mode has
    to be part of the create."""
    import installer
    env = tmp_path / '.env'
    key_line = 'OPENVIKING_API_KEY' + '=' + 'abc123'
    installer._append_env_private(env, [key_line])
    assert 'abc123' in env.read_text()
    assert env.stat().st_mode & 0o077 == 0, 'other accounts can read the key'


@needs_posix
def test_the_openviking_env_append_closes_a_loose_existing_file(tmp_path):
    import os
    import installer
    env = tmp_path / '.env'
    env.write_text('HERMES_HOME=/x\n')
    os.chmod(env, 0o644)
    installer._append_env_private(env, ['OPENVIKING_MEMORY_MODE=full'])
    assert env.stat().st_mode & 0o077 == 0


def test_the_env_append_does_not_glue_onto_a_line_without_newline(tmp_path):
    """Appending used to depend on the caller's newline check; a .env ending
    mid-line would have produced 'HERMES_HOME=/xOPENVIKING_API_KEY=***"""
    import installer
    env = tmp_path / '.env'
    env.write_text('HERMES_HOME=/x')
    installer._append_env_private(env, ['OPENVIKING_MEMORY_MODE=full'])
    assert env.read_text() == 'HERMES_HOME=/x\nOPENVIKING_MEMORY_MODE=full\n'
