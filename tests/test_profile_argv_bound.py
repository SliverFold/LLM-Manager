"""A validator whose return value is dropped is not a boundary.

Finding (CodeQL #349/#354 critical, 2026-12-21 scan): the Hermes webapp routes
allow-listed `?profile=` with `traincenter.security.safe_token` and then THREW
AWAY the result, so the raw request string is what reached
`['hermes', '-p', <profile>, ...]`. The charset did block traversal and option
injection in practice, but two things were wrong: the sink still carried a
request-tainted value, and a check that never hands its output to the code that
uses the value is the kind of seam that quietly rots the first time someone
widens the pattern. Every profile name that rides in argv is now the validator's
own return value.

Compare traincenter/security.py: the sanitizer only ends the flow (for the
reader and for CodeQL) when its return value is what gets used.
"""
import json
import os
import subprocess
from urllib.parse import quote

import pytest

import app as backend


def _fake_cli(monkeypatch):
    """A hermes that exists, and a subprocess.run that fails the test if the
    route ever reaches it with a value the boundary should have rejected."""
    monkeypatch.setattr(
        backend.shutil, 'which',
        lambda name, path=None, **kw: '/usr/bin/hermes' if name == 'hermes' else None)


def _webapp_link(profile, monkeypatch, runner):
    _fake_cli(monkeypatch)
    monkeypatch.setattr(backend.subprocess, 'run', runner)
    with backend.app.test_request_context(
            '/api/hermes/webapp-link?profile=' + quote(profile, safe='')):
        resp = backend.get_hermes_webapp_link()
    body, code = (resp, resp.status_code) if not isinstance(resp, tuple) else resp
    return code, json.loads(body.get_data())


def _never_runs(*argv, **kw):
    raise AssertionError('rejected profile must never reach a subprocess')


@pytest.mark.parametrize('bad', ['..', '../../etc', '--config=/tmp/x',
                                 'a;rm -rf /', 'a b', 'a$(id)', '.hidden'])
def test_route_refuses_before_any_subprocess(monkeypatch, bad):
    code, body = _webapp_link(bad, monkeypatch, _never_runs)
    assert code == 400
    assert 'Unknown Hermes profile' in body['message']


def test_argv_carries_the_validated_name(monkeypatch):
    """The sink itself: whatever reaches '-p' must be the sanitized string, and
    it can never read as an option (first char is alphanumeric) or escape a
    directory (no '/')."""
    _fake_cli(monkeypatch)
    argv = backend._webapp_cli_argv('strata-demo', ['webapp', '--no-open'])
    assert argv == ['/usr/bin/hermes', '-p', 'strata-demo', 'webapp', '--no-open']
    assert argv[2] == os.path.basename(argv[2])
    assert not argv[2].startswith('-')


def test_webapp_routes_never_hand_a_rejected_name_to_argv(monkeypatch):
    """Belt and braces: the refusal must happen before anything is spawned."""
    code, body = _webapp_link('../../etc/passwd', monkeypatch, _never_runs)
    assert code == 400 and 'Unknown Hermes profile' in body['message']


def test_helper_returns_the_validated_name(monkeypatch):
    monkeypatch.setattr(backend, '_hermes_profile_dir',
                        lambda p, must_exist=False: '/profiles/' + p)
    assert backend._webapp_profile_from_args('', 'strata-demo') == 'strata-demo'
    assert backend._webapp_profile_from_args('', '') == ''


@pytest.mark.parametrize('bad', ['..', '../etc', '--config=/tmp/x',
                                 'a;b', 'a b', '-x', '.x'])
def test_helper_refuses_option_and_traversal_shapes(monkeypatch, bad):
    monkeypatch.setattr(backend, '_hermes_profile_dir',
                        lambda p, must_exist=False: '/profiles/' + p)
    with pytest.raises(ValueError):
        backend._webapp_profile_from_args('', bad)
