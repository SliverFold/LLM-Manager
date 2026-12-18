"""OpenViking's startup choice belongs to the user, and the card has to report
what the service manager actually says.

Why these are pinned: the power toggle and the startup toggle look almost alike
in the card but do different things — one starts the units now, the other decides
whether they exist after a reboot. A refactor that merged them, dropped the
embedder, or replayed the last value we set instead of reading systemd would give
someone a memory service that works until the machine moves, which is the
failure nobody can reproduce for you.
"""
import installer


def _fake_system(monkeypatch, reply='enabled', rc=0):
    """A host that runs Viking as a service, which is the only host these
    questions mean anything on. Pinning the mode is not decoration: the mode is
    read from the real machine, so without it these tests passed on a box that
    had the units installed and failed on a CI runner that had never heard of
    OpenViking -- same code, same assertion, opposite answer."""
    calls = []

    def fake_run(argv, timeout=30, **kw):
        calls.append(list(argv))
        return rc, reply

    monkeypatch.setattr(installer, '_run', fake_run)
    monkeypatch.setattr(installer.shutil, 'which', lambda name: '/usr/bin/systemctl')
    monkeypatch.setattr(installer, 'openviking_mode', lambda: 'service')
    return calls


def test_enable_registers_both_units_at_login(monkeypatch):
    calls = _fake_system(monkeypatch)
    ok, err = installer.openviking_autostart(True)
    assert ok is True and err is None
    assert calls == [['systemctl', '--user', 'enable',
                      'openviking-server.service', 'openviking-embed.service']]


def test_disable_covers_the_same_units_not_a_subset(monkeypatch):
    calls = _fake_system(monkeypatch)
    ok, err = installer.openviking_autostart(False)
    assert ok is True and err is None
    assert calls[0][:3] == ['systemctl', '--user', 'disable']
    assert set(calls[0][3:]) == set(installer.OPENVIKING_UNITS)


def test_a_failed_toggle_says_so_instead_of_claiming_success(monkeypatch):
    calls = _fake_system(monkeypatch, reply='Unit not found.', rc=1)
    ok, err = installer.openviking_autostart(True)
    assert ok is None and 'not found' in err


def test_autostart_state_reads_the_service_manager_not_our_last_click(monkeypatch):
    # Server enabled, embedder disabled: the answer is OFF, because the server
    # coming up without its embedder is memory that half works and reads fine.
    def fake_run(argv, timeout=10, **kw):
        return 0, 'enabled' if 'server' in argv[-1] else 'disabled'

    monkeypatch.setattr(installer, '_run', fake_run)
    monkeypatch.setattr(installer.shutil, 'which', lambda name: '/usr/bin/systemctl')
    assert installer.openviking_autostart_state() == {
        'openviking-server.service': True, 'openviking-embed.service': False}
    assert installer.detect_openviking()['autostart'] is False


def test_no_service_manager_leaves_the_question_unanswered(monkeypatch):
    """None, not False: a host without systemd cannot say the service will stay
    off — it can only say nobody was there to ask."""
    monkeypatch.setattr(installer.shutil, 'which', lambda name: None)
    monkeypatch.setattr(installer, 'openviking_mode', lambda: 'service')
    assert installer.openviking_autostart_state() is None
    assert installer.detect_openviking()['autostart'] is None
    ok, err = installer.openviking_autostart(True)
    assert ok is None and 'systemctl' in err
    # (manager mode answers this question differently -- pinned in
    # tests/test_openviking_mode.py, where the owner choice lives)
