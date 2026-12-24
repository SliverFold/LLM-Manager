"""GHSA-3f7w-jpfj-cxv5 — a 'config/' member can escape the config directory.

_check_backup_members allowed any name starting with 'config/' that had no '..'
component. An *absolute* remainder has no '..': a member named
'config//tmp/x/pwned.json' passes, and Path(CONFIG_DIR) / '/tmp/x/pwned.json'
re-roots to '/tmp/x/pwned.json' (joining an absolute path on the right drops the
left side), so the direct config write lands anywhere the backend can write.

Config members are now resolved against the config root and refused unless the
resolved destination is still inside it. Same for a Windows drive-absolute
remainder ('config/C:/...'), which resets Path joining on Windows the same way.
"""
import io
import json
import tarfile
from pathlib import Path

import app


def _archive(abs_escape):
    """A stack snapshot that also carries one poisoned member."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as tf:
        def add(name, payload):
            data = payload.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        add('manifest.json', json.dumps({'kind': 'stack'}))
        add('config/services.json', json.dumps({'services': {}}))
        add('config/nested/ok.json', '{"fine": true}')
        add(abs_escape, 'pwned')
    buf.seek(0)
    return buf


def _env(monkeypatch, tmp_path):
    cfg = tmp_path / 'config'
    cfg.mkdir()
    monkeypatch.setattr(app, 'CONFIG_DIR', cfg)
    monkeypatch.setattr(app, 'BACKUP_DIR', tmp_path / 'backups')
    monkeypatch.setattr(app, 'make_stack_backup',
                        lambda tag: (tmp_path / f'guard-{tag}.tar.gz'))
    # The route restarts the backend after restoring; never let a test do that.
    monkeypatch.setattr(app.subprocess, 'Popen', lambda *a, **k: None)
    return cfg


def test_absolute_config_member_is_rejected_by_the_guard(tmp_path):
    outside = tmp_path / 'outside' / 'pwned.json'
    buf = _archive('config/' + str(outside))

    class _Tf:
        def getmembers(self):
            with tarfile.open(fileobj=buf, mode='r:gz') as tf:
                return tf.getmembers()

    ok, bad = app._check_backup_members(_Tf())
    assert not ok, f'guard accepted an escaping member: {bad!r}'


def test_restore_refuses_escape_and_writes_nothing_outside(tmp_path, monkeypatch):
    cfg = _env(monkeypatch, tmp_path)
    outside = tmp_path / 'outside' / 'pwned.json'
    outside.parent.mkdir()
    buf = _archive('config/' + str(outside))

    c = app.app.test_client()
    r = c.post('/api/backup/restore', data={'file': (buf, 'stack-evil.tar.gz')},
               content_type='multipart/form-data')

    assert r.status_code == 400, r.get_data(as_text=True)
    assert not outside.exists(), 'restore wrote outside CONFIG_DIR'
    assert not list((tmp_path / 'outside').glob('*')), 'stray files left behind'


def test_dotdot_remainder_is_rejected_by_the_guard(tmp_path):
    class _Tf:
        def getmembers(self):
            return [_member('config/../../etc/cron.d/evil')]

    ok, bad = app._check_backup_members(_Tf())
    assert not ok, f'guard accepted traversal: {bad!r}'


def _member(name):
    info = tarfile.TarInfo(name)
    info.size = 1
    return info


def test_config_member_dest_maps_inside_and_refuses_outside(tmp_path, monkeypatch):
    cfg = tmp_path / 'cfg'
    cfg.mkdir()
    ok = app._config_member_dest('config/services.json', cfg)
    assert ok == cfg / 'services.json'
    assert app._config_member_dest('config/nested/deep/x.json', cfg) == \
        cfg / 'nested' / 'deep' / 'x.json'

    escapes = [
        'config/' + str(tmp_path / 'x.json'),      # POSIX absolute remainder
        'config//x.json',                          # UNC-ish absolute
        'config/C:/Users/whoever/start/x.json',    # Windows drive remainder
        'config/../outside.json',                  # '../' walk out
        'config',                                  # the config dir itself
    ]
    for name in escapes:
        assert app._config_member_dest(name, cfg) is None, f'allowed: {name}'


def test_config_member_dest_refuses_writing_through_a_symlink(tmp_path, monkeypatch):
    """An escaping archive cannot use a link that already lives in the config tree."""
    cfg = tmp_path / 'cfg'
    cfg.mkdir()
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()
    try:
        (cfg / 'link').symlink_to(elsewhere)
    except OSError as e:                          # Windows without symlink rights
        import pytest
        pytest.skip(f'cannot create symlink: {e}')
    assert app._config_member_dest('config/link/x.json', cfg) is None
    # A plain member next to it is still fine.
    assert app._config_member_dest('config/services.json', cfg) == cfg / 'services.json'


def test_nested_config_members_still_restore(tmp_path, monkeypatch):
    """The fix must not break real snapshots (nested config dirs, windows names)."""
    cfg = _env(monkeypatch, tmp_path)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as tf:
        def add(name, payload):
            data = payload.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        add('manifest.json', json.dumps({'kind': 'stack'}))
        add('config/services.json', json.dumps({'services': {}}))
        add('config/nested/deep/settings.json', '{"ok": 1}')
        add('config\\bench_reference.json', '{"win": true}')
    buf.seek(0)

    c = app.app.test_client()
    r = c.post('/api/backup/restore', data={'file': (buf, 'stack-good.tar.gz')},
               content_type='multipart/form-data')
    body = r.get_json()
    assert r.status_code == 200 and body.get('success'), body
    assert (cfg / 'nested' / 'deep' / 'settings.json').is_file()
    assert (cfg / 'services.json').is_file()
