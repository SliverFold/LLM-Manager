"""Stack snapshots are a tar — tars speak '/', Windows' os.sep does not.

A v0.5.598 guest wrote members like 'config\\bench_reference.json'
(str(relative_to) on Windows), and its own restore guard then rejected every
such archive ('Archive contains unexpected path') — backups that cannot be
restored are theatre. Pin both halves: the writer emits POSIX names, and the
reader still accepts backslash archives made by the old writer while
rejecting traversal smuggled through either separator.
"""
import io
import tarfile
from pathlib import Path

import app


def _member(name):
    m = tarfile.TarInfo(name)
    m.size = 1
    return m


def test_check_backup_members_accepts_windows_backslash_names():
    class _Tf:
        def getmembers(self):
            return [_member('manifest.json'),
                    _member('VERSION'),
                    _member('config\\services.json'),
                    _member('config\\sub\\bench_reference.json'),
                    _member('scripts\\generated\\mgr_x_start.ps1')]

    ok, bad = app._check_backup_members(_Tf())
    assert ok, f'rejected: {bad}'


def test_check_backup_members_rejects_traversal_either_separator():
    for name in ('config\\..\\evil.json', '../outside.json', 'scripts\\..\\x'):
        class _Tf:
            def getmembers(self):
                return [_member(name)]

        ok, _ = app._check_backup_members(_Tf())
        assert not ok, f'accepted traversal: {name}'


def test_backup_arc_is_posix_even_for_config_tree_outside_repo(tmp_path, monkeypatch):
    root = tmp_path / 'repo'
    cfg = tmp_path / 'elsewhere-config'
    (root / 'scripts' / 'generated').mkdir(parents=True)
    cfg.mkdir()
    inside = root / 'scripts' / 'generated' / 'a.ps1'
    inside.write_text('x')
    outside = cfg / 'nested' / 'services.json'
    outside.parent.mkdir()
    outside.write_text('{}')
    monkeypatch.setattr(app, 'CONFIG_DIR', cfg)
    assert app._backup_arc(inside, root) == 'scripts/generated/a.ps1'
    assert app._backup_arc(outside, root) == 'config/nested/services.json'


def test_make_stack_backup_members_use_forward_slashes(tmp_path, monkeypatch):
    root = tmp_path / 'repo'
    root.mkdir()
    cfg = root / 'config'
    cfg.mkdir()
    (cfg / 'services.json').write_text('{}')
    monkeypatch.setattr(app, 'CONFIG_DIR', cfg)
    monkeypatch.setattr(app, 'BACKUP_DIR', cfg / 'backups')
    monkeypatch.setattr(app, '_backup_targets',
                        lambda: [cfg / 'services.json'])
    out = app.make_stack_backup('test')
    with tarfile.open(out, 'r:gz') as tf:
        names = tf.getnames()
    assert 'config/services.json' in names
    assert all('\\' not in n for n in names), names
