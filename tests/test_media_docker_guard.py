"""Docker-backed media engines answer in words when Docker is not installed.

Radiance and Paiton run as Linux/ROCm Docker containers (--device /dev/kfd,
host networking, os.getuid). Both start routes called subprocess.run(['docker',
…]) bare, so on a box with no docker CLI — every Windows install, any Linux that
never installed Docker — the call raised FileNotFoundError and the global error
handler turned an ordinary missing prerequisite into '500 Internal error
(FileNotFoundError)', a traceback in the manager log and an alert entry.
Measured on the Windows test install: POST /api/media/paiton/start with a valid
slug answered 500 and logged the traceback. A prerequisite check that says so in
words is the whole fix; the 400 body is what the media card shows in its toast.
"""
import app as A


def _no_docker(monkeypatch):
    monkeypatch.setattr(A.os, 'name', 'posix')
    monkeypatch.setattr(A.shutil, 'which', lambda name: None)


def _windows(monkeypatch):
    monkeypatch.setattr(A.os, 'name', 'nt')
    monkeypatch.setattr(A.shutil, 'which', lambda name: None)


def test_guard_names_the_missing_prerequisite(monkeypatch):
    _no_docker(monkeypatch)
    msg = A._media_docker_guard()
    assert msg and 'Docker is not installed' in msg

    _windows(monkeypatch)
    msg = A._media_docker_guard()
    assert msg and 'Windows' in msg


def test_guard_lets_a_real_docker_box_through(monkeypatch):
    monkeypatch.setattr(A.os, 'name', 'posix')
    monkeypatch.setattr(A.shutil, 'which', lambda name: '/usr/bin/docker')
    assert A._media_docker_guard() is None


def test_start_and_stop_refuse_before_touching_docker(monkeypatch):
    """Not one subprocess may run: the FileNotFoundError path must be
    unreachable, including for Stop, which shelled out the same way."""
    _windows(monkeypatch)

    def explode(*a, **kw):
        raise AssertionError('the guard must answer before any docker call')
    monkeypatch.setattr(A.subprocess, 'run', explode)
    with A.app.test_client() as c:
        for url, body in (
            ('/api/media/paiton/start', {'slug': 'qwen-image-21', 'gpu': 0}),
            ('/api/media/radiance/start', {'model': 'radiance1', 'gpu': 0}),
            ('/api/media/stop', {'engine': 'radiance'}),
        ):
            r = c.post(url, json=body)
            assert r.status_code == 400, url
            d = r.get_json()
            assert d['success'] is False, url
            assert 'Windows' in d['message'], url
