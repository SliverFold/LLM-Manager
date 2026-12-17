"""/api/media/status must carry installed flags for the container engines.

The sidebar Media chats rows and the media card's engine dropdown gate on
radiance['installed'] and paiton_installed — an uninstalled Radiance/Paiton
must vanish from both, while a stale-but-running container still counts as
installed (the row needs a visible Stop). Detection is faked; nothing real
is probed.
"""
import subprocess

import app as A


def _reset_cache():
    A._MEDIA_STATUS_CACHE['ts'] = 0.0
    A._MEDIA_STATUS_CACHE['data'] = None


def _patch_env(monkeypatch, rad_installed, rad_running, pd_installed, paiton_running):
    monkeypatch.setattr(A.installer, 'detect_radiance',
                        lambda: {'installed': rad_installed, 'detail': ''})
    monkeypatch.setattr(A.installer, 'detect_paiton_docker',
                        lambda: {'installed': pd_installed, 'detail': ''})
    monkeypatch.setattr(A.installer, 'detect_comfyui', lambda *a: {'installed': True})
    monkeypatch.setattr(A.installer, 'main_gpu_info', lambda *a: None)
    monkeypatch.setattr(A.installer, 'media_backends_status', lambda: [])
    monkeypatch.setattr(A, '_find_comfyui_server', lambda: (None, None))

    def fake_state(container, *a, **kw):
        if container == A.MEDIA_RADIANCE_CONTAINER:
            return (rad_running, rad_running)
        return (paiton_running, paiton_running)
    monkeypatch.setattr(A, '_docker_container_state', fake_state)

    # The route shells out to `docker inspect` for the model label whenever the
    # container is reported running. Container state above is faked, so this has
    # to be faked too: on a Windows runner with no docker on PATH the real call
    # raised, the error handler answered with its own JSON, and the test died on
    # a missing 'radiance' key — a runner-image problem dressed up as a product
    # bug (it went red and green across runs with no code change).
    real_run = subprocess.run

    def fake_run(args, *a, **kw):
        if args and str(args[0]) == 'docker':
            return subprocess.CompletedProcess(list(args), 0, stdout='', stderr='')
        return real_run(args, *a, **kw)
    monkeypatch.setattr(A.subprocess, 'run', fake_run)


def test_uninstalled_engines_report_not_installed(monkeypatch):
    _reset_cache()
    _patch_env(monkeypatch, rad_installed=False, rad_running=False,
               pd_installed=False, paiton_running=False)
    with A.app.test_client() as c:
        d = c.get('/api/media/status').get_json()
    assert d['radiance']['installed'] is False
    assert d['paiton_installed'] is False


def test_running_counts_as_installed(monkeypatch):
    _reset_cache()
    _patch_env(monkeypatch, rad_installed=False, rad_running=True,
               pd_installed=False, paiton_running=True)
    with A.app.test_client() as c:
        d = c.get('/api/media/status').get_json()
    assert d['radiance']['installed'] is True
    assert d['paiton_installed'] is True
