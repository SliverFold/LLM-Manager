"""A stopped engine must not cost the dashboard 2.4 seconds.

live_context asks the running engine for the context window it actually loaded.
On Windows a TCP connect to a CLOSED loopback port is not refused -- it waits out
its timeout -- so the two probes (/props then /v1/models) cost 1.2 + 1.2 s for
EVERY stopped service every time the 10 s cache expires, inside the /api/services
poll the dashboard runs constantly. 2.475 s measured on the Windows test VM.
The fix: check the listener table (one cheap read) before probing.

Nothing real is contacted: requests is booby-trapped so a probe against a closed
port fails the test outright.
"""
import app as A


class _Boom:
    def __init__(self):
        self.calls = 0

    def __call__(self, url, **kw):
        self.calls += 1
        raise AssertionError(f'http probe attempted against a closed port: {url}')


def _fresh(key):
    A._LIVE_CTX_CACHE.pop(key, None)


def test_closed_port_reports_config_without_probing(monkeypatch):
    boom = _Boom()
    monkeypatch.setattr('requests.get', boom)
    monkeypatch.setattr(A, '_port_listening', lambda port, host='127.0.0.1', ttl=0: False)
    _fresh('svc-closed')
    assert A.live_context('svc-closed', 8010, {'max_model_len': 32768}) == 32768
    assert boom.calls == 0


def test_open_port_still_asks_the_engine(monkeypatch):
    seen = []

    class Resp:
        ok = True

        def json(self):
            return {'n_ctx': 4096}

    def get(url, **kw):
        seen.append(url)
        return Resp()

    monkeypatch.setattr('requests.get', get)
    monkeypatch.setattr(A, '_port_listening', lambda port, host='127.0.0.1', ttl=0: True)
    _fresh('svc-open')
    assert A.live_context('svc-open', 8080, {'max_model_len': 32768}) == 4096
    assert any(u.endswith('/props') for u in seen)


def test_engine_without_an_answer_falls_back_to_config(monkeypatch):
    class Resp:
        ok = True

        def json(self):
            return {}

    monkeypatch.setattr('requests.get', lambda url, **kw: Resp())
    monkeypatch.setattr(A, '_port_listening', lambda port, host='127.0.0.1', ttl=0: True)
    _fresh('svc-quiet')
    assert A.live_context('svc-quiet', 8080, {'context_length': 16384}) == 16384


def test_windows_gpu_read_is_cached_for_a_long_window(monkeypatch):
    """The WMI card list is static until a driver change or reboot, and each cold
    ask spawns a PowerShell (1.36 s on the Windows test VM)."""
    calls = {'n': 0}

    def fake():
        calls['n'] += 1
        return [{'index': 0, 'name': 'Microsoft Basic Display Adapter', 'vendor': 'other'}]

    monkeypatch.setattr(A, '_gpu_windows_uncached', fake)
    monkeypatch.setitem(A._GPU_WIN_CACHE, 'gpus', None)
    for _ in range(5):
        A._gpu_windows()
    assert calls['n'] == 1
    assert A._GPU_WIN_TTL >= 120
