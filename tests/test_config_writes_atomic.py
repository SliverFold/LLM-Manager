"""Every config file the Rust shell reads must be written without a torn window.

Phase D answers GET /api/card-order, /api/chat-order and /api/settings inside the
shell — it opens those files from ITS OWN process, a reader that holds no lock
and knows nothing about Flask's threads. A writer that does open(path, 'w')
truncates the file to zero bytes and then refills it, so that reader can land in
the gap: it gets an empty or half-written document (the shell falls back to
relaying when the JSON will not parse, so the dashboard loses the fast path it
was given), and a crash inside the window loses the order somebody set.

Each test drives the real route (not the writer helper) so the wiring is what is
under test, and hammers the path from a second thread while six saves run. A
truncating writer fails these within a few iterations; the tmp+fsync+replace
writer in app.py passes.
"""
import json
import threading

import pytest

import app as A


def _hammer(tmp_path, name, save, mutate=None):
    """Save repeatedly while another thread reads `name` as fast as it can.

    Returns the path so the caller can assert on the final contents.
    """
    path = tmp_path / name
    save()                      # make sure the file exists before reading it
    first = path.read_bytes()

    stop = threading.Event()
    bad, reads = [], {'n': 0}

    def reader():
        while not stop.is_set():
            try:
                raw = path.read_bytes()
            except FileNotFoundError:
                bad.append('the file vanished mid-save')
                continue
            reads['n'] += 1
            try:
                json.loads(raw.decode('utf-8'))
            except Exception as exc:
                bad.append(f'torn read of {len(raw)} bytes: {exc}')

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    try:
        for i in range(6):
            if mutate:
                mutate(i)
            save()
    finally:
        stop.set()
        t.join(timeout=10)

    assert bad == [], bad[:3]
    assert reads['n'] > 0, 'the reader never ran'
    assert list(tmp_path.glob('*.tmp')) == [], 'temp files left in the config dir'
    assert path.read_bytes() != first, 'nothing was actually rewritten'
    return path


@pytest.fixture()
def client():
    return A.app.test_client()


def test_card_order_post_is_safe_to_read_while_it_writes(tmp_path, monkeypatch, client):
    # 3000 known ids: the saved file is big enough that a truncating writer
    # cannot refill it in one kernel write, so the window is real.
    monkeypatch.setattr(A, 'CARD_ORDER_LEFT', tuple(f'card-{i}' for i in range(3000)))
    monkeypatch.setattr(A, 'CARD_ORDER_RIGHT', ('media',))
    monkeypatch.setattr(A, 'CARD_ORDER_FILE', tmp_path / 'card_order.json')

    ids = [f'card-{i}' for i in range(3000)]

    def save():
        r = client.post('/api/card-order', json={'left': ids, 'right': ['media']})
        assert r.status_code == 200, r.get_json()

    path = _hammer(tmp_path, 'card_order.json', save,
                   mutate=lambda i: ids.insert(0, ids.pop()))
    data = json.loads(path.read_text(encoding='utf-8'))
    assert len(data['left']) == 3000 and data['right'] == ['media']


def test_chat_order_post_is_safe_to_read_while_it_writes(tmp_path, monkeypatch, client):
    # Media launcher keys are valid by shape (paiton-<slug>), so the payload can
    # be arbitrarily large without inventing service cards.
    monkeypatch.setattr(A, 'CHAT_ORDER_FILE', tmp_path / 'chat_order.json')
    keys = [f'paiton-row{i}' for i in range(3000)]

    def save():
        r = client.post('/api/chat-order', json={'order': keys})
        assert r.status_code == 200, r.get_json()

    path = _hammer(tmp_path, 'chat_order.json', save,
                   mutate=lambda i: keys.insert(0, keys.pop()))
    assert len(json.loads(path.read_text(encoding='utf-8'))) == 3000


def test_settings_save_is_safe_to_read_while_it_writes(tmp_path, monkeypatch):
    monkeypatch.setattr(A, 'SETTINGS_FILE', tmp_path / 'dashboard-settings.json')
    settings = {'theme': 'dark', 'widgets': [{'id': f'w{i}', 'text': 'x' * 40}
                                             for i in range(2000)]}

    path = _hammer(tmp_path, 'dashboard-settings.json',
                   lambda: A._save_settings(settings),
                   mutate=lambda i: settings.__setitem__('revision', i))
    assert json.loads(path.read_text(encoding='utf-8'))['revision'] == 5
