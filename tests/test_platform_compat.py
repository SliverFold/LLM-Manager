import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import platform_compat as pc


def test_cpu_name_is_read():
    assert pc.cpu_name()


def test_root_path_exists():
    assert os.path.isdir(pc.root_path())


def test_script_argv_ps1_uses_powershell():
    argv = pc.script_argv('C:\\x\\mgr_a_start.ps1')
    assert argv[0] == 'powershell' and argv[-1].endswith('.ps1')


def test_script_argv_sh_uses_bash():
    assert pc.script_argv('/x/mgr_a_start.sh') == ['bash', '/x/mgr_a_start.sh']


def test_detached_kwargs_match_platform(monkeypatch):
    kw = pc.detached_kwargs()
    assert ('creationflags' in kw) == pc.IS_WINDOWS
    # The other platform's arm has to be evaluable here too — that is what the
    # cross-platform tests drive by faking IS_WINDOWS. On a POSIX runner
    # subprocess carries no CREATE_* constants, which used to make this arm
    # raise AttributeError the moment a test asked for it.
    flipped = not pc.IS_WINDOWS
    monkeypatch.setattr(pc, 'IS_WINDOWS', flipped)
    other = pc.detached_kwargs()
    assert set(other) == ({'creationflags'} if flipped else {'start_new_session'})
    if flipped:
        assert isinstance(other['creationflags'], int)


def test_windows_disks_shape():
    if not pc.IS_WINDOWS:
        return
    disks = pc.windows_disks()
    assert disks
    for d in disks:
        assert d['mount'] and d['total_gb'] > 0 and 0 <= d['percent'] <= 100


def test_subprocess_text_survives_any_code_page(monkeypatch):
    # a child printing bytes that are invalid in UTF-8 and in cp1250 (0x88,
    # 0x98) must not fail a text-mode subprocess.run on Windows
    import subprocess
    code = "import sys; sys.stdout.buffer.write(b'ok \\x88\\x98\\xff end')"
    if not pc.IS_WINDOWS:
        return
    for enc in (None, 'utf-8', 'cp1250', 'cp932'):
        kw = dict(capture_output=True, text=True) if enc is None else dict(capture_output=True, encoding=enc)
        r = subprocess.run([sys.executable, '-c', code], **kw)
        assert r.stdout.startswith('ok ') and r.stdout.endswith(' end')
    # a caller that chose strict decoding keeps it; on Windows the decode error
    # dies in communicate()'s reader thread and stdout comes back as None,
    # which is what every default text-mode call used to get. That reader-thread
    # error is the expected outcome here, so it is caught and checked instead of
    # surfacing as PytestUnhandledThreadExceptionWarning.
    import threading
    thread_errors = []
    monkeypatch.setattr(threading, 'excepthook', lambda a: thread_errors.append(a.exc_type))
    r = subprocess.run([sys.executable, '-c', code], capture_output=True, encoding='utf-8', errors='strict')
    assert r.stdout is None
    assert thread_errors == [UnicodeDecodeError]


def test_windows_launcher_uses_utf8_mode():
    with open(os.path.join(pc.REPO_DIR, 'windows', 'launcher.ps1'), encoding='utf-8') as f:
        assert "$env:PYTHONUTF8 = '1'" in f.read()
