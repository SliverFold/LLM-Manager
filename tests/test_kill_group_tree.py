"""One entry point, two systems: ``pc.kill_group`` must sweep the WHOLE tree.

Why this file exists: the Training Center's stop path (``traincenter/engines.py``)
reaches tree-killing through ``pc.kill_group(pid, grace=5.0)`` and not through
``kill_tree`` directly, and that call path was the last one never witnessed on
Windows. On POSIX ``start_new_session=True`` makes the pid the group leader, so
``os.killpg`` covers everything below it; on Windows there are no process groups
at all and the same call has to walk children with psutil - and the tree it walks
is bigger than it looks, because a venv ``python.exe`` is a redirector that
re-execs the base interpreter (measured on the Windows guest: 3 script levels =
6 pids, and the port was held by the re-execed child rather than by the pid that
was passed, which is exactly why the caller also kills the port owner).

Launched the way production launches long-running jobs (``start_new_session``),
so both CI shards exercise the real shape.
"""
import os
import socket
import subprocess
import sys
import time

import psutil
import pytest

import platform_compat as pc

TREE = '''
import os, socket, subprocess, sys, time
here = os.path.dirname(os.path.abspath(__file__))
me = os.path.join(here, 'tree.py')
mode = sys.argv[1] if len(sys.argv) > 1 else 'top'
if mode == 'leaf':
    time.sleep(300)
elif mode == 'mid':
    subprocess.Popen([sys.executable, me, 'leaf'])
    time.sleep(300)
else:
    subprocess.Popen([sys.executable, me, 'mid'])
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    s.listen(1)
    with open(os.path.join(here, 'port.txt'), 'w') as fh:
        fh.write(str(s.getsockname()[1]))
    time.sleep(300)
'''


def _tree_pids(pid):
    try:
        proc = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return []
    return [proc.pid] + [c.pid for c in proc.children(True)]


def _live(pid):
    """A pid that runs code. An exited child its parent never reaped keeps its
    entry in the process table (POSIX zombie) - pid_exists still says True, but it
    holds no port and executes nothing."""
    if not psutil.pid_exists(pid):
        return False
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.Error:
        return False


def _listen_owner(port):
    for pid in psutil.pids():
        try:
            proc = psutil.Process(pid)
            # connections() is the deprecated spelling; net_connections() only
            # exists on newer psutil, and the guest ships an older one.
            try:
                conns = proc.net_connections()
            except AttributeError:
                conns = proc.connections()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        for c in conns:
            # psutil's pconn carries laddr/raddr, not lport/rport.
            if getattr(c.laddr, 'port', None) == port and c.status == psutil.CONN_LISTEN:
                return pid
    return None


def test_kill_group_sweeps_the_tree_and_frees_the_port(tmp_path):
    tree = tmp_path / 'tree.py'
    tree.write_text(TREE)
    port_file = tmp_path / 'port.txt'

    proc = subprocess.Popen(
        [sys.executable, str(tree)],
        start_new_session=True,  # how the app starts jobs: pid == group leader
    )
    deadline = time.time() + 15
    while not port_file.exists() and time.time() < deadline:
        time.sleep(0.1)
    assert port_file.exists(), 'the tree never got far enough to bind a port'
    port = int(port_file.read_text().strip())

    before = _tree_pids(proc.pid)
    assert len(before) >= 3, f'expected three script levels, saw {before}'

    owner = _listen_owner(port)
    assert owner in before, f'port held by {owner}, outside the tree {before}'

    assert pc.kill_group(proc.pid, grace=2.0) is True

    deadline = time.time() + 15
    while time.time() < deadline and [p for p in before if _live(p)]:
        time.sleep(0.2)
    survivors = [p for p in before if _live(p)]
    assert not survivors, f'survivors after kill_group: {survivors}'

    # The probe the dashboard actually uses. The top pid can still be sitting in
    # the process table as a zombie its parent never reaped - it runs nothing and
    # holds nothing, and reading it as alive keeps a stopped engine showing
    # 'Running' forever.
    assert pc.pid_alive(proc.pid) is False
    assert pc.group_alive(proc.pid) is False
    proc.wait(timeout=5)  # reap the child this test created

    # The listener is gone, so the port is bindable again - the claim the caller
    # makes when it reports a stopped engine.
    probe = socket.socket()
    try:
        probe.bind(('127.0.0.1', port))
    except OSError as exc:
        pytest.fail(f'port {port} still held after kill_group: {exc}')
    finally:
        probe.close()


def test_kill_group_answers_false_rather_than_raising():
    """The caller loops over several pids, some already exited, and one value can
    come from a stale port lookup. Neither may raise, and neither may claim
    success."""
    assert pc.kill_group(0x7FFFFFF0, grace=0.2) is False
    assert pc.kill_group(None) is False
    assert pc.kill_group('not-a-pid') is False
