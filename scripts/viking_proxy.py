#!/usr/bin/env python3
"""Viking friend proxy — authenticated reverse proxy in front of the
friend OpenViking instance (0.5.541).

Model: the friend's Hermes profile points memory at
https://<host>:19443 (Tailscale Serve -> this listener) and sends its
secret as X-API-Key / Authorization Bearer. We:
  1. match the secret against friends.json (constant-time),
  2. strip ALL client auth + identity headers (x-api-key, authorization,
     x-openviking-*),
  3. inject the friend instance's root key and PIN the account/user
     headers to that friend's slug,
  4. forward to the friends-only OpenViking server (never the personal
     :1934 — physical workspace isolation is the real boundary).
The personal root key never appears here; the friends-instance key never
leaves the box.

Config: ~/.local/share/llm-manager/viking-proxy.json
  {"upstream_port": 1936, "root_key": "***", "friends_file": "...json"}
friends.json: [{"id","name","viking_user","secret",...}]
Both files are 0600; re-read per request (live edits, no restarts).
"""
import hmac
import json
import os
import sys
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

CFG = Path(os.path.expanduser('~/.local/share/llm-manager/viking-proxy.json'))
LISTEN = ('127.0.0.1', 1935)
HOP = {'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization',
       'te', 'trailers', 'transfer-encoding', 'upgrade', 'content-length'}
STRIP = HOP | {'host', 'x-api-key', 'authorization', 'accept-encoding'}
MAX_BODY = 64 * 1024 * 1024


def _cfg():
    return json.loads(CFG.read_text())


def _friends():
    try:
        d = _cfg().get('friends_file') or ''
        return json.loads(Path(os.path.expanduser(d)).read_text()) or []
    except Exception:  # noqa: BLE001 - absent store means no friends yet
        return []


def _auth(headers):
    """Return the friend record matching the presented secret, else None."""
    tok = ''
    for k, v in headers.items():
        lk = k.lower()
        if lk == 'x-api-key':
            tok = v.strip()
        elif lk == 'authorization' and v.lower().startswith('bearer '):
            tok = v[7:].strip()
    if not tok:
        return None
    for f in _friends():
        s = str(f.get('secret') or '')
        if s and hmac.compare_digest(tok, s):
            return f
    return None


class H(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, format, *args):  # noqa: A002 - stdlib signature
        sys.stderr.write('%s %s\n' % (self.address_string(), format % args))

    def _send(self, code, body, ctype='application/json'):
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _proxy(self):
        f = _auth(self.headers)
        if not f:
            return self._send(401, b'{"error":"unknown credential"}')
        user = str(f.get('viking_user') or '')[:64]
        if not user:
            return self._send(500, b'{"error":"friend record has no viking_user"}')
        try:
            cfg = _cfg()
        except Exception:  # noqa: BLE001
            return self._send(503, b'{"error":"proxy not configured"}')
        clen = self.headers.get('Content-Length')
        body = b''
        if clen:
            n = int(clen)
            if n > MAX_BODY:
                return self._send(413, b'{"error":"body too large"}')
            body = self.rfile.read(n) if n else b''
        elif self.headers.get('Transfer-Encoding', '').lower() == 'chunked':
            return self._send(411, b'{"error":"chunked upload not supported"}')
        out = {}
        for k, v in self.headers.items():
            if k.lower() not in STRIP:
                out[k] = v
        out['X-API-Key'] = str(cfg['root_key'])
        out['X-OpenViking-Account'] = user
        out['X-OpenViking-User'] = user
        out['Host'] = '127.0.0.1:%d' % int(cfg.get('upstream_port') or 1936)
        conn = HTTPConnection('127.0.0.1', int(cfg.get('upstream_port') or 1936),
                              timeout=120)
        try:
            conn.request(self.command, self.path, body=body or None, headers=out)
            r = conn.getresponse()
            self.send_response(r.status, r.reason)
            sse = 'event-stream' in (r.getheader('Content-Type') or '')
            for k, v in r.getheaders():
                if k.lower() not in HOP:
                    self.send_header(k, v)
            if sse:
                self.send_header('Transfer-Encoding', 'chunked')
                self.end_headers()
                while True:
                    chunk = r.read(8192)
                    if not chunk:
                        break
                    self.wfile.write(b'%x\r\n' % len(chunk) + chunk + b'\r\n')
                    self.wfile.flush()
                self.wfile.write(b'0\r\n\r\n')
            else:
                data = r.read()
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)
        except OSError as e:
            try:
                self._send(502, json.dumps({'error': 'upstream: %s' % e}).encode())
            except Exception:  # noqa: BLE001 - headers already sent
                pass
        finally:
            conn.close()

    def do_GET(self):
        if self.path.split('?')[0] == '/healthz':
            return self._send(200, b'{"ok":true}')
        return self._proxy()

    do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _proxy


if __name__ == '__main__':
    if not CFG.exists():
        sys.exit('missing config: %s (mint a friend from the Manager first)' % CFG)
    ThreadingHTTPServer(LISTEN, H).serve_forever()
