"""windows/uninstall.ps1 has to undo everything the Manager itself created.

Finding (Windows test VM, 0.5.588): uninstall removed the two scheduled tasks but
left behind the inbound firewall allow rule that the Phone-access toggle creates
(Name 'LLM-Manager-LAN', DisplayGroup 'LLM Manager', TCP 3000/9000,
RemoteAddress LocalSubnet, Profile Any). The machine kept accepting LAN
connections to the dashboard ports forever after the Manager was uninstalled,
and the only code that removes that rule is the toggle being switched off on a
machine that is still installed.

These assertions also pin the names against platform_compat's constants: the
PowerShell script and the Python that creates the rule must not drift, or
uninstall would quietly remove nothing.
"""
import pathlib
import re

import platform_compat as pc

SCRIPT = (pathlib.Path(__file__).resolve().parents[1]
          / 'windows' / 'uninstall.ps1').read_text(encoding='utf-8')


def test_removes_both_scheduled_tasks():
    for task in pc.WIN_TASKS.values():
        assert f"'{task}'" in SCRIPT, f'{task} is not unregistered by uninstall.ps1'


def test_removes_the_lan_rule_the_product_created():
    assert f"Remove-NetFirewallRule -Name '{pc.WIN_FW_RULE_NAME}'" in SCRIPT
    assert f"-DisplayGroup '{pc.WIN_FW_GROUP}'" in SCRIPT


def test_rule_removal_survives_lacking_administrator():
    # $ErrorActionPreference is 'Stop' in this script: an unelevated removal must
    # not abort the uninstall halfway through.
    assert 'try {' in SCRIPT
    start = SCRIPT.index('Remove-NetFirewallRule')
    assert SCRIPT.index('try {') < start
    assert 'catch' in SCRIPT[start:]
    assert 'Paste' in SCRIPT          # tells the user what is left and how


def test_leaves_the_install_itself_alone():
    # Uninstall is not a factory reset: the repo, venv, build, logs and any model
    # servers the user started stay put, and no code here may delete them.
    # Match delete commands at a statement start, not the word anywhere - the
    # file's own header says "leaves ... model servers alone" and a substring
    # check reads 'del ' inside that sentence.
    deleters = re.findall(r'(?mi)^(?!\s*#)\s*(?:Remove-Item|Remove-Item2|del|erase|rmdir|rd|Clear-RecycleBin)\b',
                          SCRIPT)
    assert not deleters, f'uninstall.ps1 would delete files: {deleters}'
