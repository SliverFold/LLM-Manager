"""The Windows firewall step of Networking (phone access).

Windows has no systemd EnvironmentFile, so exposing the dashboard also has to
open the firewall, and the one command that does it had been failing on every
Windows machine since it was written: `New-NetFirewallRule -DisplayGroup ...` is
a parameter-binding error on Windows PowerShell 5.1 (the parameter is `-Group`;
`-DisplayGroup` is only a filter on Get/Set/Remove). The toggle then reported a
missing administrator -- a diagnosis that was never true -- while the launcher
bound 0.0.0.0 and every LAN caller timed out.

These tests run anywhere: they check the emitted command against the parameter
names that actually exist on 5.1 (verified with Get-Command on a Windows 11
guest), and they check that the failure message tells the truth about why.
"""
import re
from types import SimpleNamespace

import platform_compat as pc

# Verified live: (Get-Command New-NetFirewallRule).Parameters.Keys on Windows
# PowerShell 5.1 contains Group/DisplayName/Name/... and NOT DisplayGroup.
NEW_RULE_PARAMS = {
    'Name', 'DisplayName', 'Group', 'Description', 'Direction', 'Action',
    'Protocol', 'LocalPort', 'RemotePort', 'RemoteAddress', 'Profile',
    'Enabled', 'Program', 'Service', 'InterfaceAlias', 'LocalUser',
    'ErrorAction',
}
REMOVE_RULE_PARAMS = {
    'Name', 'DisplayName', 'DisplayGroup', 'Group', 'Program', 'Service',
    'Protocol', 'LocalPort', 'RemotePort', 'RemoteAddress', 'Profile',
    'ErrorAction',
}


def _params(cmd, verb):
    """Every -Parameter used in the segment that invokes `verb`. Anchored to a
    space so hyphens inside a rule name ('LLM-Manager-LAN') or the verb itself
    ('Remove-NetFirewallRule') are not read as parameters."""
    segs = [s for s in cmd.split(';') if verb in s]
    assert segs, f'no {verb} in: {cmd}'
    return {m.group(1) for seg in segs for m in re.finditer(r'(?<=\s)-(\w+)', seg)}


def test_create_only_uses_parameters_ps_5_1_binds():
    create, _remove = pc.win_fw_commands((9000, 3000))
    used = _params(create, 'New-NetFirewallRule')
    unknown = used - NEW_RULE_PARAMS
    assert not unknown, f'New-NetFirewallRule has no {sorted(unknown)} on PS 5.1'
    # The regression itself, named, so the fix cannot quietly come back.
    assert 'DisplayGroup' not in used


def test_remove_only_uses_parameters_ps_5_1_binds():
    _create, remove = pc.win_fw_commands((9000, 3000))
    used = _params(remove, 'Remove-NetFirewallRule')
    assert not used - REMOVE_RULE_PARAMS, sorted(used - REMOVE_RULE_PARAMS)


def test_rule_is_scoped_to_the_local_subnet_not_the_world():
    create, _ = pc.win_fw_commands((9000, 3000))
    assert '-RemoteAddress LocalSubnet' in create
    assert '-Action Allow' in create and '-Direction Inbound' in create
    # Both sides of the pair, or a phone can load the page and not the API.
    assert '-LocalPort 9000,3000' in create


def _fake_pw(res):
    class R:
        returncode = res[0]
        stdout = res[1]
        stderr = res[2]
    calls = []

    def call(cmd, timeout=60, **kw):
        calls.append(cmd)
        return R()
    return call, calls


def _windows(monkeypatch):
    monkeypatch.setattr(pc, 'IS_WINDOWS', True)


def test_parameter_failure_is_not_reported_as_needing_admin(monkeypatch):
    """The exact stderr the old command produced on Windows 11. Calling this an
    administrator problem hid the only real cause."""
    _windows(monkeypatch)
    err = ("New-NetFirewallRule : A parameter cannot be found that matches "
           "parameter name 'DisplayGroup'.")
    pw, _calls = _fake_pw((1, '', err))
    monkeypatch.setattr(pc, '_powershell', pw)
    ok, msg = pc.set_lan_firewall_rules(True, ports=(9000, 3000))
    assert ok is False
    assert 'needs administrator' not in msg
    assert 'New-NetFirewallRule' in msg          # a paste-able command
    assert err in msg                            # and the real reason


def test_access_denied_is_reported_as_elevation(monkeypatch):
    _windows(monkeypatch)
    pw, _calls = _fake_pw((1, '', 'Access is denied. '))
    monkeypatch.setattr(pc, '_powershell', pw)
    ok, msg = pc.set_lan_firewall_rules(True, ports=(9000, 3000))
    assert ok is False and 'needs administrator' in msg


def test_success_says_which_ports_opened(monkeypatch):
    _windows(monkeypatch)
    pw, calls = _fake_pw((0, '', ''))
    monkeypatch.setattr(pc, '_powershell', pw)
    ok, msg = pc.set_lan_firewall_rules(True, ports=(9000, 3000))
    assert ok is True and '9000,3000' in msg
    assert 'New-NetFirewallRule' in calls[0]


def test_turning_it_off_removes_the_rule_it_created(monkeypatch):
    """A rule left behind is a door left open after Networking is switched off."""
    _windows(monkeypatch)
    pw, calls = _fake_pw((0, '', ''))
    monkeypatch.setattr(pc, '_powershell', pw)
    ok, _msg = pc.set_lan_firewall_rules(False, ports=(9000, 3000))
    assert ok is True
    remove_cmd = calls[0]
    assert 'Remove-NetFirewallRule' in remove_cmd
    assert pc.WIN_FW_RULE_NAME in remove_cmd


# --- is the Windows firewall on at all? --------------------------------------
# Networking diagnostics used to answer 'unknown' on Windows, which is the one
# platform where the firewall is what breaks LAN access. Get-NetFirewallProfile
# costs 4.9 s on the test VM; `netsh advfirewall show allprofiles state` answers
# in 0.05 s (captured below), and the cmdlet path stays as the fallback for a
# localized install where 'State ON/OFF' is not the vocabulary.

# Captured: netsh advfirewall show allprofiles state
NETSH_PROFILES = (
    '\r\nDomain Profile Settings:\r\n-------\r\nState                                 ON\r\n'
    '\r\nPrivate Profile Settings:\r\n-------\r\nState                                 ON\r\n'
    '\r\nPublic Profile Settings:\r\n-------\r\nState                                 ON\r\n'
    'Ok.\r\n')


def test_firewall_status_reads_netsh_profiles_without_powershell(monkeypatch):
    monkeypatch.setattr(pc, 'IS_WINDOWS', True)
    monkeypatch.setattr(pc, '_netsh', lambda args, timeout=30:
                        SimpleNamespace(returncode=0, stdout=NETSH_PROFILES, stderr=''))
    monkeypatch.setattr(pc, '_powershell', lambda cmd, timeout=30:
                        (_ for _ in ()).throw(AssertionError('spent 4.9 s on PowerShell')))
    assert pc.win_firewall_status() == 'on'


def test_firewall_status_reports_an_all_off_firewall(monkeypatch):
    monkeypatch.setattr(pc, 'IS_WINDOWS', True)
    monkeypatch.setattr(pc, '_netsh', lambda args, timeout=30:
                        SimpleNamespace(returncode=0,
                                        stdout=NETSH_PROFILES.replace('ON', 'OFF'),
                                        stderr=''))
    monkeypatch.setattr(pc, '_powershell', lambda cmd, timeout=30:
                        SimpleNamespace(returncode=0, stdout='0,0,0', stderr=''))
    assert pc.win_firewall_status() == 'off'


def test_firewall_status_falls_back_when_netsh_says_nothing(monkeypatch):
    """A localized or blocked netsh must not read as 'the firewall is off'."""
    monkeypatch.setattr(pc, 'IS_WINDOWS', True)
    monkeypatch.setattr(pc, '_netsh', lambda args, timeout=30:
                        SimpleNamespace(returncode=0,
                                        stdout='Status                                  EIN\r\n',
                                        stderr=''))
    monkeypatch.setattr(pc, '_powershell', lambda cmd, timeout=30:
                        SimpleNamespace(returncode=0, stdout='1,1,1', stderr=''))
    assert pc.win_firewall_status() == 'on'
