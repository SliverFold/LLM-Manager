"""Peer Managers — LAN discovery + read-only remote service view (0.5.517).

A Manager with Phone/LAN access on announces itself over mDNS
(_llm-manager._tcp) and browses for the same type; discovered peers appear in
the dashboard's Network card. Pairing: if both Managers share one
MANAGER_TOKEN the probe succeeds and they auto-pair; otherwise the user
pastes the peer's pairing URL (host + ?token=) once. Tokens live only
backend-side in config/peers.json (0600) — the dashboard never sees them.

Serving-side data is allow-listed (project_services / hello): service start
scripts, commands and key material structurally cannot cross the wire.
Transport is plain HTTP for now; Release B adds a fingerprint-pinned TLS
listener on :9443 and the poller upgrades per-peer api_base without touching
peer records.

Never crash the host process: every network call is guarded; the poller
thread dies loudly into the log but takes nothing with it.
"""
import hashlib
import json
import os
import re
import secrets
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

CFG_DIR = Path(__file__).resolve().parent / 'config'
PEERS_FILE = CFG_DIR / 'peers.json'
INSTANCE_ID_FILE = CFG_DIR / 'instance.id'

SERVICE_TYPE = '_llm-manager._tcp.local.'
POLL_SECS = 5
HELLO_SECS = 30
PROBE_SECS = 20          # retry cadence for not-yet-paired peers
HTTP_TIMEOUT = 4.0

_lock = threading.Lock()
_peers = {}              # peer_id -> record
_cfg: dict = {'api_port': 9000, 'token': '', 'lan_ip': '', 'version': '',
              'machine': '', 'gpu_fn': None}
_poller = None
_zc = None               # zeroconf instance when announcing/browsing
_adv = None
_browser = None
_stop = threading.Event()


def configure(api_port=None, token=None, lan_ip=None, version=None,
              machine=None, gpu_fn=None):
    """app.py calls this at startup and whenever phone/LAN state changes."""
    if api_port is not None:
        _cfg['api_port'] = int(api_port)
    if token is not None:
        _cfg['token'] = token
    if lan_ip is not None:
        _cfg['lan_ip'] = lan_ip
    if version is not None:
        _cfg['version'] = version
    if machine is not None:
        _cfg['machine'] = machine
    if gpu_fn is not None:
        _cfg['gpu_fn'] = gpu_fn


def instance_id():
    """Stable per install, but bound to the hostname: the file holds
    '<host> <id>' and a new id is minted when the host changes — a cloned
    repo folder landing on a second machine must NOT look like itself."""
    host = socket.gethostname()
    try:
        line = INSTANCE_ID_FILE.read_text(encoding='utf-8').strip()
        parts = line.split()
        if (len(parts) == 2 and parts[0] == host
                and re.fullmatch(r'[0-9a-f]{8,32}', parts[1])):
            return parts[1]
    except FileNotFoundError:
        pass
    except OSError:
        return 'ephemeral-' + secrets.token_hex(4)
    v = secrets.token_hex(8)
    try:
        CFG_DIR.mkdir(parents=True, exist_ok=True)
        INSTANCE_ID_FILE.write_text(f'{host} {v}\n', encoding='utf-8')
        os.chmod(INSTANCE_ID_FILE, 0o600)
    except OSError:
        return 'ephemeral-' + secrets.token_hex(4)
    return v


def hello_payload():
    """Serving side: identity for /api/peer/hello (nothing sensitive)."""
    gpus = []
    try:
        fn = _cfg.get('gpu_fn')
        if fn:
            for g in (fn() or []):
                gpus.append({'name': g.get('name'),
                             'mem_total': g.get('memory_total')})
    except Exception:
        pass
    return {'success': True, 'id': instance_id(),
            'name': _cfg['machine'] or '', 'ver': _cfg['version'],
            'api_port': _cfg['api_port'], 'gpus': gpus}


# Keys an outbound peer payload may carry. Anything else (start_script,
# process_pattern, params with embedded keys, ...) never leaves the box.
_PROJECT_FIELDS = ('name', 'port', 'loader', 'model', 'full_name', 'status')


def project_services(status_map):
    """Serving side: allow-list projection of the local services status map."""
    out = []
    for key, s in (status_map or {}).items():
        if not isinstance(s, dict):
            continue
        row = {'key': key}
        for f in _PROJECT_FIELDS:
            v = s.get(f)
            if isinstance(v, (str, int, float, bool)) or v is None:
                row[f] = v
        # normalize the status blob down to a bare state word
        st = s.get('status')
        row['status'] = st if st in ('running', 'stopped') else 'unknown'
        out.append(row)
    return sorted(out, key=lambda r: str(r.get('name') or r['key']))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_opener = urllib.request.build_opener(_NoRedirect())


def _get_json(url, token=None, timeout=HTTP_TIMEOUT):
    req = urllib.request.Request(url, headers={'Accept': 'application/json'})
    if token:
        req.add_header('X-Manager-Token', token)
    try:
        with _opener.open(req, timeout=timeout) as r:
            return json.loads(r.read().decode('utf-8', 'replace'))
    except urllib.error.HTTPError as e:
        return {'_http': e.code}
    except Exception as e:
        # Structured reason only: raw exception strings (which can embed
        # URLs/paths) must not ride into API responses (CodeQL).
        why = getattr(e, 'reason', None) or type(e).__name__
        return {'_err': str(why)[:120]}


def parse_pairing(url):
    """Pairing URLs look like http://192.168.1.20:3000/?token=mk-XXXX —
    the dashboard port. Also accept a direct API URL (…:9000/…). Returns
    (api_base, token) or (None, reason)."""
    try:
        u = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return None, 'unparsable url'
    if u.scheme not in ('http', 'https') or not u.hostname:
        return None, 'url must be http(s)://host:port/?token=...'
    tok = (urllib.parse.parse_qs(u.query).get('token') or [''])[0].strip()
    port = u.port
    if port in (None, 3000):
        port = _cfg['api_port']       # dashboard port -> API port convention
    # `hostname` strips the brackets that an IPv6 literal needs in a URL, so the
    # rebuild put `http://fe80::1%2542:9000` in the peer record — the port stops
    # being separable from the address there, and the peer sits at 'unreachable'
    # with a nonsense host in the log. Re-bracket anything that looks v6.
    host = u.hostname
    if host.count(':') and not host.startswith('['):
        host = f'[{host}]'
    return f'{u.scheme}://{host}:{port}', tok or None


def _manual_id(api_base):
    return 'manual-' + hashlib.sha1(api_base.encode()).hexdigest()[:12]


def _load():
    try:
        data = json.loads(PEERS_FILE.read_text(encoding='utf-8'))
        if isinstance(data, list):
            return {p['id']: p for p in data if isinstance(p, dict) and p.get('id')}
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        pass
    return {}


def _save():
    try:
        CFG_DIR.mkdir(parents=True, exist_ok=True)
        body = json.dumps(sorted(_peers.values(), key=lambda p: p['id']),
                          indent=1)
        tmp = PEERS_FILE.with_name(PEERS_FILE.name + '.tmp')
        tmp.write_text(body, encoding='utf-8')
        os.chmod(tmp, 0o600)
        os.replace(tmp, PEERS_FILE)
    except OSError:
        pass


def upsert(rec):
    with _lock:
        _peers[rec['id']] = {**_peers.get(rec['id'], {}), **rec}
        _save()


def pair_url(url):
    api_base, tok = parse_pairing(url)
    if not api_base:
        return {'success': False, 'message': tok}
    if not tok:
        return {'success': False,
                'message': 'no token in that URL — paste the full pairing '
                           'link from the other Manager (or turn Phone '
                           'access on over there).'}
    hello = _get_json(api_base + '/api/peer/hello', tok)
    if hello.get('_http') == 403:
        return {'success': False, 'message': 'peer refused that token (403).'}
    if '_http' in hello or '_err' in hello:
        return {'success': False,
                'message': f'cannot reach {api_base}: '
                           f'{hello.get("_http") or hello.get("_err")}'}
    if str(hello.get('id')) == instance_id():
        return {'success': False,
                'message': 'that URL points at this Manager itself.'}
    pid = str(hello.get('id') or _manual_id(api_base))
    upsert({'id': pid, 'name': hello.get('name') or api_base,
            'api_base': api_base, 'token': tok, 'source': 'pair',
            'added': time.strftime('%Y-%m-%dT%H:%M:%S'),
            'state': 'paired', 'fails': 0, 'last_seen': time.time(),
            'hello': hello})
    _start_poller()  # paired peers must be kept fresh even with LAN off
    return {'success': True, 'id': pid, 'name': hello.get('name') or ''}


def add_manual(url):
    """Add by API URL without a token — shows as needs-pairing until the
    user pastes the pairing link or the shared token matches."""
    api_base, _ = parse_pairing(url)
    if not api_base:
        return {'success': False, 'message': 'unparsable host'}
    hello = _get_json(api_base + '/api/peer/hello', _cfg['token'] or None)
    if hello.get('_http') == 403:
        upsert({'id': _manual_id(api_base), 'name': api_base,
                'api_base': api_base, 'token': '', 'source': 'manual',
                'added': time.strftime('%Y-%m-%dT%H:%M:%S'),
                'state': 'needs_pairing', 'fails': 0})
        return {'success': True, 'state': 'needs_pairing'}
    if '_http' in hello or '_err' in hello:
        return {'success': False,
                'message': f'cannot reach {api_base}: '
                           f'{hello.get("_http") or hello.get("_err")}'}
    if str(hello.get('id')) == instance_id():
        return {'success': False,
                'message': 'that host is this Manager itself.'}
    pid = str(hello.get('id') or _manual_id(api_base))
    upsert({'id': pid, 'name': hello.get('name') or api_base,
            'api_base': api_base, 'token': _cfg['token'], 'source': 'auto',
            'added': time.strftime('%Y-%m-%dT%H:%M:%S'),
            'state': 'paired', 'fails': 0, 'last_seen': time.time(),
            'hello': hello})
    _start_poller()  # paired peers must be kept fresh even with LAN off
    return {'success': True, 'state': 'paired', 'id': pid}


def forget(peer_id):
    with _lock:
        gone = _peers.pop(peer_id, None)
        if gone:
            _save()
        return bool(gone)


def retry(peer_id):
    """Re-probe a discovered/needs-pairing/unreachable peer right now."""
    with _lock:
        rec = dict(_peers.get(peer_id) or {})
    if not rec.get('api_base'):
        return {'success': False, 'message': 'unknown peer'}
    _probe(rec)
    return {'success': True}


def snapshot():
    """Dashboard view — token material stripped, always."""
    with _lock:
        out = []
        for p in _peers.values():
            out.append({k: v for k, v in p.items()
                        if k not in ('token', 'fails')})
    return {'success': True, 'peers': sorted(
        out, key=lambda p: (p.get('state') != 'paired', p.get('name') or '')),
        'lan_enabled': bool(_cfg['token']), 'machine': _cfg['machine'],
        'mdns': _zc is not None}


# ------------------------------------------------------------- mDNS glue

def _on_service(zc, svc_key):
    """ServiceBrowser add/update callback: upsert a discovered peer."""
    try:
        info = zc.get_service_info(SERVICE_TYPE, svc_key)
        if info is None:
            return
        props = {}
        for k, v in (info.properties or {}).items():
            props[k.decode() if isinstance(k, bytes) else k] = (
                v.decode(errors='replace') if isinstance(v, bytes) else str(v))
        pid = props.get('id') or ''
        if not pid or pid == instance_id():
            return
        ip = None
        try:
            parsed = info.parsed_addresses()
            if parsed:
                ip = parsed[0]
        except Exception:
            pass
        if not ip and info.addresses:
            import ipaddress
            a = info.addresses[0]
            ip = str(getattr(a, 'compressed', a))
        if not ip:
            return
        api_base = f'http://{ip}:{info.port or _cfg["api_port"]}'
        rec = {'id': pid, 'name': props.get('name') or ip,
               'api_base': api_base, 'source': 'mdns', 'mdns_key': svc_key,
               'added': time.strftime('%Y-%m-%dT%H:%M:%S')}
        with _lock:
            known = _peers.get(pid, {})
            if known.get('state') == 'paired' and known.get('token'):
                rec = {**known, 'api_base': api_base, 'last_probe': 0}
            else:
                rec.update({'state': 'found', 'token': '', 'fails': 0})
            _peers[pid] = rec
            _save()
    except Exception:
        pass


def _forget_mdns(name):
    with _lock:
        for pid, p in list(_peers.items()):
            if p.get('mdns_key') == name and p.get('state') == 'found':
                _peers.pop(pid)
        _save()


def start():
    """Announce + browse. Safe to call repeatedly; re-entrant after stop()."""
    global _zc, _adv, _browser, _poller
    with _lock:
        if _zc is not None:
            return {'started': True}
        try:
            from zeroconf import (ServiceBrowser, ServiceInfo,
                                  ServiceListener, Zeroconf)
        except ImportError:
            _start_poller()
            return {'started': False, 'mdns': False,
                    'message': 'zeroconf not installed — manual peer add '
                               'still works.'}

        class _Listener(ServiceListener):
            # zeroconf fires listener callbacks by keyword; a real subclass
            # with the exact base signatures is the only stable contract.
            def add_service(self, zc, type_, name):
                _on_service(zc, name)

            def update_service(self, zc, type_, name):
                _on_service(zc, name)

            def remove_service(self, zc, type_, name):
                _forget_mdns(name)
        import socket as _s
        ip = _cfg['lan_ip']
        try:
            _zc = Zeroconf()
            if ip:
                _adv = ServiceInfo(
                    SERVICE_TYPE,
                    f'llm-{instance_id()}._llm-manager._tcp.local.',
                    addresses=[_s.inet_aton(ip)], port=_cfg['api_port'],
                    properties={'id': instance_id(),
                                'name': _cfg['machine'] or 'manager',
                                'ver': _cfg['version'],
                                'api_port': str(_cfg['api_port'])})
                _zc.register_service(_adv)
            _browser = ServiceBrowser(_zc, SERVICE_TYPE, _Listener())
        except Exception:
            try:
                if _zc:
                    _zc.close()
            except Exception:
                pass
            _zc = _adv = _browser = None
        _start_poller()
        return {'started': True, 'mdns': _zc is not None}


def stop():
    global _zc, _adv, _browser, _poller, _stop
    _stop.set()
    try:
        if _zc:
            if _adv:
                _zc.unregister_service(_adv)
            _zc.close()
    except Exception:
        pass
    _zc = _adv = _browser = _poller = None
    _stop.clear()
    with _lock:
        for pid, p in list(_peers.items()):
            if p.get('state') == 'found':
                _peers.pop(pid)
        _save()


def _probe(rec):
    """Try hello for a discovered/needs-pairing peer; auto-pair on match."""
    tok = rec.get('token') or _cfg['token'] or None
    hello = _get_json(rec['api_base'] + '/api/peer/hello', tok)
    now = time.time()
    if hello.get('_http') == 403:
        upsert({'id': rec['id'], 'state': 'needs_pairing',
                'last_probe': now})
        return
    if '_http' in hello or '_err' in hello:
        upsert({'id': rec['id'], 'state': rec.get('state') or 'found',
                'last_probe': now})
        return
    upsert({'id': rec['id'], 'name': hello.get('name') or rec.get('name'),
            'token': tok or '', 'state': 'paired', 'fails': 0,
            'last_seen': now, 'last_probe': now, 'hello': hello})


def _poller_loop():
    while not _stop.wait(POLL_SECS):
        try:
            with _lock:
                peers = list(_peers.values())
            for rec in peers:
                now = time.time()
                st = rec.get('state')
                if st == 'paired':
                    if now - rec.get('last_seen', 0) >= POLL_SECS - 1:
                        sv = _get_json(rec['api_base'] + '/api/peer/services',
                                       rec.get('token') or None)
                        if sv.get('_http') or sv.get('_err'):
                            f = int(rec.get('fails', 0)) + 1
                            upsert({'id': rec['id'], 'fails': f,
                                    'state': ('unreachable' if f >= 3
                                              else 'paired')})
                        else:
                            upsert({'id': rec['id'], 'services':
                                    sv.get('services') or [],
                                    'fails': 0, 'last_seen': now,
                                    'state': 'paired'})
                    elif now - rec.get('last_hello', 0) >= HELLO_SECS:
                        h = _get_json(rec['api_base'] + '/api/peer/hello',
                                      rec.get('token') or None)
                        if not (h.get('_http') or h.get('_err')):
                            upsert({'id': rec['id'], 'hello': h,
                                    'last_hello': now})
                elif now - rec.get('last_probe', 0) >= PROBE_SECS:
                    _probe(rec)
        except Exception:
            # The poller must not die silently — but it must also never take
            # the Manager down with it.
            try:
                with open(CFG_DIR.parent / 'logs' / 'peers.log', 'a',
                          encoding='utf-8') as fh:
                    fh.write(f'{time.strftime("%H:%M:%S")} poller hiccup\n')
            except OSError:
                pass


def _start_poller():
    global _poller
    if _poller and _poller.is_alive():
        return
    _poller = threading.Thread(target=_poller_loop, name='peer-poller',
                               daemon=True)
    _poller.start()
