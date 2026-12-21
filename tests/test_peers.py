# Peer Managers (peers.py + serving routes). House rule: isolate every
# on-disk store BEFORE any function touches it — peers reads module-level
# path constants at call time, so monkeypatching the attributes is enough.
# The isolation is AUTOUSE rather than opt-in, and the module's record dict is
# cleared around every test. Why that is worth the ceremony: peers holds its
# peers in a module dict, so fixture rows ('tower-two', 'cafe0001', 'mk-abc')
# stay in memory for the whole run, and the next *writer* to run without an
# isolated path flushes them into the live config/peers.json. Every writer is a
# route away — pair/add, forget, retry, and phone-access off, which calls
# peers.stop() and saves. On 2026-12-17 the live store did gain exactly those
# fixture rows at 15:45; the suite as it stands cannot do it (verified: with the
# pre-fix opt-in version, running this file alone left the store byte-identical),
# so the write came from an ad-hoc call made outside the suite while an audit was
# reading this code. This file's tripwire catches it if it ever happens from
# inside a test run, and the autouse fixture is what makes it structurally hard.
import json
import os
import stat

import pytest

import peers

# captured before any fixture re-points the module: the tripwire at the end of
# this file compares against this
_REAL_PEERS_FILE = peers.PEERS_FILE
_REAL_MTIME = _REAL_PEERS_FILE.stat().st_mtime_ns if _REAL_PEERS_FILE.exists() else None


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    cfg = tmp_path / 'config'
    cfg.mkdir()
    monkeypatch.setattr(peers, 'CFG_DIR', cfg)
    monkeypatch.setattr(peers, 'PEERS_FILE', cfg / 'peers.json')
    monkeypatch.setattr(peers, 'INSTANCE_ID_FILE', cfg / 'instance.id')
    with peers._lock:
        peers._peers.clear()
    yield cfg
    with peers._lock:
        peers._peers.clear()


@pytest.fixture
def store(_isolate):
    return _isolate


# ---------------------------------------------------------------- identity

def test_instance_id_stable_and_0600(store):
    a = peers.instance_id()
    b = peers.instance_id()
    assert a == b and len(a) == 16
    if os.name != 'nt':  # Windows has no POSIX mode bits; 0600 is a POSIX guarantee
        mode = stat.S_IMODE(os.stat(store / 'instance.id').st_mode)
        assert mode == 0o600


def test_instance_id_regenerated_on_garbage(store):
    (store / 'instance.id').write_text('not-an-id', encoding='utf-8')
    assert len(peers.instance_id()) == 16


# ---------------------------------------------------------------- pairing

def test_parse_pairing_dashboard_and_direct_api_urls(store, monkeypatch):
    peers.configure(api_port=9000)
    base, tok = peers.parse_pairing('http://192.168.1.20:3000/?token=mk-abc')
    assert base == 'http://192.168.1.20:9000' and tok == 'mk-abc'
    base, tok = peers.parse_pairing('http://192.168.1.20:9100/')
    assert base == 'http://192.168.1.20:9100' and tok is None
    bad, why = peers.parse_pairing('ftp://nope')
    assert bad is None and why


def test_pair_url_stores_token_but_snapshot_strips_it(store, monkeypatch):
    monkeypatch.setattr(peers, '_get_json',
                        lambda url, token=None, timeout=4.0: {
                            'id': 'deadbeef01', 'name': 'tower-two',
                            'ver': '0.5.517', 'api_port': 9000})
    r = peers.pair_url('http://10.0.0.5:3000/?token=mk-abc')
    assert r['success'] and r['id'] == 'deadbeef01'
    snap = peers.snapshot()
    peer = next(p for p in snap['peers'] if p['id'] == 'deadbeef01')
    assert peer['state'] == 'paired'
    assert 'token' not in peer and 'fails' not in peer
    # the token lives ONLY in the 0600 file
    raw = json.loads((store / 'peers.json').read_text(encoding='utf-8'))
    assert raw[0]['token'] == 'mk-abc'
    if os.name != 'nt':  # Windows has no POSIX mode bits; 0600 is a POSIX guarantee
        assert stat.S_IMODE(os.stat(store / 'peers.json').st_mode) == 0o600


def test_pair_url_refuses_self(store, monkeypatch):
    monkeypatch.setattr(peers, '_get_json',
                        lambda url, token=None, timeout=4.0: {
                            'id': peers.instance_id(), 'name': 'me'})
    r = peers.pair_url('http://127.0.0.1:3000/?token=mk-abc')
    assert not r['success'] and 'itself' in r['message']


def test_probe_auto_pairs_with_shared_token(store, monkeypatch):
    peers.configure(token='shared-tok')
    monkeypatch.setattr(peers, '_get_json',
                        lambda url, token=None, timeout=4.0: {
                            'id': 'cafe0001', 'name': 'tower-two'})
    peers.upsert({'id': 'cafe0001', 'api_base': 'http://10.0.0.9:9000',
                  'state': 'found', 'token': ''})
    peers._probe({'id': 'cafe0001', 'api_base': 'http://10.0.0.9:9000',
                  'state': 'found', 'token': ''})
    snap = peers.snapshot()
    peer = next(p for p in snap['peers'] if p['id'] == 'cafe0001')
    assert peer['state'] == 'paired'


def test_probe_marks_403_as_needs_pairing(store, monkeypatch):
    monkeypatch.setattr(peers, '_get_json',
                        lambda url, token=None, timeout=4.0: {'_http': 403})
    peers._probe({'id': 'x1', 'api_base': 'http://10.0.0.9:9000',
                  'state': 'found', 'token': 'wrong'})
    peer = next(p for p in peers.snapshot()['peers'] if p['id'] == 'x1')
    assert peer['state'] == 'needs_pairing'


# ------------------------------------------------------- serving projection

def test_project_services_allow_list_blocks_secrets():
    rows = {
        'vllm1': {'name': 'vLLM One', 'port': 8000, 'loader': 'vllm',
                  'model': 'Qwen', 'full_name': 'Qwen/X', 'status': 'running',
                  'start_script': 'python serve.py --api-key SUPERSECRET',
                  'process_pattern': 'serve.py',
                  'default_params': {'api_key': 'SUPERSECRET', 'port': 8000}},
        'lm2': {'name': 'LM Two', 'port': 8080, 'status': 'weird'},
    }
    out = peers.project_services(rows)
    blob = json.dumps(out)
    assert 'SUPERSECRET' not in blob
    assert 'start_script' not in blob and 'process_pattern' not in blob
    assert 'default_params' not in blob
    lm2 = next(r for r in out if r['key'] == 'lm2')
    assert lm2['status'] == 'unknown'             # normalized, not echoed
    assert [r['key'] for r in out] == ['lm2', 'vllm1']


# ------------------------------------------------------------- live routes

def test_peer_routes_serve_redacted_views():
    import app as appmod
    client = appmod.app.test_client()
    h = client.get('/api/peer/hello').get_json()
    assert h['success'] and h['id'] == peers.instance_id()
    s = client.get('/api/peer/services').get_json()
    assert s['success'] and isinstance(s['services'], list)
    blob = json.dumps(s)
    assert 'start_script' not in blob and 'process_pattern' not in blob
    # local dashboard view exists and carries no token material
    p = client.get('/api/peers').get_json()
    assert p['success'] and 'token' not in json.dumps(p)


# ---------------------------------------------------------------- tripwire

def _live_manager():
    """True when a Manager built from THIS checkout is running on this box.
    It polls its peers every ~20 s and rewrites the real store mid-suite, so a
    changed mtime there belongs to that process, not to a test. CI runs with no
    live Manager, so the tripwire keeps its teeth there.

    `/api/system` walks processes, GPUs and endpoints, so on a box already busy
    with the rest of the suite it can sit past a short client timeout — and a
    timeout reads as "no Manager", which turns a legitimate live write into a
    failed test. Ask more than once before answering for the port."""
    import time
    import urllib.error
    import urllib.request
    import app as appmod
    url = 'http://127.0.0.1:%d/api/system' % int(getattr(appmod, 'PORT', 9000))
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=6) as r:
                if r.status == 200:
                    return True
        except urllib.error.HTTPError:
            # A refusal is still a Manager. The token gate answers 403 to an
            # unauthenticated probe, and a gated Manager polls peers and rewrites
            # the store exactly the same way — only "nothing is listening" means a
            # changed mtime belongs to this suite.
            return True
        except Exception:
            if attempt == 2:
                return False
            time.sleep(1.0)
    return False


def test_real_peer_store_never_touched():
    """pytest keeps file order, so this runs after every store mutation above.
    The file the live Manager actually uses must carry no fixture records, and
    must not have been rewritten — unless a live Manager owns that write."""
    if _REAL_MTIME is None:
        assert not _REAL_PEERS_FILE.exists(), 'this suite created the real peers.json'
        return
    if _REAL_PEERS_FILE.stat().st_mtime_ns != _REAL_MTIME:
        assert _live_manager(), f'{_REAL_PEERS_FILE} was written by a test'
    raw = _REAL_PEERS_FILE.read_text(encoding='utf-8')
    for fixture_id in ('cafe0001', 'deadbeef01', 'tower-two'):
        assert fixture_id not in raw
