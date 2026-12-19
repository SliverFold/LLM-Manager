"""win_task_states(): a disabled Windows task must read as 'Disabled'.

Measured on the Windows test machine (0.5.587): Disable-ScheduledTask on a task
whose process is still running leaves $_.State at 'Running' - only Task
Scheduler's own export says Disabled ('Scheduled Task State' column, or
<enabled>false</enabled> in `schtasks /Query /TN name /XML`; the CIM wrapper's
.Enabled and .Definition.Settings.Enabled both read empty). The old probe read
State alone, so an autostart-off Manager reported as autostart-on in two places
that matter: app.py's /api/autostart, and installer.openviking_status(), which
uses `== 'Disabled'` to decide whether to promise "the Manager brings Viking
back after a reboot".

The flag therefore comes from the export XML, and the folding happens in Python
so it is testable off-Windows. On the real box the cycle
Running -> Disabled -> Running was verified through this function with the
process untouched (port still listening, same pid).
"""
import subprocess

import platform_compat as pc

BACKEND = pc.WIN_TASKS['vllm-manager-backend']
FRONTEND = pc.WIN_TASKS['vllm-manager-frontend']


def _fake_powershell(stdout, box):
    def run(script, *args, **kwargs):
        box.append(script)
        return subprocess.CompletedProcess(['powershell'], 0, stdout, '')
    return run


def _states(monkeypatch, stdout):
    seen = []
    monkeypatch.setattr(pc, '_powershell', _fake_powershell(stdout, seen))
    return pc.win_task_states(), seen


def test_running_but_disabled_reads_disabled(monkeypatch):
    out, _ = _states(monkeypatch, f'{BACKEND}|Running|True\n{FRONTEND}|Running|False')
    assert out['vllm-manager-backend'] == 'Disabled'
    assert out['vllm-manager-frontend'] == 'Running'


def test_normal_states_pass_through(monkeypatch):
    out, _ = _states(monkeypatch, f'{BACKEND}|Ready|False\n{FRONTEND}|Running|False')
    assert out == {'vllm-manager-backend': 'Ready', 'vllm-manager-frontend': 'Running'}


def test_missing_task_is_absent_not_guessed(monkeypatch):
    out, _ = _states(monkeypatch, f'{BACKEND}|Running|False')
    assert out == {'vllm-manager-backend': 'Running'}


def test_no_install_reads_empty(monkeypatch):
    out, _ = _states(monkeypatch, '')
    assert out == {}


def test_probe_asks_for_the_enabled_flag(monkeypatch):
    # A revert to a State-only probe would silently break both consumers, and
    # no Linux test could see it. Pin the question being asked.
    _, seen = _states(monkeypatch, '')
    script = ' '.join(seen)
    assert 'schtasks' in script and '<enabled>false</enabled>' in script
    assert 'Get-ScheduledTask' in script
