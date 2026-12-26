"""The Settings 'start at boot' toggle when a SHELL unit owns the dashboard port.

The Rust port's `manager shell` (unit `llm-manager-rust`, rust-live.sh on Linux,
packaging/llm-manager-rust.service in the AppImage) serves the dashboard port by
itself and disables `<family>-frontend` for exactly that reason. Before this was
portable, the toggle enumerated only `<family>-backend|frontend`, which produced
two wrong answers on such a box:

  * a dashboard port that IS armed for boot read 'off', because the disabled
    Next unit dragged `all(enabled)` down;
  * clicking 'on' ran `systemctl --user enable <family>-frontend.service` — a
    Next frontend booking the port the shell already holds (bind failure, then a
    restart-loop) while the unit that actually answers at boot stayed untouched.

Both directions are pinned here, plus the rule that a box WITHOUT a shell unit
behaves exactly as it always did.
"""
import subprocess

import app as appmod

RUST = 'llm-manager-rust'
REPO_UNITS = ('vllm-manager-backend.service', 'vllm-manager-frontend.service')


def _done(argv, out=''):
    return subprocess.CompletedProcess(list(argv), 0, out, '')


class UnitSystemctl:
    """systemctl keyed on the FULL unit name.

    The existing FakeSystemctl in test_boot_autostart.py keys on the family —
    correct while every unit was `<family>-<component>` — but `llm-manager-rust`
    shares the `llm-manager` prefix with the AppImage's units, so a
    family-keyed fake would let one unit answer for another and the assertions
    would pass for the wrong reason.
    """

    def __init__(self, enabled=(), active=(), record=None):
        self.enabled, self.active = set(enabled), set(active)
        self.calls = record if record is not None else []

    def __call__(self, argv, **kw):
        argv = [str(a) for a in argv]
        self.calls.append(argv)
        verb = argv[2] if len(argv) > 2 else ''
        units = [u.removesuffix('.service') for u in argv[3:]]
        if verb == 'is-enabled':
            return _done(argv, 'enabled\n' if units and units[0] in self.enabled else 'disabled\n')
        if verb == 'is-active':
            return _done(argv, 'active\n' if units and units[0] in self.active else 'inactive\n')
        if verb == 'enable':
            self.enabled |= set(units)
        elif verb == 'disable':
            self.enabled -= set(units)
        return _done(argv)


def _box(monkeypatch, tmp_path, *, enabled=(), active=(), rust=True, record=None):
    """Unit FILES in a temp dir (that is what 'installed' means) plus systemctl
    answers keyed on unit name."""
    files = list(REPO_UNITS) + ([f'{RUST}.service'] if rust else [])
    for u in files:
        (tmp_path / u).write_text('[Unit]\n')
    monkeypatch.setattr(appmod, '_unit_file_dir', lambda: tmp_path)
    monkeypatch.setattr(appmod.pc, 'IS_WINDOWS', False)
    monkeypatch.setattr(appmod.shutil, 'which', lambda name: '/usr/bin/systemctl')
    monkeypatch.delenv('APPIMAGE', raising=False)
    fake = UnitSystemctl(enabled=enabled, active=active, record=record)
    monkeypatch.setattr(appmod.subprocess, 'run', fake)
    return fake


def _client():
    appmod.app.config['TESTING'] = True
    return appmod.app.test_client()


def _verbs(calls, verb):
    return [c for c in calls if len(c) > 2 and c[0] == 'systemctl' and c[2] == verb]


# ---------------------------------------------------------------- state ----

def test_shell_holding_the_port_reads_on_not_off(tmp_path, monkeypatch):
    """backend armed + llm-manager-rust armed + Next frontend deliberately off:
    the box DOES answer its dashboard port after a reboot, so the toggle must
    read on and name the unit that owns the port."""
    _box(monkeypatch, tmp_path, enabled=('vllm-manager-backend', RUST), active=(RUST,))
    st = appmod.manager_autostart_state()
    assert st['platform'] == 'systemd' and st['installed'] is True
    assert st['family'] == 'vllm-manager'
    assert st['frontend_unit'] == RUST and st['shell_units'] == [RUST]
    assert st['enabled'] is True and st['active'] is True
    assert st['units'][RUST] == {'enabled': True, 'active': True}
    assert f'{RUST}.service' in st['message']
    assert 'restart-loop' not in st['message']          # one frontend: no warning


def test_a_box_with_no_shell_unit_is_unchanged(tmp_path, monkeypatch):
    """Regression pin: with no llm-manager-rust.service on disk the state reads
    exactly like a plain repo install (no shell keys, frontend answerer is the
    family's own Next unit)."""
    _box(monkeypatch, tmp_path, enabled=('vllm-manager-backend', 'vllm-manager-frontend'),
         rust=False)
    st = appmod.manager_autostart_state()
    assert st['shell_units'] == [] and st['frontend_unit'] == 'vllm-manager-frontend'
    assert st['enabled'] is True
    assert RUST not in st['units']


def test_disabled_shell_still_leaves_the_next_frontend_as_the_answer(tmp_path, monkeypatch):
    """`rust-live.sh off` hands the port back: the Next unit armed and active,
    the shell installed but off — the frontend answer flips back, and an
    un-armed frontend does not drag the boot answer down."""
    _box(monkeypatch, tmp_path, enabled=('vllm-manager-backend', 'vllm-manager-frontend'),
         active=('vllm-manager-frontend',))
    st = appmod.manager_autostart_state()
    assert st['frontend_unit'] == 'vllm-manager-frontend'
    assert st['enabled'] is True
    assert st['units'][RUST] == {'enabled': False, 'active': False}


def test_two_armed_frontends_are_named_not_averaged(tmp_path, monkeypatch):
    """Both the shell and the Next unit armed for one dashboard port: that is a
    boot crash-loop, so the message has to name both and say how to remove one."""
    _box(monkeypatch, tmp_path,
         enabled=('vllm-manager-backend', 'vllm-manager-frontend', RUST), active=(RUST,))
    st = appmod.manager_autostart_state()
    assert st['frontend_unit'] == RUST                    # the one holding the port wins
    assert 'restart-loop' in st['message'] and 'vllm-manager-frontend.service' in st['message']


# ------------------------------------------------------------- toggling ----

def test_enable_arms_the_shell_unit_not_the_next_frontend(tmp_path, monkeypatch):
    calls = []
    _box(monkeypatch, tmp_path, active=(RUST,), record=calls)
    r = _client().post('/api/autostart', json={'enabled': True, 'target': 'service'})
    body = r.get_json()
    assert r.status_code == 200 and body['success'] is True
    assert _verbs(calls, 'enable') == [
        ['systemctl', '--user', 'enable', 'vllm-manager-backend.service', f'{RUST}.service']]
    # the Next unit may be *probed* (that is how the answer is found), but no
    # write may touch it: enabling it books a frontend onto the port the shell
    # is holding
    writes = [c for c in calls if len(c) > 2 and c[2] in ('enable', 'disable', 'stop', 'restart')]
    assert 'vllm-manager-frontend.service' not in ' '.join(' '.join(c) for c in writes)
    assert not [c for c in writes if c[2] in ('stop', 'restart', 'disable')]
    assert body['state']['enabled'] is True               # read back, not what we asked
    assert RUST in body['message']


def test_disable_disarms_every_armed_frontend(tmp_path, monkeypatch):
    """'off' has to mean nothing takes the dashboard port at login — including a
    stale Next unit still armed next to the shell."""
    calls = []
    _box(monkeypatch, tmp_path,
         enabled=('vllm-manager-backend', 'vllm-manager-frontend', RUST), record=calls)
    r = _client().post('/api/autostart', json={'enabled': False, 'target': 'service'})
    assert r.status_code == 200 and r.get_json()['success'] is True
    disables = _verbs(calls, 'disable')
    assert set(disables[0][3:]) == {'vllm-manager-backend.service',
                                    'vllm-manager-frontend.service',
                                    f'{RUST}.service'}
    assert r.get_json()['state']['enabled'] is False


def test_enable_on_a_plain_install_still_arms_both_family_units(tmp_path, monkeypatch):
    """The other half of the regression pin: no shell unit, so the toggle writes
    the two family units exactly as before."""
    calls = []
    _box(monkeypatch, tmp_path, rust=False, record=calls)
    r = _client().post('/api/autostart', json={'enabled': True, 'target': 'service'})
    assert r.status_code == 200 and r.get_json()['success'] is True
    assert _verbs(calls, 'enable') == [['systemctl', '--user', 'enable', *REPO_UNITS]]
