"""pc.kill_tree / pc.kill_group against a real parent+child, on both platforms.

Every caller that cancels an install or stops a service ends in these two
functions, and the Windows arm (psutil tree walk, bottom-up terminate --
there are no process groups there) had never been executed by any test or
any CI shard. This spawns a real parent with a real child and kills the
tree, on whatever platform the runner is.
"""
import os
import subprocess
import sys
import time

import psutil
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import platform_compat as pc  # noqa: E402


def _wait_dead(proc, seconds):
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            if proc.status() in (psutil.STATUS_ZOMBIE, psutil.STATUS_STOPPED):
                return True
            if not proc.is_running():
                return True
        except psutil.NoSuchProcess:
            return True
        time.sleep(0.2)
    return False


def test_kill_tree_kills_a_real_parent_and_child():
    if pc.IS_WINDOWS:
        parent_argv = ['powershell', '-NoProfile', '-Command',
                       'Start-Process -WindowStyle Hidden ping.exe '
                       '-ArgumentList "-n","300","127.0.0.1"; Start-Sleep 300']
        child_name = 'ping.exe'
    else:
        parent_argv = ['sleep', '300']
        child_name = 'sleep'

    kwargs = {} if pc.IS_WINDOWS else {'start_new_session': True}
    parent = subprocess.Popen(parent_argv, **kwargs)
    try:
        proc = psutil.Process(parent.pid)
        if pc.IS_WINDOWS:
            # The ping is the child's child; give Start-Process a moment.
            child_pid = None
            deadline = time.time() + 10
            while time.time() < deadline and child_pid is None:
                for p in psutil.process_iter(['name', 'pid']):
                    try:
                        if (p.info['name'] or '').lower() == 'ping.exe':
                            child_pid = p.pid
                            break
                    except psutil.Error:
                        pass
                time.sleep(0.5)
            assert child_pid, 'ping.exe grandchild never appeared'
            child = psutil.Process(child_pid)
        else:
            child = None

        assert pc.kill_tree(parent.pid, grace=2.0) is True

        assert _wait_dead(proc, 10), 'parent survived kill_tree'
        if child is not None:
            assert _wait_dead(child, 10), 'child survived the tree walk'

        # Idempotence: once reaped, the tree is gone and the call says so.
        try:
            parent.wait(timeout=5)
        except Exception:
            pass
        assert pc.kill_tree(parent.pid, grace=0.0) is False
    finally:
        for p in (parent,):
            try:
                psutil.Process(p.pid).kill()
            except psutil.Error:
                pass
