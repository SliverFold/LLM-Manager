"""Update All: detect, remember, update concurrently.

The sweep used to run one tool at a time and forget everything between backend
restarts, so it felt slow and started from a blank card on every launch. These
tests pin the replacement:

* the catalog covers every tool (installed or not) and survives a restart,
  because the AppImage restarts the backend on every desktop launch;
* updates run concurrently — a sequential sweep fails the concurrency test —
  while tools that share a venv, the docker daemon or the dpkg lock keep one
  lane and must never overlap (that hazard is the only reason the old code ran
  serially, and pip resolvers corrupt each other when it happens);
* cancellation names the tools it did not run instead of dropping them;
* a verdict stays on the card only while the version it was true for is still
  the installed version.

Everything here drives the real helpers with fake detectors — no installer is
ever launched, and config/update_all.json is redirected into tmp_path.
"""
import json
import threading
import time
from datetime import datetime

import pytest

import installer


@pytest.fixture
def ua(tmp_path, monkeypatch):
    """An isolated Update All world: fake detectors, no media backends, the
    persisted catalog in tmp_path, and the module state restored afterwards."""
    saved = {k: (list(v) if isinstance(v, list) else dict(v) if isinstance(v, dict) else v)
             for k, v in installer.UPDATE_ALL.items()}
    saved_lanes = dict(installer._UPDATE_ALL_LANE_LOCKS)

    with installer.UPDATE_ALL_LOCK:
        installer.UPDATE_ALL.update(status='idle', started_at=None, finished_at=None,
                                    current=None, current_name=None, running=[],
                                    cancel=False, results=[], tools=[],
                                    scanned_at=None, scanning=False)
    installer._UPDATE_ALL_LANE_LOCKS.clear()

    monkeypatch.setattr(installer, '_update_all_file',
                        lambda: tmp_path / 'update_all.json')
    monkeypatch.setattr(installer, 'MEDIA_BACKENDS', {})
    monkeypatch.setattr(installer, 'UPDATE_ALL_SCAN_TTL', 3600.0)
    yield tmp_path

    with installer.UPDATE_ALL_LOCK:
        installer.UPDATE_ALL.clear()
        installer.UPDATE_ALL.update(saved)
    installer._UPDATE_ALL_LANE_LOCKS.clear()
    installer._UPDATE_ALL_LANE_LOCKS.update(saved_lanes)


def _fake_probes(*specs):
    """specs: (kind, installed, version). A probe that never touches the box."""
    def probe_for(installed, version):
        def probe():
            return {'installed': installed, 'version': version}
        return probe
    return lambda: [(kind, probe_for(installed, version))
                    for kind, installed, version in specs]


def _wait_idle(timeout=15.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if installer.UPDATE_ALL['status'] != 'running':
            return installer.UPDATE_ALL['status']
        time.sleep(0.02)
    raise AssertionError('the sweep never finished')


def test_scan_lists_every_tool_not_just_the_installed_ones(ua, monkeypatch):
    """The card shows the whole picture. A sweep is not required to find out
    what is installed, and 'not installed' is a state the user can see."""
    monkeypatch.setattr(installer, '_update_all_probes', _fake_probes(
        ('vllm', True, '0.32.1'), ('aider', False, ''), ('hermes', True, '1.1.2')))

    ok, err = installer.update_all_scan(background=False)
    assert (ok, err) == (True, None)
    by_kind = {t['kind']: t for t in installer.UPDATE_ALL['tools']}
    assert set(by_kind) == {'vllm', 'aider', 'hermes'}
    assert by_kind['vllm']['installed'] and by_kind['vllm']['status'] == 'installed'
    assert not by_kind['aider']['installed']
    assert by_kind['aider']['status'] == 'not_installed'
    assert installer.UPDATE_ALL['scanned_at']


def test_catalog_survives_a_backend_restart(ua, monkeypatch):
    """config/update_all.json is what makes the card remember: the AppImage
    restarts the backend on every desktop launch, and a fresh process used to
    know nothing until somebody started a sweep."""
    monkeypatch.setattr(installer, '_update_all_probes', _fake_probes(
        ('vllm', True, '0.32.1'), ('ollama', False, '')))
    installer.update_all_scan(background=False)

    with installer.UPDATE_ALL_LOCK:
        installer.UPDATE_ALL.update(tools=[], scanned_at=None, status='idle',
                                    results=[])
    installer._update_all_load()
    assert [t['kind'] for t in installer.UPDATE_ALL['tools']] == ['vllm', 'ollama']
    assert installer.UPDATE_ALL['tools'][0]['status'] == 'installed'
    assert installer.UPDATE_ALL['scanned_at']


def test_the_catalog_helpers_may_be_called_while_holding_the_lock(ua):
    """_update_all_save/_load/snapshot each take UPDATE_ALL_LOCK and are also
    called from code that already holds it. If the lock ever goes back to a
    plain Lock, that is a silent self-deadlock in a request thread — so it is
    pinned behaviorally, with a timeout, rather than discovered in the field."""
    done = threading.Event()

    def nested():
        with installer.UPDATE_ALL_LOCK:
            installer._update_all_save_locked()
            installer._update_all_load()
            installer.update_all_state_snapshot()
        done.set()

    threading.Thread(target=nested, daemon=True).start()
    assert done.wait(timeout=5), 'UPDATE_ALL_LOCK must be reentrant'


def test_a_restart_never_resumes_a_sweep_that_died_with_its_process(ua):
    """'running' in the file on disk means the writer died mid-sweep. Trusting
    it would leave the card spinning forever on a sweep that is not running."""
    path = installer._update_all_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"status": "running", "results": [], "scanned_at": "x",'
                    ' "tools": [{"kind": "vllm", "name": "vLLM",'
                    ' "installed": true, "status": "running"}]}', encoding='utf-8')
    installer._update_all_load()
    assert installer.UPDATE_ALL['status'] == 'idle'
    assert installer.UPDATE_ALL['tools'][0]['kind'] == 'vllm'


def test_sweep_updates_installed_tools_at_the_same_time(ua, monkeypatch):
    """The point of the rework: one click, many tools, one bounded pool. A
    sweep that still runs serially reports a peak concurrency of 1."""
    monkeypatch.setattr(installer, '_update_all_probes', _fake_probes(
        ('vllm', True, '0.32.1'), ('hermes', True, '1.1.2'),
        ('comfyui', True, 'v0.50'), ('ollama', True, '0.40.26'),
        ('aider', False, '')))
    live = {'now': 0, 'peak': 0}
    guard = threading.Lock()

    def fake_update(kind, params, name):
        with guard:
            live['now'] += 1
            live['peak'] = max(live['peak'], live['now'])
        time.sleep(0.25)
        with guard:
            live['now'] -= 1
        installer._ua_record(kind, name, 'updated', 'fake')

    monkeypatch.setattr(installer, '_update_one_installed', fake_update)
    assert installer.update_all_installed() == (True, None)
    assert _wait_idle() == 'done'
    assert live['peak'] >= 2, f'peak concurrency was {live["peak"]}'
    done = {r['kind'] for r in installer.UPDATE_ALL['results']}
    assert done == {'vllm', 'hermes', 'comfyui', 'ollama'}   # aider: not installed
    # the catalog carries the verdicts, not just the transient results list
    assert all(t['status'] == 'updated' for t in installer.UPDATE_ALL['tools']
               if t['installed'])


def test_tools_sharing_an_install_location_never_run_together(ua, monkeypatch):
    """vLLM and Qwen Code both pip into ~/vllm-venv. Two resolvers writing the
    same venv corrupt each other, so same-lane tools must serialize even though
    everything around them runs in parallel."""
    monkeypatch.setattr(installer, '_update_all_probes', _fake_probes(
        ('vllm', True, '0.32.1'), ('qwen', True, '0.0.34'),
        ('hermes', True, '1.1.2')))
    assert installer._update_all_lane('vllm')[0] == installer._update_all_lane('qwen')[0]
    assert installer._update_all_lane('hermes')[0] != installer._update_all_lane('vllm')[0]

    spans = {}
    guard = threading.Lock()

    def fake_update(kind, params, name):
        start = time.time()
        time.sleep(0.3)
        with guard:
            spans[kind] = (start, time.time())
        installer._ua_record(kind, name, 'updated')

    monkeypatch.setattr(installer, '_update_one_installed', fake_update)
    installer.update_all_installed()
    assert _wait_idle() == 'done'
    assert set(spans) == {'vllm', 'qwen', 'hermes'}
    a, b = spans['vllm'], spans['qwen']
    assert a[1] <= b[0] or b[1] <= a[0], (
        f'~/vllm-venv was written twice at once: vllm {a} vs qwen {b}')


def test_cancel_names_the_tools_it_did_not_run(ua, monkeypatch):
    """The old sweep broke out of the loop and the remaining tools simply
    vanished from the summary. A stopped card should say what did not run."""
    monkeypatch.setattr(installer, '_update_all_probes', _fake_probes(
        *[('t%d' % i, True, '1.0') for i in range(6)]))
    monkeypatch.setattr(installer, 'UPDATE_ALL_MAX_PARALLEL', 1)
    cancelled = {'done': False}

    def fake_update(kind, params, name):
        if not cancelled['done']:
            cancelled['done'] = True
            installer.cancel_update_all()
        installer._ua_record(kind, name, 'updated')

    monkeypatch.setattr(installer, '_update_one_installed', fake_update)
    installer.update_all_installed()
    assert _wait_idle() == 'cancelled'
    results = installer.UPDATE_ALL['results']
    assert any(r['status'] == 'updated' for r in results)
    skipped = [r for r in results if r['status'] == 'skipped']
    assert len(skipped) >= 4
    assert all('cancelled' in r['note'] for r in skipped)
    assert all(r['name'] for r in skipped), 'a skipped row has to name the tool'


def test_a_verdict_is_remembered_only_for_the_version_it_was_true_for(ua, monkeypatch):
    """'Up to date' stays on the card between launches — until the installed
    version moves, at which point it is a stale claim and has to go."""
    probes = [('vllm', True, '0.32.1')]
    monkeypatch.setattr(installer, '_update_all_probes', _fake_probes(*probes))
    installer.update_all_scan(background=False)
    with installer.UPDATE_ALL_LOCK:
        installer._ua_mark_locked('vllm', 'current', '', version='0.32.1')

    installer.update_all_scan(background=False)
    assert installer.UPDATE_ALL['tools'][0]['status'] == 'current'

    monkeypatch.setattr(installer, '_update_all_probes',
                        _fake_probes(('vllm', True, '0.33.0')))
    installer.update_all_scan(background=False)
    row = installer.UPDATE_ALL['tools'][0]
    assert row['version'] == '0.33.0'
    assert row['status'] == 'installed', 'a new version reset the stale verdict'


def test_a_failed_probe_does_not_erase_an_installed_tool(ua, monkeypatch):
    """A hung `--version` used to read as 'not installed', which both lied on
    the card and dropped the tool from the next sweep."""
    monkeypatch.setattr(installer, '_update_all_probes',
                        _fake_probes(('vllm', True, '0.32.1')))
    installer.update_all_scan(background=False)
    assert installer.UPDATE_ALL['tools'][0]['installed']

    def boom():
        raise RuntimeError('the probe timed out')

    monkeypatch.setattr(installer, '_update_all_probes', lambda: [('vllm', boom)])
    installer.update_all_scan(background=False)
    row = installer.UPDATE_ALL['tools'][0]
    assert row['installed'] and row['version'] == '0.32.1'
    assert row.get('probe_failed') is True
    assert installer._update_all_targets() == [('vllm', {'channel': 'stable'}, 'vLLM')]


def test_a_failed_probe_keeps_the_verdict_that_was_true_for_it(ua, monkeypatch):
    """The staleness check reads `version`, which used to be bound only when
    detection SUCCEEDED. With a failed probe it read the PREVIOUS tool's
    version, so the verdict stuck for the wrong reason — and when the first row
    failed it was a UnboundLocalError escaping the `finally:`: the scan saved no
    tools, no scanned_at, and the card kept whatever it had. A probe that simply
    could not read the version must not invalidate a verdict that is still true.
    Mirrored in Rust by update_all::tests::a_failed_probe_never_uninstalls_a_tool."""
    monkeypatch.setattr(installer, '_update_all_probes',
                        _fake_probes(('vllm', True, '0.32.1')))
    installer.update_all_scan(background=False)
    with installer.UPDATE_ALL_LOCK:
        installer._ua_mark_locked('vllm', 'current', '', version='0.32.1')

    def boom():
        raise RuntimeError('the probe timed out')

    monkeypatch.setattr(installer, '_update_all_probes', lambda: [('vllm', boom)])
    installer.update_all_scan(background=False)
    row = installer.UPDATE_ALL['tools'][0]
    assert row.get('probe_failed') is True
    assert row['status'] == 'current', 'true for 0.32.1, and 0.32.1 is still there'
    assert row['at_version'] == '0.32.1'


def test_vllm_keeps_its_detected_wheel_channel_through_the_catalog(ua, monkeypatch):
    """An update must never silently flip a nightly install to stable (or the
    other way). The channel is derived from the detected version and travels
    with the target."""
    monkeypatch.setattr(installer, '_update_all_probes',
                        _fake_probes(('vllm', True, '0.32.1.dev0+g5df63a720')))
    seen = {}

    def fake_update(kind, params, name):
        seen['params'] = params
        installer._ua_record(kind, name, 'updated')

    monkeypatch.setattr(installer, '_update_one_installed', fake_update)
    installer.update_all_installed()
    assert _wait_idle() == 'done'
    assert seen['params'] == {'channel': 'nightly'}


def test_running_names_several_tools_while_current_stays_the_first(ua, monkeypatch):
    """The card shows every tool moving at once; 'current' keeps the old
    single-tool shape for anything still reading it."""
    monkeypatch.setattr(installer, '_update_all_probes', _fake_probes(
        ('vllm', True, '0.32.1'), ('hermes', True, '1.1.2'),
        ('comfyui', True, 'v0.50'), ('ollama', True, '0.40.26')))
    started = threading.Event()
    release = threading.Event()

    def fake_update(kind, params, name):
        started.set()
        assert release.wait(timeout=10)
        installer._ua_record(kind, name, 'updated')

    monkeypatch.setattr(installer, '_update_one_installed', fake_update)
    installer.update_all_installed()
    assert started.wait(timeout=10)
    deadline = time.time() + 5
    while time.time() < deadline and len(installer.UPDATE_ALL['running']) < 2:
        time.sleep(0.02)
    running = installer.UPDATE_ALL['running']
    assert len(running) >= 2, 'several tools should be in flight'
    assert all(len(r) == 2 and r[0] and r[1] for r in running)
    assert installer.UPDATE_ALL['current'] == running[0][0]
    assert installer.UPDATE_ALL['current_name'] == running[0][1]
    release.set()
    assert _wait_idle() == 'done'
    assert installer.UPDATE_ALL['running'] == []
    assert installer.UPDATE_ALL['current'] is None


def test_sweep_state_and_catalog_are_persisted_as_it_goes(ua, monkeypatch):
    """Closing the dialog mid-sweep, or a backend restart mid-sweep, must not
    lose the tools that already finished."""
    monkeypatch.setattr(installer, '_update_all_probes', _fake_probes(
        ('vllm', True, '0.32.1'), ('hermes', True, '1.1.2')))
    monkeypatch.setattr(installer, '_update_one_installed',
                        lambda kind, params, name: installer._ua_record(kind, name, 'updated'))
    installer.update_all_installed()
    assert _wait_idle() == 'done'

    saved = json.loads(installer._update_all_file().read_text(encoding='utf-8'))
    assert saved['status'] == 'done'
    assert {t['kind'] for t in saved['tools']} == {'vllm', 'hermes'}
    assert all(t['status'] == 'updated' for t in saved['tools'])


def test_a_stale_catalog_re_scans_itself_on_read(ua, monkeypatch):
    """The GET handler is what notices the catalog has gone stale, so opening
    the card hours later refreshes it without the user pressing anything."""
    monkeypatch.setattr(installer, '_update_all_probes', _fake_probes(
        ('vllm', True, '0.32.1')))
    monkeypatch.setattr(installer, 'UPDATE_ALL_SCAN_TTL', 0.0)
    scans = []

    def fake_scan(background=True):
        scans.append(background)
        with installer.UPDATE_ALL_LOCK:
            installer.UPDATE_ALL['scanned_at'] = datetime.now().isoformat()
        return True, None

    monkeypatch.setattr(installer, 'update_all_scan', fake_scan)
    installer.update_all_state_snapshot()
    assert scans == [True]

    monkeypatch.setattr(installer, 'UPDATE_ALL_SCAN_TTL', 3600.0)
    installer.update_all_scan(background=False)
    scans.clear()
    installer.update_all_state_snapshot()
    assert scans == [], 'a fresh catalog is not re-scanned on every poll'


def test_snapshot_never_leaks_the_cancel_flag_or_the_live_lists(ua):
    """'cancel' is internal, and the caller JSON-encodes the result while other
    threads keep appending to results/running — a shallow copy would let a
    concurrently mutated list reach the serializer. (The snapshot takes
    UPDATE_ALL_LOCK itself; the lock is reentrant, so nested calls are safe.)"""
    from datetime import datetime
    with installer.UPDATE_ALL_LOCK:
        installer.UPDATE_ALL['scanned_at'] = datetime.now().isoformat()
        installer.UPDATE_ALL['results'].append({'kind': 'vllm', 'name': 'vLLM',
                                                'status': 'updated', 'note': ''})
    snapshot = installer.update_all_state_snapshot()
    with installer.UPDATE_ALL_LOCK:
        installer.UPDATE_ALL['results'].append({'kind': 'hermes', 'name': 'Hermes',
                                                'status': 'failed', 'note': ''})
    assert 'cancel' not in snapshot
    assert len(snapshot['results']) == 1
    assert len(installer.UPDATE_ALL['results']) == 2
    snapshot['results'].append({'kind': 'x', 'name': 'x', 'status': 'x', 'note': ''})
    assert len(installer.UPDATE_ALL['results']) == 2, 'the copy is detached'


def test_routes(ua, app_client, monkeypatch):
    """GET carries the catalog, POST /scan detects without updating, and a
    second sweep is refused rather than stacked on the first.

    The `ua` fixture is not optional: without it this test reads whatever
    catalog the host happens to have on disk, which is exactly the difference
    that made it pass locally and fail on CI (CI's checkout has no
    config/update_all.json, so the GET scheduled its own re-scan and the call
    sequence had an extra entry)."""
    calls = []
    monkeypatch.setattr(installer, 'update_all_scan',
                        lambda background=True: calls.append(('scan', background)) or (True, None))
    monkeypatch.setattr(installer, 'update_all_installed',
                        lambda: calls.append(('sweep',)) or (True, None))

    # Cold catalog first: that is a fresh checkout, and the GET answers from it
    # while scheduling a background re-scan. Pin that here, then stamp the
    # catalog fresh so the rest of the test measures the routes rather than the
    # staleness rule (test_a_stale_catalog_re_scans_itself_on_read owns that).
    with installer.UPDATE_ALL_LOCK:
        installer.UPDATE_ALL.update(tools=[], scanned_at=None)
    got = app_client.get('/api/installer/update-all')
    assert got.status_code == 200
    body = got.get_json()
    assert body['success'] and 'tools' in body and 'running' in body
    assert 'cancel' not in body
    assert calls == [('scan', True)]

    with installer.UPDATE_ALL_LOCK:
        installer.UPDATE_ALL['scanned_at'] = datetime.now().isoformat()
    calls.clear()
    assert app_client.post('/api/installer/update-all/scan').status_code == 200
    assert app_client.post('/api/installer/update-all').status_code == 200
    assert calls == [('scan', True), ('sweep',)]
    assert app_client.get('/api/installer/update-all').get_json()['success']
    assert calls == [('scan', True), ('sweep',)]

    monkeypatch.setattr(installer, 'update_all_installed',
                        lambda: (None, 'update-all is already running'))
    busy = app_client.post('/api/installer/update-all')
    assert busy.status_code == 409
    assert busy.get_json()['message'] == 'update-all is already running'

    monkeypatch.setattr(installer, 'update_all_scan',
                        lambda background=True: (None, 'a scan is already running'))
    busy_scan = app_client.post('/api/installer/update-all/scan')
    assert busy_scan.status_code == 409


@pytest.fixture
def app_client():
    import app as A
    A.app.config.update(TESTING=True)
    with A.app.test_client() as client:
        yield client
