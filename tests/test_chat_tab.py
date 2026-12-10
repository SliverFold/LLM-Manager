"""Tests for the Chat tab proxy (/api/chat, v0.5.415+).

The tab makes the AppImage self-contained for chat: local model cards and
saved cloud endpoints behind one endpoint, keys server-side, history trimmed
like cloud_chat. A dummy OpenAI-ish server on 127.0.0.1 stands in for both
kinds of target (it answers /v1/models too, so model auto-fill is exercised).
Pattern copied from test_cloud.py: temp cloud.json + fake provider."""

import json
import tempfile
import threading
import http.server
from pathlib import Path

import app
from app import app as flask_app


class DummyEngine(http.server.BaseHTTPRequestHandler):
    received = []  # [(body, auth_header)]

    def log_message(self, format, *args):
        pass

    def _json(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == '/v1/models':
            return self._json(200, {'object': 'list', 'data': [{'id': 'dummy-chat-model'}]})
        self._json(404, {'error': 'nope'})

    def do_POST(self):
        n = int(self.headers.get('Content-Length') or 0)
        try:
            body = json.loads(self.rfile.read(n) or b'{}')
        except Exception:
            body = {}
        DummyEngine.received.append((body, self.headers.get('Authorization')))
        if self.path == '/v1/chat/completions':
            return self._json(200, {'model': body.get('model'),
                                    'usage': {'total_tokens': 7},
                                    'choices': [{'message': {'role': 'assistant',
                                                             'content': 'pong'},
                                                 'finish_reason': 'stop'}]})
        self._json(404, {'error': 'nope'})


def setup():
    tmp = Path(tempfile.mkdtemp(prefix='llm_mgr_chat_'))
    app.CLOUD_FILE = tmp / 'cloud.json'
    app._CLOUD_PROBE_CACHE.clear()
    DummyEngine.received = []
    srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), DummyEngine)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    return flask_app.test_client(), port, srv


def test_chat_tab():
    client, port, srv = setup()
    key = 'chattest'
    app.SERVICES[key] = {'name': 'Chat Me', 'port': port,
                         'model': '', 'api_key': 'sk-local-test',
                         'chat_harness': 'bare',
                         'metrics_shim': False, 'status': 'running'}
    cid = None
    try:
        # service target: model auto-filled from the engine's /v1/models,
        # the card's key attached server-side (never through the browser)
        r = client.post('/api/chat', json={'target': 'service', 'key': key,
                                           'messages': [{'role': 'user', 'content': 'ping'}]})
        d = r.get_json()
        assert d['success'] and d['content'] == 'pong'
        assert d['usage']['total_tokens'] == 7
        body, auth = DummyEngine.received[-1]
        assert auth == 'Bearer sk-local-test'
        assert body['model'] == 'dummy-chat-model'

        # cloud target: the saved endpoint's key is used instead
        r = client.post('/api/cloud/add', json={'name': 'Chatter',
                                                'base_url': f'http://127.0.0.1:{port}/v1',
                                                'api_key': 'sk-cloud', 'model': 'dummy-chat-model'})
        cid = r.get_json()['id']
        r = client.post('/api/chat', json={'target': 'cloud', 'id': cid,
                                           'messages': [{'role': 'user', 'content': 'ping'}]})
        assert r.get_json()['content'] == 'pong'
        assert DummyEngine.received[-1][1] == 'Bearer sk-cloud'

        # history trim matches cloud_chat (last 32 messages)
        msgs = [{'role': 'user', 'content': f'm{i}'} for i in range(40)]
        client.post('/api/chat', json={'target': 'service', 'key': key, 'messages': msgs})
        assert len(DummyEngine.received[-1][0]['messages']) == 32

        # errors: bad target kind, unknown card, missing messages
        assert client.post('/api/chat', json={'target': 'nope',
                         'messages': [{'role': 'user', 'content': 'x'}]}).status_code == 400
        assert client.post('/api/chat', json={'target': 'service', 'key': 'nope',
                         'messages': [{'role': 'user', 'content': 'x'}]}).status_code == 404
        assert client.post('/api/chat', json={'target': 'service', 'key': key}).status_code == 400
    finally:
        app.SERVICES.pop(key, None)
        if cid:
            app._cloud_save({k: v for k, v in app._cloud_load().items() if k != cid})
        srv.shutdown()
