"""G: the loopback hook routes that serve a shell-owned Stop.

/api/service/<key>/stop-harness -> _stop_harness (harness handles live here)
/api/gateway/routes-changed     -> _litellm_routes_may_have_changed

Both mirror /api/alerts/raise: loopback-only, and the payload half is
in-process so a fake REMOTE_ADDR can prove the gate.
"""
import app


def test_stop_harness_hook_fires(monkeypatch):
    calls = []
    monkeypatch.setattr(app, '_stop_harness', lambda k: calls.append(k))
    c = app.app.test_client()
    r = c.post('/api/service/some_card/stop-harness')
    assert r.status_code == 200 and r.get_json() == {'success': True}
    assert calls == ['some_card']


def test_routes_changed_hook_fires(monkeypatch):
    reasons = []

    def fake_hook(reason=''):
        # the route unpacks the verdict (`scheduled, reason = ...`, app.py:8947)
        # because /api/gateway/name answers with bounce/bounce_reason — a stub
        # that returns None 500s the hook instead of proving it fired
        reasons.append(reason)
        return True, reason

    monkeypatch.setattr(app, '_litellm_routes_may_have_changed', fake_hook)
    c = app.app.test_client()
    r = c.post('/api/gateway/routes-changed',
               json={'reason': 'service stop: some_card'})
    assert r.status_code == 200 and r.get_json() == {'success': True}
    assert reasons == ['service stop: some_card']

    # absent body still rings (reason ''), like the debounced no-arg call
    r = c.post('/api/gateway/routes-changed')
    assert r.status_code == 200
    assert reasons == ['service stop: some_card', '']


def test_hooks_are_loopback_only():
    c = app.app.test_client()
    for route in ('/api/service/some_card/stop-harness',
                  '/api/gateway/routes-changed'):
        r = c.post(route, environ_base={'REMOTE_ADDR': '10.1.2.3'})
        assert r.status_code == 403, route
