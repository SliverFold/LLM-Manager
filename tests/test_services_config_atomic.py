"""services.json must be safe to read from ANOTHER process.

Phase D moves the read-only card endpoints into the Rust shell, which answers
them by reading services.json itself — a second reader that the Flask process
knows nothing about. The old writer did open(CONFIG_FILE, 'w'), which truncates
the file to zero bytes and then refills it: a reader landing in that window got
an empty or half-written file and the shell would have answered the dashboard
with no cards at all (or the backend with an empty SERVICES dict on restart).

So: every save is temp + fsync + os.replace, the file that lands is owner-only
(it holds every card's api_key), and no temp file is left behind.
"""
import json
import os
import sys
import threading

import pytest

import app as A

_PROBE_KEY = '___atomic_probe___'


def _isolate(tmp_path, monkeypatch, blob_chars=0):
    """Point app.CONFIG_FILE at a scratch file; never touch the real tree."""
    cfg = tmp_path / 'services.json'
    monkeypatch.setattr(A, 'CONFIG_FILE', cfg)
    monkeypatch.setitem(A.SERVICES, _PROBE_KEY, {
        'name': 'atomic probe',
        # A payload big enough that a truncating writer cannot finish in one
        # kernel write, so a torn read is actually reachable.
        'default_params': {'port': 8123, 'blob': 'x' * blob_chars},
    })
    return cfg


def test_save_round_trips_leaves_no_temp_and_is_owner_only(tmp_path, monkeypatch):
    cfg = _isolate(tmp_path, monkeypatch, blob_chars=20000)
    A.save_services_config()

    data = json.loads(cfg.read_text(encoding='utf-8'))
    assert data[_PROBE_KEY]['default_params']['port'] == 8123
    assert list(tmp_path.glob('*.tmp')) == []
    if os.name != 'nt':
        # st_mode is a POSIX concept; on Windows the same file is protected by
        # an ACL the writer never sets, so asserting 0o600 there measures the
        # platform, not the code.
        assert cfg.stat().st_mode & 0o777 == 0o600, 'services.json holds api_keys'


def test_a_second_reader_never_sees_a_torn_file(tmp_path, monkeypatch):
    """The property the Rust shell depends on: a read concurrent with a save
    returns either the whole old document or the whole new one, never a
    partial one. With the truncating writer this fails within a few saves."""
    cfg = _isolate(tmp_path, monkeypatch, blob_chars=400000)
    A.save_services_config()
    first = cfg.read_bytes()

    stop = threading.Event()
    bad = []
    reads = {'n': 0}

    def reader():
        while not stop.is_set():
            try:
                raw = cfg.read_bytes()
            except FileNotFoundError:
                bad.append('the file vanished mid-save')
                continue
            reads['n'] += 1
            try:
                json.loads(raw.decode('utf-8'))
            except Exception as exc:
                bad.append(f'unparseable read ({len(raw)} bytes): {exc}')

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    try:
        for i in range(6):
            A.SERVICES[_PROBE_KEY]['default_params']['port'] = 8123 + i
            A.save_services_config()
    finally:
        stop.set()
        t.join(timeout=10)

    assert bad == [], bad[:3]
    assert reads['n'] > 0, 'the reader never ran'
    # Sanity: the loop really did change the file underneath the reader, or the
    # test would be vacuous.
    assert cfg.read_bytes() != first


def test_a_failed_save_leaves_the_old_file_intact(tmp_path, monkeypatch):
    """A writer that dies mid-serialization (disk full, unserializable value)
    must not cost the live config: the swap only ever happens on success."""
    cfg = _isolate(tmp_path, monkeypatch)
    A.save_services_config()
    good = cfg.read_bytes()

    class Boom:
        def __init__(self):
            self.n = 0

        def __iter__(self):
            raise OSError('disk full mid-write')

    monkeypatch.setitem(A.SERVICES, _PROBE_KEY, {'name': Boom()})
    raised = False
    try:
        A.save_services_config()
    except Exception:
        raised = True
    assert raised, 'json.dump should have surfaced the write failure'
    assert cfg.read_bytes() == good, 'a failed save overwrote a good config'
    assert list(tmp_path.glob('*.tmp')) == [], 'the dead writer littered config/'


def test_two_savers_in_flight_get_their_own_temp(tmp_path, monkeypatch):
    """Dashboard request threads and the updater thread both save, and they can
    be in flight at the same instant. Two writers on ONE temp name interleave
    their json.dump output into a single garbage document, and whichever
    replace() lands last promotes that garbage over a good config - which the
    Rust shell then reads straight off disk and answers the dashboard with.

    Asserted by name, not by stress: both writers are held inside their temp
    file (fsync is the rendezvous) and the paths they hold must differ. With a
    shared temp name this fails every time instead of sometimes.
    """
    if not sys.platform.startswith('linux'):
        pytest.skip('/proc/self/fd is how the in-flight temp path is read back')
    cfg = _isolate(tmp_path, monkeypatch, blob_chars=20000)

    seen = []
    both_inside = threading.Barrier(2, timeout=15)
    real_fsync = os.fsync

    def spy_fsync(fd):
        try:
            seen.append(os.readlink(f'/proc/self/fd/{fd}'))
        except OSError:
            pass
        both_inside.wait()
        return real_fsync(fd)

    monkeypatch.setattr(A.os, 'fsync', spy_fsync)
    threads = [threading.Thread(target=A.save_services_config) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert [t.name for t in threads if t.is_alive()] == [], 'a saver never finished'
    assert len(seen) == 2, seen
    assert len(set(seen)) == 2, f'both savers shared one temp file: {seen}'
    assert list(tmp_path.glob('*.tmp')) == []
    assert json.loads(cfg.read_text(encoding='utf-8'))[_PROBE_KEY]['name'] == 'atomic probe'
