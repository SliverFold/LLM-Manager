#!/usr/bin/env python3
"""llmctl — tiny CLI for the LLM-Manager HTTP API (docs/API.md).

Stdlib only; works against localhost with no token, or a remote Manager via
LLM_URL / LLM_TOKEN env vars. Every command prints one JSON object or a
compact table; exit code 1 on success:false so scripts can branch on it.
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from typing import Any

BASE = os.environ.get('LLM_URL', 'http://127.0.0.1:9000').rstrip('/')
TOKEN = os.environ.get('LLM_TOKEN', '')


def api(path, method='GET', body=None, raw=False, timeout=30) -> Any:
    """Returns parsed JSON, or (bytes, headers, True) when raw=True."""
    url = BASE + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data:
        req.add_header('Content-Type', 'application/json')
    if TOKEN:
        req.add_header('X-Manager-Token', TOKEN)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            if raw:
                return r.read(), r.headers, True
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode())
        except Exception:
            return {'success': False, 'message': f'HTTP {e.code}'}
    except Exception as e:
        return {'success': False, 'message': str(e)}


def out(obj):
    print(json.dumps(obj, indent=1, ensure_ascii=False))
    ok = obj.get('success', True) if isinstance(obj, dict) else True
    sys.exit(0 if ok else 1)


def wait_back(prev_boot, limit=30):
    """Poll /api/system until a NEW boot_time answers (backend restarted)."""
    end = time.time() + limit
    while time.time() < end:
        time.sleep(1)
        d = api('/api/system', timeout=3)
        if isinstance(d, dict) and d.get('boot_time') not in (None, prev_boot):
            return True
    return False


# ---------------------------------------------------------------- commands

def cmd_services(_a):
    d = api('/api/services')
    if not isinstance(d, dict):
        return out(d)
    rows = []
    for key, s in d.items():
        if not isinstance(s, dict):
            continue
        wd = s.get('watchdog') or {}
        rows.append((key, s.get('status', '?'), str(s.get('port') or ''),
                     f"{float(s.get('gpu_memory_mb') or 0):.0f}",
                     f"{wd.get('restarts', 0)}" if wd else ''))
    w = max([len(r[0]) for r in rows] + [4])
    print(f"{'KEY'.ljust(w)}  STATUS     PORT    VRAM_MB  RSTR")
    for r in rows:
        print(f"{r[0].ljust(w)}  {r[1]:<10} {r[2]:<6} {r[3]:>7}  {r[4]}")


def cmd_start(a):
    out(api(f"/api/service/{a.key}/start", 'POST', a.params or {}))


def cmd_stop(a):
    out(api(f"/api/service/{a.key}/stop", 'POST', {}))


def cmd_stop_all(_a):
    out(api('/api/stop_all', 'POST', {}))


def cmd_logs(a):
    d = api(f"/api/service/{a.key}/logs?lines={a.n}")
    if d.get('success'):
        print(d.get('logs', ''))
        sys.exit(0)
    out(d)


def cmd_watchdog(_a):
    out(api('/api/watchdog'))


def cmd_wd(a):
    body = {'restart_on_crash': not a.off}
    out(api(f"/api/service/{a.key}/settings", 'POST', body))


def cmd_alerts(_a):
    out(api('/api/alerts'))


def cmd_alerts_set(a):
    body = {}
    if a.on:
        body['enabled'] = True
    if a.off:
        body['enabled'] = False
    if a.url is not None:
        body['webhook_url'] = a.url
    if a.disk is not None:
        body['disk_min_gb'] = a.disk
    if a.test:
        body['test'] = True
    if not body:
        body = {'test': True}   # bare call = test, never an accidental wipe
    out(api('/api/alerts', 'POST', body))


def cmd_backups(_a):
    out(api('/api/backups'))


def cmd_backup(a):
    data, headers, ok = api('/api/backup', raw=True)
    if not ok:
        out({'success': False, 'message': 'download failed'})
    name = a.file
    if not name:
        import re
        cd = headers.get('content-disposition', '')
        name = re.search(r'filename="?([^";]+)"?', cd)
        name = name.group(1) if name else 'stack-backup.tar.gz'
    with open(name, 'wb') as f:
        f.write(data)
    out({'success': True, 'message': f'saved {name} ({len(data)} bytes)'})


def cmd_restore(a):
    prev = api('/api/system').get('boot_time')
    r = api('/api/backup/restore', 'POST', {'name': a.name})
    if not r.get('success'):
        out(r)
    ok = wait_back(prev)
    out({'success': True, 'restored': a.name,
         'backend_back_online': ok,
         'message': 'backend restarted with the restored config'
         if ok else 'backend did not come back within 30 s — check it'})


def cmd_version(_a):
    out(api('/api/manager/version'))


def cmd_system(_a):
    out(api('/api/system'))


def cmd_restart(_a):
    prev = api('/api/system').get('boot_time')
    api('/api/manager/restart', 'POST', {})
    ok = wait_back(prev)
    out({'success': ok, 'message': 'backend restarted' if ok else
         'backend did not answer within 30 s'})


def cmd_loaders(_a):
    out(api('/api/loaders'))


def p(name, sub, *args, **kw):
    sp = sub.add_parser(name, help=kw.pop('h', ''))
    for a, b in args:
        sp.add_argument(a, **b)
    for a, b in kw.pop('flags', []):
        sp.add_argument(a, **b)
    sp.set_defaults(func=kw['fn'])
    return sp


def main():
    ap = argparse.ArgumentParser(prog='llmctl', description=__doc__)
    sub = ap.add_subparsers(dest='cmd', required=True)

    p('services', sub, h='list cards + status', fn=cmd_services)
    p('start', sub, ('key', dict()), flags=[('--params', dict(type=json.loads, help='JSON start overrides'))], h='start a service', fn=cmd_start)
    p('stop', sub, ('key', dict()), h='stop a service', fn=cmd_stop)
    p('stop-all', sub, h='stop everything', fn=cmd_stop_all)
    p('logs', sub, ('key', dict()), flags=[('-n', dict(type=int, default=100))], h='tail service log', fn=cmd_logs)
    p('watchdog', sub, h='watchdog state for all cards', fn=cmd_watchdog)
    p('wd', sub, ('key', dict()), flags=[('--off', dict(action='store_true')), ('--on', dict(action='store_true'))], h='per-card auto-restart on/off', fn=cmd_wd)
    p('alerts', sub, h='alert config + recent history', fn=cmd_alerts)
    p('alerts-set', sub, flags=[('--on', dict(action='store_true')), ('--off', dict(action='store_true')), ('--url', dict()), ('--disk', dict(type=float)), ('--test', dict(action='store_true'))], h='change alert settings / send test', fn=cmd_alerts_set)
    p('backups', sub, h='list snapshots', fn=cmd_backups)
    p('backup', sub, ('file', dict(nargs='?')), h='download a snapshot', fn=cmd_backup)
    p('restore', sub, ('name', dict()), h='restore a snapshot (waits for backend)', fn=cmd_restore)
    p('version', sub, h='manager version', fn=cmd_version)
    p('system', sub, h='host info + boot_time', fn=cmd_system)
    p('restart', sub, h='restart the backend (waits)', fn=cmd_restart)
    p('loaders', sub, h='loader catalog + param schema', fn=cmd_loaders)

    a = ap.parse_args()
    a.func(a)


if __name__ == '__main__':
    main()
