"""Model-map disk sizes: the `du` shortcut and the walk that replaces it.

The model map asks how big each checkpoint, venv and OpenViking folder is. It used
to shell out to `du -sb`, which does not exist on Windows: every size came back
0.0 GB, and a 40 GB checkpoint shown as 0.0 GB is not cosmetic — it reads as
"nothing downloaded yet" and sends someone off to fetch it again.

Sizes here are in megabytes on purpose: `_du_gb` rounds to three decimal places of
a GB, so a kilobyte-scale fixture is 0.0 GB by definition and proves nothing.
"""
import pytest

import app


def _tree(tmp_path, mb):
    (tmp_path / 'one.bin').write_bytes(b'x' * (mb * 1024 * 1024))
    (tmp_path / 'sub').mkdir()
    (tmp_path / 'sub' / 'two.bin').write_bytes(b'y' * (2 * mb * 1024 * 1024))
    (tmp_path / 'sub' / 'deeper').mkdir()
    (tmp_path / 'sub' / 'deeper' / 'three.bin').write_bytes(b'z' * (3 * mb * 1024 * 1024))


def test_du_gb_falls_back_to_a_walk_when_du_is_missing(monkeypatch, tmp_path):
    """On a box without `du` the size is still measured, not reported as zero."""
    def no_du(*args, **kwargs):
        raise FileNotFoundError(2, 'no such file or directory: du')

    monkeypatch.setattr(app.subprocess, 'run', no_du)
    _tree(tmp_path, 2)  # 2 + 4 + 6 = 12 MB
    got = app._du_gb(tmp_path)
    assert got == round(12 / 1024, 3), (
        'a missing du turned the folder size into 0.0 GB again')


def test_du_gb_walk_does_not_double_count_through_a_symlink(monkeypatch, tmp_path):
    """A checkpoint mirrored by a symlink (the Hugging Face hub-cache shape: the
    real blob in `blobs/`, a named link beside it) must be counted once. Follow
    the link and the same 5 GB shows up twice."""
    monkeypatch.setattr(app.subprocess, 'run',
                        lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError()))
    blob = tmp_path / 'model-5mb.safetensors'
    blob.write_bytes(b'c' * (5 * 1024 * 1024))
    try:
        (tmp_path / 'named-link').symlink_to(blob)
    except OSError:
        pytest.skip('this box does not allow unprivileged symlinks')
    got = app._du_gb(tmp_path)
    assert got == round(5 / 1024, 3), (
        'the walk counted the blob through its link as well as in place')


def test_du_gb_uses_du_when_it_exists(tmp_path):
    """The shortcut is still the fast path where `du` is installed. It is not the
    identical measurement: `du -sb` charges the directory inodes too (4 KB per
    folder), so the two agree to about a tenth of a percent on a real tree."""
    import shutil
    if shutil.which('du') is None:
        pytest.skip('no du on this box')
    _tree(tmp_path, 3)  # 18 MB of files in three folders
    with_du = app._du_gb(tmp_path)
    # Compared at the function's own resolution (3 decimals of a GB): du charges
    # the folder inodes as well, and at this scale that is the whole difference.
    assert with_du == round(18 / 1024, 3)


def test_du_gb_of_a_missing_path_is_zero(tmp_path):
    assert app._du_gb(tmp_path / 'nope') == 0.0
