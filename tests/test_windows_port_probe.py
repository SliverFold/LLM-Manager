"""Is a port open? One read of the listener table, not one connect per port.

Measured on the Windows test VM: a connect to a CLOSED loopback port is not
refused there, it waits out its timeout. So /api/media/status spent 3.91 s
(11 media backend ports x 0.35 s) and /api/services 2.4 s (harness ports x
0.4 s) doing nothing at all -- on every poll, because the status cache that was
supposed to cover it was stamped when the request started, and a 4 s build
against a 3 s TTL never lets that cache hit. The listener table answers the
same questions for under a millisecond total.
"""
import types

import psutil

import app as A
import installer as I


def _conn(port, status='LISTEN'):
    return types.SimpleNamespace(status=status,
                                 laddr=types.SimpleNamespace(port=port))


def _fresh_table(monkeypatch, listening):
    """Fake the listener table, clear both caches, make any connect a failure."""
    I._PORT_CACHE.clear()
    I._LISTENER_SNAPSHOT['ts'], I._LISTENER_SNAPSHOT['ports'] = 0.0, None
    monkeypatch.setattr(psutil, 'net_connections',
                        lambda kind='tcp': [_conn(p) for p in listening])

    def no_connect(port, host='127.0.0.1'):
        raise AssertionError(f'connected to {port}: the table should have answered')
    monkeypatch.setattr(I, '_port_connect', no_connect)


def test_closed_ports_are_answered_without_a_connect(monkeypatch):
    _fresh_table(monkeypatch, [5000, 8188])
    assert I._port_listening(5000, ttl=0) is True
    assert I._port_listening(8188, ttl=0) is True
    # The whole point: a closed port is a table lookup, not 0.35 s of waiting.
    assert I._port_listening(9090, ttl=0) is False


def test_all_the_media_ports_share_one_table_read(monkeypatch):
    """The media card asks about every backend port per poll; 11 of those
    questions used to be 11 connects."""
    ports = [spec.get('port') for spec in I.MEDIA_BACKENDS.values() if spec.get('port')]
    assert len(ports) >= 8, 'this test is about the fan-out on the media card'
    up = ports[0]
    up_slug = next(s for s, spec in I.MEDIA_BACKENDS.items() if spec.get('port') == up)

    reads = []

    def counting(kind='tcp'):
        reads.append(kind)
        return [_conn(up)]
    _fresh_table(monkeypatch, [up])
    monkeypatch.setattr(psutil, 'net_connections', counting)
    running = {slug: I._media_backend_running(slug) for slug in I.MEDIA_BACKENDS}
    assert reads == ['tcp'], f'{len(reads)} table reads for {len(ports)} ports'
    assert running[up_slug] is True
    assert sum(1 for v in running.values() if v) == 1


def test_a_stop_wait_loop_notices_the_port_close(monkeypatch):
    """ttl=0 callers wait for a service to go away; a cached or stale table
    would make them time out while the process is already gone."""
    table = [5000]
    _fresh_table(monkeypatch, table)
    monkeypatch.setattr(psutil, 'net_connections',
                        lambda kind='tcp': [_conn(p) for p in table])
    assert I._port_listening(5000, ttl=0) is True
    table.clear()
    assert I._port_listening(5000, ttl=0) is False


def test_no_table_means_one_real_connect(monkeypatch):
    """No permission to read the table (or no psutil): fall back to asking the
    port itself rather than reporting every service as down."""
    I._PORT_CACHE.clear()
    I._LISTENER_SNAPSHOT['ts'], I._LISTENER_SNAPSHOT['ports'] = 0.0, None

    def denied(kind='tcp'):
        raise psutil.AccessDenied('not for you')
    monkeypatch.setattr(psutil, 'net_connections', denied)
    seen = []

    def connect(port, host='127.0.0.1'):
        seen.append((port, host))
        return True
    monkeypatch.setattr(I, '_port_connect', connect)
    assert I._port_listening(5000, ttl=0) is True
    assert seen == [(5000, '127.0.0.1')]


def test_live_context_and_media_share_the_one_read(monkeypatch):
    """A /api/services build asks live_context per card AND fans the media
    card's ports out; the whole build costs ONE table read, not one per card."""
    A._LIVE_CTX_CACHE.clear()
    up = 9090  # invokeai's port
    reads = []

    def counting(kind='tcp'):
        reads.append(kind)
        return [_conn(up)]
    _fresh_table(monkeypatch, [up])
    monkeypatch.setattr(psutil, 'net_connections', counting)

    import requests

    def no_http(*a, **k):
        raise AssertionError('HTTP probe against a closed port')
    monkeypatch.setattr(requests, 'get', no_http)

    # Two stopped cards fall back to their configured context...
    assert A.live_context('ctx-a', 8123, {'context_length': 8192}) == 8192
    assert A.live_context('ctx-b', 3000, {'context_length': 4096}) == 4096
    # ...and the media fan-out rides the same snapshot.
    assert I._media_backend_running('invokeai') is True
    assert reads == ['tcp'], f'{len(reads)} table reads for 3 questions'
    A._LIVE_CTX_CACHE.clear()


def test_app_port_check_uses_the_shared_answer(monkeypatch):
    """app._port_listening was its own copy with a 0.4 s timeout -- the
    /api/services cost. Both now ask the same question once."""
    seen = []

    def probe(port, ttl=3.0, host='127.0.0.1'):
        seen.append((port, ttl, host))
        return True
    monkeypatch.setattr(I, '_port_listening', probe)
    assert A._port_listening(18789) is True
    assert seen == [(18789, 0, '127.0.0.1')]


def test_http_probes_consult_the_table_first(monkeypatch):
    """The four remaining direct HTTP probes (_port_health, ollama's
    /api/ps + /api/version, lmstudio's /v1/models fallback, llama.cpp's
    /metrics) are the same family: with nothing listening they should not
    connect at all -- on Windows a closed loopback port is not refused, it
    waits out the full 1.5-3 s timeout on every poll or metrics refresh."""
    monkeypatch.setattr(A, '_port_listening',
                        lambda port, ttl=0, host='127.0.0.1': False)

    def explode(*a, **k):
        raise AssertionError('HTTP probe fired on a closed port')
    monkeypatch.setattr(A.urllib.request, 'urlopen', explode)

    assert A._port_health(18765) is False

    out = A._ollama_metrics(11434)
    assert out['loaded_models'] == [] and out['detail']

    m = A._llama_cpp_metrics('probe-only-key',
                             {'name': 'x', 'default_params': {'port': 1234}})
    assert m['cache_reported'] is False

    monkeypatch.setattr(A, '_lmstudio_ps_json', lambda: None)
    monkeypatch.setattr(A, '_lmstudio_requests_window', lambda *a: [])
    lm = A._lmstudio_metrics({'default_params': {'port': 45987}})
    assert 'unavailable' in lm['detail']
