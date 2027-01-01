"""services.json must be safe to WRITE from ANOTHER process, not just read.

The atomic-save test (test_services_config_atomic.py) made the file safe for
the Rust shell as a reader. The mirror bug survived: the shell's promoted card
param write routes (config/settings/vram/gpus/max-model-len/kv-cache/
cpu-offload/strata-params/reset-params) rewrite services.json from their own
process, but SERVICES was loaded once at import — forever. Every shell-side
edit was then invisible to the backend that still owns process control:
Stop+Start regenerated the container script from the boot-time cache, so card
params never actually changed ("the per-card VRAM floor won't move"), and the
relayed GET /api/services echoed the same stale snapshot the Set click had
supposedly changed.

So: any write to the file is noticed via (mtime_ns, size) before it can
matter — every /api request and every watchdog tick calls
sync_services_with_disk(), and save_services_config() stamps its own writes so
self-writes stay a cheap stat.
"""
import json
import os

import app as A

_PROBE_KEY = '___disk_sync_probe___'


def _base():
    return {_PROBE_KEY: {
        'name': 'disk sync probe',
        'loader': 'strata',
        'default_params': {'vram_reserve_mib': 1400,
                           'vram_reserve_cards': [2000, 1400]},
    }}


def _isolate(tmp_path, monkeypatch):
    """Scratch config file + SERVICES + stamp, all restored after the test."""
    cfg = tmp_path / 'services.json'
    cfg.write_text(json.dumps(_base()))
    monkeypatch.setattr(A, 'CONFIG_FILE', cfg)
    monkeypatch.setattr(A, 'SERVICES', {})
    A.SERVICES.update(_base())
    monkeypatch.setattr(A, '_services_stamp', A._services_disk_stamp())
    return cfg


def _shell_style_write(cfg, blob):
    """The same temp + os.replace the Rust shell (and _write_json_atomic) use."""
    tmp = cfg.parent / 'services.json.tmp'
    tmp.write_text(json.dumps(blob))
    os.replace(tmp, cfg)


def test_external_write_is_seen_on_next_sync(tmp_path, monkeypatch):
    cfg = _isolate(tmp_path, monkeypatch)
    blob = _base()
    blob[_PROBE_KEY]['default_params']['vram_reserve_cards'] = [3000, 1400]
    _shell_style_write(cfg, blob)
    A.sync_services_with_disk()
    assert A.SERVICES[_PROBE_KEY]['default_params']['vram_reserve_cards'] == [3000, 1400]


def test_same_size_same_tick_replace_is_still_seen(tmp_path, monkeypatch):
    """The Windows-CI flake, pinned: a replace landing in the same clock tick
    (mtime pinned) whose payload preserves byte length ([2000, 1400] ->
    [3000, 1400]) — size and mtime both say 'unchanged'. The file id inside
    the stamp catches what the clock cannot."""
    cfg = _isolate(tmp_path, monkeypatch)
    before = cfg.stat()
    fixed_ns = before.st_mtime_ns
    blob = _base()
    blob[_PROBE_KEY]['default_params']['vram_reserve_cards'] = [3000, 1400]
    assert (len(json.dumps(_base())) == len(json.dumps(blob))
            ), "payload edit must stay byte-length-preserving for this pin"
    _shell_style_write(cfg, blob)
    os.utime(cfg, ns=(fixed_ns, fixed_ns))  # pretend the clock never ticked
    st = cfg.stat()
    # Both clock-visible signals say 'unchanged' — the old stamp would agree:
    assert st.st_mtime_ns == fixed_ns and st.st_size == before.st_size
    A.sync_services_with_disk()
    assert A.SERVICES[_PROBE_KEY]['default_params']['vram_reserve_cards'] == [3000, 1400]


def test_unchanged_file_never_reloads(tmp_path, monkeypatch):
    cfg = _isolate(tmp_path, monkeypatch)
    # A sentinel that exists only in the cache: a reload would drop it.
    A.SERVICES['___sentinel___'] = {'name': 'sentinel'}
    A.sync_services_with_disk()
    A.sync_services_with_disk()  # twice: the stat must no-op both times
    assert '___sentinel___' in A.SERVICES  # no reload happened
    # ...and a real change does drop it.
    blob = _base()
    blob['___other___'] = {'name': 'external card'}
    _shell_style_write(cfg, blob)
    A.sync_services_with_disk()
    assert '___sentinel___' not in A.SERVICES
    assert '___other___' in A.SERVICES


def test_own_save_does_not_reload(tmp_path, monkeypatch):
    cfg = _isolate(tmp_path, monkeypatch)
    A.SERVICES['___sentinel___'] = {'name': 'sentinel'}
    A.save_services_config()
    # The save wrote the sentinel to disk AND restamped: sync must no-op.
    assert A._services_stamp == A._services_disk_stamp()
    A.sync_services_with_disk()
    assert A.SERVICES['___sentinel___']['name'] == 'sentinel'


def test_corrupt_external_write_keeps_the_cache(tmp_path, monkeypatch):
    cfg = _isolate(tmp_path, monkeypatch)
    (cfg.parent / 'services.json.tmp').write_text('{"truncated"')
    os.replace(cfg.parent / 'services.json.tmp', cfg)
    A.sync_services_with_disk()  # must not raise and must not blank SERVICES
    assert A.SERVICES[_PROBE_KEY]['default_params']['vram_reserve_mib'] == 1400


def test_vanished_file_keeps_the_cache_but_reappearing_is_a_change(tmp_path, monkeypatch):
    cfg = _isolate(tmp_path, monkeypatch)
    cfg.unlink()
    A.sync_services_with_disk()  # a transient delete must not blank the dashboard
    assert _PROBE_KEY in A.SERVICES
    # A file that appears (boot recorded no file) IS a change to follow.
    monkeypatch.setattr(A, '_services_stamp', None)
    _shell_style_write(cfg, {'___new___': {'name': 'reappeared'}})
    A.sync_services_with_disk()
    assert '___new___' in A.SERVICES and _PROBE_KEY not in A.SERVICES


def test_api_request_picks_up_the_shell_write(tmp_path, monkeypatch):
    """The route-level regression: POST-then-GET (all via the shell's file)
    must be visible to the backend's relayed GET /api/services without a
    backend restart."""
    cfg = _isolate(tmp_path, monkeypatch)
    blob = _base()
    blob[_PROBE_KEY]['default_params']['vram_reserve_cards'] = [4000, 1500]
    _shell_style_write(cfg, blob)
    client = A.app.test_client()
    resp = client.get('/api/services')
    assert resp.status_code == 200
    services = resp.get_json()  # the payload IS the card map (no wrapper)
    card = services.get(_PROBE_KEY) or {}
    assert card.get('default_params', {}).get('vram_reserve_cards') == [4000, 1500]
