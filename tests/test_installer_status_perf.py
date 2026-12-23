"""Installer-status cold-start behaviour (0.5.530 perf pass).

The dashboard's installed-icons used to wait on a serial sweep of ~30
subprocess probes (~2.7s, litellm's --version alone ~5s) on every cold
backend. Fixes: parallel probe sweep, disk-backed CLI version/proxy
memos, and a persisted snapshot served stale-while-revalidated.
"""
import threading
import time

import pytest

import app as appmod
import installer
from app import app as flask_app


DEFAULT_ARGS = ('~/vllm-venv', '~/ComfyUI-plain', '~/vllm-venv', '', '',
                '~/guidellm-venv', '~/.eval-venv')


@pytest.fixture
def clean_cache(monkeypatch):
    saved = dict(appmod._INSTALLER_STATUS_CACHE)
    appmod._INSTALLER_STATUS_CACHE.clear()
    appmod._INSTALLER_REFRESHING.clear()
    yield
    appmod._INSTALLER_STATUS_CACHE.clear()
    appmod._INSTALLER_STATUS_CACHE.update(saved)
    appmod._INSTALLER_REFRESHING.clear()


def _fake_snapshot_factory(counter=None, delay=0.0):
    def fake(*args):
        if counter is not None:
            counter.append(1)
        if delay:
            time.sleep(delay)
        return {k: {'installed': False} for k in
                ('system', 'docker', 'vllm', 'litellm', 'hermes', 'vcc',
                 'openviking')}
    return fake


def test_snapshot_runs_probes_concurrently(monkeypatch):
    """30 fake probes sleeping 0.3s each: serial ~9s, concurrent must be
    far under that; also pins the merged payload shape."""
    calls = []

    def make(name):
        def fn(*a):
            calls.append(name)
            time.sleep(0.3)
            return {'installed': True, 'by': name}
        return fn

    for attr in ('detect_system', 'detect_docker', 'detect_vllm', 'detect_paiton',
                 'detect_qwen', 'detect_codex', 'detect_aider', 'detect_opencode',
                 'detect_openclaw', 'detect_media_backend', 'detect_openhands',
                 'detect_paiton_docker', 'detect_strata', 'detect_radiance',
                 'detect_hermes', 'detect_comfyui', 'detect_lmstudio',
                 'detect_llamacpp', 'detect_unsloth', 'detect_llamafactory',
                 'detect_ollama', 'detect_guidellm', 'detect_intel_venv',
                 'detect_openviking', 'detect_openviking_profiles',
                 'detect_searxng', 'detect_vcc', 'detect_vcc_profiles'):
        monkeypatch.setattr(installer, attr, make(attr))
    monkeypatch.setattr(installer, 'main_gpu_info', lambda slug, det: None)
    monkeypatch.setattr(appmod, '_service_profile_map', lambda: {})

    t0 = time.time()
    data = appmod._installer_detect_snapshot(*DEFAULT_ARGS)
    wall = time.time() - t0

    assert wall < 4.0, f'probe sweep is not concurrent: {wall:.1f}s'
    assert data['vllm']['by'] == 'detect_vllm'
    assert data['openviking']['profiles']['by'] == 'detect_openviking_profiles'
    assert 'service_profiles' in data['vcc']
    assert 'gpu' not in data['vllm']


def test_stale_snapshot_serves_immediately_and_refreshes(monkeypatch, clean_cache, tmp_path):
    # never let the route's persist branch write real config from a test
    monkeypatch.setattr(appmod, '_installer_snapshot_file',
                        lambda: tmp_path / 'installer_status_snapshot.json')
    counter = []
    # A time RATIO between two wall-clock readings is what flakes on Windows
    # runners: the "stale" request can be descheduled and double, failing the
    # ratio while the route behaves correctly. Assert the ORDER instead - the
    # refresh sweep blocks until this test releases it, so a request that
    # waited on it never returns in time.
    enter = threading.Event()
    release = threading.Event()
    block_sweep = {'on': False}

    def blocking_fake(*args):
        counter.append(1)
        if block_sweep['on']:
            enter.set()
            release.wait(timeout=20)
        return {k: {'installed': False} for k in
                ('claude_code', 'codex', 'open_ai', 'aider', 'litellm')}

    monkeypatch.setattr(appmod, '_installer_detect_snapshot', blocking_fake)
    c = flask_app.test_client()

    r1 = c.get('/api/installer/status')  # miss -> synchronous compute
    assert r1.status_code == 200
    assert len(counter) == 1

    # Expire the TTL without removing the entry: the next call must serve
    # the stale copy and revalidate in the background.
    monkeypatch.setattr(appmod, '_INSTALLER_STATUS_TTL', 0.0)
    block_sweep['on'] = True
    outcome = {}

    def stale_hit():
        r = c.get('/api/installer/status')
        outcome['code'] = r.status_code
        outcome['payload'] = r.get_json()

    worker = threading.Thread(target=stale_hit, daemon=True)
    worker.start()
    worker.join(timeout=5)
    assert not worker.is_alive(), 'stale hit should not wait on the sweep'
    assert outcome['code'] == 200
    assert outcome['payload']['codex']['installed'] is False

    # The sweep was still in flight when that request answered, which is the
    # whole point of serving a stale copy.
    assert enter.wait(timeout=2), 'background refresh never started'
    release.set()
    deadline = time.time() + 5
    while time.time() < deadline and len(counter) < 2:
        time.sleep(0.1)
    assert len(counter) == 2, 'background refresh never ran'
    # second refresh trigger must not stack while one is in flight
    key = next(iter(appmod._INSTALLER_STATUS_CACHE))
    appmod._INSTALLER_STATUS_CACHE[key] = (0.0, {})
    appmod._INSTALLER_REFRESHING.add(key)
    appmod._installer_status_refresh(key, DEFAULT_ARGS)
    time.sleep(0.4)
    assert len(counter) == 2, 'refresh stacked while one was in flight'
    appmod._INSTALLER_REFRESHING.discard(key)


def test_snapshot_persists_and_seeds_cold_start(monkeypatch, clean_cache, tmp_path):
    monkeypatch.setattr(appmod, '_installer_snapshot_file',
                        lambda: tmp_path / 'installer_status_snapshot.json')
    counter = []
    monkeypatch.setattr(appmod, '_installer_detect_snapshot',
                        _fake_snapshot_factory(counter))
    c = flask_app.test_client()
    r = c.get('/api/installer/status')
    assert r.status_code == 200 and len(counter) == 1
    assert (tmp_path / 'installer_status_snapshot.json').exists()

    # Simulate a backend restart: empty memory, load the persisted seed.
    appmod._INSTALLER_STATUS_CACHE.clear()
    appmod._installer_snapshot_load()
    seed_key = next(iter(appmod._INSTALLER_STATUS_CACHE))
    assert appmod._installer_snapshot_is_default(seed_key)

    # Only default-arg snapshots may persist:
    assert not appmod._installer_snapshot_is_default(
        ('/custom/venv', *seed_key[1:]))


def test_cli_version_memo_survives_process_restart(monkeypatch, tmp_path):
    tell = tmp_path / 'litellm'
    tell.write_text('#!/bin/sh\necho litellm 1.2.3\n')
    tell.chmod(0o755)
    memo_file = tmp_path / 'cli_versions.json'
    monkeypatch.setattr(installer, '_ver_memo_file', lambda: memo_file)

    runs = []

    def fake_run(cmd, **kw):
        runs.append(cmd)
        return 0, 'litellm 1.2.3'
    monkeypatch.setattr(installer, '_run', fake_run)

    assert installer._cli_version(tell) == '1.2.3'
    assert len(runs) == 1
    # simulate a fresh process: wipe the in-memory memo only
    installer._MEDIA_VER_MEMO.pop(str(tell), None)
    installer._ver_memo_load()
    assert installer._cli_version(tell) == '1.2.3'
    assert len(runs) == 1, 'version CLI re-run despite disk memo'


def test_litellm_proxy_memo_survives_restart(monkeypatch, tmp_path):
    import sys
    import installer
    if installer.pc.IS_WINDOWS:
        # Windows launchers are PE stubs: the probe asks the Scripts-dir sibling
        # python.exe, so the fixture is a .exe plus that sibling (subprocess.run
        # is faked below, so an empty stand-in is enough).
        exe = tmp_path / 'litellm.exe'
        exe.write_bytes(b'')
        (tmp_path / 'python.exe').write_bytes(b'')
    else:
        exe = tmp_path / 'litellm'
        exe.write_text(f'#!{sys.executable}\nprint()')
    memo_file = tmp_path / 'cli_versions.json'
    monkeypatch.setattr(installer, '_ver_memo_file', lambda: memo_file)

    runs = []

    class _FakeSP:
        def run(self, cmd, **kw):
            runs.append(cmd)

            class R:
                returncode = 0
            return R()
    monkeypatch.setattr(installer.subprocess, 'run', _FakeSP().run)

    assert installer._litellm_has_proxy(exe) is True
    assert len(runs) == 1
    installer._LITELLM_PROXY_MEMO.pop(str(exe), None)
    installer._proxy_memo_load()
    assert installer._litellm_has_proxy(exe) is True
    assert len(runs) == 1, 'proxy import re-run despite disk memo'
