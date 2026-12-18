"""One owner for Viking: the Manager's process tree, or systemd — never both.

Why these are pinned: the mode is a promise about the future. 'Attached to the
Manager' means memory closes when the dashboard closes; 'service' means it
answers after a reboot with the dashboard gone. The failure mode is not a crash,
it is two owners — a systemd server on :1934 and a leftover Manager child that
grabbed the file lock first — where the thing that works is whichever started
first and nothing in the UI says which. So the tests pin the handover (the side
that loses is stopped AND un-enabled), the detection (never remembered), and the
supervision cap that keeps a broken server from restarting forever.
"""
import json
import os
from pathlib import Path

import installer
import platform_compat as pc


class FakeProc:
    """Stands in for Popen: poll() is None while alive, an exit code after."""

    def __init__(self, alive=True, pid=4321):
        self.alive = alive
        self.pid = pid

    def poll(self):
        return None if self.alive else 1


def _unit_dir(monkeypatch, tmp_path, embed_cmd=None, server_cmd=None):
    units = tmp_path / 'units'
    units.mkdir(exist_ok=True)
    for name, cmd in (('openviking-embed.service', embed_cmd),
                      ('openviking-server.service', server_cmd)):
        path = units / name
        if cmd is None:
            path.unlink(missing_ok=True)      # None means "this host has no such unit"
            continue
        path.write_text('[Service]\nExecStart=%s\nRestart=always\n' % cmd)
    monkeypatch.setattr(installer, 'openviking_unit_path',
                        lambda unit: units / unit)
    return units


def _isolate_state(monkeypatch, tmp_path):
    monkeypatch.setattr(installer, 'OPENVIKING_STATE_FILE', tmp_path / 'mode.json')
    monkeypatch.setattr(installer, 'OPENVIKING_PID_FILE', tmp_path / 'children.json')
    monkeypatch.setattr(installer, 'LOG_DIR', tmp_path / 'logs')
    # The dev machine this runs on HAS live Viking units. Leaving those visible
    # makes every owner assertion quietly true for the wrong reason.
    units = tmp_path / 'units'
    units.mkdir(exist_ok=True)
    monkeypatch.setattr(installer, 'openviking_unit_path', lambda unit: units / unit)
    monkeypatch.setattr(installer, 'openviking_units_active', lambda: False)
    installer.OPENVIKING_CHILDREN.clear()
    del installer.OPENVIKING_RESTARTS[:]


# ---------------------------------------------------------------- commands ---

def test_the_manager_runs_what_systemd_would_run(monkeypatch, tmp_path):
    """ExecStart is parsed, not duplicated: a hand-edit or a newer installer's
    command is what the Manager-child mode starts."""
    _unit_dir(monkeypatch, tmp_path,
              embed_cmd='/opt/ov/venv/bin/python3 /opt/ov/embed_server.py',
              server_cmd='/opt/ov/venv/bin/openviking-server --config /opt/ov/ov.conf')
    cmds = installer.openviking_cmds()
    assert cmds['embed'] == '/opt/ov/venv/bin/python3 /opt/ov/embed_server.py'
    assert cmds['server'].endswith('--config /opt/ov/ov.conf')


def test_no_units_falls_back_to_the_install_layout(monkeypatch, tmp_path):
    """A host with the package and no service files can still attach to the
    Manager — that is the whole point of the mode on Windows."""
    _unit_dir(monkeypatch, tmp_path)          # no unit files at all
    ov = tmp_path / '.openviking'
    ov.mkdir(parents=True, exist_ok=True)
    (ov / 'embed_server.py').write_text('#')
    (ov / 'ov.conf').write_text('{}')
    # Build the venv the way THIS host would build one. A hand-written Linux tree
    # (venv/bin/python3) passed this test on the Windows runner for weeks while a
    # real Windows install — venv\Scripts\python.exe, openviking-server.exe —
    # found nothing there and the mode reported 'nothing to run'.
    venv = ov / 'venv'
    Path(pc.venv_python(venv)).parent.mkdir(parents=True, exist_ok=True)
    Path(pc.venv_python(venv)).write_text('#')
    Path(pc.venv_bin(venv, 'openviking-server')).write_text('#')
    real_home = Path.home

    def home():
        return tmp_path
    monkeypatch.setattr(installer.Path, 'home', staticmethod(home))
    try:
        cmds = installer.openviking_cmds()
    finally:
        monkeypatch.setattr(installer.Path, 'home', staticmethod(real_home))
    assert 'embed_server.py' in cmds['embed']
    assert 'ov.conf' in cmds['server']


# ------------------------------------------------------------------- mode ----

def test_default_mode_follows_what_the_host_has(monkeypatch, tmp_path):
    _isolate_state(monkeypatch, tmp_path)
    _unit_dir(monkeypatch, tmp_path, embed_cmd='a', server_cmd='b')
    assert installer.openviking_mode() == 'service'
    _unit_dir(monkeypatch, tmp_path)          # units removed
    assert installer.openviking_mode() == 'manager'


def test_manager_mode_stops_and_unenables_the_units_first(monkeypatch, tmp_path):
    """Losing side goes first, and un-enabled: otherwise the next login starts a
    second server underneath the Manager's own child."""
    _isolate_state(monkeypatch, tmp_path)
    _unit_dir(monkeypatch, tmp_path, embed_cmd='true', server_cmd='true')
    calls = []

    def fake_run(argv, timeout=30, **kw):
        calls.append(list(argv))
        return 0, ''
    monkeypatch.setattr(installer, '_run', fake_run)
    monkeypatch.setattr(installer.shutil, 'which', lambda n: '/usr/bin/systemctl')
    started = []
    monkeypatch.setattr(installer.subprocess, 'Popen',
                        lambda cmd, **kw: started.append(cmd) or FakeProc())

    ok, err, notes = installer.openviking_set_mode('manager')
    assert ok is True, err
    assert calls[0][:4] == ['systemctl', '--user', 'disable', '--now']
    assert set(calls[0][4:]) == set(installer.OPENVIKING_UNITS)
    assert len(started) == 2                       # embedder and server, ours now
    assert json.loads(installer.OPENVIKING_STATE_FILE.read_text())['mode'] == 'manager'


def test_service_mode_hands_the_ports_to_systemd_and_refuses_without_units(monkeypatch, tmp_path):
    _isolate_state(monkeypatch, tmp_path)
    _unit_dir(monkeypatch, tmp_path, embed_cmd='true', server_cmd='true')
    calls = []
    monkeypatch.setattr(installer, '_run',
                        lambda argv, timeout=30, **kw: calls.append(list(argv)) or (0, ''))
    installer.OPENVIKING_CHILDREN['server'] = FakeProc()

    ok, err, notes = installer.openviking_set_mode('service')
    assert ok is True, err
    assert calls == [['systemctl', '--user', 'enable', '--now',
                      *installer.OPENVIKING_UNITS]]
    assert not installer.OPENVIKING_CHILDREN

    _unit_dir(monkeypatch, tmp_path)               # no units on this host
    ok, err, notes = installer.openviking_set_mode('service')
    assert ok is False and 'units' in err


def test_an_invalid_mode_is_refused_not_guessed(monkeypatch, tmp_path):
    _isolate_state(monkeypatch, tmp_path)
    ok, err, notes = installer.openviking_set_mode('both')
    assert ok is False and 'service' in err and 'manager' in err


# ----------------------------------------------------------------- owner -----

def test_owner_reports_both_when_two_owners_have_appeared(monkeypatch, tmp_path):
    """'both' has to be sayable: it is the overlap the mode rule exists to
    prevent, and it arrives by other people's hands (a manual systemctl start)."""
    _isolate_state(monkeypatch, tmp_path)
    monkeypatch.setattr(installer, 'openviking_units_active', lambda: True)
    installer.OPENVIKING_CHILDREN['server'] = FakeProc()
    assert installer.openviking_owner() == 'both'

    installer.OPENVIKING_CHILDREN.clear()
    assert installer.openviking_owner() == 'service'

    monkeypatch.setattr(installer, 'openviking_units_active', lambda: False)
    installer.OPENVIKING_CHILDREN['server'] = FakeProc()
    assert installer.openviking_owner() == 'manager'
    installer.OPENVIKING_CHILDREN.clear()
    assert installer.openviking_owner() == 'none'


def test_children_survive_a_manager_restart_through_the_pid_file(monkeypatch, tmp_path):
    """The handle dies with the Manager; the child may not. Without the pid file
    the restarted Manager reports 'nobody is running Viking' while something is
    answering on :1934."""
    _isolate_state(monkeypatch, tmp_path)
    installer.OPENVIKING_CHILDREN['server'] = FakeProc(pid=os.getpid())
    installer._openviking_pidfile_write()
    installer.OPENVIKING_CHILDREN.clear()          # this is what a restart does

    assert installer.openviking_tracked_children() == ['server']
    assert installer.openviking_children_alive()['server'] is True
    assert installer.openviking_owner() == 'manager'


def test_a_dead_pid_in_the_file_is_not_reported_as_running(monkeypatch, tmp_path):
    _isolate_state(monkeypatch, tmp_path)
    (tmp_path / 'children.json').write_text(json.dumps({'server': 999999}))
    assert installer.openviking_children_alive()['server'] is False
    assert installer.openviking_owner() == 'none'


# ------------------------------------------------------------- supervision ---

def test_service_mode_is_left_to_systemd(monkeypatch, tmp_path):
    """Units carry Restart=always; a second supervisor would fight it."""
    _isolate_state(monkeypatch, tmp_path)
    monkeypatch.setattr(installer, 'openviking_mode', lambda: 'service')
    started = []
    monkeypatch.setattr(installer.subprocess, 'Popen',
                        lambda cmd, **kw: started.append(cmd) or FakeProc())
    assert installer.openviking_supervise() == []
    assert started == []


def test_a_dead_child_gets_restarted_and_the_cap_holds(monkeypatch, tmp_path):
    _isolate_state(monkeypatch, tmp_path)
    monkeypatch.setattr(installer, 'openviking_mode', lambda: 'manager')
    monkeypatch.setattr(installer, 'openviking_units_active', lambda: False)
    _unit_dir(monkeypatch, tmp_path, embed_cmd='true', server_cmd='true')
    started = []
    # A child that dies the moment it starts: the case the cap exists for (a
    # server that cannot bind its port), where 'keep trying' is a spin loop.
    monkeypatch.setattr(installer.subprocess, 'Popen',
                        lambda cmd, **kw: started.append(cmd) or FakeProc(alive=False))

    installer.OPENVIKING_CHILDREN['server'] = FakeProc(alive=False)
    installer._openviking_pidfile_write()
    installer.OPENVIKING_CHILDREN['server'] = FakeProc(alive=False)

    for _ in range(installer.KID_RESTART_MAX):
        installer.openviking_supervise()
    assert len(started) == installer.KID_RESTART_MAX
    installer.openviking_supervise()
    assert len(started) == installer.KID_RESTART_MAX   # capped, not looping


def test_the_manager_stands_down_when_systemd_took_over(monkeypatch, tmp_path):
    """One owner rule, enforced from the losing side: if the units are active,
    the Manager releases its children instead of racing them for the lock."""
    _isolate_state(monkeypatch, tmp_path)
    monkeypatch.setattr(installer, 'openviking_mode', lambda: 'manager')
    monkeypatch.setattr(installer, 'openviking_units_active', lambda: True)
    installer.OPENVIKING_CHILDREN['server'] = FakeProc()

    notes = installer.openviking_supervise()
    assert notes and 'one owner' in notes[0]
    assert not installer.OPENVIKING_CHILDREN


def test_detect_reports_mode_owner_and_reboot_together(monkeypatch, tmp_path):
    """The card needs 'up right now', 'who owns it', and 'who will own it after a
    reboot' from one call — three different questions people confuse."""
    _isolate_state(monkeypatch, tmp_path)
    monkeypatch.setattr(installer, 'openviking_mode', lambda: 'manager')
    monkeypatch.setattr(installer, 'openviking_owner', lambda: 'manager')
    monkeypatch.setattr(installer, 'openviking_units_installed', lambda: False)
    monkeypatch.setattr(installer.shutil, 'which', lambda n: None)
    d = installer.detect_openviking()
    assert d['mode'] == 'manager' and d['owner'] == 'manager'
    assert d['reboot'] == 'manager'
    assert d['service_available'] is False
    assert d['autostart'] is None


# ------------------------------------------------------- the other platform ----
# Everything above was written on a Linux box with systemd. The mode was designed
# for a Windows box that has neither, and each test here is a place where the
# Linux-shaped assumption was still in the code: where the venv's executables
# live, what a path with a space does, and which buttons do anything at all when
# there is no service manager to call.

def test_windows_fallback_looks_in_scripts_not_bin(monkeypatch, tmp_path):
    """A Windows venv has no venv/bin directory at all. A fallback that hard-codes
    bin reports 'nothing to run' for a Viking that installed perfectly, which is
    exactly the state a Windows user hits first (no units, so the fallback IS the
    answer)."""
    _unit_dir(monkeypatch, tmp_path)          # no unit files, like a Windows host
    monkeypatch.setattr(installer.pc, 'IS_WINDOWS', True)
    ov = tmp_path / '.openviking'
    scripts = ov / 'venv' / 'Scripts'
    scripts.mkdir(parents=True)
    (ov / 'embed_server.py').write_text('#')
    (ov / 'ov.conf').write_text('{}')
    (scripts / 'python.exe').write_text('#')
    (scripts / 'openviking-server.exe').write_text('#')
    monkeypatch.setattr(installer.Path, 'home', staticmethod(lambda: tmp_path))
    cmds = installer.openviking_cmds()
    assert 'Scripts' in cmds['embed'] and cmds['embed'].endswith('embed_server.py')
    assert 'openviking-server.exe' in cmds['server']


def test_paths_with_a_space_survive_the_build_and_split_round_trip(monkeypatch):
    """openviking_cmds() builds command STRINGS that children are later started
    from, and a Windows home is routinely C:\\Users\\Some One. Quoting has to be put
    on when building and taken off when splitting, in that order, or the Manager
    execs a program called 'C:\\Users\\Some'."""
    spaced = r'C:\Users\Some One'
    assert installer._ov_path_arg(spaced + r'\ov.conf') == '"C:\\Users\\Some One\\ov.conf"'
    assert installer._ov_path_arg('/home/j/ov.conf') == '/home/j/ov.conf'
    quoted = installer._ov_path_arg(spaced + r'\venv\Scripts\python.exe') + ' ' + \
        installer._ov_path_arg(spaced + r'\embed_server.py')
    monkeypatch.setattr(installer.pc, 'IS_WINDOWS', True)
    argv = installer._ov_split(quoted)
    assert len(argv) == 2
    assert argv[0].endswith('python.exe') and ' ' in argv[0]
    assert argv[1].endswith('embed_server.py')
    # POSIX: same quoting rule, and the POSIX lexer takes the quotes back off.
    monkeypatch.setattr(installer.pc, 'IS_WINDOWS', False)
    posix = installer._ov_split('"/home/Some One/venv/bin/python" "/home/Some One/embed_server.py"')
    assert posix == ['/home/Some One/venv/bin/python', '/home/Some One/embed_server.py']


def test_stop_reaches_a_child_adopted_from_the_pid_file(monkeypatch, tmp_path):
    """After a Manager restart the children are still running and the pid file is
    the only proof of them. A stop that looked only at its own handles would say
    'stopped' while a server went on holding :1934."""
    _isolate_state(monkeypatch, tmp_path)
    installer.OPENVIKING_CHILDREN.clear()
    installer.OPENVIKING_PID_FILE.write_text(json.dumps({'server': 424242}))
    killed, alive = [], {'pid': True}

    def kill_tree(pid):
        killed.append(pid)
        alive['pid'] = False

    monkeypatch.setattr(installer.pc, 'kill_tree', kill_tree)
    monkeypatch.setattr(installer.pc, 'pid_alive', lambda pid: alive['pid'])
    ok, err, stopped = installer.openviking_children_stop()
    assert ok and err is None
    assert killed == [424242]
    assert stopped == ['server (adopted)']
    installer.OPENVIKING_CHILDREN.clear()


def test_power_toggle_follows_the_owner(monkeypatch, tmp_path):
    """The power button was systemctl-only, so in manager mode -- the default on a
    host with no service manager -- it answered an error and did nothing. It has to
    start/stop the Manager's own children there, without changing the mode."""
    _isolate_state(monkeypatch, tmp_path)
    calls = []
    monkeypatch.setattr(installer, 'openviking_mode', lambda: 'manager')
    monkeypatch.setattr(installer, 'openviking_children_start',
                        lambda reason='': (calls.append(('start', reason)), (True, None))[1])
    monkeypatch.setattr(installer, 'openviking_children_stop',
                        lambda: (calls.append(('stop', None)), (True, None, ['server']))[1])
    assert installer.openviking_toggle('start') == (True, None)
    assert installer.openviking_toggle('stop') == (True, None)
    assert calls == [('start', 'toggle'), ('stop', None)]
    # service mode with no systemctl: name the way out instead of a bare error
    monkeypatch.setattr(installer, 'openviking_mode', lambda: 'service')
    monkeypatch.setattr(installer.shutil, 'which', lambda n: None)
    ok, err = installer.openviking_toggle('start')
    assert ok is None and 'Run OpenViking with the Manager' in err.replace(
        'run OpenViking with the Manager', 'Run OpenViking with the Manager')


def test_autostart_in_manager_mode_points_at_the_manager(monkeypatch, tmp_path):
    """'Start at login' in manager mode is a question about the Manager, not about
    Viking. Enabling a unit that will never run, or flipping the Manager's own
    logon setting behind the user's back, are both worse than saying where the real
    switch is."""
    _isolate_state(monkeypatch, tmp_path)
    monkeypatch.setattr(installer, 'openviking_mode', lambda: 'manager')
    monkeypatch.setattr(installer.shutil, 'which', lambda n: '/usr/bin/systemctl')
    calls = []
    monkeypatch.setattr(installer, '_run',
                        lambda *a, **k: calls.append(a) or (0, ''))
    ok, err = installer.openviking_autostart(True)
    assert ok is None and 'Manager' in err and 'service' in err.lower()
    assert calls == []          # nothing was enabled behind the user


def test_detect_reads_the_windows_venv_layout(monkeypatch, tmp_path):
    """Windows puts site-packages in venv/Lib, with no pythonX.Y directory between.
    Reading only lib/python*/ would call an installed Viking 'missing: server'."""
    _isolate_state(monkeypatch, tmp_path)
    monkeypatch.setattr(installer.pc, 'IS_WINDOWS', True)
    # the Manager's own logon task, asked rather than assumed
    tasks = {'state': 'Ready'}
    monkeypatch.setattr(installer.pc, 'win_task_states',
                        lambda: {'vllm-manager-backend': tasks['state']})
    site = tmp_path / '.openviking' / 'venv' / 'Lib' / 'site-packages'
    site.mkdir(parents=True)
    (site / 'openviking-0.5.9.dist-info').mkdir()
    monkeypatch.setattr(installer.Path, 'home', staticmethod(lambda: tmp_path))
    monkeypatch.setattr(installer, 'openviking_mode', lambda: 'manager')
    monkeypatch.setattr(installer, 'openviking_owner', lambda: 'none')
    monkeypatch.setattr(installer, 'openviking_units_installed', lambda: False)
    monkeypatch.setattr(installer, 'detect_openviking_profiles', lambda: [])
    monkeypatch.setattr(installer.shutil, 'which', lambda n: None)
    d = installer.detect_openviking()
    assert d['installed_at'] is not None
    assert d['reboot'] == 'manager'
    # turn the Manager's logon task off and the claim goes with it
    tasks['state'] = 'Disabled'
    assert installer.detect_openviking()['reboot'] == 'off'