"""/api/media/status must carry installed flags for the container engines.

The sidebar Media chats rows and the media card's engine dropdown gate on
radiance['installed'] and paiton_installed — an uninstalled Radiance/Paiton
must vanish from both, while a stale-but-running container still counts as
installed (the row needs a visible Stop). Detection is faked; nothing real
is probed.
"""
import subprocess
import time

import app as A


def test_container_state_when_docker_is_not_installed_at_all(monkeypatch):
    """No docker is the ordinary Windows install, not a crash. The real
    _docker_container_state used to let Popen's FileNotFoundError (WinError 2)
    escape: the media card polls every few seconds, /api/media/status answered
    500, the dashboard's error boundary unmounted the whole page, and that
    boundary then showed a sign-in card demanding a network password the install
    never created -- which is how a Windows box with a perfectly healthy backend
    looked like an auth problem. A missing CLI and a daemon that refuses both
    answer 'no containers here'."""
    def missing(*a, **kw):
        raise FileNotFoundError(2, 'The system cannot find the file specified')
    monkeypatch.setattr(A.subprocess, 'run', missing)
    assert A._docker_container_state('llm-manager-radiance') == (False, False)

    def daemon_down(cmd, *a, **kw):
        return subprocess.CompletedProcess(list(cmd), 1, stdout='', stderr='cannot connect')
    monkeypatch.setattr(A.subprocess, 'run', daemon_down)
    assert A._docker_container_state('llm-manager-radiance') == (False, False)

    # A present, idle container still reads as present-but-not-running.
    def idle(cmd, *a, **kw):
        out = 'abc123\n' if '-a' in cmd else ''
        return subprocess.CompletedProcess(list(cmd), 0, stdout=out, stderr='')
    monkeypatch.setattr(A.subprocess, 'run', idle)
    assert A._docker_container_state('llm-manager-radiance') == (False, True)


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


def test_a_build_slower_than_the_ttl_still_gets_cached(monkeypatch):
    """The snapshot was stamped when the request STARTED, not when it finished.

    On Windows the build took 4 s against a 3 s TTL, so by the time the media
    card (4 s) or the sidebar (5 s) asked again the entry was already 'expired'
    and both rebuilt it every cycle -- the cache covered nothing, forever. A
    stamp taken after the work is what makes a TTL mean anything.
    """
    _reset_cache()
    _patch_env(monkeypatch, rad_installed=False, rad_running=False,
               pd_installed=False, paiton_running=False)
    builds = []

    def slow_backends():
        builds.append(1)
        time.sleep(0.12)          # longer than the TTL set below
        return []
    monkeypatch.setattr(A.installer, 'media_backends_status', slow_backends)
    monkeypatch.setattr(A, '_MEDIA_STATUS_TTL', 0.05)
    with A.app.test_client() as c:
        first = c.get('/api/media/status').get_json()
        second = c.get('/api/media/status').get_json()
    assert len(builds) == 1, f'snapshot rebuilt {len(builds)}x back to back'
    assert second == first
