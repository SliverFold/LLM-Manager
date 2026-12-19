"""A box without the Hermes CLI must be reported, not crashed.

Finding (Windows test guest, 0.5.589): sweeping every read-only API route on a
fresh Windows install returned 500 for exactly two endpoints —
/api/hermes/webapp-access and /api/hermes/webapp-link. Both shelled out to a bare
'hermes' argv, Popen raised FileNotFoundError (the guest has no Hermes Agent), and
each route's own `except Exception` turned that into
'Internal error (FileNotFoundError); see Manager log'. The same class as the
Docker-less 500s (0.5.580): a missing external binary is a state, not a stack trace.
"""
import json

import pytest

import app as backend


def _no_hermes_cli(monkeypatch):
    monkeypatch.setattr(backend.shutil, 'which', lambda name, path=None, **kw: None)


def _answered(resp):
    """These routes return a plain Response on 200 and a (Response, code) tuple
    otherwise; read the code and body either way."""
    body, code = (resp, resp.status_code) if not isinstance(resp, tuple) else resp
    return code, json.loads(body.get_data())


def test_argv_refuses_when_the_cli_is_absent(monkeypatch):
    _no_hermes_cli(monkeypatch)
    with pytest.raises(ValueError) as e:
        backend._webapp_cli_argv('', ['webapp', '--status'])
    assert 'not installed' in str(e.value)


def test_argv_resolves_the_cli_when_it_exists(monkeypatch):
    monkeypatch.setattr(backend.shutil, 'which',
                        lambda name, path=None, **kw: '/opt/hermes/bin/hermes'
                        if name == 'hermes' else None)
    argv = backend._webapp_cli_argv('p1', ['webapp', '--status'])
    assert argv == ['/opt/hermes/bin/hermes', '-p', 'p1', 'webapp', '--status']


def test_status_read_answers_instead_of_500(monkeypatch):
    _no_hermes_cli(monkeypatch)
    with backend.app.test_request_context('/api/hermes/webapp-access'):
        resp = backend.get_webapp_access()
    assert resp.status_code == 200
    data = json.loads(resp.get_data())
    assert data['cli'] == 'missing' and 'not installed' in data['message']


def test_sign_in_link_refuses_plainly(monkeypatch):
    _no_hermes_cli(monkeypatch)
    with backend.app.test_request_context('/api/hermes/webapp-link'):
        code, body = _answered(backend.get_hermes_webapp_link())
    assert code == 400 and 'not installed' in body['message']


def test_apply_refuses_before_any_step(monkeypatch):
    _no_hermes_cli(monkeypatch)
    with backend.app.test_request_context('/api/hermes/webapp-access', method='POST',
                                          json={'profile': ''}):
        code, body = _answered(backend.set_webapp_access())
    assert code == 400 and 'not installed' in body['message']


def test_no_webapp_is_spawned_without_the_cli(monkeypatch):
    """Both sign-in paths — local profile and cloud endpoint — mint the ticket in
    one tail, so one guard covers them; nothing may reach Popen either way."""
    _no_hermes_cli(monkeypatch)
    runs = []
    monkeypatch.setattr(backend.subprocess, 'run', lambda *a, **k: runs.append(a))
    monkeypatch.setattr(backend.subprocess, 'Popen', lambda *a, **k: runs.append(a))
    for qs in ('', '?cloud=e1'):
        with backend.app.test_request_context('/api/hermes/webapp-link' + qs):
            code, _body = _answered(backend.get_hermes_webapp_link())
        assert code in (400, 404, 503)
    assert runs == []
