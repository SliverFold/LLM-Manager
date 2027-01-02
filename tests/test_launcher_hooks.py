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

    def hook(reason=''):
        reasons.append(reason)
        return True, reason

    monkeypatch.setattr(app, '_litellm_routes_may_have_changed', hook)
    c = app.app.test_client()
    r = c.post('/api/gateway/routes-changed',
               json={'reason': 'service stop: some_card'})
    # The verdict travels with the answer: /api/gateway/name's `bounce` comes
    # from here when the shell owns the naming route.
    assert r.status_code == 200
    assert r.get_json() == {'success': True, 'scheduled': True,
                            'reason': 'service stop: some_card'}
    assert reasons == ['service stop: some_card']

    # absent body still rings (reason ''), like the debounced no-arg call, and a
    # ring that folded into a pending sync is an answer rather than an error
    def folded(reason=''):
        reasons.append(reason)
        return False, 'debounce window'

    monkeypatch.setattr(app, '_litellm_routes_may_have_changed', folded)
    r = c.post('/api/gateway/routes-changed')
    assert r.status_code == 200
    assert r.get_json() == {'success': True, 'scheduled': False,
                            'reason': 'debounce window'}
    assert reasons == ['service stop: some_card', '']


def test_hooks_are_loopback_only():
    c = app.app.test_client()
    for route in ('/api/service/some_card/stop-harness',
                  '/api/gateway/routes-changed'):
        r = c.post(route, environ_base={'REMOTE_ADDR': '10.1.2.3'})
        assert r.status_code == 403, route
