"""MANAGER_OPENVIKING_OWNER=shell — the backend's stand-down (phase G.4).

With the flag set, the Rust shell on :3000 owns the OpenViking cluster: it
answers toggle/mode/autostart, runs the manager-mode children (adopting them
from the pid file across its own restarts) and supervises them. The failure
this pins is the two-supervisor shape: a backend that keeps restarting dead
children (or stops them on ITS shutdown) while the shell believes it owns
them. Flag unset must keep today's behaviour exactly — the same handler that
stands down when set must act when unset, so both directions are asserted
against the same sentinel.
"""
import app


def _sentinels(monkeypatch):
    calls = []

    def fake_stop():
        calls.append('stop')
        return True, None, ['server']

    monkeypatch.setattr(app.installer, 'openviking_mode', lambda: 'manager')
    monkeypatch.setattr(app.installer, 'openviking_children_stop', fake_stop)
    return calls


def test_shutdown_standdown_when_shell_owns(monkeypatch):
    calls = _sentinels(monkeypatch)
    monkeypatch.setenv('MANAGER_OPENVIKING_OWNER', 'shell')
    app._openviking_child_care_shutdown()
    assert calls == []


def test_shutdown_still_stops_children_when_unset(monkeypatch):
    calls = _sentinels(monkeypatch)
    monkeypatch.delenv('MANAGER_OPENVIKING_OWNER', raising=False)
    app._openviking_child_care_shutdown()
    assert calls == ['stop']


def test_shutdown_service_mode_untouched(monkeypatch):
    calls = _sentinels(monkeypatch)
    monkeypatch.setattr(app.installer, 'openviking_mode', lambda: 'service')
    app._openviking_child_care_shutdown()
    assert calls == []


def test_flag_helper_shape():
    assert app._openviking_owner_is_shell() in (True, False)
