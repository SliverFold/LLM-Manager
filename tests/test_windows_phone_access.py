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
import sys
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


def _capturing_powershell(monkeypatch, returncode=0, stdout=''):
    calls = []

    def fake(command, timeout=30):
        calls.append(command)
        return SimpleNamespace(
            returncode=returncode, stdout=stdout,
            stderr='Access is denied.' if returncode else '')

    monkeypatch.setattr(pc, '_powershell', fake)
    return calls


def _no_netsh(monkeypatch):
    """Force the PowerShell path in tests that are about the cmdlet contract.

    The Windows firewall checks ask `netsh` first (0.05-0.34 s vs 5-9 s for the
    cmdlets), so on a real Windows runner an unstubbed netsh answers these tests
    for itself and the cmdlet assertions describe a call that never happened.
    Making netsh unavailable is what the code's fallback branch is for; the netsh
    path is covered in test_windows_firewall_rules.py and
    test_windows_lan_firewall_state.py.
    """
    def _missing(args, timeout=30):
        raise FileNotFoundError('netsh')
    monkeypatch.setattr(pc, '_netsh', _missing)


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


_BLOCK_LINE = ('C:\\users\\mgrtest\\appdata\\local\\programs\\python\\python312\\python.exe'
               '|TCP Query User{A9D448A8-E477-4B0B-9A88-C9568CD10BB8}'
               '|Public')


def test_the_toggle_names_the_block_rule_that_defeats_it(monkeypatch):
    """Measured on a real Windows install: Networking reported 'Firewall opened
    for LAN callers' and meant it, while an enabled inbound BLOCK for
    python.exe -- which Windows writes on the Public profile when a firewall
    prompt is dismissed -- outranked that Allow and dropped every LAN SYN. The
    pairing URL timed out forever; the same request answered 403 the moment the
    block was flipped. A success message that promises access the firewall is
    refusing is worse than no message."""
    monkeypatch.setattr(pc, 'IS_WINDOWS', True)
    _no_netsh(monkeypatch)
    exe = _BLOCK_LINE.split('|')[0]
    calls = _capturing_powershell(monkeypatch, stdout=_BLOCK_LINE)
    ok, msg = pc.set_lan_firewall_rules(True, ports=(9000, 3000), watch=(exe,))
    assert ok
    assert 'Firewall opened' in msg
    assert 'BLOCKING' in msg and 'Public' in msg, msg
    assert 'Set-NetFirewallRule' in msg, 'the message must carry the command that clears it'
    query = [c for c in calls if 'Action Block' in c]
    assert query, 'the block rules were never looked for'
    # $_.Program is null on every rule that is not program-scoped, so reaching
    # for a method on it aborts the whole pipeline and the search reports a
    # clean firewall. The program has to come from the application filter.
    assert 'Get-NetFirewallApplicationFilter' in query[0], query[0]
    assert '$_.Program.' not in query[0], 'null-unsafe method call on $_.Program'


def test_a_clean_firewall_gets_no_conflict_sentence(monkeypatch):
    """The repair runs on every toggle-on, so it must stay silent when there is
    nothing wrong -- a scary sentence on a healthy machine is its own bug."""
    monkeypatch.setattr(pc, 'IS_WINDOWS', True)
    _no_netsh(monkeypatch)
    calls = _capturing_powershell(monkeypatch)
    ok, msg = pc.set_lan_firewall_rules(True, ports=(9000, 3000), watch=(sys.executable,))
    assert ok and 'Firewall opened' in msg and 'BLOCKING' not in msg
    assert len(calls) == 2, 'expected the create plus one block-rule query'


def test_windows_firewall_status_is_a_real_answer_not_a_shrug(monkeypatch):
    """The Networking panel printed 'unknown' for every Windows install — the one
    platform where the firewall is the thing that breaks LAN access. Reading the
    profile Enabled flags needs no elevation, and a failed probe still has to
    refuse rather than guess."""
    monkeypatch.setattr(pc, 'IS_WINDOWS', True)
    _no_netsh(monkeypatch)
    _capturing_powershell(monkeypatch, stdout='1,1,1\n')
    assert pc.win_firewall_status() == 'on'
    _capturing_powershell(monkeypatch, stdout='0,0,0')
    assert pc.win_firewall_status() == 'off'
    _capturing_powershell(monkeypatch, returncode=1, stdout='')
    assert pc.win_firewall_status() == 'unknown', 'a failed probe must not claim either way'
    monkeypatch.setattr(pc, 'IS_WINDOWS', False)
    assert pc.win_firewall_status() == 'unknown', 'must not shell out to PowerShell on Linux'


def test_a_venv_watch_covers_the_base_interpreter(monkeypatch):
    """Windows fires program firewall rules on the process IMAGE, and a venv
    python.exe re-execs its base interpreter, so the image is the base python
    while sys.executable names the venv path. Watching only sys.executable
    reported a clean firewall on the machine where a Block rule for the base
    python.exe was the whole outage."""
    monkeypatch.setattr(sys, 'executable', r'C:\app\.venv\Scripts\python.exe')
    monkeypatch.setattr(sys, '_base_executable', r'C:\Python312\python.exe')
    watch = pc.watched_interpreters()
    assert r'C:\app\.venv\Scripts\python.exe' in watch
    assert r'C:\Python312\python.exe' in watch, 'the image Windows matches is missing'
    assert len(watch) == len(set(watch)), 'no duplicates'


def test_turning_networking_on_twice_still_repairs_the_firewall(monkeypatch):
    """The repair has to be reachable without ceremony. On the measured machine
    Networking was already on -- turned on by a build whose rule creation was
    broken -- so the toggle short-circuited, answered without a word about the
    firewall, and the user could only fix it by switching Networking off and
    waiting for both services to re-bind."""
    import app
    monkeypatch.setattr(pc, 'IS_WINDOWS', True)
    monkeypatch.setattr(pc, 'windows_manager_ports', lambda: (9000, 3000))
    seen = []

    def fake_fw(want, ports=(), watch=()):
        seen.append((want, ports, watch))
        return True, 'Firewall opened for LAN callers on port(s) 9000,3000.'

    monkeypatch.setattr(pc, 'set_lan_firewall_rules', fake_fw)
    monkeypatch.setattr(app, '_phone_state',
                        lambda: ({'HOST': '0.0.0.0'}, ['HOST'], 'mk-test', True))
    r = app.app.test_client().post('/api/phone-access', json={'enabled': True})
    assert r.status_code == 200
    body = r.get_json()
    assert body['message'].startswith('Networking was already on. Firewall opened'), body
    assert seen and seen[0][0] is True and list(seen[0][1]) == [9000, 3000]
    assert sys.executable in seen[0][2], 'the Manager must watch its own interpreter'
