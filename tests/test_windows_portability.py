"""Portability guards for the Windows shard that do not need a Windows runner.

The windows-latest job runs the code; this test reads it, so the two classic
POSIX-isms cannot come back quietly:

  * a bare signal.SIGKILL - does not exist on win32, so the escalation step
    raises AttributeError the moment the Windows shard reaches it. The guarded
    constants in platform_compat (SIG_TERM / SIG_KILL) are the only legal form.
  * os.kill(pid, 0) as an 'is it alive' probe - on Windows that path goes
    through TerminateProcess, so the probe kills the process it was asking
    about. platform_compat.pid_alive() is the legal form.

Written after the 0.5.569 Windows audit, which found both (the LiteLLM gateway
bounce used a bare SIGKILL, and the shim liveness probes used kill-0).
"""
import ast
import pathlib
import signal
import sys
import time

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import platform_compat as pc  # noqa: E402


def _attr(node, mod, attr):
    """True when node is `mod.attr` written exactly (no aliasing)."""
    return (isinstance(node, ast.Attribute) and node.attr == attr
            and isinstance(node.value, ast.Name) and node.value.id == mod)


def _walk_for(tree, predicate):
    hits = []
    for node in ast.walk(tree):
        if predicate(node):
            hits.append(node)
    return hits


def _py_files():
    """Every repo source file (not tests, not the venvs): the guards below are
    source scans, so they have to see the whole tree, not just app.py."""
    skip = {'.venv', 'node_modules', '.next', '__pycache__', '.git', 'dist'}
    for path in ROOT.rglob('*.py'):
        if skip & set(path.relative_to(ROOT).parts):
            continue
        yield path


def _rel(path):
    # as_posix(), not str(): on nt a relative path renders with backslashes, and
    # then the skip list below never matches the file it is meant to skip -- the
    # guard started flagging its own test file for naming signal.SIGKILL.
    return path.relative_to(ROOT).as_posix()


def test_constants_exist_and_are_cross_platform():
    """SIG_KILL must be a real signal number on THIS box, and must fall back to
    SIGTERM where SIGKILL is absent - which is the whole point of the constant."""
    assert pc.SIG_TERM == signal.SIGTERM
    assert isinstance(pc.SIG_KILL, int)
    if hasattr(signal, 'SIGKILL'):
        assert pc.SIG_KILL == signal.SIGKILL
    else:                                   # what the Windows shard sees
        assert pc.SIG_KILL == signal.SIGTERM


def test_no_bare_sigkill_outside_the_guard():
    """`signal.SIGKILL` may only appear as the getattr fallback in platform_compat
    (and in this file, which has to name the signal to assert the fallback works)."""
    for path in _py_files():
        if _rel(path) == 'tests/test_windows_portability.py':
            continue
        for node in _walk_for(ast.parse(path.read_text(encoding='utf-8')),
                              lambda n: _attr(n, 'signal', 'SIGKILL')):
            assert _rel(path) == 'platform_compat.py', \
                f'{_rel(path)}:{node.lineno} uses signal.SIGKILL directly; use pc.SIG_KILL'
            src = path.read_text(encoding='utf-8').splitlines()[node.lineno - 1]
            assert 'getattr' in src, (f'{_rel(path)}:{node.lineno} reads SIGKILL without '
                                      f'the getattr fallback: {src.strip()}')


def test_no_kill_zero_liveness_probe():
    """os.kill(pid, 0) is a process-killer on Windows, not a probe."""
    def is_kill0(node):
        if not isinstance(node, ast.Call) or not _attr(node.func, 'os', 'kill'):
            return False
        return (len(node.args) == 2 and isinstance(node.args[1], ast.Constant)
                and node.args[1].value == 0)
    for path in _py_files():
        for node in _walk_for(ast.parse(path.read_text(encoding='utf-8')), is_kill0):
            raise AssertionError(f'{_rel(path)}:{node.lineno} uses os.kill(pid, 0); '
                                 'use pc.pid_alive(pid)')


def test_no_raw_process_group_calls_outside_the_guard():
    """os.getpgid/os.killpg raise AttributeError on Windows: pc.kill_group and
    pc.group_alive are the only legal way to touch a process group."""
    for path in _py_files():
        if _rel(path) == 'platform_compat.py':
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
            for name in ('getpgid', 'killpg'):
                if isinstance(node, ast.Call) and _attr(node.func, 'os', name):
                    raise AssertionError(
                        f'{_rel(path)}:{node.lineno} calls os.{name}(); Windows has no '
                        'process groups - use pc.kill_group()/pc.group_alive()')


def test_kill_group_and_tree_work_here():
    """The POSIX arms must really take the tree down (the Windows arms are
    exercised only on the windows-latest shard, like everything else there).
    The reaps matter: a killed-but-unreaped child is a zombie, and a zombie
    still answers to getpgid/pid_exists."""
    import subprocess as sp

    def reap(proc):
        try:
            proc.wait(timeout=5)
        except sp.TimeoutExpired:
            pass

    # start_new_session=True makes the child the group leader, so one signal
    # covers it and the sleeps it backgrounded
    proc = sp.Popen(['sh', '-c', 'sleep 120 & sleep 120'], start_new_session=True)
    assert pc.group_alive(proc.pid) is True
    assert pc.kill_group(proc.pid, grace=3.0) is True
    reap(proc)
    assert pc.group_alive(proc.pid) is False

    proc = sp.Popen(['sleep', '120'], start_new_session=True)
    assert pc.kill_tree(proc.pid, grace=3.0) is True
    reap(proc)
    assert pc.pid_alive(proc.pid) is False
    assert pc.kill_tree(proc.pid, grace=0.5) is False   # already gone
    assert pc.kill_tree(None) is False
    assert pc.kill_group('nope') is False
    assert pc.group_alive(None) is False


def test_pid_alive_probe_behaves_on_this_platform():
    import os
    assert pc.pid_alive(os.getpid()) is True
    # a pid nobody can own, and the shapes a config/json pidfile can hand us
    assert pc.pid_alive(2 ** 30) is False
    assert pc.pid_alive(None) is False
    assert pc.pid_alive('') is False
    assert pc.pid_alive('not a pid') is False


@pytest.mark.skipif(pc.IS_WINDOWS, reason='POSIX process groups; NT has no zombies')
def test_a_zombie_launcher_does_not_read_as_alive():
    """The app starts long-running jobs with Popen and never waits on them, so the
    launcher it started turns into a zombie sitting in the process table while the
    real work carries on in the same process group. Neither half may be misread: a
    zombie with live members behind it is alive, a zombie with nothing behind it is
    not - otherwise a stopped engine shows 'Running' forever (measured on Linux:
    after kill_group the group leader was a zombie and both probes said True)."""
    import subprocess as sp

    import psutil

    leader = sp.Popen(['sh', '-c', 'sleep 120 & sleep 120 & exit 0'],
                      start_new_session=True)
    pgid = leader.pid
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            if psutil.Process(pgid).status() == psutil.STATUS_ZOMBIE:
                break
        except psutil.NoSuchProcess:
            break
        time.sleep(0.1)
    assert psutil.pid_exists(pgid), 'the unreaped launcher should still be listed'
    assert psutil.Process(pgid).status() == psutil.STATUS_ZOMBIE

    # The leader is provably a zombie, so a True answer below can only be coming
    # from the sleeps that outlived it - and that is the half that must stay
    # alive. (No raw os.getpgid here either: the audit test in this file bans it
    # outside platform_compat, and pc.group_alive is the legal way to ask.)
    assert pc.pid_alive(pgid) is False, 'a zombie is not a running process'
    assert pc.group_alive(pgid) is True, 'live members, not the corpse, decide the group'

    assert pc.kill_group(pgid, grace=2.0) is True
    deadline = time.time() + 10
    while time.time() < deadline and pc.group_alive(pgid):
        time.sleep(0.2)
    assert pc.group_alive(pgid) is False, 'the zombie leader kept the group "alive"'
    leader.wait(timeout=5)  # reap the child this test made


def test_gateway_bounce_uses_the_guarded_signals(tmp_path, monkeypatch):
    """Behavioural twin of the audit finding: the bounce must ask for TERM and
    then escalate with the guarded constant - never a signal name win32 lacks.

    Both fake gateways ignore TERM (the port never drops), so the escalation is
    the only way this can end, and the fake clock keeps the two 6-second waits
    from actually costing six seconds each."""
    import app as appmod

    class Clock:
        def __init__(self):
            self.t = 1000.0

        def __call__(self):
            self.t += 3.0
            return self.t

    asked = []
    monkeypatch.setattr(appmod, '_find_media_backend_pids', lambda slug: [4242, 4243])
    monkeypatch.setattr(appmod.installer, '_port_listening', lambda port, ttl=0: True)
    monkeypatch.setattr(appmod.time, 'time', Clock())
    monkeypatch.setattr(appmod.time, 'sleep', lambda s: None)

    def fake_kill(pid, sig):
        asked.append(sig)

    monkeypatch.setattr(appmod.os, 'kill', fake_kill)
    ok, info = appmod._litellm_bounce('test')
    assert ok is False                                   # the port never dropped
    assert 'SIGTERM' in info
    assert asked == [pc.SIG_TERM, pc.SIG_TERM, pc.SIG_KILL, pc.SIG_KILL]


# --------------------------------------------------------------- spawn shapes
# Three more POSIX-isms the 0.5.569 Windows audit left behind, each one silent
# until a Windows box runs it:
#
#   * start_new_session=True — CPython accepts and IGNORES the keyword on
#     Windows, so the code believed the job was detached (and had a process
#     group to signal) while a console window popped on the desktop.
#     platform_compat.detached_kwargs() is the legal form.
#   * '/usr/bin/python3.14' as the --python of a *native* backend: that path
#     exists in the container image, never on a Windows install, so llama.cpp
#     answered "interpreter not found: /usr/bin/python3.14".
#   * os.getuid()/os.getgid() inside an except-OSError arm — AttributeError on
#     Windows sails past the handler that was there to report the failure.
#     platform_compat.uid_gid() returns None there.

def test_shared_task_names_are_only_repointed_on_request():
    r"""Both installs register the SAME two task names, so an installer that just
    registers with -Force silently moves the other install's autostart. Witnessed
    on the test guest: a second install re-pointed '\LLM-Manager Backend' and
    '\LLM-Manager Frontend' at its own launcher, then -NoAutostart disabled them,
    leaving the box with no autostart at all and nothing in the running install to
    reveal it. The installer has to read whose launcher the existing task runs and
    hold unless -TakeoverTasks asks for the move."""
    text = (ROOT / 'windows' / 'setup.ps1').read_text(encoding='utf-8')
    param_line = next(ln for ln in text.splitlines() if ln.startswith('param('))
    assert 'TakeoverTasks' in param_line, 'takeover must be an explicit installer switch'
    # Comment-aware: the fix explains itself in comments, and a scan that reads
    # those as code fails on its own fix (c68475e learned this the hard way).
    code = '\n'.join(ln for ln in text.splitlines() if not ln.strip().startswith('#'))
    i_existing = code.index('Get-ScheduledTask -TaskName $name')
    i_whose = code.index('-ne $repo')
    i_guard = code.index('-not $TakeoverTasks')
    i_reg = code.index('Register-ScheduledTask -TaskName')
    assert i_existing < i_whose < i_guard < i_reg, (
        'setup.ps1 must read the existing task, work out whose install it runs, '
        'and only then decide whether to register')
    assert 'continue' in code[i_guard:i_reg], (
        'a foreign task has to be skipped outright, not patched')
    # the ownership test needs the install root, which is two levels up from the
    # launcher.ps1 named in the task action
    assert 'Split-Path -Parent (Split-Path -Parent' in text


def test_no_direct_start_new_session_outside_the_guard():
    """Code that spawns a long-lived child has to go through the guard.
    scripts/ is exempt: the AppImage helper and the shell wrappers there only
    ever run on Linux."""
    offenders = []
    for path in _py_files():
        rel = _rel(path)
        if rel.startswith(('tests', 'scripts')) or rel == 'platform_compat.py':
            continue
        for line_no, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
            if 'start_new_session' in line.split('#')[0]:
                offenders.append(f"{rel}:{line_no}")
    assert offenders == [], (f"{offenders} pass start_new_session directly; on Windows CPython "
                             "accepts and ignores it, so the job is NOT detached — use "
                             "pc.detached_kwargs()")


def test_posix_interpreter_path_stays_inside_the_container_branch():
    """The image interpreter is only ever right for a container --python. As
    the native arm's value it is a 'not found' on any other OS."""
    runtime_guards = ('IS_WINDOWS', 'os.name ==', 'sys.platform')
    offenders = []
    for path in _py_files():
        if _rel(path).startswith('tests'):
            continue
        lines = path.read_text(encoding='utf-8').splitlines()
        for i, line in enumerate(lines):
            if '/usr/bin/python3.14' not in line:
                continue
            window = ' '.join(lines[max(0, i - 3):i + 2])
            if not any(k in window for k in runtime_guards):
                offenders.append(f"{_rel(path)}:{i + 1}")
    assert offenders == [], (f"{offenders} use the Linux image interpreter outside a "
                             "platform branch — a native backend execs that path")


def test_host_uid_lookups_go_through_the_guard():
    """Direct os.getuid()/os.getgid() calls: legal only where the surrounding
    code is already POSIX-only, which is what a trailing `# posix:` says."""
    offenders = []
    for path in _py_files():
        rel = _rel(path)
        if rel.startswith('tests') or rel == 'platform_compat.py':
            continue
        for line_no, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
            if '# posix:' in line:
                continue
            if 'os.getuid(' in line.split('#')[0] or 'os.getgid(' in line.split('#')[0]:
                offenders.append(f"{rel}:{line_no}")
    assert offenders == [], (f"{offenders} read the host uid directly; os.getuid() raises "
                             "AttributeError on Windows, which escapes an except-OSError arm")
