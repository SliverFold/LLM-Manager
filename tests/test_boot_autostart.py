"""The Settings 'start at boot' toggle: does the MANAGER answer its dashboard
ports after a reboot?

Why these are pinned: an AppImage install normally runs a private backend inside
its own window process (app-run mode), so after a reboot nobody is listening on
3100/3101 and a plain browser (Firefox, or a phone) gets a refused connection
while the Manager looks perfectly installed. The old route answered
{enabled: false} for it and stopped there — a machine that never had anything to
enable and a machine whose units were merely switched off looked identical, and
neither path could create the missing services. The three invariants that make
the toggle trustworthy: the state comes from the service manager (never from the
last value we wrote), a missing install is answered by installing it rather than
by reporting 'off', and turning it on never stops the stack that is serving the
click.
"""
import subprocess

import app as appmod

REPO_UNITS = ('vllm-manager-backend.service', 'vllm-manager-frontend.service')
APP_UNITS = ('llm-manager-backend.service', 'llm-manager-frontend.service')


def _done(argv, out=''):
    return subprocess.CompletedProcess(list(argv), 0, out, '')


def _family(unit):
    """'llm-manager-backend.service' -> 'llm-manager' (the unit name is the only
    thing the real systemctl is asked about, so the fake must read it too)."""
    return str(unit).removesuffix('.service').rsplit('-', 1)[0]


class FakeSystemctl:
    """A systemd that keeps answers in a set instead of a fixture: `enable`
    changes what the next `is-enabled` says, so a test can assert the route
    reports the state it READ BACK rather than the state it asked for. Every
    argv is recorded so another test can prove nothing stopped or restarted the
    live stack."""

    def __init__(self, enabled=(), active=(), unit_dir=None, record=None):
        self.enabled, self.active = set(enabled), set(active)
        self.unit_dir, self.calls = unit_dir, (record if record is not None else [])

    def __call__(self, argv, **kw):
        argv = [str(a) for a in argv]
        self.calls.append(argv)
        if len(argv) > 1 and argv[1] == 'install-service':
            # The AppImage installing itself as the service: it writes both
            # units, and (unless asked to disable) enables them.
            for fam in ('llm-manager',):
                for c in ('backend', 'frontend'):
                    if self.unit_dir is not None:
                        (self.unit_dir / f'{fam}-{c}.service').write_text('[Unit]\n')
                if 'disable-only' not in argv:
                    self.enabled.add(fam)
            return _done(argv)
        verb = argv[2] if len(argv) > 2 else ''
        unit = argv[3] if len(argv) > 3 else ''
        if verb == 'is-enabled':
            return _done(argv, 'enabled\n' if _family(unit) in self.enabled else 'disabled\n')
        if verb == 'is-active':
            return _done(argv, 'active\n' if _family(unit) in self.active else 'inactive\n')
        fams = {_family(u) for u in argv[3:]}
        if verb == 'enable':
            self.enabled |= fams
        elif verb == 'disable':
            self.enabled -= fams
        elif verb == 'start':
            self.active |= fams
        elif verb == 'stop':
            self.active -= fams
        return _done(argv)

    def verbs(self):
        return [c[2] for c in self.calls if len(c) > 2 and c[0] == 'systemctl']


def _systemd(monkeypatch, tmp_path, *, enabled=(), active=(), units=APP_UNITS, record=None):
    """Point the whole systemd surface at fakes: unit FILES in a temp dir (that
    is what 'installed' means) and systemctl answers from the FakeSystemctl."""
    for u in units:
        (tmp_path / u).write_text('[Unit]\n')
    monkeypatch.setattr(appmod, '_unit_file_dir', lambda: tmp_path)
    monkeypatch.setattr(appmod.shutil, 'which', lambda name: '/usr/bin/systemctl')
    fake = FakeSystemctl(enabled=enabled, active=active, unit_dir=tmp_path, record=record)
    monkeypatch.setattr(appmod.subprocess, 'run', fake)
    return fake


def _client():
    appmod.app.config['TESTING'] = True
    return appmod.app.test_client()


def _post(client, body):
    return client.post('/api/autostart', json=body)


# ---------------------------------------------------------------- state -----

def test_installed_but_disabled_units_read_as_off(tmp_path, monkeypatch):
    monkeypatch.setattr(appmod.pc, 'IS_WINDOWS', False)
    _systemd(monkeypatch, tmp_path, active=('llm-manager',))
    st = appmod.manager_autostart_state()
    assert st['platform'] == 'systemd' and st['installed'] is True
    assert st['family'] == 'llm-manager'
    assert st['enabled'] is False and st['active'] is True
    assert st['mode'] == 'service'          # the units are holding the ports
    assert st['can_install'] is False       # there is nothing left to install


def test_half_enabled_units_read_as_off(tmp_path, monkeypatch):
    """Backend enabled, frontend not: the dashboard would come back on 3100 with
    nothing on 3101, which is a broken boot, so the toggle must not read as on."""
    monkeypatch.setattr(appmod.pc, 'IS_WINDOWS', False)

    def fake_run(argv, **kw):
        argv = [str(a) for a in argv]
        verb, unit = argv[2], argv[3]
        on = 'backend' in unit
        if verb == 'is-enabled':
            return _done(argv, 'enabled\n' if on else 'disabled\n')
        if verb == 'is-active':
            return _done(argv, 'active\n')
        return _done(argv)
    monkeypatch.setattr(appmod, '_unit_file_dir', lambda: tmp_path)
    monkeypatch.setattr(appmod.shutil, 'which', lambda name: '/usr/bin/systemctl')
    monkeypatch.setattr(appmod.subprocess, 'run', fake_run)
    for u in APP_UNITS:
        (tmp_path / u).write_text('[Unit]\n')
    st = appmod.manager_autostart_state()
    assert st['installed'] is True and st['enabled'] is False


def test_app_run_install_without_units_says_nothing_is_installed(tmp_path, monkeypatch):
    """The AppImage case that used to be silent: the ports are answered by the
    window itself and no unit exists anywhere. 'enabled: false' is only honest if
    the state also says WHY and offers the install."""
    monkeypatch.setattr(appmod.pc, 'IS_WINDOWS', False)
    _systemd(monkeypatch, tmp_path, units=())
    monkeypatch.setenv('APPIMAGE', '/opt/LLM-Manager.AppImage')
    st = appmod.manager_autostart_state()
    assert st['installed'] is False and st['family'] == ''
    assert st['mode'] == 'app-run'
    assert st['can_install'] is True
    assert 'AppImage' in st['message']


def test_repo_install_without_units_points_at_setup(tmp_path, monkeypatch):
    monkeypatch.setattr(appmod.pc, 'IS_WINDOWS', False)
    _systemd(monkeypatch, tmp_path, units=())
    monkeypatch.delenv('APPIMAGE', raising=False)
    st = appmod.manager_autostart_state()
    assert st['installed'] is False and st['can_install'] is False
    assert st['mode'] == 'adhoc'
    assert 'setup.sh' in st['message']


def test_a_host_without_systemd_cannot_answer_the_question(tmp_path, monkeypatch):
    """platform 'none', not a silent False: with no service manager nobody was
    ever going to start the Manager, and saying so beats reporting 'off'."""
    monkeypatch.setattr(appmod.pc, 'IS_WINDOWS', False)
    monkeypatch.setattr(appmod, '_unit_file_dir', lambda: tmp_path)
    monkeypatch.setattr(appmod.shutil, 'which', lambda name: None)
    monkeypatch.delenv('APPIMAGE', raising=False)
    st = appmod.manager_autostart_state()
    assert st['platform'] == 'none' and st['installed'] is False
    assert 'systemd' in st['message']


def test_no_systemctl_binary_means_no_systemctl_call(tmp_path, monkeypatch):
    """The guard, pinned: with no systemctl installed the settings read must not
    ask it. Asking anyway raises FileNotFoundError out of the OS, so a container,
    WSL1 or any non-systemd host gets a 500 where the toggle should have said
    'no systemd here' — which is what the Windows runner hit at 0.5.630."""
    monkeypatch.setattr(appmod.pc, 'IS_WINDOWS', False)
    monkeypatch.setattr(appmod, '_unit_file_dir', lambda: tmp_path)
    monkeypatch.setattr(appmod.shutil, 'which', lambda name: None)

    def _never(argv, **kw):
        raise AssertionError(f'asked a service manager that is not installed: {argv}')

    monkeypatch.setattr(appmod.subprocess, 'run', _never)
    monkeypatch.delenv('APPIMAGE', raising=False)
    r = _client().get('/api/autostart')
    assert r.status_code == 200 and r.get_json()['platform'] == 'none'


# --------------------------------------------------------------- toggling ----

def test_enable_targets_the_installed_family_and_never_disturbs_the_running_stack(
        tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(appmod.pc, 'IS_WINDOWS', False)
    _systemd(monkeypatch, tmp_path, active=('llm-manager',), record=calls)
    r = _post(_client(), {'enabled': True, 'target': 'service'})
    body = r.get_json()
    assert r.status_code == 200 and body['success'] is True
    enables = [c for c in calls if c[2] == 'enable']
    assert enables == [['systemctl', '--user', 'enable', *APP_UNITS]]
    # Enabling must not take the ports now: no stop, no restart, no
    # `enable --now`. The units claim 3100/3101 at the next login; the in-window
    # service switch is the thing that hands over today.
    assert not [c for c in calls if c[0] == 'systemctl' and c[2] in ('stop', 'restart', 'disable')]
    assert '--now' not in ' '.join(' '.join(c) for c in calls)
    # and the answer carries the state READ BACK, not the value we asked for
    assert body['state']['enabled'] is True


def test_disable_is_the_same_units_not_a_subset(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(appmod.pc, 'IS_WINDOWS', False)
    _systemd(monkeypatch, tmp_path, enabled=('llm-manager',), active=('llm-manager',),
             record=calls)
    r = _post(_client(), {'enabled': False, 'target': 'service'})
    assert r.status_code == 200 and r.get_json()['success'] is True
    disables = [c for c in calls if c[2] == 'disable']
    assert set(disables[0][3:]) == set(APP_UNITS)
    assert r.get_json()['state']['enabled'] is False


def test_enable_aims_at_the_family_that_is_running_when_two_are_installed(
        tmp_path, monkeypatch):
    """Repo install and AppImage install on one box: the boot answer must be the
    family that actually owns the ports, and the state read must name the same
    family the write aimed at — or the toggle reports one service and enables
    another."""
    calls = []
    monkeypatch.setattr(appmod.pc, 'IS_WINDOWS', False)
    _systemd(monkeypatch, tmp_path, units=REPO_UNITS + APP_UNITS,
             active=('vllm-manager',), record=calls)
    assert appmod.manager_autostart_state()['family'] == 'vllm-manager'
    _post(_client(), {'enabled': True, 'target': 'service'})
    enables = [c for c in calls if c[2] == 'enable']
    assert enables == [['systemctl', '--user', 'enable', *REPO_UNITS]]


def test_appimage_enable_installs_the_service_without_stopping_the_window(
        tmp_path, monkeypatch):
    """The half that used to not exist: an AppImage with no units becomes the
    service by running its own `install-service enable-only` — the form that
    writes and enables the units WITHOUT stopping the Manager serving the click."""
    calls = []
    monkeypatch.setattr(appmod.pc, 'IS_WINDOWS', False)
    fake = _systemd(monkeypatch, tmp_path, units=(), record=calls)
    appimg = tmp_path / 'LLM-Manager.AppImage'
    appimg.write_text('#!/bin/sh\n')
    monkeypatch.setenv('APPIMAGE', str(appimg))
    r = _post(_client(), {'enabled': True, 'target': 'service'})
    body = r.get_json()
    assert r.status_code == 200 and body['success'] is True
    assert calls[0][:2] == [str(appimg), 'install-service'] and 'enable-only' in calls[0]
    assert 'next login' in body['message']
    # the units really are there and enabled now, so the toggle reads back on
    assert body['state']['installed'] is True and body['state']['enabled'] is True
    assert fake.verbs().count('stop') == 0


def test_turning_off_with_nothing_installed_is_not_an_install(tmp_path, monkeypatch):
    """Disabling must never install the thing it is being asked to switch off."""
    calls = []
    monkeypatch.setattr(appmod.pc, 'IS_WINDOWS', False)
    _systemd(monkeypatch, tmp_path, units=(), record=calls)
    appimg = tmp_path / 'LLM-Manager.AppImage'
    appimg.write_text('#!/bin/sh\n')
    monkeypatch.setenv('APPIMAGE', str(appimg))
    r = _post(_client(), {'enabled': False, 'target': 'service'})
    assert r.status_code == 200 and r.get_json()['success'] is True
    assert not [c for c in calls if len(c) > 1 and c[1] == 'install-service']


def test_a_missing_install_is_refused_not_reported_as_off(tmp_path, monkeypatch):
    """No units and no AppImage to install them with: answering 'off' would
    promise a boot start nothing performs. Say so, and say what to run."""
    calls = []
    monkeypatch.setattr(appmod.pc, 'IS_WINDOWS', False)
    _systemd(monkeypatch, tmp_path, units=(), record=calls)
    monkeypatch.delenv('APPIMAGE', raising=False)
    r = _post(_client(), {'enabled': True, 'target': 'service'})
    assert r.status_code == 409 and r.get_json()['success'] is False
    assert 'setup.sh' in r.get_json()['message']
    assert not [c for c in calls if c[2] in ('enable', 'disable')]


def test_windows_toggle_uses_the_task_scheduler(monkeypatch):
    monkeypatch.setattr(appmod.pc, 'IS_WINDOWS', True)
    tasks = {'vllm-manager-backend': 'Ready', 'vllm-manager-frontend': 'Ready'}
    calls = []
    monkeypatch.setattr(appmod.pc, 'win_task_states', lambda: dict(tasks))

    def set_enabled(enabled):
        calls.append(enabled)
        # schtasks /change keeps the task, so the read-back must show the same
        # tasks still installed with their state moved
        return True, ''
    monkeypatch.setattr(appmod.pc, 'set_win_tasks_enabled', set_enabled)
    r = _post(_client(), {'enabled': False, 'target': 'service'})
    body = r.get_json()
    assert calls == [False] and body['success'] is True
    assert body['state']['platform'] == 'windows' and body['state']['installed'] is True


def test_windows_without_tasks_says_there_is_nothing_to_start(monkeypatch):
    """Disabled tasks and never-installed tasks are different answers: an empty
    task list means no boot start exists to switch on, and turning the toggle on
    cannot invent one."""
    monkeypatch.setattr(appmod.pc, 'IS_WINDOWS', True)
    monkeypatch.setattr(appmod.pc, 'win_task_states', lambda: {})
    monkeypatch.setattr(appmod.pc, 'set_win_tasks_enabled',
                        lambda enabled: (_ for _ in ()).throw(AssertionError('must not be called')))
    r = _post(_client(), {'enabled': True, 'target': 'service'})
    assert r.status_code == 409
    assert 'install-manager.ps1' in r.get_json()['message']


def test_the_backend_refuses_a_window_target_it_cannot_honor(tmp_path, monkeypatch):
    """The login-window entry belongs to the AppImage's shell, which can stop its
    service first. If the backend served target 'window' by enabling units, one
    click would book the same login twice — so it says no instead."""
    calls = []
    monkeypatch.setattr(appmod.pc, 'IS_WINDOWS', False)
    _systemd(monkeypatch, tmp_path, active=('llm-manager',), record=calls)
    r = _post(_client(), {'enabled': True, 'target': 'window'})
    assert r.status_code == 400
    assert not [c for c in calls if c[2] == 'enable']


# -------------------------------------------- two installs on one box -------

def test_two_installed_families_warn_about_the_port_fight(tmp_path, monkeypatch):
    """A repo install and an AppImage install on the same box both book the
    dashboard port at login, and the frontend restart-loops. The toggle has to
    name the family it arms and say the other one needs removing, instead of
    letting it surface as a dashboard that comes up and dies after every
    reboot."""
    calls = []
    # Pinned, not inherited: these two read systemd unit files, so on a Windows
    # runner they were silently exercising the task-scheduler branch and reading
    # 'no families installed' (the same red-and-green trap as 0.5.627's clock).
    monkeypatch.setattr(appmod.pc, 'IS_WINDOWS', False)
    _systemd(monkeypatch, tmp_path, units=REPO_UNITS + APP_UNITS,
             enabled=('llm-manager', 'vllm-manager'), active=('vllm-manager',), record=calls)
    body = _client().get('/api/autostart').get_json()
    assert body['families'] == ['llm-manager', 'vllm-manager']
    assert body['family'] == 'vllm-manager'
    assert 'llm-manager is installed too' in body['message']
    assert 'vllm-manager is installed too' not in body['message']


def test_with_nothing_running_both_installs_arm_the_same_family(tmp_path, monkeypatch):
    """Neither family is running, so 'which one owns autostart' has no active
    answer. AppRun's installed_unit_family and this API must pick the same one,
    or a click enables one family while the next login starts the other."""
    calls = []
    monkeypatch.setattr(appmod.pc, 'IS_WINDOWS', False)
    _systemd(monkeypatch, tmp_path, units=REPO_UNITS + APP_UNITS, record=calls)
    body = _post(_client(), {'enabled': True, 'target': 'service'}).get_json()
    assert body['state']['family'] == 'llm-manager'
    enables = [c for c in calls if len(c) > 2 and c[2] == 'enable']
    assert len(enables) == 1
    assert set(enables[0][3:]) == {'llm-manager-backend.service', 'llm-manager-frontend.service'}
    assert 'llm-manager is installed too' in body['message']
