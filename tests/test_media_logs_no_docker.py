"""/api/media/logs must answer a question, not a stack trace, when docker is absent.

The container engines (radiance, paiton) are asked for logs by the media card. On
a machine with no docker at all — every Windows install, any Linux box that never
pulled the images — the route used to call subprocess.run(['docker', ...]) blind:
Popen raised FileNotFoundError (WinError 2), the endpoint answered 500, and the
dashboard showed a generic failure for what is really "not installed here". The
same class was fixed for _docker_container_state (see
test_media_status_installed.py); this covers the logs route.

Nothing real is probed: docker is faked in every shape (absent, present but the
container does not exist, present and working, hanging).
"""
import subprocess

import app as A


def _client():
    return A.app.test_client()


def test_no_docker_answers_message_not_500(monkeypatch):
    monkeypatch.setattr(A.shutil, 'which', lambda cmd: None)
    r = _client().get('/api/media/logs?engine=radiance&lines=50')
    assert r.status_code == 200, r.get_data(as_text=True)
    body = r.get_json()
    assert body['success'] is False
    assert 'docker' in body['message'].lower()
    assert body['logs'] == ''


def test_docker_present_but_container_missing(monkeypatch):
    monkeypatch.setattr(A.shutil, 'which', lambda cmd: '/usr/bin/docker')

    def failed(cmd, *a, **kw):
        return subprocess.CompletedProcess(list(cmd), 1, stdout='',
                                           stderr='Error: No such container: llm-manager-radiance')
    monkeypatch.setattr(A.subprocess, 'run', failed)
    body = _client().get('/api/media/logs?engine=radiance').get_json()
    assert body['success'] is False
    assert 'No such container' in body['message']


def test_docker_hanging_is_bounded(monkeypatch):
    monkeypatch.setattr(A.shutil, 'which', lambda cmd: '/usr/bin/docker')

    def hang(cmd, *a, **kw):
        raise subprocess.TimeoutExpired(list(cmd), 15)
    monkeypatch.setattr(A.subprocess, 'run', hang)
    body = _client().get('/api/media/logs?engine=radiance').get_json()
    assert body['success'] is False
    assert 'timed out' in body['message'].lower() or 'failed' in body['message'].lower()


def test_working_docker_still_returns_logs(monkeypatch):
    monkeypatch.setattr(A.shutil, 'which', lambda cmd: '/usr/bin/docker')

    def ok(cmd, *a, **kw):
        return subprocess.CompletedProcess(list(cmd), 0, stdout='radiance: up\n', stderr='')
    monkeypatch.setattr(A.subprocess, 'run', ok)
    body = _client().get('/api/media/logs?engine=radiance&lines=10').get_json()
    assert body['success'] is True
    assert 'radiance: up' in body['logs']


def test_engine_still_required(monkeypatch):
    """The guard sits after the argument check, so a missing engine is still 400."""
    monkeypatch.setattr(A.shutil, 'which', lambda cmd: None)
    assert _client().get('/api/media/logs').status_code == 400
