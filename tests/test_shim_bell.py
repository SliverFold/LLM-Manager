"""Q.13: the shim bell that serves a shell-owned shim toggle.

POST /api/shim/ensure-from-shell -> _ensure_shim

The throughput card's toggle (app.py's set_service_shim) is answered by the
Rust shell now, but the shim PROCESS stays here: _ensure_shim reaps the
listener by PORT, writes config/shim_config.json, debounces spawns by 6 s and
stands down under LLM_MANAGER_NO_SHIM / LLM_MANAGER_RUST_SHIM=external. The
shell saves the card flag and rings this bell, so the gate has to hold and the
supervisor must actually run — and a crash inside it must stay swallowed the
way the route's own `try:` swallows it.

Loopback-only like /api/alerts/raise: a REMOTE_ADDR fake proves the gate.
"""
import app


def test_shim_bell_runs_the_supervisor(monkeypatch):
    calls = []
    monkeypatch.setattr(app, '_ensure_shim', lambda: calls.append(1))
    c = app.app.test_client()
    r = c.post('/api/shim/ensure-from-shell')
    assert r.status_code == 200 and r.get_json() == {'success': True}
    assert calls == [1]


def test_shim_bell_survives_a_failing_supervisor(monkeypatch):
    """app.py's own toggle wraps _ensure_shim in try/except and answers 200
    anyway; the bell keeps that, or a shell-side toggle would 500 on a shim
    that refuses to come up."""
    def boom():
        raise RuntimeError('port 9010 held by docker-proxy')
    monkeypatch.setattr(app, '_ensure_shim', boom)
    c = app.app.test_client()
    r = c.post('/api/shim/ensure-from-shell')
    assert r.status_code == 200 and r.get_json() == {'success': True}


def test_shim_bell_is_loopback_only(monkeypatch):
    calls = []
    monkeypatch.setattr(app, '_ensure_shim', lambda: calls.append(1))
    c = app.app.test_client()
    r = c.post('/api/shim/ensure-from-shell',
               environ_base={'REMOTE_ADDR': '10.1.2.3'})
    # Which of the two loopback gates answers first depends on whether a network
    # password is set (require_local_or_pair refuses an unpaired remote caller
    # with its own message), so the status is the assertion here, exactly as in
    # test_launcher_hooks.py. What matters is that the supervisor never runs.
    assert r.status_code == 403
    assert calls == []          # the gate runs before the supervisor


def test_toggle_still_ensures_the_shim_itself(monkeypatch, tmp_path):
    """The Python route keeps its own behaviour: save, then re-ensure. Pinned
    to a temp config tree so the toggle cannot touch the live services.json."""
    seen = []
    monkeypatch.setattr(app, 'CONFIG_DIR', tmp_path)
    monkeypatch.setattr(app, 'CONFIG_FILE', tmp_path / 'services.json')
    app.SERVICES['shim_bell_probe'] = {'name': 'Probe', 'loader': 'vllm'}
    try:
        def snapshot():
            card = app.SERVICES.get('shim_bell_probe') or {}
            seen.append(card.get('metrics_shim'))
        monkeypatch.setattr(app, '_ensure_shim', snapshot)
        c = app.app.test_client()
        r = c.post('/api/service/shim_bell_probe/shim', json={'on': True})
        assert r.status_code == 200
        assert r.get_json() == {'success': True, 'on': True}
        # the supervisor saw the flag already written — the shell rings after
        # its own save for the same reason
        assert seen == [True]
    finally:
        app.SERVICES.pop('shim_bell_probe', None)
