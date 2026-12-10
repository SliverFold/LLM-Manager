#!/usr/bin/env python3
"""Smoke test: start the backend on a spare port, query read-only API routes.

Works on Linux and Windows. Exits 0 when every route answers 200 with JSON.

    python scripts/smoke_test.py [--port 9123] [--timeout 60]
"""
import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROUTES = [
    '/api/services', '/api/gpu', '/api/system', '/api/loaders', '/api/settings',
    '/api/manager/version', '/api/autostart', '/api/installer/status',
    '/api/comfyui/status', '/api/media/status', '/api/models/map/system',
]


def get(url, timeout=30):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return r.status, json.loads(r.read().decode('utf-8'))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--port', type=int, default=9123)
    ap.add_argument('--timeout', type=int, default=60)
    args = ap.parse_args()
    if not 1 <= args.port <= 65535:
        ap.error('--port must be between 1 and 65535')
    try:
        connection = socket.create_connection(('127.0.0.1', args.port), timeout=1)
    except OSError:
        pass
    else:
        connection.close()
        ap.error(f'port {args.port} already has a listener')
    base = f'http://127.0.0.1:{args.port}'
    log = tempfile.NamedTemporaryFile(prefix='llm-manager-smoke-', suffix='.log', delete=False)
    env = dict(os.environ, PORT=str(args.port), HOST='127.0.0.1', PYTHONUNBUFFERED='1',
               PYTHONIOENCODING='utf-8', PYTHONUTF8='1', LLM_MANAGER_NO_SHIM='1')
    proc = subprocess.Popen([sys.executable, os.path.join(REPO, 'app.py')], cwd=REPO,
                            env=env, stdout=log, stderr=subprocess.STDOUT)
    failed = []
    try:
        deadline = time.time() + args.timeout
        while True:
            if proc.poll() is not None:
                failed.append(f'backend exited with code {proc.returncode}')
                break
            try:
                get(base + '/api/manager/version', timeout=5)
                break
            except (urllib.error.URLError, OSError, ValueError):
                if time.time() > deadline:
                    failed.append(f'backend not up after {args.timeout}s')
                    break
                time.sleep(1)
        if not failed:
            for route in ROUTES:
                try:
                    status, data = get(base + route)
                    ok = status == 200
                    print(f'{"OK  " if ok else "FAIL"} {route} ({status})')
                    if not ok:
                        failed.append(route)
                    if route == '/api/installer/status':
                        # windows_kinds only on Windows: Linux keeps every card.
                        if ('windows_kinds' in data) != (os.name == 'nt'):
                            failed.append(route + ' windows_kinds')
                            print('FAIL windows_kinds presence does not match the platform')
                except Exception as e:  # noqa: BLE001 - report any route error
                    failed.append(route)
                    print(f'FAIL {route}: {e}')
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        log.close()
    if failed:
        print('SMOKE FAILED: ' + ', '.join(failed))
        with open(log.name, encoding='utf-8', errors='replace') as f:
            print('--- backend log (last 40 lines) ---')
            print(''.join(f.readlines()[-40:]))
        return 1
    print(f'SMOKE OK ({len(ROUTES)} routes)')
    return 0


if __name__ == '__main__':
    sys.exit(main())
