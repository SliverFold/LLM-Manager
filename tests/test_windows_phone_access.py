"""Phone access on Windows has two extra failure modes Linux does not have.

`Settings > Networking` writes HOST=0.0.0.0 + a pairing token into
config/security.env and restarts both services. On Linux systemd units load that
file through EnvironmentFile, so the restart rebinds. On Windows neither half
exists: the scheduled task was registered with `-BindHost 127.0.0.1` and ignores
later requests, and the firewall denies inbound by default — so the toggle
reported success while the dashboard stayed unreachable from the LAN
(verified against a real Windows install: security.env correct, sockets still
127.0.0.1:9000/3000, zero firewall rules).
"""
import pathlib
import re
from types import SimpleNamespace

import platform_compat as pc

REPO = pathlib.Path(__file__).resolve().parents[1]


def _launcher():
    return (REPO / 'windows' / 'launcher.ps1').read_text(encoding='utf-8')


def test_launcher_imports_security_env_into_the_child():
    """systemd gets these variables through EnvironmentFile; the Windows launcher
    is the only equivalent. Without MANAGER_TOKEN the backend answers /api for any
    LAN caller (measured on a real install: an unauthenticated browser on the
    network got live system stats through the :3000 proxy)."""
    src = _launcher()
    assert 'config\\security.env' in src, 'launcher no longer reads security.env'
    assert re.search(r'Set-Item\s+-Path\s+"Env:\$k"', src), 'security.env pairs not exported'
    assert 'Remove-Item "Env:$stale"' in src, \
        'Networking off must drop the token again, not leave it in the loop env'
    assert re.search(r"\$bind\s*=\s*if\s*\(\s*\$sec\['HOST'\]\s*\)", src), \
        'security.env HOST must win over the frozen task -BindHost'
    assert re.search(r'if\s*\(\s*\$sec\[.HOSTNAME.\]\s*\)', src) or '$env:HOSTNAME = $bind' in src, \
        'frontend bind not resolved'
    assert '$env:HOST = $BindHost' not in src, 'backend still pinned to the task arg'
    assert '$env:HOSTNAME = $BindHost' not in src, 'frontend still pinned to the task arg'


def test_restart_does_not_repin_the_loopback_bind(monkeypatch):
    """restart_manager_windows used to pass os.environ['HOST'] — the value this
    very process started with, which silently undid a Networking toggle."""
    seen = {}

    def fake_popen(argv, **kwargs):
        seen['argv'] = argv
        return None

    monkeypatch.setattr(pc.subprocess, 'Popen', fake_popen)
    pc.restart_manager_windows('backend', delay=1)
    argv = seen['argv']
    assert '-BindHost' not in argv, argv
    assert argv[-5:] == ['restart', '-Component', 'backend', '-DelaySeconds', '1'], argv


def _capturing_powershell(monkeypatch, returncode=0):
    calls = []

    def fake(command, timeout=30):
        calls.append(command)
        return SimpleNamespace(
            returncode=returncode, stdout='',
            stderr='Access is denied.' if returncode else '')

    monkeypatch.setattr(pc, '_powershell', fake)
    return calls


def test_windows_frontend_installs_the_gateway_wrapper():
    """manager-server.js stamps the real client socket and makes pairing work.
    The Windows frontend build shipped stock Next server.js, so once Networking
    was on the guest answered 403 for every /api call, ?token= seeded no cookie,
    and the Manager's own local browser was locked out of its own dashboard."""
    src = (REPO / 'frontend' / 'build.ps1').read_text(encoding='utf-8')
    assert "Copy-Item -Force 'manager-server.js' \"$sa\\server.js\"" in src, \
        'gateway wrapper no longer installed as server.js'
    assert 'server-real.js' in src, 'real Next server not preserved'
    assert "if ($head -notmatch 'server-real" in src, \
        're-running the build must not overwrite server-real.js with the wrapper'


def test_firewall_rules_are_scoped_to_the_local_subnet(monkeypatch):
    monkeypatch.setattr(pc, 'IS_WINDOWS', True)
    calls = _capturing_powershell(monkeypatch)
    ok, msg = pc.set_lan_firewall_rules(True, ports=(9000, 3000))
    assert ok, msg
    assert len(calls) == 1
    cmd = calls[0]
    assert '-RemoteAddress LocalSubnet' in cmd, 'rule must not open every remote address'
    assert '-LocalPort 9000,3000' in cmd
    assert '-Action Allow' in cmd and '-Direction Inbound' in cmd
    assert f"Remove-NetFirewallRule -Name '{pc.WIN_FW_RULE_NAME}'" in cmd, \
        'its own rule must go before a new one is created'


def test_off_removes_the_group(monkeypatch):
    """Off must clear both the rule this build creates (by name) and anything an
    older build left in the group -- a rule left behind is a door left open."""
    monkeypatch.setattr(pc, 'IS_WINDOWS', True)
    calls = _capturing_powershell(monkeypatch)
    ok, msg = pc.set_lan_firewall_rules(False)
    assert ok and msg == ''
    cmd = calls[0]
    assert f"Remove-NetFirewallRule -Name '{pc.WIN_FW_RULE_NAME}'" in cmd
    assert "Remove-NetFirewallRule -DisplayGroup 'LLM Manager'" in cmd


def test_admin_failure_is_reported_not_swallowed(monkeypatch):
    """A non-elevated Manager cannot add rules; the toggle must say so instead of
    claiming networking is on."""
    monkeypatch.setattr(pc, 'IS_WINDOWS', True)
    _capturing_powershell(monkeypatch, returncode=1)
    ok, msg = pc.set_lan_firewall_rules(True, ports=(9000, 3000))
    assert not ok
    assert 'administrator' in msg and 'New-NetFirewallRule' in msg and 'LocalSubnet' in msg, msg


def test_linux_never_touches_the_firewall(monkeypatch):
    calls = _capturing_powershell(monkeypatch)
    monkeypatch.setattr(pc, 'IS_WINDOWS', False)
    ok, msg = pc.set_lan_firewall_rules(True)
    assert ok and msg == '' and calls == []
