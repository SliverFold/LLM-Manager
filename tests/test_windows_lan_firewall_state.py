"""On Windows 'Networking is on' and 'a phone can reach it' are two facts.

Finding (Windows test VM, 0.5.588): the LAN firewall allow rule is created only
by the Networking toggle's POST. Uninstall removed it - and before 0.5.589 it
removed nothing firewall-related at all, which was the other half of the problem -
leaving config saying HOST=0.0.0.0 while the firewall was shut. Measured after
that uninstall: the dashboard answered a bare connect failure on :3000 from the
LAN (not even the auth wall's 403), :9000 got through only because a
prompt-created python.exe rule happened to allow Any remote, and
/api/phone-access still answered enabled:true with no hint of any of it.

So the GET now reads the rule and reports it. These tests pin the reading.
"""
import json
import re
from types import SimpleNamespace

import pytest

import platform_compat as pc


def _probe(monkeypatch, stdout, ports=(9000, 3000), watch=()):
    monkeypatch.setattr(pc, 'IS_WINDOWS', True)

    def _no_netsh(args, timeout=30):
        raise FileNotFoundError('netsh')
    # These cases exercise the PowerShell parser, so the netsh fast path is made
    # unavailable on purpose — its own tests are below.
    monkeypatch.setattr(pc, '_netsh', _no_netsh)
    monkeypatch.setattr(pc, '_powershell',
                        lambda cmd, timeout=30: SimpleNamespace(returncode=0,
                                                                stdout=stdout, stderr=''))
    return pc.lan_firewall_state(ports=ports, watch=watch)


@pytest.mark.parametrize('stdout,want', [
    # rule gone: the case that was invisible
    ('absent', 'missing'),
    # present and exactly what the product asks for
    ('present|True|9000,3000|LocalSubnet', 'ok'),
    # present but switched off by hand
    ('present|False|9000,3000|LocalSubnet', 'disabled'),
    # written for other ports (a port change, or an older install)
    ('present|True|9000|LocalSubnet', 'stale'),
    # broader than the product ever asks for
    ('present|True|9000,3000|Any', 'wide'),
    ('present|True|Any|LocalSubnet', 'wide'),
    # the query failed: must not be reported as ok
    ('', 'unknown'),
    ('Access denied', 'unknown'),
])
def test_lan_firewall_state_reads_the_rule(monkeypatch, stdout, want):
    state, note = _probe(monkeypatch, stdout)
    assert state == want
    assert note if want != 'ok' else note == ''


def test_block_rule_for_the_manager_outranks_the_allow(monkeypatch):
    monkeypatch.setattr(pc, 'find_program_block_rules',
                        lambda exes: [{'program': 'c:\\python312\\python.exe',
                                       'name': 'Block-Py', 'profile': 'Public'}])
    state, note = _probe(monkeypatch, 'present|True|9000,3000|LocalSubnet',
                         watch=('c:\\python312\\python.exe',))
    assert state == 'blocked'
    assert 'python312' in note and 'Set-NetFirewallRule' in note


def test_linux_has_nothing_to_report(monkeypatch):
    monkeypatch.setattr(pc, 'IS_WINDOWS', False)
    called = []
    monkeypatch.setattr(pc, '_powershell',
                        lambda *a, **k: called.append(a) or SimpleNamespace(returncode=0, stdout='', stderr=''))
    assert pc.lan_firewall_state() == ('ok', '')
    assert called == []          # never asks PowerShell on Linux


def test_get_reports_it_to_the_panel(monkeypatch):
    """The panel shows only `message`, so the note has to travel in it."""
    import app as backend

    monkeypatch.setattr(backend, '_phone_state', lambda: ({}, [], 'tok123', True))
    monkeypatch.setattr(backend.pc, 'IS_WINDOWS', True)
    monkeypatch.setattr(backend.pc, 'lan_firewall_state',
                        lambda ports, watch: ('missing', 'no LAN allow rule exists'))
    with backend.app.app_context():
        data = json.loads(backend.phone_access_get().get_data())
    assert data['enabled'] is True and data['firewall'] == 'missing'
    assert 'no LAN allow rule exists' in data['message']


def test_get_stays_quiet_when_the_rule_is_right(monkeypatch):
    import app as backend

    monkeypatch.setattr(backend, '_phone_state', lambda: ({}, [], 'tok123', True))
    monkeypatch.setattr(backend.pc, 'IS_WINDOWS', True)
    monkeypatch.setattr(backend.pc, 'lan_firewall_state', lambda ports, watch: ('ok', ''))
    with backend.app.app_context():
        data = json.loads(backend.phone_access_get().get_data())
    assert data['firewall'] == 'ok' and data['message'] == ''


# ---------------------------------------------------------------------------
# The netsh fast path (0.5.593), measured on the Windows test VM: the PowerShell
# rule read took 9.1 s and the program-Block scan 5.2 s, both inside one
# GET /api/phone-access, so Settings -> Networking sat at 'checking' for ten
# seconds every time it opened (10.4 s on the guest vs 0.004 s on Linux). netsh
# answers the same questions in 0.05-0.34 s. These tests pin that it reads the
# SAME states, and that anything it cannot read — localized labels, a foreign
# rule that borrowed our display name — goes back to the cmdlets instead of
# being guessed at.

# Captured verbatim: netsh advfirewall firewall show rule name="LLM Manager dashboard (LAN)"
NETSH_OK = (
    '\r\nRule Name: LLM Manager dashboard (LAN)\r\n'
    '--------------------------------------\r\n'
    'Description:\r\nGrouping: LLM Manager\r\nEnabled: Yes\r\nDirection: In\r\n'
    'Profiles: Any\r\nLocalIP: Any\r\nRemoteIP: LocalSubnet\r\nProtocol: TCP\r\n'
    'LocalPort: 9000,3000\r\nRemotePort: Any\r\nEdge traversal: No\r\n'
    'Action: Allow\r\n\r\nOk.\r\n')


def _netsh_only(monkeypatch, rule_text, dump_text=None):
    """netsh answers everything; if the code falls back to PowerShell the test
    fails, which is part of the point."""
    monkeypatch.setattr(pc, 'IS_WINDOWS', True)

    def fake_netsh(args, timeout=30):
        return SimpleNamespace(returncode=0,
                               stdout=dump_text if 'verbose' in args else rule_text,
                               stderr='')
    monkeypatch.setattr(pc, '_netsh', fake_netsh)

    def no_powershell(cmd, timeout=30):
        raise AssertionError('fell back to PowerShell for an English install')
    monkeypatch.setattr(pc, '_powershell', no_powershell)
    return pc.lan_firewall_state(ports=(9000, 3000), watch=())


@pytest.mark.parametrize('field,after,want', [
    ('LocalPort', '9000,3000', 'ok'),
    ('LocalPort', 'Any', 'wide'),
    ('LocalPort', '9000', 'stale'),
    ('Enabled', 'Yes', 'ok'),
    ('Enabled', 'No', 'disabled'),
    ('RemoteIP', 'LocalSubnet', 'ok'),
    ('RemoteIP', 'Any', 'wide'),
])
def test_netsh_fast_path_reads_the_same_states(monkeypatch, field, after, want):
    text = re.sub(rf'(?m)^{field}:.*$', f'{field}: {after}', NETSH_OK)
    state, note = _netsh_only(monkeypatch, text)
    assert state == want
    assert note if want != 'ok' else note == ''


def test_netsh_reads_a_missing_rule_without_touching_powershell(monkeypatch):
    state, note = _netsh_only(monkeypatch, '\r\nNo rules match. Ok.\r\n')
    assert state == 'missing' and 'no LAN allow rule' in note


def test_localized_netsh_output_goes_back_to_the_cmdlets(monkeypatch):
    """German Windows: reading 'Aktiviert: Ja' as 'Enabled: Yes' would call a
    broken firewall healthy, so an unrecognized vocabulary must fall back."""
    german = (NETSH_OK.replace('Rule Name:', 'Regelname:')
              .replace('Enabled: Yes', 'Aktiviert: Ja')
              .replace('LocalPort:', 'Lokaler Port:')
              .replace('RemoteIP:', 'Entfernte IP:'))
    monkeypatch.setattr(pc, 'IS_WINDOWS', True)
    monkeypatch.setattr(pc, '_netsh', lambda args, timeout=30:
                        SimpleNamespace(returncode=0, stdout=german, stderr=''))
    monkeypatch.setattr(pc, '_powershell', lambda cmd, timeout=30:
                        SimpleNamespace(returncode=0,
                                        stdout='present|True|9000,3000|LocalSubnet',
                                        stderr=''))
    assert pc.lan_firewall_state(ports=(9000, 3000), watch=())[0] == 'ok'


def test_a_foreign_rule_that_borrowed_our_name_is_not_judged_as_ours(monkeypatch):
    foreign = NETSH_OK.replace('Grouping: LLM Manager', 'Grouping: Some other app')
    monkeypatch.setattr(pc, 'IS_WINDOWS', True)
    monkeypatch.setattr(pc, '_netsh', lambda args, timeout=30:
                        SimpleNamespace(returncode=0, stdout=foreign, stderr=''))
    asked = []

    def ps(cmd, timeout=30):
        asked.append(cmd)
        return SimpleNamespace(returncode=0, stdout='absent', stderr='')
    monkeypatch.setattr(pc, '_powershell', ps)
    state, _ = pc.lan_firewall_state(ports=(9000, 3000), watch=())
    assert state == 'missing' and asked, 'the cmdlet query has to answer for a foreign rule'


# Captured from `... show rule dir=in name=all verbose` on the same VM (0.34 s
# for all 274 inbound rules; the plain dump has no Program field at all).
NETSH_BLOCK_DUMP = (
    '\r\nRule Name: Python (Public block)\r\n'
    '--------------------------------------\r\n'
    'Enabled: Yes\r\nDirection: In\r\nProfiles: Public\r\nAction: Block\r\n'
    'Program:  C:\\users\\mgrtest\\appdata\\local\\programs\\python\\python312\\python.exe\r\n'
    '\r\n'
    'Rule Name: Python (Private allow)\r\n'
    '--------------------------------------\r\n'
    'Enabled: Yes\r\nDirection: In\r\nProfiles: Private\r\nAction: Allow\r\n'
    'Program:  C:\\users\\mgrtest\\appdata\\local\\programs\\python\\python312\\python.exe\r\n'
    '\r\nOk.\r\n')


def test_netsh_dump_finds_only_the_block_rule(monkeypatch):
    monkeypatch.setattr(pc, 'IS_WINDOWS', True)
    monkeypatch.setattr(pc, '_netsh', lambda args, timeout=30:
                        SimpleNamespace(returncode=0, stdout=NETSH_BLOCK_DUMP, stderr=''))
    monkeypatch.setattr(pc, '_powershell', lambda cmd, timeout=30:
                        SimpleNamespace(returncode=0, stdout='', stderr=''))
    hits = pc.find_program_block_rules(
        ['C:\\Users\\mgrtest\\AppData\\Local\\Programs\\Python\\Python312\\python.exe'])
    assert len(hits) == 1, hits
    assert hits[0]['profile'] == 'Public'
    assert 'Set-NetFirewallRule' in pc.block_rule_note(hits)


def test_netsh_dump_with_our_names_only_skips_the_cmdlets(monkeypatch):
    """No conflict is an answer, not a reason to spend 5 more seconds checking."""
    monkeypatch.setattr(pc, 'IS_WINDOWS', True)
    monkeypatch.setattr(pc, '_netsh', lambda args, timeout=30:
                        SimpleNamespace(returncode=0,
                                        stdout=NETSH_BLOCK_DUMP.replace('Action: Block',
                                                                        'Action: Allow'),
                                        stderr=''))
    monkeypatch.setattr(pc, '_powershell', lambda cmd, timeout=30:
                        SimpleNamespace(returncode=0, stdout='not|empty|at-all', stderr=''))
    assert pc.find_program_block_rules(
        ['C:\\Users\\mgrtest\\AppData\\Local\\Programs\\Python\\Python312\\python.exe']) == []
