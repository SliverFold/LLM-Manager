"""Delete in Media Curation has to be recoverable **on the platform the user is
on**, and a refusal must never delete anything.

The POSIX path moves files to the freedesktop Trash (XDG), which is the right
answer there and a trap everywhere else: on Windows `~/.local/share/Trash` is
just a folder no shell knows about, so a gallery image vanishes from the card
and cannot be restored from any Recycle Bin. Worse, the reveal path that used to
sit next to it called os.getuid() unbranched, so 'Show in folder' answered 500.
"""
import pytest

import media_gallery as mg


@pytest.fixture
def gallery(tmp_path, monkeypatch):
    root = tmp_path / 'gallery'
    root.mkdir()
    monkeypatch.setattr(mg, 'gallery_roots', lambda: [('test', str(root))])
    shot = root / 'shot.png'
    shot.write_bytes(b'png-bytes')
    return root, shot


class _Ok:
    returncode = 0
    stdout = ''
    stderr = ''


def test_posix_delete_lands_in_the_xdg_trash(gallery, tmp_path, monkeypatch):
    root, shot = gallery
    trash = tmp_path / 'trash'
    monkeypatch.setattr(mg, '_TRASH_HOME', str(trash))   # module-level expanduser
    monkeypatch.setattr(mg.pc, 'IS_WINDOWS', False)
    ok, msg = mg.to_trash(str(shot))
    assert ok, msg
    assert not shot.exists()
    assert (trash / 'files' / 'shot.png').is_file()
    info = trash / 'info' / 'shot.png.trashinfo'
    assert info.is_file(), 'a trash entry without .trashinfo cannot be restored'


def test_windows_delete_asks_for_the_recycle_bin(gallery, monkeypatch):
    root, shot = gallery
    calls = []

    def fake_run(cmd, **kw):
        calls.append([str(c) for c in cmd])
        return _Ok()

    monkeypatch.setattr(mg.pc, 'IS_WINDOWS', True)
    monkeypatch.setattr(mg.shutil, 'which', lambda name: 'powershell.exe')
    monkeypatch.setattr(mg.subprocess, 'run', fake_run)
    ok, msg = mg.to_trash(str(shot))
    assert ok, msg
    assert calls, 'the Recycle Bin is reached through PowerShell — nothing ran'
    joined = ' '.join(calls[0])
    assert 'SendToRecycleBin' in joined, joined
    # the XDG folder is the thing that makes a delete unrecoverable here
    assert 'Trash' not in joined, joined


def test_windows_recycle_path_travels_in_the_environment(gallery, monkeypatch):
    """The path must not be a trailing -Command argument. PowerShell parses the
    extra arguments as script tokens, so a bare C:\\Users\\... path was an
    'Unexpected token' parse error: Delete answered ok=false and left the file
    on disk (proved on a Windows guest). One argument of script, path in env."""
    root, shot = gallery
    seen = {}

    def fake_run(cmd, **kw):
        seen['cmd'] = [str(c) for c in cmd]
        seen['kw'] = kw
        return _Ok()

    monkeypatch.setattr(mg.pc, 'IS_WINDOWS', True)
    monkeypatch.setattr(mg.shutil, 'which', lambda name: 'powershell.exe')
    monkeypatch.setattr(mg.subprocess, 'run', fake_run)
    ok, msg = mg.to_trash(str(shot))
    assert ok, msg
    assert str(shot) not in seen['cmd'], (
        'the path went to PowerShell as an argument, which parses it as a token')
    script = seen['cmd'][-1]
    assert 'LLM_MANAGER_TRASH_PATH' in script, script
    assert seen['kw']['env']['LLM_MANAGER_TRASH_PATH'] == str(shot)


def test_windows_delete_refuses_when_there_is_no_powershell(gallery, monkeypatch):
    """A refusal that deletes anyway is the worst shape this can have."""
    root, shot = gallery
    monkeypatch.setattr(mg.pc, 'IS_WINDOWS', True)
    monkeypatch.setattr(mg.shutil, 'which', lambda name: None)
    ok, msg = mg.to_trash(str(shot))
    assert not ok and 'nothing deleted' in msg
    assert shot.exists()


def test_windows_reveal_opens_explorer(gallery, monkeypatch):
    """Was XDG machinery with os.getuid() in it — AttributeError, and the card
    got a 500 instead of a folder."""
    root, shot = gallery
    seen = []
    monkeypatch.setattr(mg.pc, 'IS_WINDOWS', True)
    monkeypatch.setattr(mg.subprocess, 'Popen', lambda cmd, **kw: seen.append(list(cmd)))
    ok, how = mg.reveal_folder(str(shot))
    assert ok and how == 'explorer', (ok, how)
    assert seen and seen[0][0] == 'explorer.exe'
    assert seen[0][1] == str(root), 'Explorer gets the containing folder'


def test_paths_outside_the_gallery_are_never_touched(gallery, monkeypatch):
    root, shot = gallery
    outside = root.parent / 'elsewhere.png'
    outside.write_bytes(b'not yours')
    monkeypatch.setattr(mg.pc, 'IS_WINDOWS', True)
    monkeypatch.setattr(mg.shutil, 'which', lambda name: 'powershell.exe')
    monkeypatch.setattr(mg.subprocess, 'run', lambda cmd, **kw: _Ok())
    ok, msg = mg.to_trash(str(outside))
    assert not ok and 'gallery' in msg
    assert outside.exists()
