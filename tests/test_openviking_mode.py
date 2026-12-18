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
    (ov / 'venv' / 'bin').mkdir(parents=True)
    (ov / 'embed_server.py').write_text('#')
    (ov / 'ov.conf').write_text('{}')
    (ov / 'venv' / 'bin' / 'python3').write_text('#')
    (ov / 'venv' / 'bin' / 'openviking-server').write_text('#')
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