"""OpenViking on Windows: memory installs there, and runs as the Manager's child.

Why these are pinned: the card's install button is generated from
WIN_INSTALLER_KINDS and the command it runs comes from _windows_job_cmd. A kind in
that list with no script -- or a flag renamed on one side only -- installs nothing
and exits 0, so the job log is the only place that would say so. The second half is
the cross-platform contract: one request body, two dispatchers, and the same
params have to mean the same thing on both machines.
"""
import os

import installer


def test_kind_is_windows_installable():
    assert 'openviking' in installer.WIN_INSTALLER_KINDS
    assert installer._windows_job_cmd('openviking', {}, 'install') is not None
    assert installer._windows_job_cmd('openviking', {}, 'uninstall') is not None
    # the sentence shown when a kind is refused no longer claims this one is missing
    assert 'openviking' not in installer.WINDOWS_UNPORTED_WHY


def test_windows_job_cmd_points_at_scripts_that_exist():
    for op in ('install', 'uninstall'):
        cmd = installer._windows_job_cmd('openviking', {'profile': 'work'}, op)
        script = next(a for a in cmd if a.endswith('.ps1'))
        assert script.endswith(f'{op}_openviking.ps1'), cmd
        assert os.path.isfile(script), script


def test_job_params_arrive_as_script_flags():
    ins = installer._windows_job_cmd('openviking', {
        'profile': 'work',
        'vlm_api_base': 'http://10.0.0.2:8000/v1',
        'vlm_model': 'Qwen3.8'}, 'install')
    for flag, value in (('-ProfileId', 'work'),
                        ('-VlmApiBase', 'http://10.0.0.2:8000/v1'),
                        ('-VlmModel', 'Qwen3.8')):
        assert flag in ins, ins
        assert ins[ins.index(flag) + 1] == value, ins
    removed = installer._windows_job_cmd('openviking', {'remove_workspace': True}, 'uninstall')
    assert '-RemoveWorkspace' in removed
    # the memory data is only deleted when the card said so
    assert '-RemoveWorkspace' not in installer._windows_job_cmd('openviking', {}, 'uninstall')


def test_the_same_params_mean_the_same_thing_on_linux():
    """One request body, two dispatchers. vlm_api_base/vlm_model go to the POSIX
    script as its $2/$3 as well, or the same click quietly means something
    different depending on which machine the job runs on."""
    cmd = installer._build_install_cmd('openviking', {
        'profile': 'work',
        'vlm_api_base': 'http://10.0.0.2:8000/v1',
        'vlm_model': 'Qwen3.8'})
    assert cmd[0] == 'bash' and cmd[1].endswith('install_openviking.sh'), cmd
    assert cmd[2] == 'work'
    assert cmd[3:] == ['http://10.0.0.2:8000/v1', 'Qwen3.8'], cmd
    # and with no params the script's own defaults still apply
    assert installer._build_install_cmd('openviking', {}) == [
        'bash', str(installer.SCRIPTS_DIR / 'install_openviking.sh'), '']


def test_scripts_honor_the_flags_the_dispatcher_passes():
    """A switch renamed on one side parses fine on the other and does nothing: the
    job still reports success. So the PARAMETERS the scripts declare are asserted
    by name ($OvHome, not '-OvHome', so the usage comment cannot satisfy it)."""
    wanted = {'install_openviking.ps1': ['$OvHome', '$ProfileId', '$VlmApiBase',
                                         '$VlmModel', '$DryRun'],
              'uninstall_openviking.ps1': ['$OvHome', '$ProfileId', '$RemoveWorkspace']}
    for name, flags in wanted.items():
        text = (installer.WIN_SCRIPTS_DIR / name).read_text(encoding='utf-8')
        for flag in flags:
            assert flag in text, f'{name} never declares {flag}'


def test_the_windows_install_creates_no_service():
    """Deliberate: on Windows the owner is the Manager, so a Windows service or a
    second logon task would be a second owner starting behind the card. Viking
    starts when the Manager's existing logon task starts it."""
    for name in ('install_openviking.ps1', 'uninstall_openviking.ps1'):
        text = (installer.WIN_SCRIPTS_DIR / name).read_text(encoding='utf-8').lower()
        for banned in ('new-service', 'sc.exe create', 'schtasks /create',
                       'register-scheduledtask'):
            assert banned not in text, f'{name} mentions {banned}'
