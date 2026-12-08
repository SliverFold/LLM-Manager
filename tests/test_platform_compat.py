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


def test_detached_kwargs_match_platform():
    kw = pc.detached_kwargs()
    assert ('creationflags' in kw) == pc.IS_WINDOWS


def test_windows_disks_shape():
    if not pc.IS_WINDOWS:
        return
    disks = pc.windows_disks()
    assert disks
    for d in disks:
        assert d['mount'] and d['total_gb'] > 0 and 0 <= d['percent'] <= 100
