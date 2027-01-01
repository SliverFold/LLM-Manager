"""Exercise Darwin CPU detection on every CI host."""
import runpy
import subprocess
import sys
from unittest.mock import call, patch

import platform_compat


def test_macos_cpu_name():
    # Evaluate the platform flags without reloading the shared module.
    with patch.object(sys, 'platform', 'darwin'):
        cpu_name = runpy.run_path(platform_compat.__file__)['cpu_name']

    brand = call(['/usr/sbin/sysctl', '-n', 'machdep.cpu.brand_string'],
                 stderr=subprocess.DEVNULL, text=True, timeout=2)
    model = call(['/usr/sbin/sysctl', '-n', 'hw.model'],
                 stderr=subprocess.DEVNULL, text=True, timeout=2)
    with patch('subprocess.check_output', return_value=' Apple M1\n') as read:
        assert cpu_name() == 'Apple M1'
        assert read.call_args_list == [brand]

    for missing in (' \n', subprocess.CalledProcessError(1, 'sysctl'),
                    subprocess.TimeoutExpired('sysctl', 2)):
        with patch('subprocess.check_output', side_effect=[missing, 'Macmini9,1\n']) as read:
            assert cpu_name() == 'Macmini9,1'
            assert read.call_args_list == [brand, model]

    with patch('subprocess.check_output', side_effect=OSError):
        assert cpu_name() == ''
