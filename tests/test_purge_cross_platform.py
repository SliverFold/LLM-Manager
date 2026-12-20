"""'Unload all' and the watchdog's log janitor on platforms without /proc,
os.getuid or st_blocks (Windows): the purge finds and kills a matching
leftover process through psutil, and the janitor rotates by file size."""
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app  # noqa: E402

PROBE = 'purge_probe_7f3a91'


@pytest.fixture
def probe():
    p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)', PROBE])
    yield p
    if p.poll() is None:
        p.kill()
    p.wait(timeout=10)


def _fresh_snapshot():
    app._PROC_SNAP['entries'] = None


def test_purge_kills_matching_leftover_process(probe, monkeypatch):
    monkeypatch.setattr(app, 'SERVICES', {'probe': {'process_pattern': PROBE}})
    for _ in range(50):  # wait until the child's command line is visible
        if PROBE in ' '.join(psutil.Process(probe.pid).cmdline()):
            break
        time.sleep(0.1)
    _fresh_snapshot()

    # A venv python on Windows is a launcher that re-runs the real interpreter
    # with the same command line, so the probe can be two processes: both match.
    dry = app._purge_strays(dry_run=True)
    hit = {k['pid'] for k in dry['killed']}
    assert probe.pid in hit
    assert all(PROBE in k['cmd'] or len(k['cmd']) == 120 for k in dry['killed'])
    assert all(k['dry'] and k['rss_kb'] > 0 for k in dry['killed'])
    assert probe.poll() is None

    _fresh_snapshot()
    out = app._purge_strays()
    assert {k['pid'] for k in out['killed']} == hit
    probe.wait(timeout=15)
    assert out['containers'] == []


def test_purge_never_targets_our_own_process_tree(monkeypatch):
    keep = app._purge_keep_pids()
    me = psutil.Process()
    assert me.pid in keep and me.ppid() in keep
    # pid 1 (init on Linux) is never a service process; the /proc walk stops there
    assert all(p.pid in keep for p in me.parents() if p.pid > 1)


def test_stop_all_route_answers_with_purge_summary(monkeypatch):
    monkeypatch.setattr(app, 'SERVICES', {})
    _fresh_snapshot()
    res = app.app.test_client().post('/api/stop_all')
    body = res.get_json()
    assert res.status_code == 200 and body['success']
    # ports_still_held: the purge names any card port it could not free, so a
    # green toast can't precede the same 409 (2026-12-19, :8080 for two hours).
    assert body['purge'] == {'killed': [], 'containers': [], 'ports_still_held': {}, 'freed_gb': 0.0}


def test_log_janitor_rotates_by_size_without_st_blocks(tmp_path, monkeypatch):
    logs = tmp_path / 'logs'
    logs.mkdir()
    big = logs / 'svc.log'
    big.write_bytes(b'x' * 4096)
    monkeypatch.setattr(app.os.path, 'expanduser', lambda p: p.replace('~', str(tmp_path)))
    monkeypatch.setattr(app, 'LOG_MAX_BYTES', 1024)
    monkeypatch.setattr(app, 'LOG_KEEP_BYTES', 512)
    assert app._log_janitor_scan() == 1
    assert big.stat().st_size < 4096
