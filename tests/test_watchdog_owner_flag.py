"""MANAGER_WATCHDOG_OWNER=shell — the backend's stand-down (phase F.2).

With the flag set, the Rust shell on :3000 owns the crash supervisor:
15-s ticks, card auto-restart, the log janitor and the low-disk alert.
The failure modes this pins:

  * two supervisors — a backend that keeps restarting cards while the
    shell believes it owns them (and vice versa: neither does it);
  * a Stop that reads as a crash — the shell cannot see this process's
    WATCHDOG dict, so the Stop hooks must mirror stop intent into
    config/watchdog_stop_ts.json (the file the shell's tick reads);
  * split alert history — the shell raises through POST /api/alerts/raise
    so the ONE history (and its 60-s per-tag cooldown) stays here.

Flag unset must keep today's behaviour exactly: no file, the full
_watchdog_loop thread, and the raise route still behaves (it is additive).
"""
import json
from collections import deque

import app


def _history_isolation(monkeypatch):
    monkeypatch.setattr(app, 'ALERT_HISTORY', deque(maxlen=30))
    monkeypatch.setattr(app, 'ALERT_COOLDOWN', {})


def test_flag_parsing(monkeypatch):
    monkeypatch.setenv('MANAGER_WATCHDOG_OWNER', ' SHELL ')
    assert app._watchdog_owner_is_shell()
    monkeypatch.setenv('MANAGER_WATCHDOG_OWNER', 'backend')
    assert not app._watchdog_owner_is_shell()
    monkeypatch.delenv('MANAGER_WATCHDOG_OWNER', raising=False)
    assert not app._watchdog_owner_is_shell()


def test_stop_ts_not_written_when_backend_owns(monkeypatch, tmp_path):
    f = tmp_path / 'watchdog_stop_ts.json'
    monkeypatch.delenv('MANAGER_WATCHDOG_OWNER', raising=False)
    monkeypatch.setattr(app, 'WD_STOP_TS_FILE', f)
    app._wd_stop_ts_persist('svc', 123.0)
    assert not f.exists()


def test_stop_ts_written_and_merged_when_shell_owns(monkeypatch, tmp_path):
    f = tmp_path / 'watchdog_stop_ts.json'
    monkeypatch.setenv('MANAGER_WATCHDOG_OWNER', 'shell')
    monkeypatch.setattr(app, 'WD_STOP_TS_FILE', f)
    app._wd_stop_ts_persist('a', 1.0)
    app._wd_stop_ts_persist('b', 2.5)
    assert json.loads(f.read_text()) == {'a': 1.0, 'b': 2.5}
    # A corrupt file is replaced, not an exception on the Stop path.
    f.write_text('not json at all')
    app._wd_stop_ts_persist('c', 3.0)
    assert json.loads(f.read_text()) == {'c': 3.0}


def test_raise_route_history_and_cooldown(monkeypatch):
    _history_isolation(monkeypatch)
    posted = []
    monkeypatch.setattr(app, '_alerts_cfg',
                        lambda: {'enabled': True, 'webhook_url': 'https://example/hook'})
    monkeypatch.setattr(app.urllib.request, 'urlopen',
                        lambda req, timeout=8: posted.append(req.full_url))
    c = app.app.test_client()
    r = c.post('/api/alerts/raise', json={'tag': 't1', 'title': 'T', 'body': 'B'})
    assert r.status_code == 200
    assert r.get_json() == {'success': True, 'sent': True}
    assert posted == ['https://example/hook']
    # Same tag inside the 60-s cooldown: not sent, not recorded.
    r2 = c.post('/api/alerts/raise', json={'tag': 't1', 'title': 'T2', 'body': 'B2'})
    assert r2.get_json()['sent'] is False
    assert len(posted) == 1
    hist = list(app.ALERT_HISTORY)
    assert len(hist) == 1
    assert hist[0]['title'] == 'T' and hist[0]['body'] == 'B'
    # A different tag goes through.
    r3 = c.post('/api/alerts/raise', json={'tag': 't2', 'title': 'T2', 'body': 'B2'})
    assert r3.get_json()['sent'] is True
    assert len(app.ALERT_HISTORY) == 2


def test_raise_route_without_webhook_records_but_not_sent(monkeypatch):
    _history_isolation(monkeypatch)
    monkeypatch.setattr(app, '_alerts_cfg', lambda: {'enabled': False})
    c = app.app.test_client()
    r = c.post('/api/alerts/raise', json={'tag': 't9', 'title': 'T', 'body': 'B'})
    assert r.get_json() == {'success': True, 'sent': False}
    assert len(app.ALERT_HISTORY) == 1


def test_raise_route_truncates_like_callers_do(monkeypatch):
    _history_isolation(monkeypatch)
    c = app.app.test_client()
    c.post('/api/alerts/raise',
           json={'tag': 'x' * 100, 'title': 'T' * 500, 'body': 'B' * 5000})
    assert len(app.ALERT_HISTORY) == 1


def test_raise_route_is_loopback_only():
    c = app.app.test_client()
    r = c.post('/api/alerts/raise', json={'tag': 'x'},
               environ_base={'REMOTE_ADDR': '10.0.0.5'})
    assert r.status_code == 403


def test_lite_loop_exists_for_the_split():
    # The spawn site picks one of the two loops; both must exist and the
    # slim one must not carry card supervision (no _watchdog_tick inside).
    import inspect
    src = inspect.getsource(app._watchdog_lite_loop)
    assert '_gateway_keepalive' in src
    assert '_watchdog_tick' not in src
    assert '_log_janitor_scan' not in src
