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
from types import SimpleNamespace

import pytest

import platform_compat as pc


def _probe(monkeypatch, stdout, ports=(9000, 3000), watch=()):
    monkeypatch.setattr(pc, 'IS_WINDOWS', True)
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
