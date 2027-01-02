#!/usr/bin/env python3
"""
LLM Model Manager
A web management system for managing and monitoring LLM model services
"""

from flask import Flask, render_template, jsonify, request, send_file, Response
from flask_cors import CORS
import subprocess
import hashlib
import hmac
import secrets
import os
import sys
import atexit
import glob
import shutil
import socket
import psutil
import json
import signal
import threading
import time
import re
import urllib.request
import urllib.error
import urllib.parse
from datetime import datetime, date, timezone
from pathlib import Path

from loaders import all_loaders, get_loader
from loaders.base import next_free_port, make_service_key, _scripts_dir, service_key_file, tail_file
from loaders.hardware import host_profile
import platform_compat as pc
import basalt_tools

app = Flask(__name__, static_folder='static', template_folder='templates')

# ── Security gates ──────────────────────────────────────────────────────────
# Local-first. The dashboard browser talks to us ONLY through the Next.js
# (:3000) proxy, which stamps every request with X-Manager-Proxy: 1. So:
#   * MANAGER_TOKEN unset  -> loopback only (proxy, CLI, self-calls). Any
#     non-local caller is refused, even if HOST was opened by mistake.
#   * MANAGER_TOKEN set    -> PROXIED traffic from REMOTE browsers must
#     carry the token — every remote dashboard browser pairs once by
#     opening http://<host>:<dashboard-port>/?token=<token> (token-catcher
#     keeps it in localStorage from then on). The Manager's OWN browser
#     (loopback client behind the proxy, per the proxy's X-Manager-Remote
#     stamp) and direct loopback calls (CLI/scripts/self-calls) stay
#     token-free; a LAN caller cannot fake that because the stamp is only
#     believed from a loopback socket peer and the proxy overwrites any
#     client-supplied value. Bind stays a second wall: HOST defaults to
#     127.0.0.1. That own-machine pass is an OPTION (0.5.602): with
#     MANAGER_WALL_LOCAL_BROWSER=1 in config/security.env (Settings →
#     Networking) this machine's OWN browsers must present the password as
#     well, so a desktop dashboard on an unlocked screen is no more open than
#     a phone. Direct loopback calls keep their pass whatever that switch
#     says: a process running as the owner's own user can already read
#     security.env, so demanding a token from the CLI buys no boundary, only
#     friction.
# Mutating requests from a browser must carry an Origin matching the
# dashboard (CORS alone does NOT stop drive-by POSTs to localhost).
MANAGER_TOKEN = os.environ.get('MANAGER_TOKEN', '').strip()
# The dashboard (frontend) port. Production is 3000; the AppImage runs the
# pair on 3100/9100. The origin/host walls below must accept whichever one
# this instance actually serves, or the AppImage GUI locks itself out.
DASHBOARD_PORT = int(os.environ.get('LLM_MANAGER_DASHBOARD_PORT') or 3000)

def _backend_port() -> int:
    try:
        return int(os.environ.get('PORT') or 9000)
    except (TypeError, ValueError):
        return 9000

# UI-managed network password (0.5.546): a token stored hashed next to the
# other Manager state, set from the Networking card. It behaves exactly like
# the MANAGER_TOKEN env var (pair a remote dashboard once with ?token=<pw>);
# the env var still wins if both exist. Enforced by the gate below AND when a
# serve route for the dashboard/backend port is requested.
AUTH_FILE = Path(os.path.expanduser('~/.local/share/llm-manager/auth.json'))

def _auth_hash() -> str:
    try:
        return str(json.loads(AUTH_FILE.read_text()).get('token_hash') or '')
    except Exception:  # noqa: BLE001 - no store means no password yet
        return ''

def _auth_set(token: str) -> None:
    AUTH_FILE.parent.mkdir(parents=True, exist_ok=True)
    AUTH_FILE.write_text(json.dumps(
        {'token_hash': hashlib.sha256(token.encode()).hexdigest(),
         'updated': datetime.now(timezone.utc).isoformat(timespec='seconds')}))
    os.chmod(AUTH_FILE, 0o600)

def _auth_clear() -> None:
    try:
        AUTH_FILE.write_text(json.dumps({'token_hash': ''}))
        os.chmod(AUTH_FILE, 0o600)
    except OSError:
        pass

def _net_key_active() -> bool:
    return bool(MANAGER_TOKEN or _auth_hash())


WLB_KEY = 'MANAGER_WALL_LOCAL_BROWSER'
_WLB_CACHE = None        # (path, mtime_ns, size) -> parsed bool of security.env


def _wall_local_browser() -> bool:
    """Should this machine's OWN dashboards present the password as well?

    Opt-in (0.5.602), because the honest answer differs per machine: on a
    workstation the owner IS the trust boundary, on a shared/always-on box an
    unlocked screen shouldn't hand out a running GPU stack. Settings →
    Networking writes ``MANAGER_WALL_LOCAL_BROWSER=1`` into
    config/security.env; the gate then drops its own-browser pass.

    Read per request: the environment first, so the settings route takes
    effect on the next call with no restart, and the file second, so a
    hand-edited security.env is honoured in run modes that never load it into
    the environment (ad-hoc/AppImage launches). Cached on the file signature;
    a missing file simply means off.
    """
    global _WLB_CACHE
    v = (os.environ.get(WLB_KEY) or '').strip().lower()
    if v:
        return v in ('1', 'true', 'yes', 'on')
    try:
        st = SECURITY_ENV_FILE.stat()
        sig = (str(SECURITY_ENV_FILE),) + _stat_sig(st)
        if _WLB_CACHE and _WLB_CACHE[0] == sig:
            return _WLB_CACHE[1]
        val = ''
        for line in SECURITY_ENV_FILE.read_text(encoding='utf-8').splitlines():
            s = line.strip()
            if s.startswith(WLB_KEY + '='):
                val = s.split('=', 1)[1].strip().lower()
                break
        _WLB_CACHE = (sig, val in ('1', 'true', 'yes', 'on'))
        return _WLB_CACHE[1]
    except OSError:
        return False

_CHAT_PW_CACHE = None

def _chat_pw_hashes() -> list[str]:
    """scrypt hash strings from every Hermes sign-in on this machine
    (root config.yaml + each profile's), refreshed when the files change."""
    global _CHAT_PW_CACHE
    root = Path(os.path.expanduser('~/.hermes'))
    paths = [root / 'config.yaml']
    try:
        paths += sorted((root / 'profiles').glob('*/config.yaml'))
    except OSError:
        pass
    sig = []
    for p in paths:
        try:
            st = p.stat()
            sig.append((str(p),) + _stat_sig(st))
        except OSError:
            continue
    if _CHAT_PW_CACHE and _CHAT_PW_CACHE[0] == tuple(sig):
        return _CHAT_PW_CACHE[1]
    found = []
    try:
        import yaml as _yaml
    except ImportError:
        return []
    for p in paths:
        try:
            cfg = _yaml.safe_load(p.read_text()) or {}
        except (OSError, Exception):  # noqa: BLE001 - a broken profile config never gates
            continue
        ba = ((cfg.get('dashboard') or {}).get('basic_auth') or {})
        h = str(ba.get('password_hash') or '') if isinstance(ba, dict) else ''
        if h.startswith('scrypt$'):
            found.append(h)
    _CHAT_PW_CACHE = (tuple(sig), found)
    return found

def _chat_pw_ok(supplied: str) -> bool:
    """True when *supplied* matches this machine's Hermes chat sign-in password
    (verified against the stored scrypt hash — the password is never copied).
    Lets one password open both the Webapp chat and the network Manager."""
    import base64, hmac
    for enc in _chat_pw_hashes():
        try:
            scheme, n_s, r_s, p_s, salt_b64, dk_b64 = enc.split('$')
            dk_want = base64.b64decode(dk_b64)
            dk = hashlib.scrypt(supplied.encode('utf-8'),
                                salt=base64.b64decode(salt_b64),
                                n=int(n_s), r=int(r_s), p=int(p_s),
                                dklen=len(dk_want), maxmem=0)
            if hmac.compare_digest(dk, dk_want):
                return True
        except Exception:  # noqa: BLE001 - malformed hash entry: keep trying others
            continue
    return False

def _net_token_ok(supplied: str) -> bool:
    import hmac
    if not supplied:
        return False
    if MANAGER_TOKEN and hmac.compare_digest(supplied, MANAGER_TOKEN):
        return True
    want = _auth_hash()
    if want and hmac.compare_digest(
            hashlib.sha256(supplied.encode()).hexdigest(), want):
        return True
    return _chat_pw_ok(supplied)

def _ts_host() -> str:
    try:
        return str(_ts_state().get('tailnet_host') or '')
    except Exception:  # noqa: BLE001 - tailscale absent -> no ts host
        return ''

app.config['MAX_CONTENT_LENGTH'] = 32 * 1024 * 1024  # no giant-upload DoS

def _clean_ip(value):
    """An address as the gate reads it: stripped, IPv4-mapped prefix removed."""
    return (value or '').strip().removeprefix('::ffff:').strip()


def _loopback(value):
    """'This machine' — 127/8 and ::1. Empty is NOT loopback (unknown peer)."""
    ip = _clean_ip(value)
    return ip == '::1' or ip.startswith('127.')


def _xff_says_remote(request_obj):
    """True when any X-Forwarded-For entry names a non-local address.

    XFF is used here in ONE direction only: to mark a caller remote. It can
    never mark one local, because the header arrives written by someone else —
    Tailscale Serve stamps the real tailnet peer (the daemon overwrites any
    client XFF), but the dashboard proxy forwards whatever the browser sent, so
    its first entry is attacker-writable. Checking every entry rather than only
    the first also stops a chain like '127.0.0.1, 192.168.1.9' that a proxy
    appends to a forged first hop.
    """
    return any(_clean_ip(a) and not _loopback(a)
               for a in (request_obj.headers.get('X-Forwarded-For') or '').split(','))


def _wsgi_serve_kwargs(host, port):
    """How the backend must be served so the gate can still see who called.

    waitress (>= 2.1.2) DELETES X-Forwarded-For / -Proto from the WSGI environ
    unless it runs behind a configured trusted_proxy — and this app configures
    none. The gate reads XFF for exactly one thing: to mark a caller REMOTE
    (Tailscale Serve stamps the real tailnet peer there; the dashboard relay
    appends the peer it actually accepted). With the header gone, every LAN and
    tailnet caller looks like this machine's own browser — the 0.5.626 locality
    rule was exercised green in dev (Flask's app.run keeps headers) and inert in
    every installed Manager. Keeping the header is safe: XFF only ever REFUSES,
    never admits, so a forged one can mark an honest local caller remote but can
    never make a remote caller look local.

    Do NOT swap this for trusted_proxy=: that rewrites request.remote_addr FROM
    the header and hands the writable header the position of socket truth.
    """
    kwargs = dict(host=host, port=port, threads=16)
    try:
        from waitress.adjustments import Adjustments
        if hasattr(Adjustments, 'clear_untrusted_proxy_headers'):
            kwargs['clear_untrusted_proxy_headers'] = False
    except ImportError:
        pass
    return kwargs


def _origin_ok(origin):
    """Browser Origin must be a local dashboard. A loopback name on ANY port
    is allowed (dev :3000, AppImage :3100, ...): the rebinding wall is the
    Host check, not a pinned port — and the Manager serves its own dashboard
    on whichever port the deployment picked. Non-loopback origins must name
    one of THIS machine's own IPv4 addresses on the dashboard port: browsers
    cannot forge Origin, so this admits a LAN phone dashboard (behind the
    Next proxy, whose Host the rewrite hides) while still rejecting
    evil.com / DNS-rebinding origins."""
    if not origin:
        return True  # CLI/SDK never send Origin
    import urllib.parse as _up
    o = _up.urlsplit(origin)
    if o.scheme not in ('http', 'https'):
        return False
    if o.hostname in ('localhost', '127.0.0.1', '::1'):
        return True
    if _ts_host() and o.hostname == _ts_host():
        return True  # tailnet-served dashboard (Tailscale Serve https route)
    return o.hostname in _local_addrs() and o.port == DASHBOARD_PORT

CORS(app, origins=[re.compile(r'^http://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?$')])

_RFC1918 = re.compile(r'(?:(?:192\.168|10)\.\d{1,3}\.\d{1,3}|'
                     r'172\.(?:1[6-9]|2\d|3[01])\.\d{1,3})\.\d{1,3}$')
_token_fails = {}          # ip -> (count, window_start)
_token_fails_lock = threading.Lock()

def _host_ok_local():
    """A local caller must address us by a loopback name, a LAN IP literal,
    or the dashboard port (the :3000 proxy forwards the browser's Host).
    Real users never hit :9000 under a domain name — DNS rebinding does."""
    me = urllib.parse.urlsplit('//' + (request.host or '')).hostname or ''
    if not me:
        return True  # pre-HTTP/1.1 client with no Host header
    if me in ('localhost', '127.0.0.1', '::1') or _RFC1918.fullmatch(me):
        return True
    return (request.host or '').endswith(f':{DASHBOARD_PORT}')

def _token_throttled(remote):
    with _token_fails_lock:
        now = time.time()
        n, start = _token_fails.get(remote, (0, now))
        if now - start > 60:
            n, start = 0, now
        n += 1
        _token_fails[remote] = (n, start)
        return n > 8

@app.before_request
def _security_gate():
    if not request.path.startswith('/api/'):
        return None
    if request.path == '/api/auth/status' and request.method == 'GET':
        return None  # reports only booleans; lets unpaired UIs find the wall
    # Browser-only headers: curl/urllib never send Origin or Sec-Fetch-*,
    # so these walls reject drive-by abuse without touching CLI/scripts.
    if request.headers.get('Sec-Fetch-Site', '') == 'cross-site':
        # blind <img>/<iframe>/form hits from other sites (no Origin sent)
        return jsonify({'success': False, 'message':
            'blocked: cross-site browser request'}), 403
    if not _origin_ok(request.headers.get('Origin', '')):
        # covers GETs too — a cross-origin fetch carries Origin even when
        # the body is unreadable, stopping rebinding-style blind reads/writes
        return jsonify({'success': False, 'message':
            'blocked: browser Origin is not the Manager dashboard'}), 403
    proxied = request.headers.get('X-Manager-Proxy') == '1'
    remote = _clean_ip(request.remote_addr)
    # Tailscale Serve hops in on a LOOPBACK socket but stamps the real tailnet
    # peer in X-Forwarded-For; the dashboard proxy forwards the browser's own
    # XFF. So XFF only ever marks a caller remote (see _xff_says_remote) — what
    # grants locality is the socket peer, plus the proxy's X-Manager-Remote
    # stamp (manager-server.js takes it from its own socket) when the call came
    # through the proxy. A LAN device cannot make its socket loopback, so it can
    # no longer launder locality out of a header.
    local = _loopback(remote) and not _xff_says_remote(request)
    if local and not _host_ok_local():
        return jsonify({'success': False, 'message':
            'blocked: request Host is not a local address '
            '(DNS-rebinding protection)'}), 403
    # /api/fs/<slug>/<token> is a bearer-URL route: the path token IS the
    # credential, and the friend fetching it has no Manager token to give -- that
    # is the entire point (they are at a machine they cannot paste into). Its own
    # constant-time check is in the handler; the Origin and rebinding walls above
    # still apply, and the response is no-store.
    if request.path.startswith('/api/fs/'):
        return None
    if _net_key_active():
        # Media can't send headers: <img>/<video>/<audio> tags load their
        # src through the gate like any other call, and the patched fetch's
        # X-Manager-Token header only covers fetch(). Pairing therefore also
        # drops a SameSite=Strict cookie (token-catcher.ts) which the browser
        # attaches to every same-site request, so thumbnails render for a
        # paired phone instead of blank boxes. Cookies are accepted for
        # admission but NEVER counted by the wrong-token throttle below —
        # a stale cookie after a password rotation would otherwise DoS the
        # owner's own image grid with 429s.
        from_head = request.headers.get('X-Manager-Token')
        from_qs = request.args.get('token')
        supplied = from_head or from_qs or request.cookies.get('mgr_wall', '')
        if _net_token_ok(supplied):
            _token_fails.pop(remote, None)
            return None
        # Own-browser exemption: the user's dashboard on the Manager
        # machine arrives THROUGH the proxy, whose loopback socket would
        # otherwise hide it. The proxy overwrites X-Manager-Remote with the
        # peer of ITS OWN socket (manager-server.js), ignoring any XFF the
        # client sent unless that socket is itself loopback — the one case
        # where an upstream hop (Tailscale Serve) writes XFF authoritatively.
        # A LAN caller therefore gets stamped with its real address and still
        # needs the token.
        xr = _clean_ip(request.headers.get('X-Manager-Remote'))
        if local and (not proxied or _loopback(xr)):
            # Browsers are tellable even off the proxy path: Sec-Fetch-* ships
            # on every request a modern browser makes and curl/urllib never
            # send it, so 'this machine's dashboards must unlock' also closes
            # a browser typed straight at :9000 rather than only the
            # :3000/:3100 dashboard ports. Scripts stay free (see the header
            # comment) — that is the deliberate line of this option.
            browserish = proxied or bool(request.headers.get('Sec-Fetch-Mode'))
            if not (browserish and _wall_local_browser()):
                return None  # local CLI/scripts/self-calls and local browsers
        # Throttle wrong-token attempts only. No-token requests (an
        # unpaired dashboard polling away) must not accumulate toward a
        # 429 — that just DoSes the user's own browser. Brute-forcers send
        # guesses, and every guess is counted.
        if (from_head or from_qs) and _token_throttled(remote):
            return jsonify({'success': False,
                            'message': 'too many bad tokens — wait a minute'}), 429
        return jsonify({'success': False, 'message':
            'Manager password required — open the dashboard once as '
            'http://<host>:<dashboard-port>/?token=<password> (set one under '
            'Networking → Tailscale)'}), 403
    # No password configured: serve localhost (proxy or direct). A non-local
    # caller can only reach us if HOST was opened or Tailscale Serve points
    # at us — refuse it explicitly.
    if local:
        return None
    return jsonify({'success': False, 'message':
        'This Manager has no network password set, so it only serves '
        'localhost. Set one (Networking card) to allow LAN/tailnet access.'}), 403

@app.route('/api/authorize')
def authorize_probe():
    """A no-op "may this caller act?" answer, for routes the gate cannot see.

    The dashboard's Next server answers a few /api paths itself — the AppImage's
    login-autostart switch — so the before_request gate never runs for them and
    they were reachable, unauthenticated, from anything that could reach the
    dashboard port. Such a route asks HERE instead: the probe crosses the same
    gate with the same headers the browser sent (X-Manager-Token plus the
    proxy's X-Manager-Remote stamp), so there is exactly one place that decides
    who is in, and a Next-local route can never be more open than the API. A 403
    here means the caller has not paired; the route must refuse, not proceed.
    """
    return jsonify({'success': True})


@app.errorhandler(413)
def _upload_too_large(e):
    return jsonify({'success': False,
                    'message': 'upload too large (32 MB limit)'}), 413

# --- Network password endpoints (0.5.546) ----------------------------------
# set/clear are NOT gate-exempt: they pass the gate like everything else, so
# they are reachable from loopback always, and from LAN/tailnet only when the
# current password is already presented (or no password exists yet — before
# that, non-local callers are refused by the gate anyway).

@app.route('/api/auth/status', methods=['GET'])
def auth_status_get():
    remote = _clean_ip(request.remote_addr)
    local = _loopback(remote) and not _xff_says_remote(request)
    src = 'env' if MANAGER_TOKEN else ('stored' if _auth_hash() else 'none')
    # chat_pw_set: a Hermes chat sign-in account exists somewhere on this
    # machine, and _net_token_ok() accepts that password too — so the UI can
    # tell the user the account they made in Settings IS a Manager login
    # (booleans only; no hash, no secret ever crosses this route).
    return jsonify({'success': True, 'token_set': src != 'none', 'source': src,
                    'local': local, 'dashboard_port': DASHBOARD_PORT,
                    'chat_pw_set': bool(_chat_pw_hashes()),
                    # Why the unlock card appeared at all: 'desktop dashboards
                    # must unlock too' is a setting the owner chose, and an
                    # unpaired browser on THIS machine needs to be told that
                    # rather than looking broken. Booleans only — this route is
                    # gate-exempt, so nothing secret may cross it.
                    'wall_local_browser': _wall_local_browser()})


@app.route('/api/auth/set-token', methods=['POST'])
def auth_set_token_post():
    if MANAGER_TOKEN:
        return jsonify({'success': False, 'message':
            'a MANAGER_TOKEN environment variable is set — manage the '
            'password there instead'}), 409
    body = request.get_json(silent=True) or {}
    tok = str(body.get('token') or '').strip()
    if len(tok) < 8 or len(tok) > 128 or any(ord(c) < 32 for c in tok):
        return jsonify({'success': False, 'message':
            'password must be 8–128 printable characters'}), 400
    _auth_set(tok)
    return jsonify({'success': True})


@app.route('/api/auth/clear-token', methods=['POST'])
def auth_clear_token_post():
    if MANAGER_TOKEN:
        return jsonify({'success': False, 'message':
            'a MANAGER_TOKEN environment variable is set — manage the '
            'password there instead'}), 409
    _auth_clear()
    return jsonify({'success': True})


@app.route('/api/auth/wall-local', methods=['POST'])
def auth_wall_local_post():
    """Let the owner decide whether THIS machine's dashboards need the password.

    Deliberately not gate-exempt: flipping it requires being inside the wall
    already, so an unpaired browser — including a desktop dashboard that this
    very switch locked — can see the setting but can never switch itself open.
    Nothing restarts: the gate re-reads the flag per request. It is also
    independent of the Networking toggle, because a Tailscale Serve hop is
    remote traffic whether Networking is on or off.
    """
    body = request.get_json(silent=True) or {}
    if 'enabled' not in body:
        return jsonify({'success': False,
                        'wall_local_browser': _wall_local_browser(),
                        'message': 'expected {"enabled": true|false}'}), 400
    want = bool(body.get('enabled'))
    if not _net_key_active():
        # Turning this on with no credential anywhere would 403 every browser
        # on the box with nothing to type into the unlock card.
        return jsonify({'success': False, 'wall_local_browser': False,
                        'message': 'No Manager password is set yet — set one '
                                   'under Networking first. Turning this on '
                                   'now would ask every browser on this '
                                   'machine for a password that does not '
                                   'exist.'}), 409
    kv, order = _read_security_env()
    if want:
        kv[WLB_KEY] = '1'
    else:
        kv.pop(WLB_KEY, None)
    _write_security_env(kv, order)
    # The gate reads the environment first, so this lands on the next request;
    # clearing it (rather than deleting) lets the file, which no longer holds
    # the key, decide — and a hand-set MANAGER_TOKEN-style override elsewhere
    # stays untouched, exactly like the token toggle above.
    os.environ[WLB_KEY] = '1' if want else ''
    return jsonify({
        'success': True, 'wall_local_browser': want,
        'message': (
            "This machine's dashboards ask for the password now too — reload "
            'the desktop dashboard and unlock once with the network password '
            '(or your Hermes chat sign-in password). Locked out? Delete '
            'MANAGER_WALL_LOCAL_BROWSER from config/security.env and restart '
            'the Manager.' if want else
            "This machine's dashboards are password-free again; phones, LAN "
            'and tailnet devices still need it.')})

# Process start stamp — served on /api/system so the UI can tell when the
# backend has ACTUALLY come back after a self-restart (restore/rollback),
# instead of racing the old process that is still answering for a moment.

# Per-service state for computing live token rates (rolling window of samples)
from collections import deque
VLLM_STATE = {}

def _parse_prom(text):
    """Parse Prometheus text format. Returns (scalars, buckets):
    scalars = {name: value} and {name: {'sum': x, 'count': y}} for histograms;
    buckets = {name: [(le, count), ...]} for histogram _bucket lines."""
    out = {}
    buckets = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        m = re.match(r'^([a-zA-Z_][\w:]*)(?:\{([^}]*?)\})? (-?[0-9a-fA-F.]*(?:[eE][+-]?\d+)?)$', line)
        if not m:
            continue
        name, labels, raw = m.groups()
        try:
            val = float(raw)
        except ValueError:
            continue
        if name.endswith('_bucket'):
            base = name[:-7]
            le_m = re.search(r'le="([^"]+)"', labels or '')
            if le_m:
                le = float('inf') if le_m.group(1) == '+Inf' else float(le_m.group(1))
                buckets.setdefault(base, []).append((le, val))
        elif name.endswith('_sum'):
            out.setdefault(name[:-4], {})['sum'] = val
        elif name.endswith('_count'):
            out.setdefault(name[:-6], {})['count'] = val
        else:
            out[name] = val
    return out, buckets

# Load service config from the config file
#
# ONE shared config tree. Every Manager variant (installer service, AppImage
# private stack, AppImage install-service units) is pointed at the same
# directory with LLM_MANAGER_CONFIG_DIR, so the same cards/ports/profiles
# are the source of truth whichever one runs — a card created or edited on
# one Manager is live on the other. Unset (plain repo/dev runs) keeps the
# historic config/ directory next to the code.
CONFIG_DIR = Path(os.environ.get('LLM_MANAGER_CONFIG_DIR')
                  or (Path(__file__).resolve().parent / 'config'))
CONFIG_DIR.mkdir(parents=True, exist_ok=True)
CONFIG_FILE = CONFIG_DIR / 'services.json'

def load_services_config():
    """Load the service configuration"""
    if CONFIG_FILE.exists():
        with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    return {}


SERVICES = load_services_config()

# services.json now has TWO writers: this process and the Rust shell (the
# promoted card-param write routes rewrite the file directly). A cache loaded
# once at boot silently rolls back every shell-side edit: Start regenerates the
# container script from SERVICES, so the card keeps baking boot-time values
# ("the per-card VRAM floor won't move"), and the relayed GET /api/services
# echoes a snapshot the Set click appears to have never changed. The reload
# guard keys on (mtime_ns, size); save_services_config stamps its own writes so
# the stat is a no-op for changes this process made itself.
SERVICES_LOCK = threading.Lock()


def _stat_sig(st):
    """Change-detection signature for a stat() result: (mtime_ns, size, file-id).

    (mtime_ns, size) alone missed external writes on Windows CI: the runner
    resolved file times coarsely enough that a rewrite landing in the same
    tick kept the mtime, and a payload edit that preserves byte length
    ([2000, 1400] -> [3000, 1400]) kept the size — the sync then no-oped and
    the dashboard served stale cards. The file id (st_ino: inode on POSIX,
    the 64-bit file id Windows hands back since 3.8) changes on every atomic
    replace regardless of the clock, and is 0 on platforms without it, which
    degrades to the old signature rather than lying.
    """
    return (st.st_mtime_ns, st.st_size, getattr(st, 'st_ino', 0))


def _services_disk_stamp():
    try:
        return _stat_sig(os.stat(CONFIG_FILE))
    except OSError:
        return None


_services_stamp = _services_disk_stamp()


def sync_services_with_disk():
    """Re-read services.json if any process changed it since we last looked.

    Reload keeps the existing SERVICES object (clear+update): other threads
    holding the dict see the fresh cards. A half-written or corrupt file must
    never blank the live cache — load failure keeps the current contents and
    the new stamp, so a retry happens on the next external change, not per
    request. The window where a Python handler's mutate-then-save can race an
    external write (last writer wins) is inherent to two writers, not to this
    guard; writers are rare UI clicks and the file swap itself is atomic.
    """
    global _services_stamp
    stamp = _services_disk_stamp()
    if stamp is None or stamp == _services_stamp:
        # None = the file is gone. A vanished services.json is not a change to
        # follow — reloading would blank the live dashboard on a transient
        # delete, and boot treats "no file" as "no cards" anyway. An APPEARED
        # file is a change: boot recorded None, so any stamp differs from it.
        return
    _services_stamp = stamp
    try:
        fresh = load_services_config()
    except Exception as e:
        print(f"services.json reload failed (keeping current cache): {e}", flush=True)
        return
    with SERVICES_LOCK:
        SERVICES.clear()
        SERVICES.update(fresh)


@app.before_request
def _sync_services_before_api_request():
    # One stat() per request; the reload itself only fires when the file moved.
    if request.path.startswith('/api/'):
        sync_services_with_disk()


def _reconcile_service_keys():
    """Make every stored card's API key the one its start script will read.

    Strata/Radiance bake a per-card key into the container, and clients (Hermes,
    the chat page) read it from the card in services.json. Those files used to
    live next to the code, so the installed Manager and the AppImage each held a
    different key for the same card: the container came up with one, Hermes sent
    the other, and the chat answered nothing but HTTP 401. The key file now lives
    in the shared config tree; this pass re-points any card still reading a
    per-tree file and heals a file that disagrees with its card.
    """
    for key, svc in SERVICES.items():
        api_key = (svc.get('api_key') or '').strip()
        if not api_key:
            continue
        loader = str(svc.get('loader') or '')
        if loader not in ('strata', 'radiance', 'unsloth'):
            continue
        try:
            path = service_key_file(loader, key)
            if os.path.exists(path) and open(path).read().strip() == api_key:
                continue
            with open(path, 'w') as f:
                f.write(api_key)
            os.chmod(path, 0o600)
            # 'key' is the card name (the key VALUE is only ever written to
            # the 0600 file above) — still mask it in logs as a convention:
            # never print anything key-shaped in the clear.
            print(f"service key: {key[:4]}… -> {path} (card value wins, shared tree)", flush=True)
        except Exception as e:
            print(f"service key reconcile failed for {key[:4]}…: {e}", flush=True)


_reconcile_service_keys()

def _rocm_smi():
    """Resolve rocm-smi to an absolute path — systemd user services get a minimal PATH (/usr/bin:/bin) that lacks /opt/rocm/bin."""
    p = shutil.which('rocm-smi')
    if p:
        return p
    for cand in ('/opt/rocm/bin/rocm-smi', '/usr/bin/rocm-smi', '/usr/local/bin/rocm-smi'):
        if os.path.exists(cand):
            return cand
    return 'rocm-smi'

def _gpu_metrics_rocm():
    """AMD: combined rocm-smi JSON (util/temp/power/VRAM). Returns dict card -> metrics or None."""
    if pc.IS_WINDOWS:  # no rocm-smi on Windows; skip the per-poll error print
        return None
    try:
        result = subprocess.run(
            [_rocm_smi(), '--showuse', '--showtemp', '--showpower', '--showmeminfo', 'vram', '--showclocks', '--json'],
            capture_output=True, text=True, timeout=5
        )
        if result.returncode == 0 and result.stdout.strip():
            return json.loads(result.stdout)
    except Exception as e:
        print(f"rocm-smi metrics failed: {e}")
    return None

def _hwmon_sensors(dev):
    """amdgpu hwmon sensors of a drm card's device dir, keyed by sensor label
    (lowercased): temps in milli-°C, freqs in Hz, powers in µW. Only entries
    with a readable *_input are kept (power1_input is absent on gfx12xx —
    power1_average is read separately below)."""
    out = {}
    try:
        hws = list(Path(dev, 'hwmon').glob('hwmon*'))
    except OSError:
        return out
    for hw in hws:
        for lp in hw.glob('*_label'):
            stem = lp.name[:-len('_label')]
            inp = hw / (stem + '_input')
            try:
                raw = inp.read_text().strip()
                if raw:
                    out[lp.read_text().strip().lower()] = float(raw)
            except (OSError, ValueError):
                continue
    return out


def _amd_power_avg(dev):
    """Average board power (W) for one drm card: hwmon powerN_average (µW).
    gfx12xx (R9700/9070) leave power1_input empty but fill power1_average —
    the same number rocm-smi's 'Average Graphics Package Power' reads."""
    try:
        for hw in Path(dev, 'hwmon').glob('hwmon*'):
            for cap in hw.glob('power*_average'):
                raw = cap.read_text().strip()
                if raw:
                    return float(raw) / 1e6
    except (OSError, ValueError):
        pass
    return 0.0


_GPU_NAMES_TTL = 3600.0
_GPU_NAMES_CACHE = {'ts': 0.0, 'names': {}}


def _gpu_names_cached():
    """Card names change only at reboot — pay the rocm-smi cost once an hour
    instead of once per 2s poll."""
    now = time.time()
    if not _GPU_NAMES_CACHE['names'] or now - _GPU_NAMES_CACHE['ts'] >= _GPU_NAMES_TTL:
        _GPU_NAMES_CACHE['names'] = _gpu_names_rocm()
        _GPU_NAMES_CACHE['ts'] = now
    return _GPU_NAMES_CACHE['names']


def _gpu_amd_sysfs():
    """GPU metrics straight from amdgpu sysfs — microseconds, no subprocess.
    This is the steady-state path: the dashboard polls /api/gpu every 2s and
    the rocm-smi CLI cost ~250 ms + ~0.6 CPU-s per poll for the same numbers.
    Returns [] when the kernel doesn't expose the files, so the caller falls
    back to the rocm-smi CLI. Order: ascending cardN == PCI order ==
    rocm-smi card order (what power_limit indexing relied on)."""
    try:
        cards = [p for p in Path('/sys/class/drm').iterdir()
                 if p.name.startswith('card') and p.name[4:].isdigit()]
    except OSError:
        return []
    names = _gpu_names_cached()
    gpus = []
    for c in sorted(cards, key=lambda p: int(p.name[4:])):
        dev = c / 'device'
        try:
            busy = float((dev / 'gpu_busy_percent').read_text())
            vram_used = float((dev / 'mem_info_vram_used').read_text())
            vram_total = float((dev / 'mem_info_vram_total').read_text())
        except (OSError, ValueError):
            continue
        s = _hwmon_sensors(dev)
        # sclk = shader clock (freq1, matches KDE/rocm-smi 'sclk'); mclk is
        # the memory BASE clock — double for the DDR effective rate, same
        # convention as the rocm-smi path below.
        clock_mhz = s.get('sclk', 0.0) / 1e6
        mem_clock_mhz = s.get('mclk', 0.0) / 1e6 * 2
        # Power limit: same hwmon sensor (power1_cap, µW), replacing the
        # separate /sys/class/hwmon scan the rocm path needed.
        power_limit = 0
        try:
            for hw in dev.glob('hwmon/hwmon*'):
                for cap in hw.glob('power1_cap'):
                    raw = cap.read_text().strip()
                    if raw:
                        power_limit = float(raw) / 1e6
                        break
        except (OSError, ValueError):
            pass
        idx = len(gpus)
        gpus.append({
            'index': idx,
            # rocm-smi numbers cards from 0; sysfs cardN numbering may start
            # at 1 — key the name by the same idx the UI uses.
            'name': names.get(f'card{idx}', {}).get('Card Series', f'AMD GPU {idx}'),
            'vendor': 'amd',
            'utilization': busy,
            'memory_used': vram_used / 1024 ** 2,
            'memory_total': vram_total / 1024 ** 2,
            'temperature': s.get('junction', 0.0) / 1000,   # hotspot
            'memory_temperature': s.get('mem', 0.0) / 1000,  # VRAM
            'power_draw': _amd_power_avg(dev),
            'power_limit': power_limit,
            'clock_mhz': clock_mhz,
            'mem_clock_mhz': mem_clock_mhz
        })
    return gpus


def _gpu_names_rocm():
    try:
        result = subprocess.run(
            [_rocm_smi(), '--showproductname', '--json'],
            capture_output=True, text=True, timeout=5
        )
        if result.returncode == 0 and result.stdout.strip():
            return json.loads(result.stdout)
    except Exception as e:
        print(f"rocm-smi names failed: {e}")
    return {}

def _amd_power_caps():
    """Power caps (W) of AMD cards from sysfs hwmon (power1_cap, µW), in PCI
    order — the same order rocm-smi indexes its cards. The cap is what the
    card is allowed to draw: overclocked/underpowered machines benchmark
    differently, so run records keep it. [] when not readable."""
    try:
        hws = []
        for h in Path('/sys/class/hwmon').glob('hwmon*'):
            try:
                if (h / 'name').read_text().strip() != 'amdgpu':
                    continue
                hws.append((str(h.resolve()), round(int((h / 'power1_cap').read_text().strip()) / 1_000_000)))
            except (OSError, ValueError):
                continue
        return [w for _p, w in sorted(hws)]
    except OSError:
        return []

# nvidia-smi --query-gpu field sets, tried in order. One unsupported field
# makes nvidia-smi reject the WHOLE --query-gpu string and print nothing, which
# used to empty /api/gpu with no explanation: the fork anddom03/LLM-Manager hit
# exactly that on Windows, where that driver refuses 'clocks.graphics' while
# 'clocks.gr' works, and power.limit is likewise unavailable with power
# reporting off. So: ask for everything, then retry without the optional
# columns, so a card still paints with partial metrics instead of vanishing.
_NV_FIELDS = ['index', 'name', 'utilization.gpu', 'memory.used', 'memory.total',
              'temperature.gpu', 'power.draw', 'power.limit', 'clocks.gr', 'clocks.mem']
_NV_FIELDS_MIN = ['index', 'name', 'utilization.gpu', 'memory.used', 'memory.total',
                  'temperature.gpu']


def _nv_num(parts, i):
    """Column i of an nvidia-smi CSV row as a float; 0.0 when the column is
    missing from a reduced query or the driver answered '[N/A]' / '[Not Supported]'."""
    if i >= len(parts):
        return 0.0
    v = parts[i]
    if v in ('', '[N/A]') or v.startswith('['):
        return 0.0
    try:
        return float(v)
    except ValueError:
        return 0.0


def _nvidia_csv(fields):
    """nvidia-smi CSV rows for these query fields, or None when the query was
    refused / nvidia-smi is not installed (the caller then tries the reduced
    field set)."""
    try:
        result = subprocess.run(
            ['nvidia-smi', '--query-gpu=' + ','.join(fields),
             '--format=csv,noheader,nounits'],
            capture_output=True,
            text=True,
            timeout=5
        )
    except Exception:
        return None
    if result.returncode != 0 or not result.stdout.strip():
        return None
    return [ln for ln in result.stdout.strip().split('\n') if ln.strip()]


# 300 s, not 10: this is the only GPU source on a Windows box with no nvidia-smi,
# and each cold ask spawns a PowerShell (1.36 s measured on the test VM) inside
# /api/services and /api/gpu. What it reports -- card names, AdapterRAM --
# changes only at a driver install or a reboot, both of which restart the Manager.
_GPU_WIN_TTL = 300.0
_GPU_WIN_CACHE = {'ts': 0.0, 'gpus': None}


def _gpu_windows_uncached():
    """The Windows GPU list from WMI: names are trustworthy, sizes mostly are not.

    Win32_VideoController.AdapterRAM is a 32-bit field that saturates at
    0xFFFFFFFF (4 GiB) -- below every card this manager puts a model on -- so a
    reading of exactly that value is treated as "no reading" rather than as a 4 GB
    card. Those cards report zero memory and carry `memory_unknown`, which keeps
    them OUT of the VRAM budget map (the same way a box with no GPU monitor at all
    is handled) instead of in it with 0 bytes free, which would refuse to start
    anything. NVIDIA on Windows never gets here: nvidia-smi answers with real
    numbers first.
    """
    try:
        r = pc.powershell(
            'Get-CimInstance Win32_VideoController | '
            'Select-Object -Property Name, AdapterRAM | ConvertTo-Json -Compress',
            timeout=20)
        raw = (r.stdout or '').strip()
        if r.returncode != 0 or not raw:
            return []
        rows = json.loads(raw)
    except Exception:
        return []
    if isinstance(rows, dict):
        rows = [rows]
    out, seen = [], set()
    for row in rows:
        name = str(row.get('Name') or '').strip()
        # A desktop often exposes the same physical card twice (the render
        # driver alongside the real one); one entry per distinct name.
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        low = name.lower()
        if any(k in low for k in ('nvidia', 'geforce', 'rtx', 'gtx', 'quadro')):
            vendor = 'nvidia'
        elif any(k in low for k in ('radeon', 'amd', 'firepro', 'instinct')):
            vendor = 'amd'
        else:
            vendor = 'other'
        try:
            ram = int(row.get('AdapterRAM') or 0)
        except (TypeError, ValueError):
            ram = 0
        # The lie is the exact saturated value: drivers that cannot report more
        # than 32 bits stop at 0xFFFFFFFF. Anything above that is a driver that
        # does report 64 bits correctly, and is believed.
        known = ram > 0 and ram != 0xFFFFFFFF
        out.append({
            'index': len(out),
            'name': name,
            'vendor': vendor,
            'utilization': 0.0,
            'memory_used': 0.0,
            'memory_total': (ram / 1024 ** 2) if known else 0.0,
            'memory_unknown': not known,
            'temperature': 0.0,
            'memory_temperature': 0.0,
            'power_draw': 0.0,
            'power_limit': 0,
            'clock_mhz': 0.0,
            'mem_clock_mhz': 0.0,
        })
    return out


def _gpu_windows():
    """TTL-cached, because /api/gpu, the service poller and the fit estimates all
    ask, and each uncached ask is a PowerShell process."""
    now = time.time()
    if _GPU_WIN_CACHE['gpus'] is not None and now - _GPU_WIN_CACHE['ts'] < _GPU_WIN_TTL:
        return _GPU_WIN_CACHE['gpus']
    gpus = _gpu_windows_uncached()
    _GPU_WIN_CACHE['ts'] = now
    _GPU_WIN_CACHE['gpus'] = gpus
    return gpus


def get_gpu_info():
    """Get GPU info — AMD via amdgpu sysfs first (µs, no subprocess), rocm-smi
    CLI for kernels without the sysfs files, nvidia-smi as the NVIDIA path."""
    gpus = _gpu_amd_sysfs()
    if gpus:
        return gpus
    metrics = _gpu_metrics_rocm()
    if metrics:
        names = _gpu_names_rocm()
        amd_caps = _amd_power_caps()
        gpus = []
        for card, m in metrics.items():
            def f(key, default=0.0):
                try:
                    return float(m.get(key, default))
                except (TypeError, ValueError):
                    return default
            # sclk = shader/core clock (what the kernel amdgpu hwmon freq1 + KDE system
            # monitor report; fclk is the fabric clock — a different, lower domain on
            # gfx1201/R9700, so it disagreed with the system monitor)
            try:
                match = re.search(r'\((\d+)Mhz\)', str(m.get('sclk clock speed:', '')))
                clock_mhz = float(match.group(1)) if match else 0.0
            except (ValueError, TypeError):
                clock_mhz = 0.0
            # mclk = VRAM memory clock. rocm-smi reports the memory BASE clock;
            # the effective data rate is DDR (both edges) — the same basis
            # nvidia-smi's clocks.mem reports — so double it. Never double on
            # the NVIDIA path: nvidia-smi already reports the effective rate.
            try:
                mmatch = re.search(r'\((\d+)Mhz\)', str(m.get('mclk clock speed:', '')))
                mem_clock_mhz = float(mmatch.group(1)) * 2 if mmatch else 0.0
            except (ValueError, TypeError):
                mem_clock_mhz = 0.0
            try:
                idx = int(card.replace('card', ''))
            except ValueError:
                idx = len(gpus)
            gpus.append({
                'index': idx,
                'name': names.get(card, {}).get('Card Series', f'AMD GPU {idx}'),
                'vendor': 'amd',
                'utilization': f('GPU use (%)'),
                'memory_used': f('VRAM Total Used Memory (B)') / 1024 ** 2,
                'memory_total': f('VRAM Total Memory (B)') / 1024 ** 2,
                'temperature': f('Temperature (Sensor junction) (C)'),  # hotspot
                'memory_temperature': f('Temperature (Sensor memory) (C)'),  # VRAM
                'power_draw': f('Average Graphics Package Power (W)'),
                # sysfs power1_cap, PCI order == rocm-smi card order. The cap
                # is what the card may draw — a bench number is meaningless
                # without it when someone raised or lowered it.
                'power_limit': amd_caps[idx] if idx < len(amd_caps) else 0,
                'clock_mhz': clock_mhz,
                'mem_clock_mhz': mem_clock_mhz
            })
        if gpus:
            return gpus
    for fields in (_NV_FIELDS, _NV_FIELDS_MIN):
        rows = _nvidia_csv(fields)
        if rows is None:
            continue
        gpus = []
        for line in rows:
            parts = [p.strip() for p in line.split(',')]
            if len(parts) < 5:
                continue
            gpus.append({
                'index': int(parts[0]),
                'name': parts[1],
                'vendor': 'nvidia',
                'utilization': _nv_num(parts, 2),
                'memory_used': _nv_num(parts, 3),
                'memory_total': _nv_num(parts, 4),
                # temperature.gpu is the EDGE sensor on NVIDIA (the
                # junction/hotspot is not exposed — hidden entirely on
                # the RTX 50 series), so the UI labels it "Edge".
                'temperature': _nv_num(parts, 5),
                'memory_temperature': 0,  # no separate VRAM sensor on NVIDIA
                'power_draw': _nv_num(parts, 6),
                'power_limit': _nv_num(parts, 7),
                'clock_mhz': _nv_num(parts, 8),
                'mem_clock_mhz': _nv_num(parts, 9),
            })
        if gpus:
            return gpus
    if pc.IS_WINDOWS:
        # Neither AMD source exists there (no sysfs, no rocm-smi), and NVIDIA was
        # just tried by name. WMI at least names the cards, which is what the GPU
        # widget, the ComfyUI picker and the card list need.
        return _gpu_windows()
    return []

_GPU_PIDS_TTL = 10.0
_GPU_PIDS_CACHE = {'ts': 0.0, 'map': None}


def _rocm_pid_vram(ttl=_GPU_PIDS_TTL):
    """PID -> VRAM bytes for every GPU process (rocm-smi --showpids), cached
    for a moment so one /api/services poll pays ONE subprocess however many
    services it checks. None when the probe failed (caller may fall back)."""
    now = time.time()
    if now - _GPU_PIDS_CACHE['ts'] < ttl:
        return _GPU_PIDS_CACHE['map']
    m = None
    if pc.IS_WINDOWS:
        # No rocm-smi there (ROCm on Windows is a SDK, not this CLI), and the
        # sibling AMD probes already skip Windows — asking anyway put an error in
        # the log on every status poll.
        _GPU_PIDS_CACHE['ts'] = now
        _GPU_PIDS_CACHE['map'] = None
        return None
    try:
        result = subprocess.run(
            [_rocm_smi(), '--showpids'],
            capture_output=True,
            text=True,
            timeout=5
        )
        if result.returncode == 0:
            m = {}
            for line in result.stdout.strip().split('\n'):
                parts = [p.strip() for p in line.split('\t')]
                if len(parts) >= 4 and parts[0].isdigit():
                    try:
                        # A process can hold several contexts (KFD + render):
                        # sum, don't overwrite.
                        m[int(parts[0])] = m.get(int(parts[0]), 0) + int(parts[3])
                    except ValueError:
                        pass
    except Exception as e:
        print(f"rocm-smi pids failed: {e}")
    _GPU_PIDS_CACHE['ts'] = now
    _GPU_PIDS_CACHE['map'] = m
    return m


# A machine with neither rocm-smi nor nvidia-smi (any Windows box, any CPU-only
# Linux) failed this probe once per service per poll — thousands of identical
# 'Failed to get process GPU usage: [WinError 2]' lines a day in the manager
# log, burying the lines that matter. Fail once, then stay quiet about it.
_NVIDIA_SMI_ABSENT = False


def get_process_gpu_usage(pid):
    """Get GPU usage for a specific process (AMD: cached rocm-smi --showpids
    map, NVIDIA: nvidia-smi query)."""
    global _NVIDIA_SMI_ABSENT
    if _NVIDIA_SMI_ABSENT:
        return None
    m = _rocm_pid_vram()
    if m is not None:
        return m.get(pid, 0) / 1024 ** 2  # VRAM USED, bytes -> MB
    try:
        result = subprocess.run(
            ['nvidia-smi', '--query-compute-apps=pid,used_memory', '--format=csv,noheader,nounits'],
            capture_output=True,
            text=True,
            timeout=5
        )

        if result.returncode != 0:
            return None

        for line in result.stdout.strip().split('\n'):
            if line.strip():
                parts = [p.strip() for p in line.split(',')]
                if len(parts) >= 2 and parts[0] == str(pid):
                    return float(parts[1])
        return None
    except FileNotFoundError:
        # No nvidia-smi here at all (Windows, CPU-only Linux): say it once.
        _NVIDIA_SMI_ABSENT = True
        print('nvidia-smi not found — skipping per-process NVIDIA VRAM probes')
        return None
    except Exception as e:
        print(f"Failed to get process GPU usage: {e}")
        return None

_DOCKER_STATE = {}      # container name -> (ts, running, pid)
_PROC_OBJECTS = {}      # service key -> psutil.Process (cpu% windows need a persistent object)

# One /proc cmdline snapshot serves every _find_pid_psutil call inside its
# TTL window. A full process_iter with cmdline reads costs ~20-30 ms, and a
# single poll cycle used to pay it 4-6 times (once per process-pattern
# service, per status caller, per _card_share_counts refresh) — the snapshot
# makes the whole cycle pay it at most once.
_PROC_SNAP = {'ts': 0.0, 'entries': None}
_PROC_SNAP_TTL = 1.0
_PROC_SNAP_LOCK = threading.Lock()


def _proc_snapshot():
    """[(pid, cmdline)] for every live process, rebuilt at most once per
    _PROC_SNAP_TTL seconds (thread-safe: concurrent waitress workers share
    one rebuild)."""
    now = time.time()
    ent = _PROC_SNAP['entries']
    if ent is not None and now - _PROC_SNAP['ts'] < _PROC_SNAP_TTL:
        return ent
    with _PROC_SNAP_LOCK:
        now = time.time()
        ent = _PROC_SNAP['entries']
        if ent is not None and now - _PROC_SNAP['ts'] < _PROC_SNAP_TTL:
            return ent
        entries = []
        for p in psutil.process_iter(['pid', 'cmdline']):
            try:
                cmd = ' '.join(p.info['cmdline'] or [])
                if cmd:
                    entries.append((p.pid, cmd))
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        _PROC_SNAP['ts'] = now
        _PROC_SNAP['entries'] = entries
        return entries


def _docker_state(name, ttl=2.0):
    """(running, pid) for a container — cached for a moment so the /api/services
    poll and the metrics ticker don't each pay a docker exec per service."""
    now = time.time()
    ent = _DOCKER_STATE.get(name)
    if ent and now - ent[0] < ttl:
        return ent[1], ent[2]
    running, pid = False, 0
    try:
        r = subprocess.run(
            ['docker', 'ps', '--filter', f'name={name}', '--format', '{{.State}}'],
            capture_output=True, text=True, timeout=10
        )
        if r.returncode == 0 and 'running' in r.stdout:
            running = True
            r2 = subprocess.run(
                ['docker', 'inspect', name, '--format', '{{.State.Pid}}'],
                capture_output=True, text=True, timeout=10
            )
            try:
                pid = int(r2.stdout.strip() or 0)
            except ValueError:
                pid = 0
            if pc.IS_WINDOWS:
                # Docker Desktop: that pid lives in its Linux VM - on the
                # Windows side it would name some unrelated process.
                pid = 0
    except (subprocess.SubprocessError, OSError):
        pass
    _DOCKER_STATE[name] = (now, running, pid)
    return running, pid


def _find_pid_psutil(pattern):
    """pgrep -f equivalent without a subprocess per poll: regex over the
    shared /proc cmdline snapshot, lowest pid wins (same as pgrep's first line)."""
    try:
        rx = pc.process_regex(pattern)
    except re.error:
        return None
    me = os.getpid()
    for pid, cmd in _proc_snapshot():
        if pid == me:
            continue
        if rx.search(cmd):
            return pid
    return None


def _port_health(port):
    """Same verdict as `curl -s localhost:PORT/health` exit 0 — any HTTP
    response counts — but in-process, no subprocess per poll."""
    # Ask the listener table before connecting (see _port_listening): on
    # Windows a connect to a CLOSED loopback port is not refused, it waits
    # out this whole 2 s timeout, and /api/services runs this for every
    # card with a port on every poll. A port missing from the table would
    # only have timed out here anyway; ttl=3.0 shares one read per cycle.
    if not _port_listening(port, ttl=3.0):
        return False
    try:
        with urllib.request.urlopen(f'http://localhost:{port}/health', timeout=2) as r:
            return True
    except urllib.error.HTTPError:
        return True   # responded (even an error status) = port is alive
    except Exception:
        return False


# Status verdicts are computed by at least three callers per poll cycle
# (the /api/services route, get_service_power, the totals poller, and
# _card_share_counts). One ~1s verdict cache turns those into one probe set
# per cycle; the UI already polls at 2s, so freshness is unchanged.
# State-change decisions (start/stop guards, launch refusals) pass force.
_SERVICE_STATUS_CACHE = {}   # key -> (ts, verdict)
_SERVICE_STATUS_TTL = 1.0


def check_service_status(service_key, force=False):
    ent = _SERVICE_STATUS_CACHE.get(service_key)
    if not force and ent and time.time() - ent[0] < _SERVICE_STATUS_TTL:
        return ent[1]
    verdict = _check_service_status_uncached(service_key)
    _SERVICE_STATUS_CACHE[service_key] = (time.time(), verdict)
    return verdict


def _check_service_status_uncached(service_key):
    """Check service status — probes are process-internal + briefly cached so
    a 2s dashboard poll costs milliseconds instead of a pgrep/curl/docker
    subprocess and a 100 ms sleep per service."""
    service = SERVICES[service_key]

    try:
        if pc.IS_WINDOWS and service.get('loader') == 'lmstudio':
            from loaders.lmstudio_windows import PORT, instance_id, loaded_instances
            identifier = instance_id(service_key)
            port = service.get('default_params', {}).get('port', PORT)
            instances = loaded_instances(port, service.get('api_key', ''))
            if instances is not None and identifier in instances:
                return {'status': 'running', 'port_accessible': True,
                        'models_served': 1, 'model_loaded': True}
            worker = rf'(?:^|\s)-m loaders\.lmstudio_windows load {re.escape(identifier)}(?:\s|$)'
            return {'status': 'stopped', 'model_loading': bool(_find_pid_psutil(worker))}

        # Docker-container services (Paiton): container state via docker ps,
        # then the container's PID for CPU/memory/GPU stats.
        container_name = service.get('container_name')
        if container_name:
            running, pid = _docker_state(container_name)
            if running and pid:
                proc = psutil.Process(pid)
                cpu_percent = proc.cpu_percent(None)
                memory_info = proc.memory_info()
                memory_mb = memory_info.rss / 1024 / 1024
                port = service.get('port', service.get('default_params', {}).get('port', 8000))
                port_accessible = _port_health(port)
                gpu_memory = get_process_gpu_usage(pid)
                # Same rule as the process path below: a running container is
                # not a loaded model — the engine inside can be up with an
                # empty /v1/models (a load that died on VRAM, or one still
                # copying weights) and the card would otherwise read 'running'
                # while chat answered nothing at all.
                served = (_engine_model_count(port, service.get('api_key', ''))
                          if port_accessible else None)
                return {
                    'status': 'running',
                    'pid': pid,
                    'cpu_percent': cpu_percent,
                    'memory_mb': memory_mb,
                    'port_accessible': port_accessible,
                    'models_served': served,
                    'model_loaded': (served > 0) if served is not None else None,
                    'gpu_memory_mb': gpu_memory,
                    'uptime': datetime.fromtimestamp(proc.create_time()).strftime('%Y-%m-%d %H:%M:%S'),
                    'uptime_seconds': int(time.time() - proc.create_time())
                }
            if running:
                port = service.get('port', service.get('default_params', {}).get('port', 8000))
                return {'status': 'running',
                        'port_accessible': _port_health(port) if pc.IS_WINDOWS else False}
            return {'status': 'stopped'}

        # Process-based services: check if the process is running
        pid = _find_pid_psutil(service['process_pattern'])

        if pid:
            # Get process info
            try:
                proc = _PROC_OBJECTS.get(service_key)
                if not proc or proc.pid != pid:
                    proc = psutil.Process(pid)
                    _PROC_OBJECTS[service_key] = proc
                # interval=None: % over the window since this object's previous
                # call — no 100 ms sleep per service per poll. The first call
                # reports the average since process start.
                cpu_percent = proc.cpu_percent(None)
                memory_info = proc.memory_info()
                memory_mb = memory_info.rss / 1024 / 1024

                # Check if the port is accessible
                port = service.get('port', service.get('default_params', {}).get('port', 8000))
                port_accessible = _port_health(port)

                # GPU VRAM held by this process (0.0 for non-GPU processes).
                # (Lost in the bb0d7df refactor — process cards then returned
                # status:'error' on every poll. Never restart a running GPU
                # service to prove this; unit-checked below.)
                gpu_memory = get_process_gpu_usage(pid)

                # A live process and a usable model are different things. Every
                # loader here keeps its HTTP server up even when no model is
                # loaded — LM Studio does it after a failed load ('unable to
                # allocate ROCm0 buffer', 'Model not found', 'V Cache
                # Quantization requires flash attention'), and the card read
                # green while each chat request came back empty. Ask the API
                # what it actually serves so the UI and the chat page can say
                # "server up, nothing loaded" instead of going silent.
                # (Dec 7: after a reboot three cards failed their loads on VRAM
                # and all three still reported 'running'.)
                served = (_engine_model_count(port, service.get('api_key', ''))
                          if port_accessible else None)

                return {
                    'status': 'running',
                    'pid': pid,
                    'cpu_percent': cpu_percent,
                    'memory_mb': memory_mb,
                    'port_accessible': port_accessible,
                    'models_served': served,
                    'model_loaded': (served > 0) if served is not None else None,
                    'gpu_memory_mb': gpu_memory,
                    'uptime': datetime.fromtimestamp(proc.create_time()).strftime('%Y-%m-%d %H:%M:%S'),
                    'uptime_seconds': int(time.time() - proc.create_time())
                }
            except psutil.NoSuchProcess:
                _PROC_OBJECTS.pop(service_key, None)
                return {'status': 'stopped'}
        else:
            _PROC_OBJECTS.pop(service_key, None)
            return {'status': 'stopped'}
    except Exception as e:
        return {'status': 'error', 'message': str(e)}

@app.route('/')
def index():
    """API info"""
    return jsonify({
        'name': 'LLM Model Manager API',
        'version': '1.0.0',
        'endpoints': {
            'services': '/api/services',
            'gpu': '/api/gpu',
            'system': '/api/system',
            'start': '/api/service/{service_key}/start',
            'stop': '/api/service/{service_key}/stop',
            'logs': '/api/service/{service_key}/logs'
        },
        'frontend': 'http://{}:3000'.format(request.host.split(':')[0])
    })

def _atomic_replace(tmp, path, dump):
    """os.replace, except patient about the one way Windows differs.

    A handle opened without FILE_SHARE_DELETE — which is what Python's open()
    gets on Windows — makes the rename fail with WinError 5 for exactly as long
    as that reader holds the file. Every reader of these config files (this
    process, the Rust shell) reads and closes in well under a millisecond, so a
    short wait wins. A handle that never lets go — an editor, an indexer, an
    antivirus scan — must not turn a dashboard drag-reorder into a 500, so the
    last resort is an in-place rewrite: that one save loses the read-atomicity
    guarantee, but the data lands.
    """
    if os.name != 'nt':
        os.replace(tmp, path)
        return
    deadline = time.monotonic() + 1.0
    while True:
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                print('config: rename of {} blocked by an open handle, '
                      'writing in place'.format(path))
                with open(path, 'w', encoding='utf-8') as f:
                    dump(f)
                tmp.unlink(missing_ok=True)
                return
            time.sleep(0.02)


def _write_json_atomic(path, payload, indent=4, ensure_ascii=True, private=False):
    """Write a JSON config file so a reader in ANOTHER process can never see it
    half-made (temp + fsync + rename, one temp per writer).

    app.py used to have exactly one reader of its config files: itself. Phase D
    of the Rust port added a second one — the shell answers the read-only card
    endpoints by opening these files directly, and it knows nothing about
    Flask's threads or locks. A plain open(path, 'w') truncates the file to zero
    bytes before refilling it, so a read landing in that window gets an empty or
    partial document; os.replace is atomic within a filesystem, so a reader sees
    either the whole old file or the whole new one.

    The temp name carries pid and thread id because writers overlap: dashboard
    requests run on several Flask threads and the updater thread writes too. Two
    writers on one shared temp name interleave their json.dump output into a
    single garbage document, and whichever replace() lands last promotes it over
    good data. private=True chmods the temp BEFORE the swap — services.json
    holds every card's api_key and must never flash into the shared path at
    umask permissions.
    """
    tmp = path.with_name('{}.{}.{}.tmp'.format(
        path.name, os.getpid(), threading.get_ident()))

    def _dump(f):
        json.dump(payload, f, indent=indent, ensure_ascii=ensure_ascii)
        f.flush()
        os.fsync(f.fileno())

    try:
        with open(tmp, 'w', encoding='utf-8') as f:
            _dump(f)
        if private:
            # Tolerant: the mode is a hardening step, not the point of the save,
            # and a filesystem that has no chmod must not lose the config.
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
        _atomic_replace(tmp, path, _dump)
    except BaseException:
        # A writer that dies (disk full, unserializable value, signal) leaves
        # the good file in place and no litter behind: config/ is also the
        # directory the stack export walks for *.json.
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def save_services_config():
    """Save the service config to file. Owner-only (api_keys) and atomic: the
    Rust shell reads this file from its own process, and this runs on several
    Flask threads plus the updater thread — see _write_json_atomic."""
    global _services_stamp
    _write_json_atomic(CONFIG_FILE, SERVICES, indent=4, ensure_ascii=False,
                       private=True)
    # Our own write must not read back as an external change.
    _services_stamp = _services_disk_stamp()

# Sidebar chat-button order. Lives server-side (NOT browser localStorage) so
# the order survives a reboot/ephemeral profile and is identical from every
# machine and browser that opens the dashboard.
CHAT_ORDER_FILE = CONFIG_DIR / 'chat_order.json'

# The chat-list order covers BOTH service cards and the sidebar media
# launcher rows (comfyui, radiance, paiton-<slug>, backend-<slug>) so any
# row can be moved up. Media slugs from the live catalogs are stable, and
# a slug that later disappears is simply ignored by the frontend — so
# media keys are accepted by shape rather than checked against catalogs
# (the backend doesn't own the paiton launcher list anyway).
_CHAT_MEDIA_RE = re.compile(r'^(comfyui|radiance|paiton-[a-z0-9_.-]+|backend-[a-z0-9_.-]+)$', re.I)

def _valid_chat_key(k) -> bool:
    return isinstance(k, str) and (k in SERVICES or bool(_CHAT_MEDIA_RE.match(k)))

def load_chat_order():
    """Saved chat-button order: list of service/media keys (stale keys pruned)."""
    try:
        if CHAT_ORDER_FILE.exists():
            with open(CHAT_ORDER_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
            if isinstance(data, list):
                return [k for k in data if _valid_chat_key(k)]
    except Exception as e:
        print(f"chat order load failed: {e}")
    return []

@app.route('/api/chat-order')
def get_chat_order():
    return jsonify({'order': load_chat_order()})

@app.route('/api/chat-order', methods=['POST'])
def set_chat_order():
    data = request.get_json(silent=True) or {}
    order = data.get('order')
    if not isinstance(order, list):
        return jsonify({'success': False, 'message': 'order must be a list'}), 400
    # Only known service keys, no repeats; unknown keys (a card removed
    # mid-edit) are silently dropped.
    clean, seen = [], set()
    for k in order:
        if _valid_chat_key(k) and k not in seen:
            seen.add(k)
            clean.append(k)
    try:
        CHAT_ORDER_FILE.parent.mkdir(parents=True, exist_ok=True)
        _write_json_atomic(CHAT_ORDER_FILE, clean, indent=4, ensure_ascii=False)
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500
    return jsonify({'success': True, 'order': clean})

# Dashboard card order (main window). The page shows two columns; each is a
# flat list of card ids the user can shuffle with the ↑ handle on each card.
# The service card is deliberately NOT orderable (it stays at the top).
# Unknown ids are dropped, so a card removed later just vanishes from the file.
CARD_ORDER_FILE = CONFIG_DIR / 'card_order.json'
CARD_ORDER_LEFT = ('comfy', 'backend', 'frontend', 'training', 'system', 'media')
CARD_ORDER_RIGHT = ('totals', 'throughput', 'benchmark', 'livebench')


def _clean_card_list(order, allowed):
    if not isinstance(order, list):
        return []
    clean, seen = [], set()
    for k in order:
        if isinstance(k, str) and k in allowed and k not in seen:
            seen.add(k)
            clean.append(k)
    return clean


def load_card_order():
    try:
        if CARD_ORDER_FILE.exists():
            with open(CARD_ORDER_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
            if isinstance(data, dict):
                return {
                    'left': _clean_card_list(data.get('left'), CARD_ORDER_LEFT),
                    'right': _clean_card_list(data.get('right'), CARD_ORDER_RIGHT),
                }
    except Exception as e:
        print(f"card order load failed: {e}")
    return {'left': [], 'right': []}


@app.route('/api/card-order')
def get_card_order():
    return jsonify({'order': load_card_order()})


@app.route('/api/card-order', methods=['POST'])
def set_card_order():
    data = request.get_json(silent=True) or {}
    clean = {
        'left': _clean_card_list(data.get('left'), CARD_ORDER_LEFT),
        'right': _clean_card_list(data.get('right'), CARD_ORDER_RIGHT),
    }
    try:
        CARD_ORDER_FILE.parent.mkdir(parents=True, exist_ok=True)
        _write_json_atomic(CARD_ORDER_FILE, clean, indent=4, ensure_ascii=False)
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500
    return jsonify({'success': True, 'order': clean})

_LIVE_CTX_CACHE = {}  # key -> (context, ts): the engine probe is a bit costly


def live_context(key, port, default_params):
    """Total context window of a service, as the engine actually runs it.
    Running services are asked directly (llama.cpp /props n_ctx, OpenAI-compatible
    /v1/models max_model_len — covers vLLM/Paiton/Radiance/LM Studio); when the
    port does not answer, the configured launch value is reported instead.
    Cached 10 s since /api/services is polled often."""
    now = time.time()
    ent = _LIVE_CTX_CACHE.get(key)
    if ent and now - ent[1] < 10:
        return ent[0]
    ctx = None
    # Ask the listener table before the HTTP probes. On Windows a connect to a
    # CLOSED loopback port is not refused, it waits out its timeout (1.2 s each
    # probe here, 2.4 s per stopped service -- see _port_listening), and a
    # stopped service is the common case: /api/services calls this for every
    # card on every poll. The table is one read for the whole set of ports --
    # ttl=3.0 takes that same answer rather than forcing a fresh read per card
    # (ttl=0 would re-read the table for every uncached card in the build).
    if _port_listening(port, ttl=3.0):
        try:
            import requests as _rq
            try:
                r = _rq.get(f'http://127.0.0.1:{port}/props', timeout=1.2)
                if r.ok:
                    ctx = int(r.json().get('n_ctx') or 0) or None
            except Exception:
                pass
            if ctx is None:
                try:
                    r = _rq.get(f'http://127.0.0.1:{port}/v1/models', timeout=1.2)
                    if r.ok:
                        for mdl in (r.json().get('data') or []):
                            v = mdl.get('max_model_len') or mdl.get('max_context_length')
                            if v:
                                ctx = int(v)
                                break
                except Exception:
                    pass
        except Exception:
            pass
    if ctx is None:
        for pk in ('max_model_len', 'context_length', 'max_context_length'):
            v = default_params.get(pk)
            if v:
                try:
                    ctx = int(v)
                except (TypeError, ValueError):
                    ctx = None
                break
    _LIVE_CTX_CACHE[key] = (ctx, now)
    return ctx


@app.route('/api/services')
def get_services():
    """Get status of all services"""
    services_status = {}

    for key, service in SERVICES.items():
        status = check_service_status(key)
        default_params = service.get('default_params', {})
        port = default_params.get('port', service.get('port', 8000))
        services_status[key] = {
            'name': service['name'],
            'port': port,
            'gpus': default_params.get('gpus', service.get('gpus', [])),
            'default_params': default_params,
            'loader': service.get('loader'),
            'gpu_managed_by_lmstudio': pc.IS_WINDOWS and service.get('loader') == 'lmstudio',
            # Throughput-card shim: effective on/off for this card (defaults
            # True for the silent loaders), visible even while stopped.
            'metrics_shim': _shim_enabled_for(service),
            # Which chat harness this card's Chat button opens (Hermes default).
            'chat_harness': service.get('chat_harness') or 'hermes',
            'model': service.get('model'),
            'full_name': service.get('full_name') or service.get('model'),
            'context': live_context(key, port, default_params),
            # Crash supervisor state for this card (restarts in last 30 min,
            # gave-up flag, last classified death) — drives the card badge.
            'watchdog': _watchdog_view(key),
            **status
        }
        if status.get('status') == 'running' and (service.get('loader') or '') == 'strata':
            # A Strata container stays "running" for a long time before its port
            # answers — fetching or checking model files, pulling a draft layer.
            # That looks exactly like a hang, so the container's own log line is
            # surfaced as a phase (None once it serves or if the log went quiet).
            from loaders.strata import prepare_phase
            phase = prepare_phase(service.get('log_file'),
                                  services_status[key]['port'])
            if phase:
                services_status[key]['phase'] = phase

    return jsonify(services_status)

@app.route('/api/gpu')
def get_gpu():
    """Get GPU info"""
    gpu_info = get_gpu_info()
    return jsonify(gpu_info)

@app.route('/api/service/<service_key>/config', methods=['GET'])
def get_service_config(service_key):
    """Get a service's default config"""
    if service_key not in SERVICES:
        return jsonify({'success': False, 'message': 'Service not found'}), 404

    service = SERVICES[service_key]
    default_params = service.get('default_params', {
        'gpus': service.get('gpus', [0]),
        'port': service.get('port', 8000),
        'tensor_parallel_size': 1,
        'gpu_memory_utilization': 0.97,
        'max_model_len': 102400,
        'dtype': 'auto'
    })

    return jsonify({
        'success': True,
        'config': default_params,
        'model_path': service.get('model_path', ''),
        'extra_args': service.get('extra_args', '')
    })

@app.route('/api/service/<service_key>/config', methods=['POST'])
def save_service_config(service_key):
    """Save a service's default config"""
    if service_key not in SERVICES:
        return jsonify({'success': False, 'message': 'Service not found'}), 404

    data = request.get_json(silent=True) or {}
    params = data.get('params', {})

    if params:
        SERVICES[service_key]['default_params'] = {
            'gpus': params.get('gpus', [0]),
            'port': params.get('port', 8000),
            'tensor_parallel_size': params.get('tensorParallelSize', params.get('tensor_parallel_size', 1)),
            'gpu_memory_utilization': params.get('gpuUtil', params.get('gpu_memory_utilization', 0.97)),
            'max_model_len': params.get('maxModelLen', params.get('max_model_len', 102400)),
            'dtype': params.get('dtype', 'auto')
        }
        save_services_config()

    return jsonify({'success': True, 'message': 'Configuration saved'})

@app.route('/api/service/<service_key>/vram', methods=['POST'])
def set_service_vram(service_key):
    """Set a service's GPU VRAM utilization (0-100%).

    Merges into the service's default_params (does not reset other fields).
    The value is capped at 97% (0.97) to leave room for OS/driver overhead.
    """
    if service_key not in SERVICES:
        return jsonify({'success': False, 'message': 'Service not found'}), 404

    data = request.get_json(silent=True) or {}
    pct = data.get('vram_pct')
    if pct is None:
        return jsonify({'success': False, 'message': 'vram_pct is required'}), 400
    try:
        pct = float(pct)
    except (ValueError, TypeError):
        return jsonify({'success': False, 'message': 'vram_pct must be a number'}), 400
    if not (0 <= pct <= 100):
        return jsonify({'success': False, 'message': 'vram_pct out of range (0-100)'}), 400

    # Cap at 97% (0.97) to leave room for OS/driver overhead
    gmu = min(pct / 100.0, 0.97)

    # Merge into the service's default_params (don't reset other fields)
    default_params = SERVICES[service_key].get('default_params', {}) or {}
    default_params['gpu_memory_utilization'] = gmu
    SERVICES[service_key]['default_params'] = default_params
    save_services_config()

    return jsonify({'success': True, 'message': 'VRAM utilization set', 'vram_pct': gmu * 100})

@app.route('/api/service/<service_key>/context', methods=['POST'])
def set_service_context(service_key):
    """Set a service's context length (tokens) — for LM Studio (and any loader
    that takes a context_length param). Merges into the service's default_params
    (does not reset other fields). Range: 30000–260000 tokens.
    """
    if service_key not in SERVICES:
        return jsonify({'success': False, 'message': 'Service not found'}), 404

    data = request.get_json(silent=True) or {}
    ctx = data.get('context_length')
    if ctx is None:
        return jsonify({'success': False, 'message': 'context_length is required'}), 400
    try:
        ctx = int(ctx)
    except (ValueError, TypeError):
        return jsonify({'success': False, 'message': 'context_length must be a number'}), 400
    if not (30000 <= ctx <= 260000):
        return jsonify({'success': False, 'message': 'context_length out of range (30000-260000)'}), 400

    # Merge into the service's default_params (don't reset other fields)
    default_params = SERVICES[service_key].get('default_params', {}) or {}
    default_params['context_length'] = ctx
    SERVICES[service_key]['default_params'] = default_params
    save_services_config()

    # Sync the Hermes profile's context_length to match (LM Studio doesn't
    # report it in /v1/models, so the profile needs the explicit value).
    try:
        _ensure_hermes_profile(service_key, SERVICES[service_key])
    except Exception:
        pass  # non-fatal — the profile will be re-synced on next chat click

    return jsonify({'success': True, 'message': 'Context length set', 'context_length': ctx})

@app.route('/api/service/<service_key>/max-model-len', methods=['POST'])
def set_service_max_model_len(service_key):
    """Set a service's max_model_len (vLLM/Paiton context window). Merges into
    the service's default_params. Range: 2048–262144 tokens.
    """
    if service_key not in SERVICES:
        return jsonify({'success': False, 'message': 'Service not found'}), 404

    data = request.get_json(silent=True) or {}
    mml = data.get('max_model_len')
    if mml is None:
        return jsonify({'success': False, 'message': 'max_model_len is required'}), 400
    try:
        mml = int(mml)
    except (ValueError, TypeError):
        return jsonify({'success': False, 'message': 'max_model_len must be a number'}), 400
    # Radiance can stretch past a model's native window at serve time (static
    # YaRN), so its context bound goes to the engine's 1M ceiling; other
    # backends stay at 262144.
    svc = SERVICES[service_key]
    upper = 1048576 if svc.get('loader') == 'radiance' else 262144
    if not (2048 <= mml <= upper):
        return jsonify({'success': False, 'message': f'max_model_len out of range (2048-{upper})'}), 400

    default_params = SERVICES[service_key].get('default_params', {}) or {}
    default_params['max_model_len'] = mml
    SERVICES[service_key]['default_params'] = default_params
    save_services_config()

    return jsonify({'success': True, 'message': 'Max model length set', 'max_model_len': mml})

# --- Per-frontend compaction controls (see frontends.py) --------------------
# One control for every chat frontend: Hermes/VCC share config.yaml (edited
# via `hermes config set/unset`, per profile); the other frontends keep their
# own files. GET reports each frontend's current knobs; POST applies a choice
# to one profile (the service card's Hermes profile) or all of them.

def _compaction_profile(data):
    if data.get('service') and data['service'] in SERVICES:
        try:
            return _hermes_profile_for_service(data['service'], SERVICES[data['service']])
        except Exception:
            pass
    return data.get('profile') or 'default'

@app.route('/api/frontends/compaction')
def get_frontends_compaction():
    import frontends as F
    svc = request.args.get('service')
    if svc and svc in SERVICES:
        profile = _compaction_profile({'service': svc})
    else:
        profile = request.args.get('profile') or 'default'
    state = {'profile': profile,
             'hermes': F.hermes_get(profile),
             'vcc': F.vcc_get(profile),
             'profiles': [p for p in F.hermes_profiles() if not p.startswith('.')]}
    for slug in ('aider', 'codex', 'opencode', 'openhands', 'openclaw'):
        getter = getattr(F, f'{slug}_get', None)
        if getter:
            state[slug] = getter()
        else:
            state[slug] = {'present': F.frontend_present(slug), 'supported': False}
    return jsonify(state)

@app.route('/api/frontends/compaction', methods=['POST'])
def set_frontends_compaction():
    import frontends as F
    data = request.get_json(silent=True) or {}
    targets = [x for x in (data.get('targets') or ['hermes']) if isinstance(x, str)]
    import frontends as _F
    if not data.get('context_length'):
        prof = _compaction_profile(data)
        ctx = _F._hermes_config(prof, 'model.context_length')
        try:
            ctx = int(ctx) if ctx and int(ctx) > 0 else 131072
        except ValueError:
            ctx = 131072
        data['context_length'] = ctx
    if data.get('apply_all'):
        profiles = [p for p in F.hermes_profiles() if not p.startswith('.')]
    else:
        profiles = [_compaction_profile(data)]
    out = {}
    ok_all = True
    for tgt in targets:
        if tgt == 'hermes':
            results = [F.hermes_set(p, threshold=data.get('threshold'),
                                    enabled=data.get('enabled'),
                                    null_token_counters=bool(data.get('null_token_counters', True)))
                       for p in profiles]
        elif tgt == 'vcc':
            results = [F.vcc_set(p, active=data.get('active'),
                                 idle_compaction=data.get('idle_compaction'),
                                 cold_cache_prune=data.get('cold_cache_prune'))
                       for p in profiles]
        else:
            setter = getattr(F, f'{tgt}_set', None)
            results = [setter(data) if setter else {'success': False, 'errors': ['not supported yet']}]
        out[tgt] = results
        ok_all = ok_all and all(r.get('success') for r in results)
    return jsonify({'success': ok_all, 'results': out})


def _strata_gpu_order(gpus):
    """Order a Strata card list biggest-card-first.

    The container's `-e GPU=` list is read in order and its first entry is the
    main card. The engine measured the smaller/second card as several times more
    expensive to page experts through, and one container run had picked the 16 GB
    card as main, so the selection is sorted by VRAM instead of host index.
    """
    try:
        sizes = {g.get('index'): (g.get('memory_total') or 0) for g in get_gpu_info()}
    except Exception:
        return gpus
    if not any(sizes.values()):
        return gpus
    return sorted(gpus, key=lambda i: (-sizes.get(i, 0), i))

@app.route('/api/service/<service_key>/gpus', methods=['POST'])
def set_service_gpus(service_key):
    """Set a service's GPU card selection (persisted to default_params.gpus —
    the Start dialog preselects it, and for radiance it becomes `cards:` in
    the generated radiance.yaml at start; for vLLM it sets
    tensor_parallel_size, baked into --tensor-parallel-size at start; for
    Paiton it's the single card the one-GPU-per-server launcher runs on,
    baked into --devices at start).
    Multi-card = tensor parallel: the tp default follows the selection
    ('auto' for one card, N ranks for N cards), so the next start actually
    splits across the chosen cards (radiance / vLLM only — Paiton's release
    launchers take one card).
    """
    if service_key not in SERVICES:
        return jsonify({'success': False, 'message': 'Service not found'}), 404

    data = request.get_json(silent=True) or {}
    gpus = data.get('gpus')
    if (not isinstance(gpus, list) or not gpus or len(gpus) > 8
            or not all(isinstance(g, int) and 0 <= g < 16 for g in gpus)):
        return jsonify({'success': False, 'message': 'gpus must be a list of 1-8 card indices (0-15)'}), 400
    loader_key = SERVICES[service_key].get('loader')
    gpus = sorted(set(gpus))
    if loader_key == 'strata':
        # For Strata the order is meaningful (first card = main), so sort by
        # VRAM rather than by host index.
        gpus = _strata_gpu_order(gpus)

    tp = data.get('tp')
    if tp is None:
        tp = 'auto' if len(gpus) == 1 else str(len(gpus))
    tp = str(tp).strip().lower()
    if tp != 'auto':
        try:
            tp = str(min(int(tp), len(gpus)))  # never more ranks than cards
        except (ValueError, TypeError):
            return jsonify({'success': False, 'message': "tp must be 'auto' or a number"}), 400
        if not (1 <= int(tp) <= 8):
            return jsonify({'success': False, 'message': 'tp out of range (1-8)'}), 400

    default_params = SERVICES[service_key].get('default_params', {}) or {}
    default_params['gpus'] = gpus
    if loader_key == 'radiance':
        default_params['tp'] = tp  # vLLM uses tensor_parallel_size, not tp
    elif loader_key == 'vllm':
        # The card selection drives the split (same rule as radiance): the
        # next start bakes --tensor-parallel-size matching the cards, so the
        # card's estimate and the launched engine agree. 'auto' = all
        # selected cards (1 card = TP1).
        default_params['tensor_parallel_size'] = int(tp) if tp.isdigit() else len(gpus)
    elif loader_key == 'paiton':
        # Paiton: one GPU per server — only the card selection is persisted
        # (no tp); the start script bakes --devices <first card>.
        pass
    elif loader_key == 'lmstudio':
        # LM Studio: the card selection pins the model (disabledGpus in the
        # app's hardware-config.json). The split strategy is only meaningful
        # with 2+ cards, and the app's own GPU menu gates the options by
        # hardware (from its main bundle): NVIDIA/CUDA runtimes get
        # evenly | priorityOrder | tensor (tensor is feature-gated by engine
        # version), every other vendor gets evenly only.
        strategy = str(data.get('strategy') or 'evenly').strip().lower()
        if strategy not in ('evenly', 'priorityorder', 'tensor'):
            return jsonify({'success': False, 'message': "strategy must be 'evenly', 'priorityorder' or 'tensor'"}), 400
        # Canonicalize to the app's own enum casing (hardware-config.json
        # validates against the exact strings: evenly / priorityOrder / tensor).
        strategy = {'evenly': 'evenly', 'priorityorder': 'priorityOrder', 'tensor': 'tensor'}[strategy]
        if len(gpus) == 1:
            strategy = 'evenly'  # nothing to split on one card
        if strategy == 'tensor':
            gpus_info = get_gpu_info()
            if not any(g.get('vendor') == 'nvidia' for g in gpus_info):
                return jsonify({'success': False, 'message': 'Tensor parallelism is only available on NVIDIA (CUDA) hardware — LM Studio gates it to CUDA runtimes.'}), 400
        if strategy == 'priorityOrder':
            prio = data.get('priority')
            if not (isinstance(prio, list) and prio
                    and all(isinstance(g, int) for g in prio)
                    and sorted(prio) == gpus):
                return jsonify({'success': False, 'message': 'priority must be an ordering of the selected cards'}), 400
            default_params['lmstudio_gpu_priority'] = prio
        else:
            default_params.pop('lmstudio_gpu_priority', None)
        default_params['lmstudio_gpu_strategy'] = strategy
    SERVICES[service_key]['default_params'] = default_params
    save_services_config()

    return jsonify({'success': True, 'message': 'GPU selection saved', 'gpus': gpus, 'tp': tp})

# Per-loader KV cache quantization: the card's 8-bit/4-bit toggle maps to
# each backend's own flag vocabulary.
KV_QUANT_MAP = {
    'vllm': {'fp8': 'fp8', 'fp4': 'fp4'},
    'paiton': {'fp8': 'fp8', 'fp4': 'kv4'},
    'lmstudio': {'fp8': 'q8_0', 'fp4': 'q4_0', 'auto': 'auto'},
    # llama.cpp: its own --cache-type-k/v vocabulary. f16 is the engine
    # default (full precision); the quantized types shrink the KV cache so a
    # bigger context fits the same card.
    'llama_cpp': {'f16': 'f16', 'q8_0': 'q8_0', 'q5_0': 'q5_0', 'q4_0': 'q4_0'},
    # Strata: the engine's own --kv vocabulary (int8 is its default; fp16 costs
    # about twice the memory of int8, k8v4 splits K 8-bit / V 4-bit).
    'strata': {'int8': 'int8', 'q4_0': 'q4_0', 'k8v4': 'k8v4', 'fp16': 'fp16'},
}
KV_QUANT_PARAM = {'vllm': 'kv_cache', 'paiton': 'kv_cache', 'lmstudio': 'kv_cache_quant', 'llama_cpp': 'kv_cache_type', 'strata': 'kv'}

@app.route('/api/service/<service_key>/kv-cache', methods=['POST'])
def set_service_kv_cache(service_key):
    """Set a service's KV cache quantization — for loaders that support it
    (vLLM, Paiton, LM Studio, llama.cpp). Merges into the service's
    default_params in the loader's own vocabulary; the start script picks it
    up on the next start. 'auto' is LM-Studio-only (engine default = f16 KV;
    the manager then stops managing the model's KV quant); f16 is
    llama.cpp-only (its engine default, full-precision KV)."""
    if service_key not in SERVICES:
        return jsonify({'success': False, 'message': 'Service not found'}), 404

    loader_key = SERVICES[service_key].get('loader') or 'vllm'
    if loader_key not in KV_QUANT_MAP:
        return jsonify({'success': False, 'message': f'{loader_key} services have no KV cache quantization setting'}), 400

    data = request.get_json(silent=True) or {}
    quant = data.get('kv_cache')
    allowed = tuple(KV_QUANT_MAP[loader_key])
    quant = str(quant) if quant is not None else ''
    if quant not in allowed:
        return jsonify({'success': False, 'message': f"kv_cache must be one of: {', '.join(allowed)}"}), 400

    default_params = SERVICES[service_key].get('default_params', {}) or {}
    default_params[KV_QUANT_PARAM[loader_key]] = KV_QUANT_MAP[loader_key][quant]
    SERVICES[service_key]['default_params'] = default_params
    save_services_config()

    return jsonify({'success': True, 'message': 'KV cache quantization set', 'kv_cache': quant, 'loader_value': KV_QUANT_MAP[loader_key][quant]})


@app.route('/api/service/<service_key>/cpu-offload', methods=['POST'])
def set_service_cpu_offload(service_key):
    """Set a vLLM service's CPU expert offload (GB of weights pinned in
    system RAM instead of on-card). vLLM never does this by itself: it loads
    everything on the card and OOMs when the model doesn't fit. With N GB
    pinned in RAM, MoE expert weights stream over PCIe as they activate —
    workable for MoE models (only a few B params are touched per token),
    hopeless for dense ones. The weights must FIT in free physical RAM and
    stay pinned there, so check host memory before raising this. 0 (or
    missing) = everything on card, the engine default. Merges into
    default_params; applies on the next start."""
    if service_key not in SERVICES:
        return jsonify({'success': False, 'message': 'Service not found'}), 404
    if (SERVICES[service_key].get('loader') or 'vllm') != 'vllm':
        return jsonify({'success': False, 'message': 'Only vLLM services have a CPU offload setting'}), 400

    data = request.get_json(silent=True) or {}
    raw = data.get('cpu_offload_gb', 0)
    try:
        gb = int(raw)
    except (ValueError, TypeError):
        return jsonify({'success': False, 'message': 'cpu_offload_gb must be a whole number of GB'}), 400
    if not (0 <= gb <= 512):
        return jsonify({'success': False, 'message': 'cpu_offload_gb out of range (0-512)'}), 400

    default_params = SERVICES[service_key].get('default_params', {}) or {}
    if gb > 0:
        default_params['cpu_offload_gb'] = gb
    else:
        default_params.pop('cpu_offload_gb', None)  # absent = engine default, keeps configs clean
    SERVICES[service_key]['default_params'] = default_params
    save_services_config()

    return jsonify({'success': True, 'message': 'CPU offload set (applies on next start)',
                    'cpu_offload_gb': gb})


# Everything a user can dial in on a service card — the reset button clears
# these so the next start runs on the engine's own defaults. Card selection,
# port, model and tensor-parallel are the service's identity, not options,
# so they survive. Loader-vocabulary variants (kv_cache vs kv_cache_type vs
# kv, context_length vs max_model_len) all go in one set: reset is per
# service and popping keys the loader never used is a no-op.
RESET_PARAM_KEYS = (
    'gpu_memory_utilization', 'max_model_len', 'context_length',
    'kv_cache', 'kv_cache_quant', 'kv_cache_type', 'kv',
    'dtype', 'cpu_offload_gb', 'max_num_seqs', 'perf_preset',
    'ram_budget_gib', 'ram_keep_gib', 'kv_resident_cells', 'pool_workers',
    'vram_reserve_mib', 'vram_reserve_cards', 'vision', 'drafting', 'tune', 'parallel',
)

def _cpu_name():
    """The machine's CPU model string (/proc/cpuinfo, or the registry on Windows)."""
    return pc.cpu_name() or None

def _bench_run_ctx(service, tokenizer_dir=None):
    """Hardware + launch-options snapshot baked into the benchmark's preset
    sidecar when the run starts, so every archived run is self-describing
    even after the model is reconfigured: the GPU cards the service is pinned
    to (name, VRAM, power cap in W), the CPU, the non-default Flags/Options
    (perf arms are stamped separately as ids/args/env), and the tokenizer
    GuideLLM used to size its prompts. Power caps matter: an overclocked or
    power-limited card changes the number, so comparison across machines
    needs the whole equation."""
    dp = service.get('default_params') or {}
    ctx: dict = {'loader': service.get('loader') or 'vllm'}
    sel = set()
    for g in dp.get('gpus') or service.get('gpus') or []:
        try:
            sel.add(int(g))
        except (TypeError, ValueError):
            pass
    try:
        ginfo = get_gpu_info()
    except Exception:
        ginfo = []
    if ginfo:
        # No explicit card selection -> the loader's default placement, which
        # can use any/each card: name them ALL rather than claim card 0.
        chosen = [g for g in ginfo if g.get('index') in sel] or ginfo
        cards = []
        for g in chosen:
            c = {'name': str(g.get('name') or f"GPU {g.get('index')}")}
            mt = g.get('memory_total') or 0
            if mt:
                c['vram_gib'] = round(mt / 1024)
            pl = g.get('power_limit') or 0
            if pl:
                c['watts'] = int(pl)
            cards.append(c)
        ctx['gpus'] = cards
        ctx['n_gpu'] = len(cards)
        if not sel:
            ctx['gpu_auto'] = True
    cpu = _cpu_name()
    if cpu:
        ctx['cpu'] = cpu
    opts = {}
    for k in RESET_PARAM_KEYS:
        if k == 'perf_preset':
            continue  # stamped separately as ids/args/env
        v = dp.get(k)
        if v not in (None, '', 0, [], False):
            opts[k] = v
    if opts:
        ctx['opts'] = opts
    if tokenizer_dir:
        ctx['tokenizer'] = os.path.basename(str(tokenizer_dir).rstrip('/'))
    return ctx

@app.route('/api/service/<service_key>/reset-params', methods=['POST'])
def reset_service_params(service_key):
    """Clear every start-option override from a service's default_params
    (%VRAM, context, KV quantization, CPU offload, perf arms, Strata
    memory knobs) — the card's 'Defaults' button. Nothing restarts: the
    cleared set only takes effect on the next start."""
    if service_key not in SERVICES:
        return jsonify({'success': False, 'message': 'Service not found'}), 404

    default_params = SERVICES[service_key].get('default_params', {}) or {}
    cleared = [k for k in RESET_PARAM_KEYS if default_params.pop(k, None) is not None]
    SERVICES[service_key]['default_params'] = default_params
    save_services_config()

    return jsonify({'success': True, 'message': 'Options cleared — engine defaults on next start',
                    'cleared': cleared})


def _service_gpu_vendor(service_key):
    """GPU vendor of a service's card(s): the vendor of its first selected
    card, else the machine's first card. Gates which perf presets apply."""
    info = get_gpu_info()
    wanted = set()
    for g in (SERVICES.get(service_key, {}).get('default_params') or {}).get('gpus') or []:
        try:
            wanted.add(int(g))
        except (TypeError, ValueError):
            pass
    for g in info:
        if g.get('index') in wanted:
            return g.get('vendor')
    return info[0].get('vendor') if info else None


def _service_gpu_vendors(service_key):
    """EVERY distinct vendor among the cards selected for a service, in card
    order. One card -> one vendor; a mixed selection (an AMD card plus an
    NVIDIA card on the same service) -> both, so the UI can light both chips
    and offer the arms of either vendor."""
    info = get_gpu_info()
    wanted = set()
    for g in (SERVICES.get(service_key, {}).get('default_params') or {}).get('gpus') or []:
        try:
            wanted.add(int(g))
        except (TypeError, ValueError):
            pass
    out = []
    for g in info:
        v = g.get('vendor')
        if g.get('index') in wanted and v and v not in out:
            out.append(v)
    if not out:
        v = _service_gpu_vendor(service_key)
        out = [v] if v else []
    return out


@app.route('/api/service/<service_key>/perf-presets')
def service_perf_presets(service_key):
    """The perf-preset dropdown list for a service: impact-ordered, with
    entries tagged for another vendor filtered out (an AMD card never offers
    FlashInfer). [] means the loader has no perf controls — hide the control.
    The selection is inert until the next Start (build_service bakes it)."""
    if service_key not in SERVICES:
        return jsonify({'success': False, 'message': 'Service not found'}), 404
    loader = get_loader(SERVICES[service_key].get('loader') or 'vllm')
    presets = getattr(loader, 'perf_presets', []) if loader else []
    vendor = _service_gpu_vendor(service_key)
    # EVERY distinct vendor among the service's selected cards: a mixed
    # selection (AMD + NVIDIA cards together) offers the arms of either and
    # lights both chips in the UI.
    vendors = _service_gpu_vendors(service_key)
    # Arms can also be gated to specific models ('models') - the Paiton
    # launcher flags only exist for its two 'flags' type entries.
    _model = ((SERVICES[service_key].get('params') or {}).get('model')
              or SERVICES[service_key].get('model'))
    visible = [
        {'id': p['id'], 'label': p.get('label', p['id']), 'note': p.get('note', ''),
         'cpu_mode': p.get('cpu_mode', '')}
        for p in presets
        if (not p.get('vendors') or any(v in p.get('vendors') for v in vendors))
        and (not p.get('models') or _model in p.get('models'))
    ]
    raw = (SERVICES[service_key].get('default_params') or {}).get('perf_preset')
    if isinstance(raw, str):
        raw = [raw]  # legacy single-select form ('default' kept as explicit state)
    # Vendor baseline for THIS loader/vendor pair: what the card shows
    # pre-selected when the user hasn't picked anything (and what the start
    # script bakes then — perf_entries resolves the same way).
    pdef = getattr(loader, 'perf_defaults', {}) or {}
    _vis_ids = [p['id'] for p in visible]
    defaults = [i for i in (pdef.get(vendor) or []) if i in _vis_ids]
    # Vendor support matrix for THIS loader — the same MAIN_GPU_SUPPORT table
    # the backend installer cards' VendorChips light up from, so the service
    # card can show the full row (all vendors, compatibility marks) with this
    # service's own card lit. Loader keys that differ from installer slugs
    # map by hand; unknown loaders send {} and the FE skips the row.
    _slug = {'llama_cpp': 'llamacpp'}.get(
        SERVICES[service_key].get('loader') or 'vllm',
        SERVICES[service_key].get('loader') or 'vllm')
    try:
        from installer import MAIN_GPU_SUPPORT
        vsupport = MAIN_GPU_SUPPORT.get(_slug) or {}
    except Exception:
        vsupport = {}
    return jsonify({'success': True, 'vendor': vendor, 'vendors': vendors,
                    'vendor_support': vsupport,
                    'presets': visible,
                    'defaults': defaults,
                    'current': [str(x) for x in (raw or []) if str(x)]})


@app.route('/api/service/<service_key>/perf-preset', methods=['POST'])
def set_service_perf_preset(service_key):
    """Pick a service's perf preset (benchmark arm). The id must be in the
    vendor-applicable catalog; it merges into default_params and the next
    start's generated script bakes the flags/exports/config-fields in."""
    if service_key not in SERVICES:
        return jsonify({'success': False, 'message': 'Service not found'}), 404
    service = SERVICES[service_key]
    loader = get_loader(service.get('loader') or 'vllm')
    presets = getattr(loader, 'perf_presets', []) if loader else []
    if not presets:
        return jsonify({'success': False, 'message': 'This loader has no perf presets'}), 400
    data = request.get_json(silent=True) or {}
    # Ordered multi-select: 'presets' is the full new selection (load order).
    # 'preset' (single id) is still accepted for older clients/automation.
    if 'presets' in data:
        wanted = data.get('presets') or []
        if not isinstance(wanted, list):
            return jsonify({'success': False, 'message': 'presets must be a list'}), 400
    else:
        one = str(data.get('preset') or '')
        wanted = [] if one in ('', 'default') else [one]
    ids = [str(x) for x in wanted if str(x)]
    # 'default' is the explicit engine-only state: no arms, vendor baseline
    # suppressed. It cannot be mixed with arms (an empty explicit list means
    # the same baseline as no selection, so clearing stays []).
    if 'default' in ids and len(ids) > 1:
        return jsonify({'success': False, 'message': "'default' cannot be combined with other arms"}), 400
    if len(set(ids)) != len(ids):
        return jsonify({'success': False, 'message': 'duplicate presets'}), 400
    vendor = _service_gpu_vendor(service_key)
    # Every arm is selectable on any machine (benchmark everything, everywhere);
    # arms the current card's vendor can't run are skipped at bake time and
    # never appear in the benchmark's resolved-flags stamp.
    allowed = [p['id'] for p in presets] + ['default']
    bad = [x for x in ids if x not in allowed]
    if bad:
        return jsonify({'success': False, 'message': f"unknown/inapplicable preset(s): {', '.join(bad)} (allowed: {', '.join(allowed)})"}), 400
    default_params = service.get('default_params', {}) or {}
    default_params['perf_preset'] = ids
    SERVICES[service_key]['default_params'] = default_params
    save_services_config()
    return jsonify({'success': True, 'message': 'Perf arms set in load order (applied at next start)', 'perf_presets': ids})

# Strata's card settings beyond context + KV: how much of the model lives in RAM
# instead of on the cards, and the engine's own mode switches. The keys below are
# exactly what loaders/strata.py::build_service reads; each numeric one is turned
# into a `--set name=value` pair in the container's STRATA_SET, because the image's
# entrypoint ignores the direct env spellings (it warns and drops
# RESIDENT_BUDGET_GIB / LAYER_SPLIT / KV_STREAMING / LOW_RAM). 0 or 'auto' means
# "let Strata decide", which is what the engine's own sizing rules want on a host
# where the free RAM changes between launches.
STRATA_NUMBER_PARAMS = {
    # name -> (min, max, engine flag)
    'ram_budget_gib': (1, 512, 'resident-budget-gib'),  # GiB of experts pinned in RAM
    'ram_keep_gib': (1, 128, 'ram-keep-gib'),           # GiB left free before the arena is used
    'kv_resident_cells': (1024, 1048576, 'kv-resident'),  # KV cells kept in VRAM
    'pool_workers': (1, 64, 'pool-workers'),            # CPU worker threads
    'vram_reserve_mib': (1, 16384, 'vram-reserve-mib'),  # VRAM held back for the desktop/driver
}
STRATA_SELECT_PARAMS = {
    'vision': ('on', 'off', 'gpu', 'cpu'),
    'drafting': ('auto', 'mtp', 'dflash2', 'off'),
    'tune': ('auto', 'quick', 'thorough', 'skip'),
}

@app.route('/api/service/<service_key>/strata-params', methods=['POST'])
def set_service_strata_params(service_key):
    """Merge a Strata service's card settings into its default_params.

    Nothing is applied to a running container — the container's config is baked
    as `-e` lines, and Start regenerates that script from default_params, so the
    next start picks these up. Only strata services; other loaders have their own
    endpoints. Numbers outside the range (or a non-number) are rejected with 400
    rather than clamped, so a typo can't silently shrink the RAM budget.
    """
    if service_key not in SERVICES:
        return jsonify({'success': False, 'message': 'Service not found'}), 404
    service = SERVICES[service_key]
    if service.get('loader') != 'strata':
        return jsonify({'success': False, 'message': 'Not a Strata service'}), 400

    data = request.get_json(silent=True) or {}
    default_params = service.get('default_params', {}) or {}
    changed = False

    for name, (lo, hi, _flag) in STRATA_NUMBER_PARAMS.items():
        if name not in data:
            continue
        raw = data[name]
        if raw in (None, '', 0, '0', 'auto'):
            default_params[name] = None  # 0 = let Strata size it
            changed = True
            continue
        try:
            val = int(raw)
        except (TypeError, ValueError):
            return jsonify({'success': False, 'message': f'{name} must be a number (0 = auto)'}), 400
        if not (lo <= val <= hi):
            return jsonify({'success': False, 'message': f'{name} out of range ({lo}-{hi}, or 0 for auto)'}), 400
        default_params[name] = val
        changed = True

    for name, allowed in STRATA_SELECT_PARAMS.items():
        if name not in data:
            continue
        val = str(data[name]).strip().lower()
        if val not in allowed:
            return jsonify({'success': False, 'message': f"{name} must be one of: {', '.join(allowed)}"}), 400
        default_params[name] = val
        changed = True

    # Per-card VRAM floors, aligned with the service's picked GPUs (up to 4).
    # The engine has ONE --vram-reserve-mib for every card, so each entry is
    # "keep at least this much free on card N"; the loader turns the smallest
    # into the flag and claims the difference on the others with the
    # strata_reserve_hold sidecar (the engine sizes its expert cache around the
    # VRAM actually free at load, so a pre-claimed block lands as extra floor).
    # An empty entry means "same as the base Keep-off-the-card value".
    if 'vram_reserve_cards' in data:
        raw = data['vram_reserve_cards']
        if raw in (None, '', []):
            default_params.pop('vram_reserve_cards', None)
            changed = True
        else:
            if not isinstance(raw, list) or len(raw) > 4:
                return jsonify({'success': False, 'message': 'vram_reserve_cards needs a list of up to 4 entries'}), 400
            vals = []
            for i, item in enumerate(raw):
                if item in (None, '', 'auto'):
                    vals.append(None)
                    continue
                try:
                    v = int(item)
                except (TypeError, ValueError):
                    return jsonify({'success': False, 'message': f'card {i} reserve must be a number (1-16384, empty = base value)'}), 400
                if not (1 <= v <= 16384):
                    return jsonify({'success': False, 'message': f'card {i} reserve out of range (1-16384)'}), 400
                vals.append(v)
            default_params['vram_reserve_cards'] = vals
            changed = True

    if 'parallel' in data:
        raw = data['parallel']
        if raw in (None, '', 0, '0', 'auto'):
            default_params['parallel'] = 'auto'
        else:
            try:
                val = int(raw)
            except (TypeError, ValueError):
                return jsonify({'success': False, 'message': "parallel must be 'auto' or a number"}), 400
            if not (1 <= val <= 8):
                return jsonify({'success': False, 'message': 'parallel out of range (1-8)'}), 400
            default_params['parallel'] = val
        changed = True

    if changed:
        SERVICES[service_key]['default_params'] = default_params
        save_services_config()

    return jsonify({'success': True, 'message': 'Strata settings saved (they apply on the next start)',
                    'params': {k: default_params.get(k) for k in
                               list(STRATA_NUMBER_PARAMS) + list(STRATA_SELECT_PARAMS)
                               + ['parallel', 'vram_reserve_cards']}})

def _radiance_model_entry(model):
    """Map a Radiance model display name to its catalog entry (installer.RADIANCE_MODELS).

    Radiance services store the catalog display name (e.g. 'Qwen3.8-27B IQ4R-L
    (IQR-V4)') as the service's model, not an HF repo id — the catalog entry
    carries the repo (for the architecture config), the .rad file (for the real
    loaded size) and the model's KV cache dtype.
    """
    try:
        from installer import RADIANCE_MODELS
    except Exception:
        return None
    return RADIANCE_MODELS.get(model)

def _radiance_rad_size_gb(entry):
    """Size in GiB of the .rad container radiance actually loads: the local
    file first (quantized container = what lands in VRAM), then the catalog's
    size string, then the HF API. Returns 0.0 when unknown."""
    if not entry:
        return 0.0
    local = Path.home() / 'radiance' / 'models' / entry.get('file', '')
    try:
        if local.is_file():
            return local.stat().st_size / 1024**3
    except OSError:
        pass
    m = re.search(r'([\d.]+)\s*(GiB|GB|TiB)', str(entry.get('size', '')))
    if m:
        gb = float(m.group(1))
        return gb * 1024 if m.group(2) == 'TiB' else gb
    try:
        url = f'https://huggingface.co/api/models/{entry["repo"]}?files=true'
        req = urllib.request.Request(url, headers={'User-Agent': 'vllm-model-manager'})
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.load(resp)
        for f in data.get('siblings', []):
            if f.get('rfilename') == entry.get('file'):
                return f.get('size', 0) / 1024**3
    except Exception:
        pass
    return 0.0

def _model_native_window(model, service):
    """The model's native context window (position embeddings), or None.

    build_service() call sites pass this into loader params so vLLM/llama.cpp
    can bake the right YaRN factor into the start script when the card's
    context sits above the native window. Same config lookups the estimate
    endpoint already uses (GGUF metadata for GGUF-served backends, HF config
    otherwise)."""
    try:
        cfg = None
        loader = (service or {}).get('loader')
        if (loader in ('lmstudio', 'llama_cpp')) or (model and str(model).endswith('.gguf')):
            cfg = _get_gguf_config(model, service)
        if not cfg:
            cfg = _get_model_config(model) if model else None
        if not cfg:
            return None
        mp = cfg.get('max_position_embeddings') or (cfg.get('text_config') or {}).get('max_position_embeddings')
        return int(mp) if mp else None
    except Exception:
        return None


@app.route('/api/vllm/estimate-max-context', methods=['POST'])
def estimate_max_context():
    """Estimate the max context length for a vLLM model based on its architecture
    and the GPU's VRAM. Returns the estimated max_model_len that will fit."""
    data = request.get_json(silent=True) or {}
    model = data.get('model')  # e.g., "cyankiwi/Qwen3.5-9B-AWQ-4bit"
    gpu_index = data.get('gpu_index', 0)
    # 'or', not a default arg: the frontend can send an explicit null when the
    # service has no %VRAM saved, and None slipped straight into the math
    # (float * None) as a 500.
    gpu_mem_util = data.get('gpu_memory_utilization') or 0.97
    kv_cache_dtype = data.get('kv_cache_dtype', 'fp8')

    if not model:
        return jsonify({'success': False, 'message': 'model is required'}), 400

    # 1. Get the model's config — GGUF (LM Studio / llama.cpp) first, then HF config.json.
    # GGUF models store their architecture + RoPE scaling in the file header, not in a
    # config.json, so we read the GGUF metadata directly for those backends.
    service = SERVICES.get(data.get('service_key') or '')
    # Path bound for the request-supplied 'model' (one guard, here, for every
    # file touch below): it reaches _find_gguf_file/_get_gguf_config, which
    # Path()-stat it directly, and GGUF cards carry it as a real path. Bare
    # ids/names can't traverse; '..' is rejected outright; an absolute or
    # '~' path must sit under a scanned model root or be this card's own
    # saved model/model_path (the picker saves exactly that).
    model = str(model)
    if len(model) > 1024 or '..' in Path(model).parts:
        return jsonify({'success': False,
                        'message': 'invalid model: no path traversal allowed'}), 400
    if model[:1] in ('/', '~'):
        roots = set(MODEL_SCAN_ROOTS) | set(_model_scan_known_dirs())
        mnorm = os.path.normpath(os.path.expanduser(model))
        if not any(mnorm == r or mnorm.startswith(r + os.sep) for r in roots) \
                and model not in ((service or {}).get('model'),
                                  (service or {}).get('model_path')):
            return jsonify({'success': False,
                            'message': 'invalid model: path must live under a '
                                       'scanned model root'}), 400
    is_radiance = bool(service) and service.get('loader') == 'radiance'
    is_vllm = bool(service) and service.get('loader') == 'vllm'
    is_paiton = bool(service) and service.get('loader') == 'paiton'
    is_llama_cpp = bool(service) and service.get('loader') == 'llama_cpp'
    radiance_entry = _radiance_model_entry(model) if is_radiance else None
    config = None
    is_gguf = bool(service) and (
        service.get('loader') in ('lmstudio', 'llama_cpp')
        or (model and model.endswith('.gguf'))
        or (service.get('full_name') and service.get('full_name').endswith('.gguf'))
    )
    if is_radiance:
        # Radiance: the service's model is a catalog display name. The HF
        # repos ship only the quantized .rad container (no config.json), but
        # the container embeds the model's full HF config in its metadata —
        # parse it directly (architecture, native window, RoPE params); the
        # catalog's HF repo is the fallback. The loaded size is the local
        # .rad container's (the quantized weights radiance actually pins in
        # VRAM — not the repo's unquantized checkpoints).
        if radiance_entry:
            from loaders.radiance import parse_radiance_config
            rad_file = Path.home() / 'radiance' / 'models' / radiance_entry.get('file', '')
            config = parse_radiance_config(str(rad_file))
            if not config and radiance_entry.get('repo'):
                config = _get_model_config(radiance_entry['repo'])
        # KV dtype is a per-model catalog choice (i8 for the IQR/W8A8 family,
        # fp8 for MXFP4) — the card's fp8/fp4 toggle doesn't apply.
        kv_cache_dtype = (radiance_entry or {}).get('kv_cache') or kv_cache_dtype
    elif is_gguf:
        config = _get_gguf_config(model, service)
        # The service's PERSISTED KV quant is what the engine runs with on the
        # next start — budget against it, not the value the card echoes.
        # llama.cpp persists its --cache-type-k/v type directly (f16 = engine
        # default, full precision; q8_0/q5_0/q4_0 shrink the KV ~2x/2.5x/6x
        # for a bigger context). LM Studio's 'auto' = the engine default
        # (f16 KV, 2 bytes/elem), NOT fp8 — budgeting it as fp8 would promise
        # ~2x the real context.
        _dp = (service or {}).get('default_params') or {}
        _lt = str(_dp.get('kv_cache_type') or '').lower()
        if _lt in ('f16', 'bf16', 'q8_0', 'q5_0', 'q4_0', 'q5_1', 'q4_1'):
            kv_cache_dtype = _lt
        else:
            _qq = str(_dp.get('kv_cache_quant') or 'auto').lower()
            kv_cache_dtype = {'q8_0': 'fp8', 'q4_0': 'fp4'}.get(_qq, 'fp16')
    if not config and not is_radiance:
        config = _get_model_config(model)
    if not config and not is_radiance:
        # Fallback for Paiton models (display names, not HF repo names)
        # Use a default estimate based on the model size
        model_size_gb = _get_model_size_gb(model)
        if model_size_gb == 0:
            return jsonify({'success': False, 'message': 'Could not find model config'}), 404
        # Default: assume 32 layers, 8 KV heads, 128 head_dim (typical for 9B-27B models)
        kv_per_token = 2 * 8 * 128 * 32 * 1  # fp8
    else:
        # 2. Calculate KV cache per token (heuristic when the config is unknown)
        kv_per_token = _calc_kv_per_token(config, kv_cache_dtype) if config else 2 * 8 * 128 * 32 * 1
        # 3. Get the model's size (from local cache or HF API)
        if is_radiance:
            model_size_gb = _radiance_rad_size_gb(radiance_entry)
        elif is_gguf:
            # The GGUF is what's actually loaded — use its real file size
            # (more accurate than the HF-cache / 8GB fallback, and it skips
            # the generic path's HF-API round-trip with a raw filename).
            gguf_path = _find_gguf_file(model, service)
            if gguf_path and gguf_path.exists():
                model_size_gb = gguf_path.stat().st_size / 1024**3
            else:
                model_size_gb = _get_model_size_gb(model)
        else:
            model_size_gb = _get_model_size_gb(model)
        if is_radiance and model_size_gb <= 0:
            return jsonify({'success': False, 'message': 'Could not find radiance model size (.rad not downloaded, no catalog/HF fallback)'}), 404

    # 4. Get the GPU's total VRAM — radiance and vLLM may span several cards,
    # and Paiton tracks the selection the same way (one card per server — its
    # options list every card, not just the selected one), so track them per
    # card (the card sends them; the service's saved gpus backstop). LM
    # Studio's layer split POOLS VRAM across the selected cards, so its
    # budget is their sum (unlike vLLM's min-of-ranks). Other backends use
    # one card.
    if is_radiance or is_vllm or is_paiton or is_gguf:
        cards = [int(g) for g in (data.get('gpus') or ((service or {}).get('default_params') or {}).get('gpus') or [gpu_index])]
    else:
        cards = [int(gpu_index)]
    vram_gb_by_card = {g: _get_gpu_vram_gb(g) for g in cards}
    # The budget is the card's FULL VRAM (times the service's %VRAM claim),
    # never "what is free right now". A free-VRAM clamp made the sliders
    # un-settable while another model sat on the card (radiance mid-teardown,
    # Strata, ComfyUI): the ceiling dropped to the leftovers, so tuning this
    # service's VRAM/context required unloading everything else first. What
    # is free for a next start is still measured (free_start_gb_by_card) and
    # reported so the card can WARN in amber when the current settings
    # wouldn't fit at start — the start path and the engine stay the
    # enforcement (vLLM refuses to reserve what isn't there, llama.cpp gets
    # _llama_cpp_context_guard's advice). A probe failure (no usage value
    # for a card) just omits that card from the advisory.
    # The driver/OS baseline that sits on EVERY ROCm card (~1 GiB — amdgpu
    # state, surfaces, kernel). It is not a competitor for a new launch:
    # counting it as occupancy made the advertised numbers rattle ~1 GB with
    # the driver's transient state.
    DRIVER_BASELINE_GB = 1.2
    free_start_gb_by_card: dict = {}
    try:
        # get_gpu_info() reports memory_used / memory_total in MB (both
        # vendor paths).
        gpus_now = get_gpu_info() or []
        used_by_card = {int(g['index']): (g.get('memory_used') or 0) / 1024 for g in gpus_now}
        total_by_card = {int(g['index']): (g.get('memory_total') or 0) / 1024 for g in gpus_now}
    except Exception:
        used_by_card, total_by_card = {}, {}
    running_gpus = set()
    sk = data.get('service_key')
    if sk and sk in SERVICES and used_by_card:
        try:
            if check_service_status(sk, force=True).get('status') == 'running':
                running_gpus = {int(g) for g in ((SERVICES[sk].get('default_params') or {}).get('gpus') or [])}
        except Exception:
            running_gpus = set()
    if used_by_card:
        for g in cards:
            if g in used_by_card and g not in running_gpus:
                # Third-party occupancy (above the driver baseline) only —
                # this service's OWN occupancy frees on the next restart, so
                # it doesn't shrink the space a start would get.
                real_used = max(0.0, used_by_card[g] - DRIVER_BASELINE_GB)
                free_start_gb_by_card[g] = max(
                    0.0, total_by_card.get(g, vram_gb_by_card[g]) - real_used)
    total_vram_gb = sum(vram_gb_by_card.values())

    # 4b. Effective %VRAM / context / KV budget for the estimate. The
    # service's persisted default_params are the source of truth — the
    # generated script/yaml only reflects the LAST start, so a %VRAM or
    # context the user just saved on the card would be hidden behind the
    # stale baked flag (the card's slider would snap back to the old value
    # and the context estimate would budget against it). The script is the
    # fallback for values dp doesn't model: hand-written scripts, and Paiton
    # launcher profiles that pin a --kv-cache-memory-bytes budget.
    service_key = data.get('service_key')
    kv_budget_bytes = None
    max_model_len_cap = None
    radiance_claim_mib = None
    radiance_max_num_seqs = 8
    overhead_floor_gb = overhead_frac = None  # radiance only (set below)
    dp = ((service or {}).get('default_params') or {})
    if service_key and service_key in SERVICES:
        if is_radiance:
            # Radiance's config lives in the generated radiance.yaml (the start
            # script just runs the container). The claimed VRAM
            # (memory.gpu-memory-mib) is what the estimate must budget against.
            start_script = SERVICES[service_key].get('start_script')
            if start_script:
                yaml_file = Path(start_script).parent / f'radiance_{service_key}.yaml'
                if yaml_file.exists():
                    ytext = yaml_file.read_text()
                    m = re.search(r'max-model-len:\s*(\d+)', ytext)
                    if m:
                        max_model_len_cap = int(m.group(1))
                    m = re.search(r'gpu-memory-mib:\s*(\d+)', ytext)
                    if m:
                        radiance_claim_mib = int(m.group(1))
                    m = re.search(r'max-num-seqs:\s*(\d+)', ytext)
                    if m:
                        radiance_max_num_seqs = int(m.group(1))
            # Persisted %VRAM: recompute the claim (the yaml may predate it) —
            # same math as the loader: one uniform claim, smallest card sets it.
            try:
                if dp.get('gpu_memory_utilization') is not None:
                    gmu = float(dp['gpu_memory_utilization'])
                    if 0 < gmu <= 1:
                        from loaders.radiance import _card_vram_mib
                        radiance_claim_mib = min(int(_card_vram_mib(g) * gmu) for g in cards)
            except (TypeError, ValueError):
                pass
            if dp.get('max_model_len') is not None:
                try:
                    max_model_len_cap = int(dp['max_model_len'])
                except (TypeError, ValueError):
                    pass
        else:
            script = None
            start_script = SERVICES[service_key].get('start_script')
            if start_script and os.path.exists(start_script):
                with open(start_script) as f:
                    script = f.read()
            # Pinned KV budget (Paiton launcher profiles) — dp doesn't model
            # it, so the script is the only source.
            if script:
                m = re.search(r'--kv-cache-memory-bytes\s+(\d+)', script)
                if m:
                    kv_budget_bytes = int(m.group(1))
            # %VRAM: the persisted card setting is authoritative — the request
            # echoes it, and the script only reflects the last start (the path
            # can also be stale before a regen, so never gate on it).
            if dp.get('gpu_memory_utilization') is not None:
                try:
                    gpu_mem_util = float(dp['gpu_memory_utilization'])
                except (TypeError, ValueError):
                    pass
            elif script:
                m = re.search(r'--gpu-memory-utilization\s+([\d.]+)', script)
                if m:
                    gpu_mem_util = float(m.group(1))
            # Context cap: persisted setting wins, script fallback.
            if dp.get('max_model_len') is not None:
                try:
                    max_model_len_cap = int(dp['max_model_len'])
                except (TypeError, ValueError):
                    pass
            elif script:
                m = re.search(r'--max-model-len\s+(\d+)', script)
                if m:
                    max_model_len_cap = int(m.group(1))

    # 5. Calculate max context
    tp_used = None
    tp_options = []
    bottleneck_gpu = None
    if is_radiance:
        # Radiance claims the SAME VRAM on every selected card (one
        # memory.gpu-memory-mib value), and `tp: N` splits the weights (1/N per
        # rank) and the KV cache (1/N per rank). So the context that fits is
        # the bottleneck card's headroom — never the sum of the cards.
        #   tp=1: the model is placed on one card (the planner picks; we take
        #         the one with the most headroom) and its KV lives there.
        #   tp>1: every rank's card needs weights/tp plus its KV slice.
        # 'auto' (default) evaluates every valid tp and reports the best.
        claim_gb = {}
        if radiance_claim_mib:
            # The generated yaml already pins the claim — budget against it
            # (it's uniform per card, clamped to what the card actually has).
            for g in cards:
                claim_gb[g] = min(radiance_claim_mib, int(vram_gb_by_card[g] * 1024)) / 1024
        else:
            # One UNIFORM claim on every card, set by the SMALLEST: radiance's
            # memory.gpu-memory-mib is a single value and the loader applies
            # the fraction per card and takes the minimum. Claiming each card's
            # own share would let the estimate promise what the small card
            # cannot hold (the big card's headroom is unreachable once the
            # claim is uniform).
            min_vram_gb = min(vram_gb_by_card.values())
            claim_gb = {g: min_vram_gb * gpu_mem_util for g in cards}
        text_cfg = (config or {}).get('text_config') or {}
        attn_heads = text_cfg.get('num_attention_heads')
        kv_heads = text_cfg.get('num_key_value_heads')
        tp_choice = str(data.get('tp') or 'auto').strip().lower()
        from loaders.radiance import (claim_fit_tokens, OVERHEAD_FLOOR_GB,
                                      OVERHEAD_FRAC, KV_FIXED_PER_SEQ_GB)
        overhead_floor_gb, overhead_frac = OVERHEAD_FLOOR_GB, OVERHEAD_FRAC
        kv_fixed_gb = KV_FIXED_PER_SEQ_GB * radiance_max_num_seqs

        def _radiance_tp_fit(tp):
            if not (1 <= tp <= len(cards)):
                return None
            # Attention/KV heads must divide evenly across the ranks.
            if attn_heads and int(attn_heads) % tp:
                return None
            if kv_heads and int(kv_heads) % tp:
                return None
            per = []
            best_toks, best_gpu = None, None
            for g in (cards if tp == 1 else cards[:tp]):
                c = claim_gb[g]
                # Per-rank costs before any KV token (calibrated against the
                # engine's startup reports — see loaders.radiance): fixed
                # overhead (floor + fraction of the claim) plus the per-
                # sequence linear/conv state.
                ovh = max(OVERHEAD_FLOOR_GB, c * OVERHEAD_FRAC)
                headroom = (c
                            - (w := (model_size_gb / tp if tp > 1 else model_size_gb))
                            - ovh - kv_fixed_gb)
                toks = claim_fit_tokens(c, model_size_gb, kv_per_token,
                                        tp, radiance_max_num_seqs)
                if headroom <= 0:
                    if tp > 1:
                        return None  # a rank's card can't hold its slice
                    # tp=1: this card can't hold the model — but it still
                    # counts in the uniform claim, so list it (0 tokens).
                    per.append({'gpu': g, 'vram_gb': round(vram_gb_by_card[g], 1),
                                'claim_gb': round(c, 1), 'headroom_gb': 0.0, 'tokens': 0,
                                'ovh_gb': round(ovh, 2), 'kv_fixed_gb': round(kv_fixed_gb, 2)})
                    continue
                per.append({'gpu': g, 'vram_gb': round(vram_gb_by_card[g], 1),
                            'claim_gb': round(c, 1),
                            'headroom_gb': round(headroom, 2), 'tokens': toks,
                            'ovh_gb': round(ovh, 2), 'kv_fixed_gb': round(kv_fixed_gb, 2)})
                if tp == 1 and (best_toks is None or toks > best_toks):
                    best_toks, best_gpu = toks, g
            if tp > 1:
                bottleneck = min(per, key=lambda p: p['tokens'])
                return {'tp': tp, 'tokens': bottleneck['tokens'],
                        'bottleneck_gpu': bottleneck['gpu'], 'per_gpu': per}
            if best_toks is None:
                return None
            return {'tp': 1, 'tokens': best_toks,
                    'bottleneck_gpu': best_gpu, 'per_gpu': per}

        all_tps = list(range(1, len(cards) + 1))
        want = [int(tp_choice)] if (tp_choice.isdigit() and int(tp_choice) >= 1) else all_tps
        tp_options = [fit for fit in
                      (_radiance_tp_fit(tp) for tp in want) if fit]
        if not tp_options and want != all_tps:
            # The explicit tp doesn't work on these cards (head divisibility
            # or no room) — report the options that do, not "no context".
            tp_options = [fit for fit in
                          (_radiance_tp_fit(tp) for tp in all_tps) if fit]
        tp_options.sort(key=lambda f: -f['tokens'])
        if tp_options:
            best = tp_options[0]
            tp_used, bottleneck_gpu = best['tp'], best['bottleneck_gpu']
            max_context = best['tokens']
            available_vram_gb = sum(p['headroom_gb'] for p in best['per_gpu'])
            overhead_gb = sum(p['ovh_gb'] + p['kv_fixed_gb'] for p in best['per_gpu'])
        else:
            # No tp fits (model larger than any card's claim) — report the
            # floor; the card shows the numbers so the cause is visible.
            tp_used = 1
            max_context = 2048
            available_vram_gb = 0.0
            min_claim = min(claim_gb.values())
            overhead_gb = (max(OVERHEAD_FLOOR_GB, min_claim * OVERHEAD_FRAC)
                           + kv_fixed_gb)
    elif is_vllm:
        # vLLM shards the weights (1/tp per rank) and the KV cache (kv_heads/tp
        # per rank) across the FIRST `tp` of the selected cards, and sizes the
        # scheduler's KV pool from the rank with the LEAST free memory — so
        # the claim that matters is one UNIFORM value set by the SMALLEST rank
        # card (never the big card's share, never the sum — the big card's
        # headroom is unreachable once the pool is pinned to the minimum).
        # tp=1 runs on the FIRST selected card only; the rest sit idle.
        # Every valid tp is reported (the card shows the comparison so a split
        # that makes things worse than one card is visible); the sliders
        # budget against the SAVED split — what the next start bakes into
        # --tensor-parallel-size.
        from loaders.vllm import (vllm_claim_fit_tokens, vllm_gdn_state_bytes_per_seq,
                                  VLLM_MAMBA_STATE_COPIES, VLLM_OVERHEAD_FLOOR_GB,
                                  VLLM_OVERHEAD_FRAC)
        overhead_floor_gb, overhead_frac = VLLM_OVERHEAD_FLOOR_GB, VLLM_OVERHEAD_FRAC
        vllm_cfg = (config or {})
        text_cfg = vllm_cfg.get('text_config') or vllm_cfg
        attn_heads = text_cfg.get('num_attention_heads')
        kv_heads = text_cfg.get('num_key_value_heads')
        tp_choice = str(data.get('tp') or dp.get('tensor_parallel_size') or 'auto').strip().lower()

        def _vllm_tp_fit(tp):
            if not (1 <= tp <= len(cards)):
                return None
            # Attention/KV heads must divide evenly across the ranks.
            if attn_heads and int(attn_heads) % tp:
                return None
            if kv_heads and int(kv_heads) % tp:
                return None
            rank_cards = cards[:tp]  # vLLM's ranks are the first tp cards
            claim = min(vram_gb_by_card[g] for g in rank_cards) * gpu_mem_util
            ovh = max(overhead_floor_gb, claim * overhead_frac)
            # Hybrid GDN models: each sequence's linear-attention state is
            # charged to the same GPU budget — a fixed per-rank cost (not
            # per-token), out of the headroom before the token math.
            kv_fixed = (vllm_gdn_state_bytes_per_seq(vllm_cfg, tp)
                        * VLLM_MAMBA_STATE_COPIES / 1024**3)
            headroom = (claim - (model_size_gb / tp if tp > 1 else model_size_gb)
                        - ovh - kv_fixed)
            toks = vllm_claim_fit_tokens(claim, model_size_gb, kv_per_token, tp,
                                         fixed_kv_gb=kv_fixed)
            per = [{'gpu': g, 'vram_gb': round(vram_gb_by_card[g], 1),
                    'claim_gb': round(claim, 1), 'headroom_gb': round(max(0.0, headroom), 2),
                    'tokens': toks, 'ovh_gb': round(ovh, 2),
                    'kv_fixed_gb': round(kv_fixed, 3)}
                   for g in rank_cards]
            # Ranks report the same token count (uniform claim), so the
            # bottleneck is the smallest card — it sets the claim itself.
            bottleneck = per[0] if tp == 1 else min(
                per, key=lambda p: (p['tokens'], p['vram_gb']))
            return {'tp': tp, 'tokens': bottleneck['tokens'],
                    'bottleneck_gpu': bottleneck['gpu'], 'per_gpu': per}

        all_tps = list(range(1, len(cards) + 1))
        tp_options = [fit for fit in (_vllm_tp_fit(tp) for tp in all_tps) if fit]
        tp_options.sort(key=lambda f: -f['tokens'])
        saved_tp = int(tp_choice) if tp_choice.isdigit() else None
        tp_used = (saved_tp if (saved_tp and any(o['tp'] == saved_tp for o in tp_options))
                   else (tp_options[0]['tp'] if tp_options else 1))
        if tp_options:
            chosen = next((o for o in tp_options if o['tp'] == tp_used), tp_options[0])
            bottleneck_gpu = chosen['bottleneck_gpu']
            max_context = chosen['tokens']
            available_vram_gb = sum(p['headroom_gb'] for p in chosen['per_gpu'])
            overhead_gb = sum(p['ovh_gb'] + p['kv_fixed_gb'] for p in chosen['per_gpu'])
        else:
            # No tp fits (model larger than any card's claim) — report the
            # floor; the card shows the numbers so the cause is visible.
            tp_used = 1
            max_context = 2048
            available_vram_gb = 0.0
            overhead_gb = overhead_floor_gb
    elif is_paiton:
        # Paiton = vLLM + the AMD kernel plugin, so the same per-card overhead
        # model + hybrid GDN state apply — but ONE card per server: the
        # launcher's --devices takes a single GPU (and the release is R9700 —
        # --list-gpus marks the RX 9070 "not supported by this release"). No
        # catalog model splits cards (Paiton's only multi-GPU release is
        # Qwen3.8 Flash Next, TP2 on two R9700s), so there are no tp options:
        # every machine card is its own tp=1 fit, reported side by side so the
        # readout shows which card the model runs on — and that a card it
        # doesn't fit reports 0.
        from loaders.vllm import (vllm_claim_fit_tokens, vllm_gdn_state_bytes_per_seq,
                                  VLLM_MAMBA_STATE_COPIES, VLLM_OVERHEAD_FLOOR_GB,
                                  VLLM_OVERHEAD_FRAC)
        from loaders.paiton import PAITON_MODELS
        overhead_floor_gb, overhead_frac = VLLM_OVERHEAD_FLOOR_GB, VLLM_OVERHEAD_FRAC
        # Release-profile context ceiling: the profiles pin their own KV
        # budgets per mode (MXFP4 long mode is the one-request profile — its
        # fp8 pool holds 231,067 tokens, 220,000 is the largest tested;
        # 3-bit long+vision: 245,000). VRAM fit beyond the profile's tested
        # ceiling is not servable, so the profile caps the fit.
        paiton_entry = PAITON_MODELS.get(model)
        profile_max = paiton_entry.get('context_max') if paiton_entry else None
        gdn_fixed = (vllm_gdn_state_bytes_per_seq(config, 1)
                     * VLLM_MAMBA_STATE_COPIES / 1024**3) if config else 0.0
        all_cards = sorted({g['index'] for g in get_gpu_info()} | set(cards))

        def _paiton_card_fit(g):
            vram = vram_gb_by_card.get(g) or _get_gpu_vram_gb(g)
            claim = vram * gpu_mem_util
            ovh = max(overhead_floor_gb, claim * overhead_frac)
            headroom = claim - model_size_gb - ovh - gdn_fixed
            toks = vllm_claim_fit_tokens(claim, model_size_gb, kv_per_token, 1,
                                         fixed_kv_gb=gdn_fixed)
            if kv_budget_bytes:  # profile-pinned KV budget (3-bit long)
                toks = min(toks, int(kv_budget_bytes / kv_per_token))
            if profile_max:      # release profile's tested context ceiling
                toks = min(toks, int(profile_max))
            return {'tp': 1, 'tokens': toks, 'bottleneck_gpu': g,
                    'per_gpu': [{'gpu': g, 'vram_gb': round(vram, 1),
                                 'claim_gb': round(claim, 1),
                                 'headroom_gb': round(max(0.0, headroom), 2),
                                 'tokens': toks, 'ovh_gb': round(ovh, 2),
                                 'kv_fixed_gb': round(gdn_fixed, 3)}]}

        tp_options = [_paiton_card_fit(g) for g in all_cards]
        tp_options.sort(key=lambda f: -f['tokens'])
        tp_used = 1
        if not tp_options:
            bottleneck_gpu = None
            max_context = 2048
            available_vram_gb = 0.0
            overhead_gb = overhead_floor_gb
        else:
            # The answer is the SELECTED card's fit — that's the card the next
            # start runs on (--devices); the other cards ride along as the
            # comparison (a card the model doesn't fit shows 0K there).
            chosen = next((o for o in tp_options if o['bottleneck_gpu'] == cards[0]), None)
            ref = chosen or tp_options[0]
            bottleneck_gpu = ref['bottleneck_gpu']
            max_context = ref['tokens']
            available_vram_gb = sum(p['headroom_gb'] for p in ref['per_gpu'])
            overhead_gb = sum(p['ovh_gb'] + p['kv_fixed_gb'] for p in ref['per_gpu'])
    elif kv_budget_bytes:
        # The service pins an explicit KV cache budget — that's the exact answer.
        available_vram_gb = kv_budget_bytes / 1024**3
        max_context = int(kv_budget_bytes / kv_per_token)
        overhead_gb = 0.0  # the pinned budget already includes everything
    else:
        # Available VRAM for KV cache = Total * util - model_size - overhead
        # Overhead: ~2GB (driver context, activations, draft model) — the old
        # 30%-of-VRAM assumption was too pessimistic for big models on big cards
        # (it drove the estimate to the 2048 minimum on a 32GB card).
        overhead_gb = max(2.0, total_vram_gb * 0.05)
        available_vram_gb = total_vram_gb * gpu_mem_util - model_size_gb - overhead_gb
        if available_vram_gb < 0:
            available_vram_gb = 0
        max_context = int(available_vram_gb * 1024**3 / kv_per_token)

    # Round down to a multiple of 1024
    max_context = (max_context // 1024) * 1024
    # Cap: the model's *effective* window (native window * RoPE factor when the
    # model has RoPE scaling / YaRN, else the native window), the service's
    # --max-model-len, and 262144 as a fallback when the window is unknown.
    rope = _get_rope_scaling(config)
    max_pos = (config or {}).get('max_position_embeddings') or (config or {}).get('text_config', {}).get('max_position_embeddings')
    effective_window = (rope['effective_max_window'] if rope and rope.get('effective_max_window') else max_pos)
    caps = []
    # Which loaders can stretch past the native window at serve time by
    # applying YaRN automatically when the chosen context exceeds it:
    # radiance (rope-scaling yaml line), vLLM/Paiton-family (--rope-scaling
    # JSON), llama.cpp (--rope-scaling yarn). LM Studio and Strata expose no
    # rope knob, so their cards stay capped at the native window.
    yarn_extendable = is_radiance or is_vllm or is_llama_cpp
    if is_radiance:
        # Radiance can stretch past the native window at serve time (static
        # YaRN, rope-scaling), and its stored max-model-len is a serving
        # choice, not a hardware bound — so the estimate reports what the
        # VRAM can actually hold, up to the engine's 1M ceiling. The card
        # shows the native window and the YaRN factor needed to reach further.
        caps.append(1048576)
    elif yarn_extendable:
        # vLLM / llama.cpp bake the YaRN flag in at start (the manager passes
        # the model's native window into build_service), so the slider may go
        # past the native window whenever VRAM holds. Guarded at 4x native —
        # past that the long-range degradation of static YaRN gets real — and
        # at the 1M engine ceiling.
        base_window = int(effective_window or max_pos or 0)
        caps.append(min(4 * base_window, 1048576) if base_window else 262144)
    elif effective_window:
        caps.append(int(effective_window))
    else:
        caps.append(262144)
    if max_model_len_cap and not is_radiance and not is_vllm and not is_paiton and not is_llama_cpp:
        caps.append(max_model_len_cap)
    # (vLLM / Paiton / llama.cpp, like radiance: the stored max-model-len is
    # the slider's POSITION, not its ceiling — when the card/VRAM/KV-quant
    # selection changes, the slider max must track what the new VRAM holds,
    # and the % input must be able to reach it. Capping at the saved value
    # would freeze the slider in place. Paiton's real ceiling is the release
    # profile's tested context, already applied in the fit.)
    max_context = max(2048, min(max_context, min(caps)))

    return jsonify({
        'success': True,
        'max_context': max_context,
        # Radiance: which tp achieves max_context, its bottleneck card, and
        # every valid tp option (the card shows the comparison so a split
        # that makes things worse is visible). Non-radiance: null.
        'tp': tp_used,
        'bottleneck_gpu': bottleneck_gpu,
        'tp_options': tp_options,
        'kv_per_token_bytes': kv_per_token,
        'model_size_gb': round(model_size_gb, 1),
        'total_vram_gb': round(total_vram_gb, 1),
        # What a start right NOW would get per card (total minus other
        # models' occupancy; this service's own occupancy excluded). Advisory
        # only — the estimate above is static (full card). Omitted when the
        # probe failed or the service itself runs on the card.
        'free_vram_gb_by_card': ({str(g): round(v, 1)
                                  for g, v in free_start_gb_by_card.items()}
                                 or None),
        'available_kv_gb': round(available_vram_gb, 2),
        # Effective values the frontend uses to tie the %VRAM and context
        # sliders together (pct <-> context is not linear: model size +
        # overhead are fixed offsets).
        'gpu_mem_util': gpu_mem_util,
        'overhead_gb': round(overhead_gb, 2),
        # Radiance: the per-rank overhead model (floor + fraction of the
        # claim, plus the per-sequence KV state in tp_options[].per_gpu) so
        # the frontend can re-derive the %VRAM <-> context tie at slider
        # claims other than the estimate's.
        'overhead_floor_gb': overhead_floor_gb,
        'overhead_frac': overhead_frac,
        # RoPE scaling / context-extension info: tells the frontend whether the
        # model can be pushed past its native window (and to what effective
        # window), so it can show the "push to 300-400K" capability.
        'rope_scaling': rope,
        # True when a context above the native window is servable: the loader
        # applies YaRN at start by itself (radiance/vLLM/llama.cpp). The card
        # pairs this with config.max_position_embeddings to label how far the
        # slider reaches and which factor a given position means.
        'yarn_extendable': yarn_extendable,
        'config': {
            'num_hidden_layers': (config or {}).get('num_hidden_layers') or (config or {}).get('text_config', {}).get('num_hidden_layers'),
            'num_key_value_heads': (config or {}).get('num_key_value_heads') or (config or {}).get('text_config', {}).get('num_key_value_heads'),
            'head_dim': (config or {}).get('head_dim') or (config or {}).get('text_config', {}).get('head_dim'),
            'max_position_embeddings': (config or {}).get('max_position_embeddings') or (config or {}).get('text_config', {}).get('max_position_embeddings'),
        },
    })

def _paiton_cache_dir(model):
    """Map a Paiton display name (e.g. 'Qwen3.8 27B (MXFP4)') to its model-cache dir."""
    paiton_cache = Path.home() / 'Desktop' / 'AI' / 'paiton-vllm-plugin' / 'model-cache'
    if not paiton_cache.exists():
        return None
    # Map display names to cache dirs
    paiton_map = {
        'qwen3.8 27b (mxfp4)': 'qwen38-mxfp4',
        'qwen3.8 27b (3-bit w3a4)': 'qwen38-nvfp4',
        'gpt-oss 20b': 'gpt-oss-20b',
        'minicpm5 2b': 'minicpm5-2b',
        'ornith 1.5 35b': 'ornith-1.5-35b',
        'qwen3-coder 30b': 'qwen3-coder-30b',
        'qwen3.8 neo coder max': 'qwen3.8-neo-coder-max',
    }
    model_lower = model.lower().strip()
    for display_name, cache_dir in paiton_map.items():
        if display_name in model_lower:
            cache_path = paiton_cache / cache_dir
            if cache_path.exists():
                return cache_path
    return None


def _get_model_config(model):
    """Get the model's config.json from local HF cache, the Paiton model cache,
    or the HF API."""
    # Check local HF cache
    hf_cache = Path.home() / '.cache' / 'huggingface' / 'hub'
    # Convert model name to cache dir name (e.g., "org/model" → "models--org--model")
    cache_dir = hf_cache / f'models--{model.replace("/", "--")}'
    if cache_dir.exists():
        # Find config.json in the snapshots
        for snapshot in cache_dir.glob('snapshots/*/config.json'):
            try:
                with open(snapshot) as f:
                    return json.load(f)
            except Exception:
                continue

    # Check Paiton model cache (display names like "Qwen3.8 27B (MXFP4)")
    paiton_dir = _paiton_cache_dir(model)
    if paiton_dir:
        try:
            with open(paiton_dir / 'config.json') as f:
                return json.load(f)
        except Exception:
            pass

    # Check HF API
    try:
        url = f'https://huggingface.co/{model}/raw/main/config.json'
        req = urllib.request.Request(url, headers={'User-Agent': 'vllm-model-manager'})
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.load(resp)
    except Exception:
        return None

def _find_gguf_file(model, service):
    """Locate a GGUF file for a model (LM Studio / llama.cpp backends).

    Uses the service's full_name (the actual .gguf filename) or the model
    string, then searches the LM Studio models directory.
    """
    service = service or {}
    candidates = [service.get('full_name'), model]
    lmstudio_dir = Path.home() / '.lmstudio' / 'models'
    for name in candidates:
        if not name:
            continue
        p = Path(name)
        if p.exists() and p.suffix == '.gguf':
            return p
        if name.endswith('.gguf'):
            for f in lmstudio_dir.rglob(name):
                if f.suffix == '.gguf':
                    return f
    return None

# Cache of parsed GGUF configs. GGUFReader on a 10GB+ file is SLOW (~7s
# solo, 40s+ when two parses run concurrently — the card double-fires the
# estimate on every service switch, so concurrent parses blew past the
# :3000 proxy's 30s timeout and 500'd the card's context estimate).
# The header only changes if the model is re-downloaded, so key on
# (path, mtime, size) and cache the parse.
_GGUF_CONFIG_CACHE: dict = {}
# Serializes the (slow) parse itself: the card double-fires the estimate on
# every switch, so without the lock two cold-cache requests would both parse
# the 10GB header concurrently (the 40s stall). With it, the second request
# waits out the first parse (~7s) and then hits the cache.
_GGUF_CONFIG_LOCK = threading.Lock()

def _get_gguf_config(model, service):
    """Read a GGUF file's metadata and return a synthetic HF-like config dict.

    Used for LM Studio / llama.cpp models where there is no config.json.
    The GGUF header stores the architecture name plus per-architecture
    metadata (context length, RoPE scaling, block count, ...). We map the
    fields we need onto the HF config shape so the existing _calc_kv_per_token
    and _get_rope_scaling helpers work unchanged. Returns None if the GGUF
    can't be found or read.
    """
    gguf_path = _find_gguf_file(model, service)
    if not gguf_path:
        return None
    try:
        st = gguf_path.stat()
        cache_key = (str(gguf_path),) + _stat_sig(st)
    except OSError:
        cache_key = None
    if cache_key is not None and cache_key in _GGUF_CONFIG_CACHE:
        return _GGUF_CONFIG_CACHE[cache_key]
    with _GGUF_CONFIG_LOCK:
        # Double-checked: another request may have finished the parse while
        # we waited for the lock.
        if cache_key is not None and cache_key in _GGUF_CONFIG_CACHE:
            return _GGUF_CONFIG_CACHE[cache_key]
        config = _parse_gguf_header(gguf_path)
        if cache_key is not None and config is not None:
            _GGUF_CONFIG_CACHE[cache_key] = config
        return config

def _parse_gguf_header(gguf_path):
    """Parse a GGUF header into the synthetic config dict — the slow part
    (GGUFReader memmaps the whole file). No caching here; _get_gguf_config
    owns that. Returns None on any read failure."""
    try:
        from gguf import GGUFReader, GGUFValueType
    except ImportError:
        return None
    try:
        r = GGUFReader(str(gguf_path))
    except Exception:
        return None

    def decode(key):
        f = r.get_field(key)
        if f is None:
            return None
        t = f.types[0]
        last = f.parts[-1]
        if t == GGUFValueType.STRING:
            return last.tobytes().decode('utf-8', 'replace')
        arr = last
        if arr.size == 1:
            return arr[0].item()
        return arr.tolist()

    arch = decode('general.architecture')
    if not arch:
        return None

    config = {}
    max_pos = decode(f'{arch}.context_length')
    if max_pos:
        config['max_position_embeddings'] = int(max_pos)

    # RoPE scaling / context extension (YaRN, linear, dynamic)
    rope_type = decode(f'{arch}.rope.scaling.type')
    rope_factor = decode(f'{arch}.rope.scaling.factor')
    if rope_type:
        config['rope_scaling'] = {
            'type': rope_type,
            'factor': float(rope_factor) if rope_factor else 1.0,
        }

    # Architecture params (GGUF field names -> HF config names)
    layer_map = {'block_count': 'num_hidden_layers', 'n_layer': 'num_hidden_layers'}
    for gguf_field, hf_field in layer_map.items():
        v = decode(f'{arch}.{gguf_field}')
        if v is not None:
            config[hf_field] = int(v)
            break
    embd = decode(f'{arch}.embedding_length') or decode(f'{arch}.n_embd')
    if embd:
        config['hidden_size'] = int(embd)
    # Attention head counts. llama.cpp writes these DOTTED —
    # '<arch>.attention.head_count' / '.head_count_kv'; the underscored
    # spelling never appears in a real GGUF, so these reads always missed and
    # _calc_kv_per_token silently guessed 8 KV heads x hidden/32 for EVERY
    # GGUF. 'n_head' / 'n_head_kv' is the legacy spelling of older archs.
    n_head = decode(f'{arch}.attention.head_count') or decode(f'{arch}.n_head')
    if n_head:
        config['num_attention_heads'] = int(n_head)
    n_head_kv = decode(f'{arch}.attention.head_count_kv') or decode(f'{arch}.n_head_kv')
    if n_head_kv:
        config['num_key_value_heads'] = int(n_head_kv)
    # head_dim is stored directly as the per-head K/V width. Guessing it as
    # hidden_size // num_heads is wrong whenever head_dim is decoupled from the
    # embedding width (Qwen3-family: 256 vs 5120/24 = 213), which inflates KV.
    head_dim = decode(f'{arch}.attention.key_length') or decode(f'{arch}.attention.value_length')
    if head_dim:
        config['head_dim'] = int(head_dim)
    # Hybrid attention (Qwen3-Next and friends): only every Nth layer keeps a
    # KV cache — the linear-attention layers cost nothing per token. Emit the
    # same layer_types shape the HF path already understands, so a 65-layer
    # hybrid is sized as ~17 caching layers instead of 65.
    interval = decode(f'{arch}.full_attention_interval')
    total_layers = int(config.get('num_hidden_layers') or 0)
    if interval and int(interval) > 1 and total_layers > 0:
        interval = int(interval)
        config['full_attention_interval'] = interval
        config['layer_types'] = ['full_attention' if i % interval == 0 else 'linear_attention'
                                 for i in range(total_layers)]

    return config

def _get_rope_scaling(config):
    """Extract RoPE-scaling / context-extension info from a model config.

    Returns a dict describing whether the model can be pushed past its native
    window (via YaRN / linear / dynamic RoPE scaling), and the effective max
    window (native window * factor). Returns None if the config has no
    rope_scaling block (model is capped at its native window).
    """
    if not config:
        return None
    # RoPE scaling lives at the top level for text-only models, or under
    # text_config for multimodal (vision) wrappers.
    scopes = [config]
    if isinstance(config.get('text_config'), dict):
        scopes.append(config['text_config'])
    for scope in scopes:
        rs = scope.get('rope_scaling')
        if rs:
            factor = rs.get('factor', 1.0) or 1.0
            rope_type = rs.get('type', 'unknown')
            max_pos = scope.get('max_position_embeddings')
            effective = int(max_pos * factor) if max_pos else None
            return {
                'type': rope_type,
                'factor': factor,
                'max_position_embeddings': max_pos,
                'effective_max_window': effective,
            }
    return None

def _calc_kv_per_token(config, kv_cache_dtype):
    """Calculate the KV cache size per token based on the model's architecture.
    
    For standard transformers: 2 * num_kv_heads * head_dim * num_layers * dtype_bytes
    For hybrid models (linear + full attention): only count full_attention layers
    """
    # Determine dtype bytes (4-bit KV cache = nvfp4/mxfp4, 0.5 bytes/elem)
    dtype_bytes = {
        'fp8': 1, 'auto': 1, 'fp16': 2, 'bf16': 2, 'float16': 2, 'bfloat16': 2,
        'fp4': 0.5,
        # Radiance KV cache dtypes: i8 (int8) is 1 byte/elem; i6r / i4r are
        # rotated int6 / int4 — 3/4 and 1/2 of i8's per-element cost.
        'i8': 1, 'i6r': 0.75, 'i4r': 0.5,
        # llama.cpp GGUF block quants for --cache-type-k/v: bytes per element
        # INCLUDING each block's scale/min overhead (Q8_0: 65B/64, Q5_0:
        # 26B/32, Q4_0: 10B/32, Q5_1: 28B/32, Q4_1: 12B/32).
        'q8_0': 1.125, 'q5_0': 0.8125, 'q4_0': 0.3125,
        'q5_1': 0.875, 'q4_1': 0.375,
    }.get(kv_cache_dtype, 2)

    # Get architecture params (handle nested text_config for multimodal models)
    text_config = config.get('text_config', config)
    num_layers = text_config.get('num_hidden_layers', 32)
    num_kv_heads = text_config.get('num_key_value_heads', 8)
    head_dim = text_config.get('head_dim', None)
    hidden_size = text_config.get('hidden_size', 4096)
    num_heads = text_config.get('num_attention_heads', 32)

    if head_dim is None:
        head_dim = hidden_size // num_heads

    # Check if this is a hybrid model (linear + full attention)
    layer_types = text_config.get('layer_types', None)
    if layer_types:
        # Only count full_attention layers for KV cache
        num_full_attn = sum(1 for lt in layer_types if lt == 'full_attention')
        if num_full_attn > 0:
            num_layers = num_full_attn

    # KV per token = 2 (K+V) * num_kv_heads * head_dim * num_layers * dtype_bytes
    kv_per_token = 2 * num_kv_heads * head_dim * num_layers * dtype_bytes
    return kv_per_token

def _get_model_size_gb(model):
    """Get the model's size in GB from local HF cache or estimate from HF API."""
    # Check local HF cache
    hf_cache = Path.home() / '.cache' / 'huggingface' / 'hub'
    cache_dir = hf_cache / f'models--{model.replace("/", "--")}'
    if cache_dir.exists():
        total = 0
        for root, dirs, files in os.walk(cache_dir):
            for f in files:
                if f.endswith(('.safetensors', '.bin', '.pt')):
                    total += os.path.getsize(os.path.join(root, f))
        if total > 0:
            return total / 1024**3

    # Estimate from HF API (sum of file sizes)
    try:
        url = f'https://huggingface.co/api/models/{model}?files=true'
        req = urllib.request.Request(url, headers={'User-Agent': 'vllm-model-manager'})
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.load(resp)
            total = 0
            for f in data.get('siblings', []):
                if f.get('rfilename', '').endswith(('.safetensors', '.bin', '.pt')):
                    total += f.get('size', 0)
            if total > 0:
                return total / 1024**3
    except Exception:
        pass

    # Check Paiton model cache (display names like "Qwen3.8 27B (MXFP4)")
    paiton_dir = _paiton_cache_dir(model)
    if paiton_dir:
        total = 0
        for root, dirs, files in os.walk(paiton_dir):
            for f in files:
                if f.endswith(('.safetensors', '.bin', '.pt')):
                    total += os.path.getsize(os.path.join(root, f))
        if total > 0:
            return total / 1024**3

    # Default estimate for a 9B model
    return 8.0

# Card total VRAM never changes at runtime, so probe at most once per TTL: a
# rocm-smi hiccup (timeout under GPU load, deprecation banner churn) can't
# silently fall back to 16 GB within the window, yet a one-off BAD probe (a
# boot-time read before the driver settles) self-corrects on the next call
# instead of sticking for the backend's whole life.
_VRAM_TOTALS_GB: dict = {}
_VRAM_TOTALS_TS: dict = {}
_VRAM_TOTALS_TTL_S = 300  # 5 min: re-probe if the last good read is older

def _get_gpu_vram_gb(gpu_index):
    """Get the GPU's total VRAM in GB (TTL-cached after a successful probe)."""
    ts = _VRAM_TOTALS_TS.get(gpu_index)
    if ts is not None and (time.monotonic() - ts) < _VRAM_TOTALS_TTL_S:
        return _VRAM_TOTALS_GB[gpu_index]
    try:
        # rocm-smi --showmeminfo needs a type ('vram'); output is in BYTES:
        #   GPU[0]		: VRAM Total Memory (B): 34208743424
        #   GPU[0]		: VRAM Total Used Memory (B): 15828570112
        # Match ONLY the total line — "Total Used Memory" also contains
        # "Total Memory", and returning the used figure would make every
        # estimate depend on what happens to be resident.
        result = subprocess.run(
            ['rocm-smi', '--showmeminfo', 'vram'],
            capture_output=True, text=True, timeout=15
        )
        for line in result.stdout.splitlines():
            match = re.search(r'GPU\[(\d+)\]\s*:\s*VRAM Total Memory \(B\):\s*(\d+)', line)
            if match:
                g = int(match.group(1))
                gb = int(match.group(2)) / 1024**3
                if gb >= 1.0:  # a real card is >= 1 GiB; reject a garbage read
                    _VRAM_TOTALS_GB[g] = gb
                    _VRAM_TOTALS_TS[g] = time.monotonic()
    except Exception:
        pass
    if gpu_index not in _VRAM_TOTALS_GB:
        # No rocm-smi (an NVIDIA box, a Windows box, or a kernel without it):
        # the GPU monitor already knows the card total. Without this every
        # NVIDIA card silently
        # got the 16 GB default below — a 12 GB RTX 4080 was given 4 GB of
        # phantom VRAM in every context/fit estimate (found by the fork
        # anddom03/LLM-Manager while porting to Windows).
        try:
            for g in get_gpu_info() or []:
                gb = (g.get('memory_total') or 0) / 1024  # nounits => MiB
                if gb >= 1.0:
                    _VRAM_TOTALS_GB[int(g['index'])] = gb
                    _VRAM_TOTALS_TS[int(g['index'])] = time.monotonic()
        except Exception:
            pass

    # Default: 16 GB (common for 9070) — fallback only, never cached
    return _VRAM_TOTALS_GB.get(gpu_index, 16.0)

def _gpu_free_gb():
    """{card index: GB of VRAM free RIGHT NOW} — {} when it can't be read.

    Whatever else holds the card — a desktop compositor on the display card, an
    engine this manager does not own (Strata, ComfyUI) — is already counted as
    used here, so this figure is what a NEW launch can actually be handed. It is
    NOT the budget for a service that is about to be replaced: that occupancy
    frees on its own, and is credited separately via own_cards.
    """
    try:
        # get_gpu_info() reports memory in MB on both vendor paths. A card whose
        # size could not be read (a Windows AMD card, where WMI's AdapterRAM
        # saturates at 4 GiB) is left out entirely rather than entered as 0 free:
        # in the map it would mean "no room for anything", out of it the caller
        # knows the budget simply cannot be measured here.
        return {
            int(g['index']): max(0.0, (g.get('memory_total') or 0) - (g.get('memory_used') or 0)) / 1024
            for g in (get_gpu_info() or [])
            if not g.get('memory_unknown')
        }
    except Exception:
        return {}

def _own_stale_holder(service):
    """True when this service's OWN container/process is still alive or still
    being torn down.

    `docker ps -a` (not the running-only `docker ps`) so an Exited/Stopping
    container that the driver is still draining VRAM from is also recognized as
    our own teardown. check_service_status flips to 'stopped' the moment the
    running list drops the container, but the driver can keep its VRAM for
    seconds after that — so the pre-flight checks must not budget a restart
    against occupancy that is already on its way out. A *different* service's
    container is real occupancy and must count (the trim there is the safety
    net); the anchored name filter keeps this check scoped to this service.
    """
    container = service.get('container_name')
    if container:
        try:
            r = subprocess.run(
                ['docker', 'ps', '-a', '--filter', f'name=^/{container}$', '--format', '{{.Status}}'],
                capture_output=True, text=True, timeout=10)
            return bool((r.stdout or '').strip())
        except Exception:
            return False
    pattern = service.get('process_pattern')
    if not pattern:
        return False
    try:
        return bool(pc.pids_matching(pattern))
    except Exception:
        return False

def _port_in_use(port):
    """True when a socket is actively LISTENing on the port on this host.

    The check is for a LIVE LISTENER, not a bind probe: freshly-closed
    connections (e.g. a chat streaming through the service port at stop time)
    leave TIME_WAIT entries for ~60 s, and a bare bind without SO_REUSEADDR
    reports those as in-use — which false-409'd Stop->Start for up to a full
    minute after any shutdown ("the manager reload fixed it" was really the
    60 s expiring). The LISTEN check ignores TIME_WAIT; the bind probe is only
    a fallback for when psutil can't read connections, with SO_REUSEADDR so
    TIME_WAIT can't trip it there either."""
    if _port_holder_pids(port):
        return True
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(('0.0.0.0', port))
        return False
    except OSError:
        return True
    finally:
        s.close()


def _port_holder_pids(port):
    """PIDs currently LISTENing on the port (psutil; empty on error)."""
    pids = set()
    try:
        for c in psutil.net_connections(kind='tcp'):
            if c.laddr and c.laddr.port == port and c.status == psutil.CONN_LISTEN:
                if c.pid:
                    pids.add(c.pid)
    except Exception:
        pass
    return pids


DOCKER_SCAN_TIMEOUT = 8


def _docker_containers_on_port(port):
    """{name: state} for every container publishing host `port`, any state.

    A card's own container is not the only thing that can squat on a port: the
    container of a deleted card, or one whose stop never finished, keeps the
    published port allocated while `docker ps` (running-only) already reports
    the card as stopped. `docker ps -a` prints the mapping for running *and*
    exited containers — exactly the set that can still hold it.
    """
    try:
        r = subprocess.run(
            ['docker', 'ps', '-a', '--format', '{{.Names}}|{{.State}}|{{.Ports}}'],
            capture_output=True, text=True, timeout=DOCKER_SCAN_TIMEOUT)
    except Exception:
        return {}
    if r.returncode != 0:
        return {}
    hit, needle = {}, f':{port}->'
    for line in (r.stdout or '').splitlines():
        parts = line.split('|')
        if len(parts) >= 3 and needle in parts[2]:
            hit[parts[0]] = parts[1]
    return hit


def _card_for_container(name):
    """Service-card key that owns a container name ('' when no card owns it)."""
    for key, service in SERVICES.items():
        if service.get('container_name') == name:
            return key
    return ''


def _docker_opt(args, flag):
    """Value following a docker-proxy flag ('' when absent)."""
    try:
        return args[args.index(flag) + 1]
    except (ValueError, IndexError):
        return ''


def _docker_proxy_holders(port):
    """docker-proxy processes publishing `port` — the holder a non-root user can't see.

    The manager runs as the user, and psutil's connection table reports
    pid=None for sockets owned by another user, so a Docker-published port
    looks ownerless to _port_holder_pids: every refusal said "stop whatever
    holds it" while port 8080 sat busy for two hours with nothing to point at
    (user, 2026-12-19; only a reboot released it). Process cmdlines ARE
    world-readable and docker-proxy's carries the host port, so a cmdline scan
    names the holder without root. With -use-listen-fd (docker >= 23) the
    LISTEN socket belongs to dockerd and the proxy is only its handler —
    killing the proxy does not free the port, restarting dockerd does.
    """
    hits = []
    try:
        procs = psutil.process_iter(['pid', 'name', 'username', 'cmdline'])
    except Exception:
        return hits
    for p in procs:
        try:
            if (p.info.get('name') or '') != 'docker-proxy':
                continue
            args = p.info.get('cmdline') or []
            for i, arg in enumerate(args):
                if arg == '-host-port' and i + 1 < len(args) and args[i + 1] == str(port):
                    hits.append({'pid': p.info.get('pid'), 'user': p.info.get('username') or '?',
                                 'host_ip': _docker_opt(args, '-host-ip'),
                                 'daemon_socket': '-use-listen-fd' in args})
                    break
        except (psutil.Error, AttributeError, KeyError, IndexError):
            continue
    return hits


def _port_holder_report(port):
    """Who holds :port, phrased so a refusal names it and says what to run.

    {'holders': [...], 'advice': str, 'text': str}. Every branch resolves
    without root: containers through docker, the listener through its command
    line, and when neither resolves, the exact sudo command for the user to
    run — never a bare "something holds it" the user can only guess at.
    """
    holders, advice = [], ''
    conts = _docker_containers_on_port(port)
    proxies = _docker_proxy_holders(port)
    for name, state in sorted(conts.items()):
        owner = _card_for_container(name)
        holders.append(f"container '{name}' [{state}, "
                       f"{f'card {owner}' if owner else 'no card (leftover)'}]")
    for h in proxies:
        holders.append(f"docker-proxy pid {h['pid']} ({h['user']}) on {h['host_ip'] or '0.0.0.0'}:{port}")
    if conts:
        names = ' '.join(sorted(conts))
        tracked = [n for n in conts if _card_for_container(n)]
        advice = (f'stop the card that owns it first, or: docker rm -f {names}'
                  if tracked else f'clear the leftover: docker rm -f {names}')
    elif proxies:
        advice = ('no container publishes this port — dockerd itself is keeping the '
                  'allocation; release it with: sudo systemctl restart docker')
    else:
        for pid in sorted(_port_holder_pids(port)):
            cmd = _purge_cmdline(pid) or ''
            holders.append(f"pid {pid}{': ' + cmd[:120] if cmd else ''}")
        if not holders:
            advice = ('the holder belongs to another user and is invisible to the manager; '
                      f"identify it with: sudo ss -ltnp '( sport = :{port} )'")
    text = ('held by ' + '; '.join(holders)) if holders else 'holder unknown'
    if advice:
        text += f' — {advice}'
    return {'holders': holders, 'advice': advice, 'text': text}


def _clear_stale_native_process(service, port):
    """Clear this service's own orphaned native process if it holds the port.

    A native (non-docker) service's stop script sends SIGTERM and returns as
    soon as the signal is delivered — a heavy model (e.g. a 21GB llama.cpp load
    killed mid-stream) can take tens of seconds to actually release its port.
    A Stop->Start in that window hits the _port_in_use 409 even though the
    holder is this service's own dying process. Only SIGKILLs THIS service's
    pattern-matching holder; a foreign holder still 409s. Returns True when the
    port is (now) free, False when something else still holds it.
    """
    pattern = service.get('process_pattern')
    if not pattern:
        return False
    pids = _port_holder_pids(port)
    if not pids:
        return True  # port is free after all (TOCTOU)
    own = []
    for pid in pids:
        try:
            proc = psutil.Process(pid)
            cmdline = ' '.join(proc.cmdline()) or proc.name()
        except Exception:
            continue
        try:
            if pc.process_regex(pattern).search(cmdline):
                own.append(proc)
        except re.error:
            if pattern in cmdline:
                own.append(proc)
    if not own:
        return False  # held by something else — keep the 409
    for proc in own:
        try:
            proc.kill()  # it outlived the stop's SIGTERM — force it
        except Exception:
            pass
    for _ in range(20):  # wait up to ~20s for the port to release
        if not _port_in_use(port):
            return True
        time.sleep(1)
    return not _port_in_use(port)


def _clear_stale_container(service, port, service_key=None):
    """Clear this service's own stale/exiting docker container if it exists,
    and wait for the port AND the VRAM to be released.

    `docker stop --time 60` can take up to a minute to release the port, and
    check_service_status (running-only `docker ps`) already reports the service
    as "stopped" during that window — so a Stop→Start in that window hits the
    _port_in_use 409 even though the start script's own `docker rm -f` would
    have handled it. Only force-clears THIS service's named container, never
    anything else. A big dual-card teardown can hold the port for ~90s and the
    driver keeps draining the VRAM a while AFTER the port frees (observed
    2026-12-02: three 409s on a radiance Stop→Start) — so the wait covers
    both: the port is the hard gate, and when we know the old claim we also
    wait for the cards to hand it back, so the new engine's reservation
    doesn't OOM on a card that is only half-drained. Returns True when the
    port is (now) free, False when some other process is still holding it.
    """
    container = service.get('container_name')
    if not container:
        return False
    # The OLD claim, read before anything regenerates the config: for radiance
    # that is the uniform per-card gpu-memory-mib in the generated yaml.
    old_claim_mib = None
    if service_key and (service.get('loader') or 'vllm') == 'radiance' and service.get('start_script'):
        try:
            yaml_file = Path(service['start_script']).parent / f'radiance_{service_key}.yaml'
            if yaml_file.exists():
                m = re.search(r'gpu-memory-mib:\s*(\d+)', yaml_file.read_text())
                if m:
                    old_claim_mib = int(m.group(1))
        except Exception:
            pass
    try:
        r = subprocess.run(
            ['docker', 'inspect', container, '--format', '{{.State.Status}}'],
            capture_output=True, text=True, timeout=10)
    except Exception:
        return False
    if r.returncode != 0 or not (r.stdout or '').strip():
        # Not our container. A leftover container that NO card owns — a deleted
        # card's container, or one whose stop never finished — still holds the
        # published port, and nothing in the manager could reach it: Unload all
        # only stops tracked containers, so the port stayed busy until a reboot
        # (2026-12-19, :8080 for two hours). Untracked leftovers ARE ours to
        # clear. A container owned by a DIFFERENT card is a real conflict and
        # stays untouched — _port_holder_report will name that card.
        strays = [n for n in _docker_containers_on_port(port) if n != container
                  and not _card_for_container(n)]
        if not strays:
            return False  # no such container — the port is held by something else
        for name in strays:
            try:
                subprocess.run(['docker', 'rm', '-f', name], capture_output=True, timeout=90)
            except Exception:
                pass
    # Our own container exists (running/exiting/created) — force-clear it.
    # Budgets are generous on purpose: tearing down a 20GB+ container can keep
    # the docker daemon busy well past 30s, and a tight wait is exactly what
    # turned this path into a spurious 409 during a Stop->Start.
    try:
        subprocess.run(['docker', 'rm', '-f', container],
                       capture_output=True, timeout=90)
    except Exception:
        pass
    gpus = []
    try:
        gpus = [int(g) for g in (service.get('default_params') or {}).get('gpus') or []]
    except Exception:
        pass
    deadline = time.time() + 150  # up to ~2.5 min for a full dual-card teardown
    while True:
        port_free = not _port_in_use(port)
        vram_free = True
        if port_free and old_claim_mib and gpus:
            need = old_claim_mib / 1024.0 - 0.25  # the 256 MB margin, as in the guard
            free_map = _gpu_free_gb()
            vram_free = all(free_map.get(g, 0.0) >= need for g in gpus if g in free_map) or not free_map
        if port_free and vram_free:
            return True
        if time.time() >= deadline:
            break
        time.sleep(1)
    # Out of budget: the port is the hard gate — if it still holds, it is held
    # by something we must not touch. A slow VRAM drain alone is tolerable:
    # the claim guard budgets the card and the engine will say so if it can't
    # reserve, which is strictly more informative than a 409 loop.
    return not _port_in_use(port)


def _concurrent_load_warnings(service_key, gpus, service):
    """Advise (never block) when another card is mid-load on a card this start
    wants.

    Every VRAM pre-flight here sizes a launch against *live* free VRAM, and a
    model whose weights are still being copied has not committed its allocation
    yet — so while one card is loading, the cards read as empty and a second
    card on the same GPU gets a clean estimate and a green light. What actually
    happens then is the failure this is meant to make visible: the second load
    stalls at "Loading the model…" for minutes and never finishes, or the engine
    dies at reservation once it tries to claim memory that is already being
    filled (Strata IQ3_S on both cards started 40 s after an LM Studio 260k-context
    9B on GPU 0 is the recorded case). Two such loads are usually one too many.

    It stays a warning, not a veto: the first load may still fail and free the
    card, the sizes may genuinely both fit, or the user may be aiming this card
    at the second GPU on purpose. A card that is already *serving* is not warned
    about — its VRAM is committed, so the claim guard already budgets it.
    """
    try:
        want = {int(g) for g in (gpus or [])}
    except (TypeError, ValueError):
        return []
    out = []
    for other_key, other in SERVICES.items():
        if other_key == service_key:
            continue
        try:
            others = {int(g) for g in ((other.get('default_params') or {}).get('gpus') or [])}
        except (TypeError, ValueError):
            others = set()
        # No explicit pin means the loader picks the card(s), so it can land on
        # any of the ones this start is claiming.
        overlap = (want & others) if others else want
        if not overlap:
            continue
        port = int(other.get('port')
                   or (other.get('default_params') or {}).get('port') or 0)
        serving = bool(port) and _port_health(port)
        try:
            st = check_service_status(other_key, force=True)
        except Exception:
            continue
        if st.get('status') != 'running':
            continue
        # Port answering + a process that has been up for a while = loaded and
        # serving. A live card whose port has not come up yet, or whose engine
        # process only just appeared, is still copying weights. The uptime rule
        # matters for LM Studio: llmster answers on the shared API port long
        # before the model is resident.
        up = st.get('uptime_seconds')
        if serving and (up is None or up > 180):
            continue
        name = other.get('name') or other_key
        cards = ', '.join(f'GPU {g}' for g in sorted(overlap))
        out.append(
            f'{name} is still loading on {cards}. Its weights are not in VRAM yet, '
            f'so the free-VRAM check could not count it: a second card on the same '
            f'GPU now usually costs one of the two. Wait for {name} to finish, or '
            f'start this one on a different GPU.'
        )
    return out


def _llama_cpp_context_guard(service, gpus, data, service_key=None, own_cards=None):
    """Advise (never block) when the saved context can't fit the card llama.cpp
    will actually load onto.

    llama.cpp's auto-fit probe (-fit on, its default) does not report an OOM for
    an oversized KV reservation — it dies inside the HIP driver (coredump:
    common_fit_params -> graph_reserve -> ggml_backend_sched_synchronize ->
    hipStreamCreateWithFlags), which reads as "it stopped after a second". This
    check says so BEFORE a minute of model load is burned. Returns a list of
    warnings — Start proceeds either way: a pre-flight estimate must never be
    the thing that stops a card from starting.
    """
    params = service.get('default_params') or {}
    ctx = int(data.get('context') or data.get('max_model_len')
              or params.get('max_model_len') or params.get('context_length') or 4096)
    model = service.get('model') or ''
    if not model:
        return []
    model_path = model
    if not os.path.isfile(model_path) and not os.path.isabs(model_path):
        # A bare name — resolve it against the GGUF dirs the same way the
        # loader does (the service stores the display name, not a path).
        try:
            from loaders.base import scan_gguf_dirs
            for m in scan_gguf_dirs():
                if m['name'] == model or m['name'].startswith(model):
                    model_path = m['path']
                    break
        except Exception:
            pass
    if not os.path.isfile(model_path):
        return []  # let the engine's own error speak (missing file, ...)
    config = _get_gguf_config(model, service)
    if not config:
        return []  # arch unknown — can't compute a budget
    kv = str(params.get('kv_cache_type') or 'f16').lower()
    kv_per_token = _calc_kv_per_token(config, kv)
    model_gb = os.path.getsize(model_path) / 1024**3
    # ONE card: llama.cpp defaults to --split-mode none, so it puts the model
    # on a single device no matter how many are visible. Summing the whole
    # selection — what this guard used to do — green-lit a 262K context that
    # one 16 GB card could never hold.
    card = int(gpus[0]) if gpus else 0
    total_gb = _get_gpu_vram_gb(card)
    free_gb = _gpu_free_gb()
    own_cards = {int(g) for g in (own_cards or ())}
    # Only occupancy that is NOT this service's own is subtracted: its own
    # teardown releases as the launch proceeds.
    budget = total_gb if (card in own_cards or card not in free_gb) else min(total_gb, free_gb[card])
    overhead = max(2.0, total_gb * 0.05)
    avail_gb = max(0.0, budget - model_gb - overhead)
    warnings = []
    if len(gpus) > 1:
        others = ', '.join(str(g) for g in gpus[1:])
        warnings.append(f'llama.cpp defaults to --split-mode none, so the model lands on card {card} '
                        f'and card(s) {others} are not used — this check sizes the context for '
                        f'card {card} alone (splitting one model across cards needs '
                        f'--split-mode/--tensor-split on the start command)')
    if model_gb + overhead > budget:
        warnings.append(f'the model file alone ({model_gb:.1f} GB) does not fit in the {budget:.1f} GB '
                        f'available on card {card} of {total_gb:.1f} — llama.cpp will keep layers on the '
                        f'CPU (lower the GPU layers) or refuse the load')
    else:
        fit = int(avail_gb * 1024**3 / kv_per_token) if kv_per_token else 0
        if ctx > fit:
            need_gb = ctx * kv_per_token / 1024**3
            ceiling = (f'~{fit:,} tokens is the ceiling here: lower the context, pick a smaller KV '
                       f'cache type, or use a card with more free VRAM'
                       if fit >= 4096 else
                       'there is no room left on this card for a usable context right now')
            warnings.append(f"Context {ctx:,} wants ~{need_gb:.1f} GB of KV cache, but only ~{avail_gb:.1f} GB "
                            f"is left on card {card} after the model ({model_gb:.1f} GB) and overhead "
                            f'(KV {kv} = {kv_per_token:,.0f} B/token) — the load is likely to fail. '
                            f'{ceiling}')
    if card in free_gb and card not in own_cards and free_gb[card] < total_gb - 0.5:
        warnings.append(f'card {card} is holding {total_gb - free_gb[card]:.1f} GB this manager does not own — '
                        f'only ~{free_gb[card]:.1f} GB of {total_gb:.1f} is free for this start')
    return warnings

def _resident_process_vram():
    """[(pid, name, gpus_str, vram_mib)] per KFD process right now
    (rocm-smi --showpids); [] when unreadable.
    Used to refuse a radiance launch under a FOREIGN engine — a 97% claim
    will not fit under it and the engine would die mid-load at reservation."""
    out = []
    try:
        r = subprocess.run(['rocm-smi', '--showpids'], capture_output=True, text=True, timeout=10)
        for line in (r.stdout or '').splitlines():
            m = re.match(r'\s*(\d+)\s+(\S+)\s+(\S+)\s+(\d+)', line)
            if m:
                pid, name, gpus_s, vram = m.groups()
                out.append((int(pid), name, gpus_s, int(vram) / 1024**2))
    except Exception:
        pass
    return out


def _wait_radiance_cards_settled(gpus, port, service_key, timeout_s=150, settle_s=8,
                                 margin_mib=256, foreign_mib=1536):
    """Wait until the selected cards ACTUALLY free up before a radiance launch.

    A Stop->Start looks clean the moment the old container is rm'd, but the
    AMD driver keeps the old engine's VRAM for ~1-2 min after that (observed
    drain: 15 GB -> 1 GB). Launching at the saved 97% claim against that
    residual is what produced the "clamped card": the claim guard trimmed the
    claim to fit the residual, and the loader shrank max-model-len to match —
    for the whole life of the container. So for radiance we do not trim: we
    wait until every selected card plateaus (drain done), the service port has
    no live listener, and no foreign engine is still resident. A foreign
    holder >1.5 GiB is named and the launch refused — 97% will not fit under
    it anyway. Returns (ok, detail).
    """
    gpus = [int(g) for g in gpus]
    deadline = time.monotonic() + timeout_s
    min_used = {}
    stable_since = {}
    used = {}
    while time.monotonic() < deadline:
        try:
            for g in (get_gpu_info() or []):
                if g.get('index') is not None:
                    used[int(g['index'])] = g.get('memory_used') or 0
        except Exception:
            used = {}
        now = time.monotonic()
        for g in gpus:
            u = used.get(g)
            if u is None:
                continue
            if g not in min_used or u < min_used[g]:
                min_used[g] = u
                stable_since[g] = now
            elif u - min_used[g] > margin_mib:
                # plateau broke (something newly allocated) — start a fresh
                # epoch at the current level; a stable HIGH level then fails
                # the foreign-holder check below with a name
                min_used[g] = u
                stable_since[g] = now
        settled = all(
            g in min_used and g in used
            and used[g] - min_used[g] <= margin_mib
            and now - stable_since[g] >= settle_s
            for g in gpus)
        if settled and not _port_in_use(port):
            for pid, name, gpus_s, vram in _resident_process_vram():
                if vram > foreign_mib:
                    return False, (f'{name} (PID {pid}, GPU(s) {gpus_s}) still holds '
                                   f'{vram / 1024:.1f} GiB — a 97% claim will not fit under it')
            return True, 'settle ok — ' + '; '.join(
                f'GPU {g} baseline {min_used[g] / 1024:.2f} GiB' for g in gpus if g in min_used)
        time.sleep(4)
    detail = '; '.join(
        (f'GPU {g} {used.get(g, 0) / 1024:.2f} GiB used '
         f'(lowest seen {min_used.get(g, used.get(g, 0)) / 1024:.2f} GiB)' if g in used
         else f'GPU {g} unreadable') for g in gpus)
    return False, f'cards did not settle within {timeout_s}s — {detail}'


def _docker_claim_guard(service, gpus, gmu, service_key=None, own_cards=None):
    """Advise + trim (never block) a containerized engine's per-card VRAM claim.

    vLLM/Paiton reserve gmu x card total per card. Radiance is EXCLUDED: its
    start path waits for the cards to settle first and launches at the saved
    claim — a trim there bakes a permanently smaller max-model-len. When the
    claim outruns the cards' live free VRAM the engine dies at reservation
    ("not enough space on card") AFTER already paying for the model load —
    nothing catchable from Python. Rather than refuse the start (a pre-flight
    guess must never be the reason a card cannot start), the claim is TRIMMED
    to what the cards can actually hand over for this launch: a smaller KV
    cache beats a launch that dies a minute in. Returns (warnings, gmu_to_use).
    """
    loader = service.get('loader') or 'vllm'
    if loader not in ('vllm', 'paiton'):
        return [], gmu
    free_map = _gpu_free_gb()
    if not free_map:
        return [], gmu
    totals = {g: _get_gpu_vram_gb(g) for g in gpus if g in free_map}
    if not totals:
        return [], gmu
    # This service's OWN teardown frees as the launch proceeds, so those cards
    # budget their full total (a restart must not be sized against itself).
    own = {int(g) for g in (own_cards or ())}
    # 256 MB of margin per card: the engine keeps its own headroom/staging
    # slice out of the claim, so claiming the exact free GB is a coin flip.
    usable = {g: (totals[g] if g in own else free_map[g]) - 0.25 for g in totals}
    smallest = min(totals.values())
    # Biggest fraction of a card total the live cards can support, in the
    # loader's own claiming model (radiance: one uniform claim sized by the
    # SMALLEST card, so the whole selection is only as big as its weakest card).
    cap = min(usable.values()) / smallest if loader == 'radiance' else min(usable[g] / totals[g] for g in totals)
    cap = max(0.0, min(cap, 1.0))
    if gmu <= cap + 0.005:
        return [], gmu
    claim = gmu * smallest if loader == 'radiance' else None
    occupancy = '; '.join(
        f'GPU {g}: claims ~{(claim if claim is not None else gmu * totals[g]):.1f} GB, '
        f'{max(0.0, usable[g]):.1f} GB free of {totals[g]:.1f}' for g in totals)
    if cap < 0.15:
        # Not a sizing problem — the cards are essentially full. Trimming to a
        # token utilization would only move the failure into the engine, so say
        # what is actually true and let the operator decide.
        return ([f"{service.get('name') or service_key}: the selected card(s) are essentially full — "
                 + occupancy
                 + '. Nothing meaningful of the saved claim fits; free the card (or Stop what holds it) '
                   'and start again. Starting anyway — expect the engine to refuse the reservation.'], gmu)
    trimmed = round(cap, 3)
    return ([f"{service.get('name') or service_key}: the {int(gmu * 100)}% VRAM claim does not fit the "
             'live cards — ' + occupancy
             + f'. Using {int(trimmed * 100)}% for this start (a smaller KV cache); the saved setting is unchanged.'],
            trimmed)

def _capture_studio_launch(service_key):
    """Pick up the Unsloth Studio launch marker lines onto the card after start.

    Studio owns its OpenAI API keys (hashed in studio/auth.db, cached per
    launch name and REUSED across restarts, so clients don't churn). The
    loader launches with _UNSLOTH_START_API_KEY_MARKER=1, which makes the CLI
    print `UNSLOTH_START_PORT: <bound port>` and `UNSLOTH_START_API_KEY: ***`
    once the server is up. The key lands on the card like the strata cards'
    (clients — Hermes, the chat page — read it from there); a port the server
    had to shift to is followed instead of leaving the card dialing blind.
    The key is stable across launches, so an older marker in the same log is
    the same value — reading the last one early is harmless."""
    svc = SERVICES.get(service_key)
    log_file = (svc or {}).get('log_file') or ''
    if not svc or not log_file:
        return

    def poll():
        deadline = time.time() + 150
        while time.time() < deadline:
            text = tail_file(log_file, 400) or ''
            mk = re.findall(r'UNSLOTH_START_API_KEY: (\S+)', text)
            if mk:
                s = SERVICES.get(service_key)
                if s:
                    s['api_key'] = mk[-1]
                    mp = re.findall(r'UNSLOTH_START_PORT: (\d+)', text)
                    if mp:
                        port = int(mp[-1])
                        dp = s.setdefault('default_params', {})
                        if int(dp.get('port') or 0) != port:
                            print(f'studio {service_key}: card follows shifted port '
                                  f'{dp.get("port")} -> {port}', flush=True)
                            dp['port'] = port
                    save_services_config()
                    try:
                        # Re-bind the Hermes chat profile with the fresh key
                        # (generate ran before the key existed; the next
                        # backend start would also do it, but chat can open
                        # before then).
                        _ensure_hermes_profile(service_key, s)
                    except Exception:
                        pass
                return
            time.sleep(2)
    threading.Thread(target=poll, daemon=True).start()


@app.route('/api/service/<service_key>/start', methods=['POST'])
def start_service(service_key):
    """Start a service (supports dynamic parameters)"""
    if service_key not in SERVICES:
        return jsonify({'success': False, 'message': 'Service not found'}), 404

    service = SERVICES[service_key]

    # Check if it is already running
    status = check_service_status(service_key, force=True)
    if status['status'] == 'running':
        return jsonify({'success': False, 'message': 'Service already running'})

    # Get request parameters, falling back to defaults
    data = request.get_json(silent=True) or {}
    default_params = service.get('default_params', {})

    # Parameter validation
    VALID_DTYPES = {'auto', 'float16', 'bfloat16', 'float32'}

    gpus = data.get('gpus') or default_params.get('gpus') or [0]
    if not isinstance(gpus, list) or not all(isinstance(g, int) and 0 <= g < 16 for g in gpus):
        return jsonify({'success': False, 'message': 'Invalid GPU parameter'}), 400

    port = int(data.get('port') or default_params.get('port') or 8000)
    if not (1024 <= port <= 65535):
        return jsonify({'success': False, 'message': 'Port out of range (1024-65535)'}), 400
    # The Start button sends no overrides — the service starts exactly as the
    # card saved it. A still-exiting instance of this same service may hold the
    # saved port (docker stop takes up to 60s; a SIGTERM'd native model can take
    # just as long to release its allocations) — clear the service's OWN stale
    # process/container and wait for the port. Fail loudly only when something
    # ELSE occupies it: then the fix is a free port, i.e. recreate the card.
    # The guards below must not size a restart against the service's OWN dying
    # occupancy: check_service_status already says "stopped" while the driver
    # still holds the VRAM, and the port may already be released even though the
    # allocations are not. Detected BEFORE this start clears them, so the cards
    # that are about to come free budget their full total.
    own_cards = set()
    if _own_stale_holder(service):
        own_cards = {int(g) for g in (default_params.get('gpus') or gpus)}

    if _port_in_use(port):
        if service.get('container_name'):
            cleared = _clear_stale_container(service, port, service_key)
        elif (service.get('loader') or '') == 'lmstudio':
            # An LM Studio server on the port is owned by the llmster daemon,
            # not by a tracked service PID. The start script handles it: it
            # reuses that server (fast path) or cycles the daemon. Never reject
            # the start here — that dead-ended every relaunch with 'port in
            # use' while the daemon sat ownerless.
            cleared = True
        else:
            cleared = _clear_stale_native_process(service, port)
        if not cleared:
            # Name the holder instead of shrugging, and say what clears it: the
            # bare 'stop whatever holds it' left a two-hour :8080 deadlock with
            # nothing to act on and no trace in the journal (2026-12-19).
            report = _port_holder_report(port)
            print(f'start {service_key}: REFUSED — port {port} in use — {report["text"]}',
                  flush=True)
            return jsonify({'success': False,
                            'message': f'Port {port} is already in use — {report["text"]}'}), 409

    # llama.cpp: warn (loudly, in the log and the toast) when the saved context
    # can't fit — the engine segfaults in the GPU driver instead of reporting
    # OOM, which otherwise just looks like "it stopped after a second".
    vram_warnings = []
    # Another card mid-load on the same GPU: its VRAM is not committed yet, so
    # every live-VRAM check below (and the claim trim) reads the card as empty.
    # Say so before launching rather than after one of the two loads fails.
    vram_warnings += _concurrent_load_warnings(service_key, gpus, service)
    if (service.get('loader') or 'vllm') == 'llama_cpp':
        vram_warnings += _llama_cpp_context_guard(service, gpus, data, service_key, own_cards)

    tensor_parallel_size = int(data.get('tensorParallelSize', data.get('tensor_parallel_size', default_params.get('tensor_parallel_size', 1))))
    if not (1 <= tensor_parallel_size <= 16):
        return jsonify({'success': False, 'message': 'tensor_parallel_size out of range (1-16)'}), 400

    gpu_memory_utilization = float(data.get('gpuUtil', data.get('gpu_memory_utilization', default_params.get('gpu_memory_utilization', 0.97))))
    if not (0.1 <= gpu_memory_utilization <= 0.97):
        return jsonify({'success': False, 'message': 'gpu_memory_utilization out of range (0.1-0.97)'}), 400

    # Radiance launches at the SAVED claim — never a trim. A stop->start must
    # wait for the old engine's VRAM drain (up to ~2 min) instead of baking a
    # smaller claim against the residual: trimming is what produced the
    # permanently clamped max-model-len ("97% card that only gives 128K").
    # The settle wait refuses loudly when a FOREIGN engine still holds a card —
    # 97% can never fit under it.
    if (service.get('loader') or 'vllm') == 'radiance':
        settled, settle_detail = _wait_radiance_cards_settled(gpus, port, service_key)
        if not settled:
            return jsonify({'success': False, 'message': f'{service.get("name") or service_key}: cannot launch — {settle_detail}.'}), 503

    # Containerized engines (vLLM/Paiton) reserve a per-card VRAM claim at
    # boot. With another engine still holding the card (a desktop on the
    # display card, an unmanaged Strata, a teardown still draining), the engine
    # dies at reservation ("not enough space on card") only AFTER a long model
    # load — the classic "seems like it might work, then stops". Trim the claim
    # to what the cards can actually hand over for THIS start and say so; the
    # card's saved setting is untouched. Radiance is excluded (settle wait
    # above): a trim there bakes a permanently smaller max-model-len.
    requested_gmu = gpu_memory_utilization
    claim_warnings, gpu_memory_utilization = _docker_claim_guard(
        service, gpus, gpu_memory_utilization, service_key, own_cards)
    vram_warnings += claim_warnings
    for w in vram_warnings:
        print(f'start {service_key}: VRAM advisory — {w}', flush=True)

    max_model_len = int(data.get('maxModelLen', data.get('max_model_len', default_params.get('max_model_len', 102400))))
    mml_upper = 1048576 if (service.get('loader') or 'vllm') == 'radiance' else 262144  # radiance: YaRN stretch
    if not (256 <= max_model_len <= mml_upper):
        return jsonify({'success': False, 'message': f'max_model_len out of range (256-{mml_upper})'}), 400

    dtype = str(data.get('dtype', default_params.get('dtype', 'auto')))
    if dtype not in VALID_DTYPES:
        return jsonify({'success': False, 'message': f'Invalid dtype, must be one of {VALID_DTYPES}'}), 400

    kv_cache = str(data.get('kv_cache', default_params.get('kv_cache', 'fp8')))
    if kv_cache not in {'auto', 'kv4', 'fp8', 'bf16', 'fp16'}:
        return jsonify({'success': False, 'message': 'Invalid kv_cache, must be one of auto/kv4/fp8/bf16/fp16'}), 400

    # CPU expert offload (vLLM card control): GB of weights pinned in system
    # RAM instead of on-card; MoE experts stream over PCIe as they activate.
    # vLLM does NOT do this on its own — without the flag a model bigger than
    # the card dies at load. 0 = engine default (all on card).
    try:
        cpu_offload_gb = int(data.get('cpu_offload_gb', default_params.get('cpu_offload_gb', 0) or 0))
    except (ValueError, TypeError):
        return jsonify({'success': False, 'message': 'cpu_offload_gb must be a number'}), 400
    if not (0 <= cpu_offload_gb <= 512):
        return jsonify({'success': False, 'message': 'cpu_offload_gb out of range (0-512)'}), 400

    parallel_mode = str(data.get('parallelMode', data.get('parallel_mode', default_params.get('parallel_mode', 'tp'))))
    if parallel_mode not in {'tp', 'pp'}:
        return jsonify({'success': False, 'message': 'parallel_mode must be "tp" or "pp"'}), 400

    # Debug aid: the exact card selection this start bakes into the script.
    # (A "picked 2 cards but it loaded on one" report is otherwise untraceable
    # — the generated yaml is overwritten by the next start.)
    print(f'start {service_key}: loader={service.get("loader")} gpus={gpus} '
          f'port={port} tp={default_params.get("tp") or tensor_parallel_size}', flush=True)

    save_as_default = data.get('saveAsDefault', False)

    # Save as default config — only persist the fields that apply to this service's loader,
    # so a non-vLLM service (ollama/lmstudio/llama_cpp) doesn't get vLLM fields
    # (tensor_parallel_size, dtype, ...) baked into its default_params.
    if save_as_default:
        loader_key = service.get('loader') or 'vllm'
        new_params = {'gpus': gpus, 'port': port}
        if loader_key == 'vllm':
            new_params.update({
                'tensor_parallel_size': tensor_parallel_size,
                'gpu_memory_utilization': gpu_memory_utilization,
                'max_model_len': max_model_len,
                'dtype': dtype,
            })
            if cpu_offload_gb > 0:
                new_params['cpu_offload_gb'] = cpu_offload_gb
            if parallel_mode and (service.get('default_params', {}) or {}).get('parallel_mode') is not None:
                new_params['parallel_mode'] = parallel_mode
        # Every loader: persist the dialog's param_schema fields (kv_cache for
        # paiton/vllm, kv_cache_quant/context_length for lmstudio, kv/context for
        # strata, ...), so the saved selection shows in the next start dialog.
        loader = get_loader(loader_key)
        if loader is not None:
            for f in loader.param_schema:
                if f['name'] in data:
                    new_params[f['name']] = data[f['name']]
        # preserve any loader-specific fields already in default_params (e.g. context_length)
        for k, v in (service.get('default_params', {}) or {}).items():
            if k not in new_params:
                new_params[k] = v
        SERVICES[service_key]['default_params'] = new_params
        save_services_config()

    # Check if there is a model_path (new config format)
    model_path = service.get('model_path')

    if model_path:
        # Build the vLLM start command dynamically
        cuda_devices = ','.join(map(str, gpus))
        log_file = service.get('log_file', f'/tmp/vllm_{service_key}.log')
        extra_args = service.get('extra_args', '')
        # KV cache args (the dialog's selection; vLLM's --kv-cache-dtype has no
        # 4-bit option — auto/fp8/bf16/fp16)
        kv_args = ''
        if kv_cache and kv_cache != 'auto':
            kv_args += f' \\\n    --kv-cache-dtype {kv_cache}'

        # CPU expert offload: only meaningful (and only settable) on vLLM.
        offload_arg = (f' \\\n    --cpu-offload-gb {cpu_offload_gb}'
                       if cpu_offload_gb > 0 and (service.get('loader') or 'vllm') == 'vllm' else '')

        cmd = f'''
source /root/miniconda3/etc/profile.d/conda.sh 2>/dev/null || true
conda activate base 2>/dev/null || true
mkdir -p $(dirname {log_file})
CUDA_VISIBLE_DEVICES={cuda_devices} nohup vllm serve {model_path} \
    --tensor-parallel-size {tensor_parallel_size} \
    --port {port} \
    --host 0.0.0.0 \
    --gpu-memory-utilization {gpu_memory_utilization} \
    --max-model-len {max_model_len} \
    --dtype {dtype}{kv_args}{offload_arg} \
    {extra_args} \
    > {log_file} 2>&1 &
echo "Starting service, log: {log_file}"
'''
        try:
            result = subprocess.run(
                ['bash', '-c', cmd],
                capture_output=True,
                text=True,
                timeout=30
            )
            return jsonify({
                'success': True,
                'message': 'Service started',
                'output': result.stdout,
                'warnings': vram_warnings,
                'params': {
                    'gpus': gpus,
                    'port': port,
                    'tensor_parallel_size': tensor_parallel_size,
                    'gpu_memory_utilization': gpu_memory_utilization,
                    'max_model_len': max_model_len,
                    'dtype': dtype
                }
            })
        except subprocess.TimeoutExpired:
            return jsonify({'success': True, 'message': 'Service is starting in the background',
                            'warnings': vram_warnings})
        except Exception as e:
            return jsonify({'success': False, 'message': str(e)})
    else:
        # Backward compat: use start_script
        start_script = service.get('start_script')
        if not start_script:
            return jsonify({'success': False, 'message': 'Service config missing model_path or start_script'})

        # Any loader: make the start dialog's parameter choices (KV cache
        # quantization, context, ...) take effect by regenerating the start
        # script with the dialog's values (build_service bakes the flags in).
        # Services without a model field (the hand-written Paiton service) fall
        # through to the plain start-script path.
        if service.get('model'):
            loader = get_loader(service.get('loader') or 'vllm')
            if loader is None:
                return jsonify({'success': False, 'message': f'Loader not found: {service.get("loader")}'}), 500
            try:
                schema_names = {f['name'] for f in loader.param_schema}
                regen = loader.build_service(service_key, service['model'], {
                    **service.get('default_params', {}),
                    'port': port,
                    'gpus': gpus,
                    # The card's stored key wins over any key file: clients
                    # (Hermes, the chat page, strata connect) already dial with
                    # it, and a re-generated script must not mint or adopt a
                    # different one — that mismatch is what made every chat on
                    # the card answer 401.
                    'existing_key': service.get('api_key', ''),
                    # vLLM/llama_cpp bake the YaRN factor into the script when
                    # the chosen context is above the model's native window.
                    'native_window': _model_native_window(service['model'], service),
                    **{k: v for k, v in data.items() if k in schema_names},
                    # Last on purpose: when the live cards can't honor the
                    # requested claim the guard trims it, and the script must
                    # get the trimmed number (the warning spells it out).
                    'gpu_memory_utilization': gpu_memory_utilization,
                })
                service['start_script'] = regen['service']['start_script']
                service['stop_script'] = regen['service']['stop_script']
                # MERGE, never replace: the loader's returned params are
                # authoritative for what it bakes into the script, but keys a
                # loader doesn't model (e.g. %VRAM / context on backends whose
                # launcher is pinned) must survive the regen — a hard replace
                # silently wiped card settings from services.json on every start.
                service['default_params'] = {
                    **service.get('default_params', {}),
                    **regen['service']['default_params'],
                }
                if gpu_memory_utilization != requested_gmu:
                    # The claim guard trimmed THIS launch (the script above got
                    # the smaller claim); the card keeps the number the user
                    # set, so the next start re-sizes against the cards as they
                    # are then instead of ratcheting the setting down.
                    service['default_params']['gpu_memory_utilization'] = requested_gmu
                service['generated'] = True
                save_services_config()
                start_script = service['start_script']
            except Exception as e:
                return jsonify({'success': False, 'message': f'Failed to regenerate {loader.name} start script: {e}'}), 500

        try:
            env = os.environ.copy()
            # The manager's own environment (systemd unit) carries PORT=9000/HOST=0.0.0.0
            # for the Flask app. Start scripts use ${PORT:-8000}-style defaults, so an
            # inherited PORT would make vLLM try to bind the manager's port and crash
            # with "Address already in use". Strip ambient PORT/HOST and pass the
            # service's port explicitly instead.
            env.pop('PORT', None)
            env.pop('HOST', None)
            env['PARALLEL_MODE'] = parallel_mode
            env['PORT'] = str(port)
            if service.get('loader') == 'paiton' and not service.get('generated'):
                env['KV_CACHE'] = kv_cache
            result = pc.run_script(start_script, timeout=300, env=env)

            if result.returncode == 0:
                if service.get('loader') == 'unsloth':
                    # Studio mints its own OpenAI key at launch — pull it off
                    # the log onto the card (clients dial with it).
                    _capture_studio_launch(service_key)
                # The gateway routes every RUNNING card as svc-<key>; a card that
                # comes up after the proxy has no route at all, so a friend's key
                # aimed at it fails until someone remembers to press refresh.
                _litellm_routes_may_have_changed(f'service start: {service_key}')
                return jsonify({'success': True, 'message': 'Service started', 'output': result.stdout,
                                'warnings': vram_warnings})
            else:
                return jsonify({'success': False, 'message': 'Failed to start service', 'error': result.stderr})
        except subprocess.TimeoutExpired:
            return jsonify({'success': False, 'message': 'Start timed out'})
        except Exception as e:
            return jsonify({'success': False, 'message': str(e)})

@app.route('/api/service/<service_key>/stop', methods=['POST'])
def stop_service(service_key):
    """Stop a service"""
    if service_key not in SERVICES:
        return jsonify({'success': False, 'message': 'Service not found'}), 404

    service = SERVICES[service_key]

    # A service stop takes its attached chat harness down with it: the
    # harness talks to this service's endpoint, so a dangling serve/UI
    # process would just red-screen on next use.
    _stop_harness(service_key)

    # Check if it is running
    status = check_service_status(service_key, force=True)
    if status['status'] != 'running':
        return jsonify({'success': False, 'message': 'Service is not running'})

    # The watchdog must know this death was requested, not a crash.
    WATCHDOG.setdefault(service_key, {'prev_running': True, 'stop_ts': time.time(),
                                      'restarts': deque(maxlen=RESTART_MAX + 2),
                                      'gaveup': False, 'wd_restarted': False,
                                      'last_cause': ''})['stop_ts'] = time.time()
    _wd_stop_ts_persist(service_key, time.time())

    try:
        # Run the stop script. 90s budget on purpose: docker stop scripts run
        # `docker stop --time 60` and block until the container actually
        # exits — the old 30s timeout aborted legitimate long stops and
        # reported "Stop timed out" while the container was still alive.
        result = pc.run_script(service['stop_script'], timeout=90)

        if result.returncode == 0:
            # A stop click is the classic "about to shut down the machine"
            # moment: force the totals ledger to disk now, so a hard
            # power-off can't eat the unflushed part of the 5-minute window
            # (the SIGTERM handler only helps on graceful shutdowns).
            _totals_flush_now(f'service stop: {service_key}')
            if not service.get('container_name'):
                # Docker stop scripts block until the container exits — nothing
                # left to wait for. Native stop scripts just send SIGTERM and
                # return: a heavy model killed mid-load can keep its process
                # (and its port) alive for tens of seconds, and an immediate
                # Stop->Start 409s on it. Wait for the process to actually go,
                # escalating to SIGKILL if it outlives a short grace period.
                pattern = service.get('process_pattern')
                if pattern:
                    for _ in range(20):
                        if not pc.pids_matching(pattern):
                            break
                        pc.kill_matching(pattern)
                        time.sleep(1)
            else:
                # The docker stop script is SUPPOSED to block until the
                # container exits, but that has been observed to fail: a stop
                # returned in ~1s while the container (and its VRAM) stayed
                # alive 45+ seconds more, and the Stop->Start into it crashed
                # the new model mid weight-copy (driver segfault). Don't trust
                # the script's exit code alone — wait until the container is
                # actually gone, or the budget runs out: "stopped" must mean
                # "the cards are free", not "I asked".
                cname = service['container_name']
                deadline = time.time() + 120
                while time.time() < deadline:
                    try:
                        r = subprocess.run(
                            ['docker', 'ps', '--filter', f'name={cname}',
                             '--format', '{{.Names}}'],
                            capture_output=True, text=True, timeout=10)
                    except Exception:
                        r = None
                    if r is not None and r.returncode == 0 and not r.stdout.strip():
                        break
                    time.sleep(2)
                else:
                    # Graceful stop expired and the engine is still there. The
                    # old code only told the user to run `docker kill`
                    # themselves — which is exactly what a Stop button is for,
                    # and it matters: a container left running keeps the whole
                    # engine loaded on the GPU. Dec 7: this card's stop hit the
                    # deadline at 13:40, and its engine still held 29.5 GB on
                    # GPU0 and 13.9 GB on GPU1 afterwards; every model load on
                    # the manager's own cards then died on 'unable to allocate
                    # ROCm0 buffer'. Escalate to SIGKILL ourselves. The
                    # container is left stopped, not removed, so Start still
                    # works.
                    subprocess.run(['docker', 'kill', cname],
                                   capture_output=True, timeout=30)
                    killed_deadline = time.time() + 15
                    while time.time() < killed_deadline:
                        try:
                            chk = subprocess.run(
                                ['docker', 'ps', '--filter', f'name={cname}',
                                 '--format', '{{.Names}}'],
                                capture_output=True, text=True, timeout=10)
                        except Exception:
                            chk = None
                        if chk is not None and chk.returncode == 0 and not chk.stdout.strip():
                            break
                        time.sleep(1)
                    else:
                        return jsonify({
                            'success': False,
                            'message': (f'Stop timed out: container "{cname}" ignored both stop and '
                                        f'kill — kill it with: docker kill {cname}')
                        })
                    return jsonify({
                        'success': True,
                        'message': ('Service stopped (SIGKILL after the graceful '
                                    'stop deadline — the engine was not shutting down)'),
                    })
            # A stopped card must leave the gateway table too: a svc-<key> route
            # whose api_base is dead does not just error, it trips the cloud
            # fallback chain, so a chat that should have failed fast starts
            # spending cloud quota instead.
            _litellm_routes_may_have_changed(f'service stop: {service_key}')
            return jsonify({'success': True, 'message': 'Service stopped', 'output': result.stdout})
        else:
            return jsonify({'success': False, 'message': 'Failed to stop service', 'error': result.stderr})
    except subprocess.TimeoutExpired:
        return jsonify({'success': False, 'message': 'Stop timed out'})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})

@app.route('/api/service/<service_key>/remove', methods=['POST'])
def remove_service(service_key):
    """Remove a service: stop it (if running), delete its entry from services.json,
    and delete its generated start/stop scripts (for generated services)."""
    if service_key not in SERVICES:
        return jsonify({'success': False, 'message': 'Service not found'}), 404
    service = SERVICES[service_key]

    # Stop the service first (if running)
    status = check_service_status(service_key, force=True)
    if status.get('status') == 'running':
        WATCHDOG.setdefault(service_key, {'prev_running': True, 'stop_ts': time.time(),
                                          'restarts': deque(maxlen=RESTART_MAX + 2),
                                          'gaveup': False, 'wd_restarted': False,
                                          'last_cause': ''})['stop_ts'] = time.time()
        _wd_stop_ts_persist(service_key, time.time())
        try:
            pc.run_script(service['stop_script'], timeout=30)
        except Exception as e:
            return jsonify({'success': False, 'message': f'Failed to stop service before removing: {e}'})
    elif service.get('container_name') and service.get('generated'):
        # An exited container (e.g. a failed start) is not "running" but still
        # holds the name; without this it outlives the card.
        try:
            subprocess.run(['docker', 'rm', '-f', service['container_name']],
                           capture_output=True, timeout=30)
        except Exception:
            pass

    # Delete generated start/stop scripts (only for generated services; hand-written
    # services use scripts in ~/Desktop/AI that the user may want to keep)
    deleted_scripts = []
    if service.get('generated'):
        for script in (service.get('start_script'), service.get('stop_script')):
            if script and os.path.exists(script):
                try:
                    os.remove(script)
                    deleted_scripts.append(script)
                except Exception:
                    pass
        # Windows start scripts leave a pid file next to the scripts.
        pid_path = os.path.join(_scripts_dir(), f'mgr_{service_key}.pid')
        if os.path.exists(pid_path):
            try:
                os.remove(pid_path)
            except OSError:
                pass

    # Remove from the in-memory registry + persist to services.json
    del SERVICES[service_key]
    save_services_config()
    # A removed card must leave the gateway table as well (its route would keep
    # pointing at a port that nothing will ever own again).
    _litellm_routes_may_have_changed(f'service removed: {service_key}')

    # Drop the bound Hermes chat profile for a removed service (best-effort).
    profile = _hermes_profile_for_service(service_key, service)
    if profile:
        try:
            subprocess.run(['hermes', 'profile', 'delete', profile, '-y'],
                           capture_output=True, text=True, timeout=30, env=_hermes_env())
        except Exception:
            pass

    return jsonify({
        'success': True,
        'message': 'Service removed',
        'deleted_scripts': deleted_scripts,
    })

def _stop_all_local(shutdown=False):
    """Stop every running service (the body of /api/stop_all, callable without
    a request context — the AppImage's shutdown handler uses it so the manager
    dying also unloads the models and containers it manages).

    shutdown=True uses a short per-script budget: a dying process must not sit
    in `docker stop --time 60` for a minute while systemd counts down toward
    SIGKILL. Idempotent — already-stopped services are reported as such.
    """
    results = {}
    for key, service in list(SERVICES.items()):
        status = check_service_status(key, force=True)
        if status.get('status') == 'running':
            WATCHDOG.setdefault(key, {'prev_running': True, 'stop_ts': time.time(),
                                      'restarts': deque(maxlen=RESTART_MAX + 2),
                                      'gaveup': False, 'wd_restarted': False,
                                      'last_cause': ''})['stop_ts'] = time.time()
            _wd_stop_ts_persist(key, time.time())
            try:
                result = pc.run_script(service['stop_script'], timeout=8 if shutdown else 30)
                ok = result.returncode == 0
                results[key] = {'success': ok, 'message': 'stopped' if ok else result.stderr}
            except Exception as e:
                results[key] = {'success': False, 'message': str(e)}
        else:
            results[key] = {'success': True, 'message': 'not running'}
    return results


@app.route('/api/stop_all', methods=['POST'])
def stop_all():
    """Stop ALL services (unload every model), then force-purge stragglers.
    Used by the top-of-page 'Unload all' button. The graceful stop scripts
    don't always reclaim everything: llama.cpp/vLLM children can survive their
    service wrapper, and engine containers (Strata/Paiton) hold tens of GB of
    shared-memory weight caches that persist until the container itself stops
    — a reboot would do it, this button is the no-reboot version (user,
    2026-12-10). The purge summary rides along so the UI can say what died
    and how much RAM came back."""
    results = _stop_all_local()
    return jsonify({'success': True, 'results': results, 'purge': _purge_strays()})


# Never touch these even if a pattern matches (the Manager's own stack, and
# the Hermes agent — its profile name can contain 'strata').
PURGE_EXCLUDES = ('shim.py', '/app/app.py', 'gui.py', 'media_gallery.py',
                  'hermes', 'node_modules')

def _shmem_kb():
    try:
        with open('/proc/meminfo') as f:
            for ln in f:
                if ln.startswith('Shmem:'):
                    return int(ln.split()[1])
    except (OSError, ValueError):
        pass
    return 0

_HAS_PROC = os.path.isdir('/proc') and hasattr(os, 'getuid')


def _purge_keep_pids():
    """Our own pid and its ancestor chain: never kill our own launcher."""
    me = os.getpid()
    keep = {me, os.getppid()}
    if not _HAS_PROC:
        try:
            keep.update(p.pid for p in psutil.Process(me).parents())
        except psutil.Error:
            pass
        return keep
    p = me
    for _ in range(16):
        try:
            p = int(open(f'/proc/{p}/stat').read().split(')')[-1].split()[1])
        except (OSError, IndexError, ValueError):
            break
        if p <= 1:
            break
        keep.add(p)
    return keep


def _purge_owned_rss_kb(pid):
    """RSS in kB of a process run by our own user, or None if it belongs to
    someone else or is gone. /proc on Linux, psutil elsewhere (Windows has no
    uid: the owner is compared by user name)."""
    if _HAS_PROC:
        if os.stat(f'/proc/{pid}').st_uid != os.getuid():  # posix: inside the _HAS_PROC arm
            return None
        for ln in open(f'/proc/{pid}/status'):
            if ln.startswith('VmRSS:'):
                return int(ln.split()[1])
        return 0
    try:
        proc = psutil.Process(pid)
        if proc.username() != psutil.Process().username():
            return None
        return proc.memory_info().rss // 1024
    except psutil.Error:
        return None


def _purge_cmdline(pid):
    """Current command line of a pid, or None once it has exited."""
    if _HAS_PROC:
        if not os.path.exists(f'/proc/{pid}'):
            return None
        return open(f'/proc/{pid}/cmdline', 'rb').read().replace(b'\x00', b' ').decode('utf-8', 'replace')
    try:
        return ' '.join(psutil.Process(pid).cmdline())
    except psutil.Error:
        return None


def _purge_strays(dry_run=False):
    """Force-kill leftover model backends after a graceful stop-all.

    Scoped strictly to the service cards: for every tracked service we use
    its own process_pattern (same regex the status card uses) and its own
    container_name — no free-for-all signature sweep, so unrelated
    strata/venv processes are never touched. llama.cpp/vLLM children can
    survive their stop script, and engine containers hold tens of GB of
    shared-memory weight caches that persist until the container itself
    stops (a reboot would do it; this button is the no-reboot version,
    user 2026-12-10). Process kills are same-UID only and exclude our own
    tree; reports freed Shmem — that's where MoE caches live."""
    before = _shmem_kb()
    keep = _purge_keep_pids()
    killed = []
    for key, service in SERVICES.items():
        pattern = service.get('process_pattern')
        if not pattern:
            continue
        try:
            rx = pc.process_regex(pattern)
        except re.error:
            continue
        for pid, cmd in _proc_snapshot():
            if pid in keep or not rx.search(cmd):
                continue
            if any(x in cmd.lower() for x in PURGE_EXCLUDES):
                continue
            try:
                rss = _purge_owned_rss_kb(pid)
            except (OSError, ValueError):
                continue
            if rss is None:
                continue
            if dry_run:
                killed.append({'pid': pid, 'service': key, 'rss_kb': rss,
                               'cmd': cmd[:120], 'dry': True})
                continue
            try:
                os.kill(pid, signal.SIGTERM)
                killed.append({'pid': pid, 'service': key, 'rss_kb': rss,
                               'cmd': cmd[:120]})
            except OSError:
                pass
    containers = []
    if not dry_run:
        for key, service in SERVICES.items():
            name = service.get('container_name')
            if not name:
                continue
            try:
                r = subprocess.run(['docker', 'stop', '-t', '25', name],
                                   capture_output=True, text=True, timeout=40)
                if r.returncode == 0:
                    containers.append(name)
            except Exception:
                pass
            # Stop leaves the container (and its published-port allocation,
            # which dockerd itself holds since -use-listen-fd) sitting there
            # exited. That leftover is what Unload all could never clear on
            # 2026-12-19: the card read as stopped while :8080 stayed bound.
            # Removal is what the start scripts do anyway (`docker rm -f`
            # before `docker run`), so an unloaded card owns nothing back.
            try:
                subprocess.run(['docker', 'rm', '-f', name], capture_output=True, timeout=30)
            except Exception:
                pass
        # Escalate survivors (re-check the pattern so a recycled pid can't be hit).
        for k in killed:
            try:
                cmd = _purge_cmdline(k['pid'])
                if cmd is None:
                    continue
                rx = pc.process_regex(SERVICES[k['service']]['process_pattern'])
                if rx.search(cmd) and not any(x in cmd.lower() for x in PURGE_EXCLUDES):
                    # Windows has no SIGKILL; os.kill there always terminates.
                    os.kill(int(k['pid']), pc.SIG_KILL)
            except (OSError, KeyError, re.error):
                pass
        time.sleep(1)
    after = _shmem_kb() if not dry_run else before
    # The purge's own report card: a button that says 'purged' while a card's
    # port is still bound sends the user straight back into the same 409. Name
    # the holder per port so Unload all admits what it could not reach (and
    # what to run for it) instead of implying it fixed everything.
    ports_held = {}
    if not dry_run:
        for key, service in SERVICES.items():
            port = (service.get('default_params') or {}).get('port')
            if port is None:
                continue
            try:
                port = int(port)
            except (TypeError, ValueError):
                continue
            if _port_in_use(port):
                ports_held[str(port)] = _port_holder_report(port)['text']
    return {'killed': killed, 'containers': containers, 'ports_still_held': ports_held,
            'freed_gb': round(max(0, before - after) / 1048576.0, 1) if not dry_run else 0.0}

@app.route('/api/hermes/switch', methods=['POST'])
def switch_hermes_port():
    """Switch Hermes to point at a specific vLLM port (so the user can keep
    talking to the agent while the Paiton service is stopped for a dual-card cutover).
    
    Example: POST /api/hermes/switch {"port": 8002}
    """
    data = request.get_json(silent=True) or {}
    port = data.get('port')
    if not port or not (1024 <= int(port) <= 65535):
        return jsonify({'success': False, 'message': 'Invalid port'}), 400

    port = int(port)
    base_url = f'http://127.0.0.1:{port}/v1'

    # 1. Update the Hermes config (the manager's minimal PATH lacks the hermes CLI;
    #    add its bin dir explicitly)
    try:
        env = os.environ.copy()
        env['PATH'] = env.get('PATH', '') + os.pathsep + installer.hermes_extra_path()
        result = subprocess.run(
            ['hermes', 'config', 'set', 'model.base_url', base_url],
            capture_output=True, text=True, timeout=_HERMES_CLI_T, env=env
        )
        if result.returncode != 0:
            return jsonify({'success': False, 'message': f'Failed to set config: {result.stderr}'})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})

    # 2. Restart the Hermes gateway (from the manager's backend, not the gateway itself)
    try:
        if pc.IS_WINDOWS:
            # No systemd user service there: the CLI restarts its own gateway.
            # Going through systemctl instead would report failure AFTER the
            # config above was already written, which is the worst possible
            # order -- Hermes is pointed at the new port either way.
            hb = _hermes_bin()
            if not hb:
                return jsonify({
                    'success': False,
                    'message': f'Config set to {base_url}, but the hermes CLI was '
                               'not found to restart its gateway',
                })
            result = subprocess.run(
                [hb, 'gateway', 'restart'],
                capture_output=True, text=True, timeout=30
            )
            err = (result.stderr or result.stdout or '').strip()
        else:
            result = subprocess.run(
                ['systemctl', '--user', 'restart', 'hermes-gateway'],
                capture_output=True, text=True, timeout=15
            )
            err = result.stderr
        if result.returncode != 0:
            return jsonify({
                'success': False,
                'message': f'Config set to {base_url}, but gateway restart failed: {err}',
            })
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})

    return jsonify({
        'success': True,
        'message': f'Hermes switched to port {port} ({base_url}). Gateway restarting.',
        'port': port,
        'base_url': base_url
    })

@app.route('/api/hermes/current', methods=['GET'])
def get_hermes_current():
    """Return the port Hermes is currently pointed at (model.base_url in its config)."""
    import re
    try:
        env = os.environ.copy()
        env['PATH'] = env.get('PATH', '') + os.pathsep + installer.hermes_extra_path()
        result = subprocess.run(
            ['hermes', 'config', 'get', 'model.base_url'],
            capture_output=True, text=True, timeout=10, env=env
        )
        if result.returncode != 0:
            return jsonify({'success': False, 'message': f'Failed to read config: {result.stderr}'})
        base_url = result.stdout.strip()
        m = re.search(r':(\d{2,5})', base_url)
        if not m:
            return jsonify({'success': False, 'message': f'No port found in base_url: {base_url}'})
        return jsonify({'success': True, 'port': int(m.group(1)), 'base_url': base_url})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})

@app.route('/api/hermes/context', methods=['GET'])
def get_hermes_context():
    """Return the current Hermes model.context_length (the global context pin)."""
    try:
        env = os.environ.copy()
        env['PATH'] = env.get('PATH', '') + os.pathsep + installer.hermes_extra_path()
        result = subprocess.run(
            ['hermes', 'config', 'get', 'model.context_length'],
            capture_output=True, text=True, timeout=10, env=env
        )
        if result.returncode != 0:
            return jsonify({'success': False, 'message': f'Failed to read context_length: {result.stderr}'})
        return jsonify({'success': True, 'context_length': int(result.stdout.strip())})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})

@app.route('/api/hermes/context', methods=['POST'])
def set_hermes_context():
    """Force a specific Hermes context_length (overrides auto-detect from the model server).

    Example: POST /api/hermes/context {"context_length": 245000}
    Set to 0 to restore auto-detect.
    """
    data = request.get_json(silent=True) or {}
    ctx = data.get('context_length')
    if ctx is None:
        return jsonify({'success': False, 'message': 'context_length is required'}), 400
    try:
        ctx = int(ctx)
    except (ValueError, TypeError):
        return jsonify({'success': False, 'message': 'context_length must be an integer'}), 400
    if not (0 <= ctx <= 262144):
        return jsonify({'success': False, 'message': 'context_length must be 0-262144'}), 400

    try:
        env = os.environ.copy()
        env['PATH'] = env.get('PATH', '') + os.pathsep + installer.hermes_extra_path()
        result = subprocess.run(
            ['hermes', 'config', 'set', 'model.context_length', str(ctx)],
            capture_output=True, text=True, timeout=_HERMES_CLI_T, env=env
        )
        if result.returncode != 0:
            return jsonify({'success': False, 'message': f'Failed to set context_length: {result.stderr}'})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})

    # Verify it landed
    try:
        env = os.environ.copy()
        env['PATH'] = env.get('PATH', '') + os.pathsep + installer.hermes_extra_path()
        verify = subprocess.run(
            ['hermes', 'config', 'get', 'model.context_length'],
            capture_output=True, text=True, timeout=10, env=env
        )
        if verify.returncode == 0:
            ctx = int(verify.stdout.strip())
    except Exception:
        pass

    return jsonify({
        'success': True,
        'message': f'Hermes context_length set to {ctx}',
        'context_length': ctx
    })

# ---- Chat harness attach (service-card dropdown; experimental) ---------
# Each service card picks which chat harness its sidebar Chat button
# launches: Hermes (default — VCC compaction + OV-plugin recall) or one of
# the experimental harnesses (OpenCode/OpenClaw/OpenHands Canvas), which all
# share the OpenViking long-term memory through the MCP bridge
# (scripts/register_ov_mcp.sh). The harness URL is resolved by the same
# /api/hermes/webapp-link endpoint the chat buttons already call, so the
# frontend contract is unchanged.
CHAT_HARNESS_KINDS = ('hermes', 'opencode', 'openclaw', 'openhands', 'localai', 'litellm')
_harness_procs = {}          # service_key (or '__openhands__') -> Popen we started


def _harness_bin(kind):
    if kind == 'localai':
        # LocalAI is a media-catalog engine, not an npm tool: the binary is
        # there whenever its card shows installed. Windows name comes from the
        # installer (local-ai.exe), matching installer.detect_media_backend.
        d = os.path.expanduser(str(installer.MEDIA_BACKENDS['localai']['dir']))
        p = os.path.join(d, pc.exe_name('local-ai'))
        return p if os.access(p, os.X_OK) else None
    bins = {'opencode': 'opencode', 'openclaw': 'openclaw', 'openhands': 'agent-canvas'}
    name = bins.get(kind)
    if not name:
        return None
    found = shutil.which(name)
    if found:
        return found
    return pc.npm_cli_path(name)


def _port_listening(port, host='127.0.0.1', ttl=0):
    """Is anything listening on this port right now?

    Delegates to installer._port_listening, which answers from one read of the
    listener table. The socket version this replaces cost 0.4 s per CLOSED port
    on Windows -- a connect to a closed loopback port is not refused there, it
    waits out its timeout -- and /api/services asks about half a dozen harness
    ports per request (2.4 s measured on the Windows test VM). ttl=0 (the
    default) keeps the 'ask now' behaviour the start/stop wait loops depend
    on; callers that only want 'is this card up in this poll' pass a few
    seconds so one table read serves the whole build.
    """
    return installer._port_listening(port, ttl=ttl, host=host)


def _harness_base_url(service_key, service):
    """The OpenAI-compatible URL a harness should be pointed at. Cloud endpoint
    cards carry their provider's own URL (chat_base_url); service cards resolve
    to the engine port (or the metrics shim in front of it)."""
    b = (service.get('chat_base_url') or '').strip()
    if b:
        return b.rstrip('/')
    return f'http://127.0.0.1:{_service_api_port(service_key, service)}/v1'


def _harness_opencode_port(service_key):
    """One `opencode serve` per card on a stable port. Cards under SERVICES
    keep the historical 4711+index map; cloud cards (key 'cloud-<eid>') live
    from 4761 up so they can never land on a service's port."""
    if service_key in SERVICES:
        return 4711 + sorted(SERVICES).index(service_key)
    if service_key.startswith('cloud-'):
        eid = service_key[len('cloud-'):]
        ids = sorted(_cloud_load().keys())
        return 4761 + (ids.index(eid) if eid in ids else 0)
    return 4711


def _cloud_ep_for_key(service_key):
    """Reverse of the 'cloud-<eid>' harness key back to the cloud.json record
    ({} for anything else) — needed by _stop_harness' openhands sweep."""
    if service_key.startswith('cloud-'):
        return _cloud_load().get(service_key[len('cloud-'):]) or {}
    return {}


def _stop_harness(service_key):
    """Terminate a harness process this backend started for the service."""
    p = _harness_procs.pop(service_key, None)
    # LocalAI: drop this card's proxy model, but the engine itself stays up —
    # its lifecycle belongs to the media card, the user may be chatting with
    # LocalAI-served gallery models right now.
    if (SERVICES.get(service_key) or _cloud_ep_for_key(service_key)).get(
            'chat_harness') == 'localai':
        try:
            d = Path(os.path.expanduser(str(installer.MEDIA_BACKENDS['localai']['dir'])))
            (d / 'models' / f'{_localai_harness_name(service_key)}.yaml').unlink(missing_ok=True)
            (d / '.manager-keys' / f'{_localai_harness_name(service_key)}.key').unlink(missing_ok=True)
        except Exception:
            pass
    # Agent Canvas is shared across services AND daemonizes: the launcher
    # handle dies while its node/uvx children keep running under their own
    # process groups — pattern-kill the whole stack when the service being
    # stopped uses it (the next Chat click relaunches it).
    if (SERVICES.get(service_key) or _cloud_ep_for_key(service_key)).get(
            'chat_harness') == 'openhands':
        _harness_procs.pop('__openhands__', None)
        for pat in ('agent-canvas', 'openhands-agent-server', 'openhands-automation'):
            try:
                # pkill does not exist on Windows, and SIGTERM is what these
                # stacks want (they flush their session store on the way out).
                for _pid in pc.pids_matching(pat):
                    pc.kill_tree(_pid, grace=3)
            except Exception:
                pass
    if p and p.poll() is None:
        try:
            p.terminate()
            for _ in range(20):
                if p.poll() is not None:
                    break
                time.sleep(0.25)
            if p.poll() is None:
                p.kill()
        except Exception:
            pass


OPENCLAW_PROVIDER_ID = 'llm-manager'


def _openclaw_point_at(service_key, service):
    """Point the OpenClaw agent at this service card's OpenAI endpoint.
    Writes models.providers['llm-manager'] + agents.defaults.model.primary
    into ~/.openclaw/openclaw.json; restarts the gateway only when the
    values actually change (loopback provider = auth 'none')."""
    cfg_path = Path.home() / '.openclaw' / 'openclaw.json'
    if not cfg_path.exists():
        return
    model_id = _service_model_id(service_key, service)
    if not model_id:
        return
    want_provider = {
        'baseUrl': _harness_base_url(service_key, service),
        'api': 'openai-completions',
        # Loopback providers with no card key = auth 'none' semantics; cards
        # WITH a key (Strata engines enforce one) keep the card's own key.
        'apiKey': service.get('api_key') or 'llm-manager-local',
        'timeoutSeconds': 600,
        'models': [{'id': model_id, 'name': model_id,
                    'input': ['text'],
                    'cost': {'input': 0, 'output': 0, 'cacheRead': 0, 'cacheWrite': 0},
                    'contextWindow': 32768, 'maxTokens': 8192}],
    }
    want_primary = f'{OPENCLAW_PROVIDER_ID}/{model_id}'
    try:
        cfg = json.loads(cfg_path.read_text() or '{}')
    except Exception:
        return
    provs = cfg.setdefault('models', {}).setdefault('providers', {})
    cfg['models'].setdefault('mode', 'merge')
    agents = cfg.setdefault('agents', {}).setdefault('defaults', {})
    changed = (provs.get(OPENCLAW_PROVIDER_ID) != want_provider
               or (agents.get('model') or {}).get('primary') != want_primary)
    if not changed:
        return
    provs[OPENCLAW_PROVIDER_ID] = want_provider
    agents['model'] = {'primary': want_primary}
    cfg_path.write_text(json.dumps(cfg, indent=2))
    if pc.IS_WINDOWS:
        # Nothing restarts openclaw here (no systemd); the harness entry point
        # refuses the kind on Windows, so this is belt-and-braces for a config
        # edit made by some other path.
        return
    subprocess.run(['systemctl', '--user', 'restart', 'openclaw-gateway'],
                   capture_output=True, timeout=30)
    for _ in range(20):
        if _port_listening(18789):
            return
        time.sleep(0.5)


def _openhands_point_at(service_key, service):
    """Seed + activate an 'llm-manager' LLM profile in Agent Canvas pointing
    at this service card (POST /api/profiles + /activate on the agent-server).
    Run on every canvas launch/chat-click so the first-run wizard never asks
    for a key and a wizard save can't strand the deployment unconfigured."""
    key_file = Path.home() / '.openhands' / 'agent-canvas' / 'api-key.txt'
    sess_key = None
    for _ in range(24):  # key file appears only after the canvas first boot
        if key_file.exists():
            sess_key = key_file.read_text().strip()
            break
        time.sleep(2.5)
    if not sess_key:
        return
    # Engine port (or the metrics shim in front of it), or the provider's own
    # URL for cloud endpoint cards (see _harness_base_url).
    base = _harness_base_url(service_key, service)
    card_key = service.get('api_key') or ''
    model_id = None
    try:  # live /v1/models: Strata serves its own lowercased id, not the card name
        import urllib.request
        req = urllib.request.Request(f'{base}/models',
                                     headers={'Authorization': f'Bearer {card_key}'})
        model_id = json.loads(urllib.request.urlopen(req, timeout=10).read())['data'][0]['id']
    except Exception:
        model_id = _service_model_id(service_key, service)
    if not model_id:
        return
    body = json.dumps({'llm': {'model': f'openai/{model_id}',
                               'base_url': base,
                               'api_key': card_key,
                               'max_input_tokens': 32768, 'max_output_tokens': 4096,
                               'stream': False},
                       'include_secrets': True}).encode()
    import urllib.request
    def post(path):
        req = urllib.request.Request(f'http://127.0.0.1:18000{path}', data=b'{}' if path.endswith('activate') else body,
                                     method='POST',
                                     headers={'X-Session-API-Key': sess_key,
                                              'Content-Type': 'application/json'})
        return urllib.request.urlopen(req, timeout=15).status
    try:
        post('/api/profiles/llm-manager')
        post('/api/profiles/llm-manager/activate')
    except Exception:
        pass  # canvas may not expose profile endpoints on older versions


def _localai_harness_name(service_key):
    """File/model name of the per-service LocalAI proxy config."""
    return 'manager-' + re.sub(r'[^a-z0-9]+', '-', service_key.lower()).strip('-')


def _ov_mcp_conf():
    """(base_url, account, user, api_key) for the OpenViking MCP bridge, or
    None when OpenViking isn't installed / has no usable key."""
    conf = Path.home() / '.openviking' / 'ovcli.conf'
    if not conf.exists():
        return None
    try:
        c = json.loads(conf.read_text())
    except Exception:
        return None
    key = c.get('api_key') or c.get('root_api_key') or ''
    if not key:
        return None
    return ((c.get('url') or 'http://127.0.0.1:1934').rstrip('/'),
            c.get('account', 'j'), c.get('user', 'j'), key)


def _ov_mcp_for_localai():
    """The `mcp:` block LocalAI model configs take, wiring the same OpenViking
    MCP bridge every harness shares — or None when OpenViking isn't installed.
    LocalAI's model-level remote MCP speaks static bearer tokens; the OV
    bridge accepts that when account/user ride in the URL (verified live).
    Model-level MCP reaches LocalAI's backend agent loop; the 5.x chat app
    additionally needs the instance connector below (verified live)."""
    m = _ov_mcp_conf()
    if not m:
        return None
    base, account, user, key = m
    url = f'{base}/mcp?account_id={account}&user_id={user}'
    servers = {'mcpServers': {'openviking': {'url': url, 'token': key}}}
    # auto: plain /v1/chat/completions clients cannot send metadata.mcp_servers,
    # so enable every configured server when the request names none.
    return {'auto': True, 'remote': json.dumps(servers, indent=2)}


def _ov_mcp_connector_payload():
    """POST body for LocalAI's instance-level MCP connector registry
    (/api/chats/mcp-connectors) — the ONLY way its 5.x chat app attaches MCP
    tools; model yaml mcp: blocks never show up in the chat tool list. The
    bridge wants the account/user headers plus the bearer key (verified live:
    connector test lists all 27 OV tools). None when OV isn't installed."""
    m = _ov_mcp_conf()
    if not m:
        return None
    base, account, user, key = m
    return {'name': 'openviking', 'transport': 'http', 'url': f'{base}/mcp',
            'headers': {'X-OpenViking-Account': account, 'X-OpenViking-User': user},
            'token': key, 'enabled': True}


def _seed_localai_ov_connectors(port):
    """Create the OpenViking connector on the LocalAI instance once so every
    chat — proxy models AND LocalAI's own gallery models — gets viking
    recall/write-back as chat tools. Best-effort: an older LocalAI without
    the endpoint, or a bridge that's down, just leaves chats as they were."""
    payload = _ov_mcp_connector_payload()
    if not payload:
        return
    try:
        import requests
        b = f'http://127.0.0.1:{port}'
        # A loopback OV bridge counts as 'private' to LocalAI's SSRF guard,
        # which refuses connector URLs by default.
        requests.post(f'{b}/api/settings',
                      json={'mcp_connectors_allow_private': True}, timeout=5)
        r = requests.get(f'{b}/api/chats/mcp-connectors', timeout=5)
        if payload['name'] in {c.get('name') for c in (r.json() or {}).get('connectors', [])}:
            return
        requests.post(f'{b}/api/chats/mcp-connectors', json=payload, timeout=10)
    except Exception:
        pass


def _start_harness(kind, service_key, service):
    """Ensure the harness web UI answers and return its URL. Raises with a
    user-readable message when the harness is missing or won't come up."""
    if kind == 'litellm':
        # 'Harness' here means the gateway itself: ensure it is up with fresh
        # routes and hand back its URL.
        ok, msg = _litellm_ensure_running()
        if not ok:
            raise RuntimeError(msg)
        return f'http://127.0.0.1:{installer.MEDIA_BACKENDS["litellm"]["port"]}/'
    binp = _harness_bin(kind)
    if not binp:
        raise RuntimeError(f'{kind} is not installed — install it from the Frontend Installers first.')
    if kind == 'openclaw':
        if pc.IS_WINDOWS:
            # OpenClaw installs its own systemd user service and its installer is
            # a bash script; there is no Windows installer kind for it yet. Say so
            # instead of letting systemctl raise WinError 2 two frames up.
            raise RuntimeError('OpenClaw runs as a systemd user service here and has '
                               'no Windows installer yet (docs/windows-parity-plan.md).')
        # openclaw installs its own systemd user service; the Control UI is
        # served by the Gateway itself on :18789.
        _openclaw_point_at(service_key, service)
        r = subprocess.run(['systemctl', '--user', 'is-active', 'openclaw-gateway'],
                           capture_output=True, text=True, timeout=10)
        if (r.stdout or '').strip() != 'active':
            subprocess.run(['systemctl', '--user', 'start', 'openclaw-gateway'],
                           capture_output=True, timeout=30)
        for _ in range(20):
            if _port_listening(18789):
                return 'http://127.0.0.1:18789'
            time.sleep(0.5)
        raise RuntimeError('OpenClaw Gateway did not come up on :18789 — check "openclaw gateway status".')
    if kind == 'openhands':
        # Agent Canvas keeps LLM settings per conversation in its own UI, so
        # one shared instance serves every service. Default port 8000 would
        # collide with the vLLM :8000 service, so pin it to 8123.
        p = _harness_procs.get('__openhands__')
        if not (p and p.poll() is None) and not _port_listening(8123):
            p = subprocess.Popen([binp, '-p', '8123'], **pc.detached_kwargs(),
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            _harness_procs['__openhands__'] = p
        for _ in range(30):
            if _port_listening(8123):
                reg = str(REPO_DIR / 'scripts' / 'register_ov_mcp.sh')
                # POSIX-only helper: the canvas itself runs on Windows (uvx), but
                # this MCP registration is a bash script, and spawning bash there
                # raises FileNotFoundError after the canvas already came up.
                if os.path.exists(reg) and not pc.IS_WINDOWS:
                    subprocess.Popen(['bash', reg, 'openhands', '30'],
                                     **pc.detached_kwargs())
                _openhands_point_at(service_key, service)
                return 'http://127.0.0.1:8123'
            time.sleep(0.5)
        # First uvx boot downloads the whole SDK — minutes, not seconds. The
        # canvas launcher daemonizes (its children outlive the Popen handle),
        # so p.poll() proves nothing: check for a live canvas process or a
        # responding agent-server instead, and hand back the URL if either is
        # there — the tab can just reload once boot finishes.
        alive = _port_listening(18000)
        if not alive:
            # pgrep does not exist on Windows, and the answer is the same on
            # every platform: is there a canvas process that has not reached its
            # port yet? _proc_snapshot is the cross-platform process list already
            # used by the card liveness sweep, cached once per second.
            try:
                alive = any('agent-canvas' in cmd for _pid, cmd in _proc_snapshot())
            except Exception:
                pass
        if alive:
            reg = str(REPO_DIR / 'scripts' / 'register_ov_mcp.sh')
            if os.path.exists(reg) and not pc.IS_WINDOWS:  # bash helper, see above
                subprocess.Popen(['bash', reg, 'openhands', '30'],
                                 **pc.detached_kwargs())
            return 'http://127.0.0.1:8123'
        raise RuntimeError('Agent Canvas did not come up on :8123 — it needs Node 24+ and uv (uvx).')
    if kind == 'opencode':
        # One `opencode serve` per service on a stable port, with a
        # per-service config dir pointing OpenCode at THIS service's
        # OpenAI-compatible endpoint (opencode.json in cwd is honoured).
        port = _harness_opencode_port(service_key)
        cfg = Path.home() / '.llm-manager' / 'harness' / 'opencode' / service_key
        # OpenCode sessions must anchor to a working directory; the picker it
        # shows otherwise confuses chat-only users. Land straight in a new
        # session in this service's scratch dir instead.
        # NOTE: the 1.19.x web UI ignores /new-session?directory= deep links —
        # it opens its own project picker. serve already runs with cwd=cfg, so
        # the scratch dir is the natural pick there.
        if _port_listening(port):
            return f'http://127.0.0.1:{port}'
        p = _harness_procs.get(service_key)
        if not (p and p.poll() is None):
            cfg.mkdir(parents=True, exist_ok=True)
            # Engine port, or the metrics shim in front of it when the shim is
            # really serving this card (see _harness_base_url) — a shim that is
            # only listening turns the harness silent instead of informative.
            # Cloud cards: the provider URL itself.
            model_id = _service_model_id(service_key, service)
            conf = {
                '$schema': 'https://opencode.ai/config.json',
                'provider': {'llmmanager': {
                    'npm': '@ai-sdk/openai-compatible',
                    'name': service.get('name') or 'LLM-Manager',
                    'options': {'baseURL': _harness_base_url(service_key, service),
                                'apiKey': service.get('api_key', '')},
                }},
            }
            if model_id:
                conf['provider']['llmmanager']['models'] = {model_id: {'name': model_id}}
                conf['model'] = f'llmmanager/{model_id}'
            oc_conf = cfg / 'opencode.json'
            oc_conf.write_text(json.dumps(conf, indent=2))
            # The provider config carries the card's apiKey inline — owner-only.
            try:
                os.chmod(oc_conf, 0o600)
            except OSError:
                pass
            p = subprocess.Popen([binp, 'serve', '--port', str(port)], cwd=str(cfg),
                                 **pc.detached_kwargs(),
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            _harness_procs[service_key] = p
        for _ in range(30):
            if _port_listening(port):
                return f'http://127.0.0.1:{port}'
            time.sleep(0.5)
        raise RuntimeError(f'opencode serve did not come up on :{port} — run "opencode serve" by hand to see the error.')
    if kind == 'localai':
        # LocalAI is an engine AND a full web frontend: its UI talks to
        # LocalAI's own /v1, and a 'cloud-proxy' model config makes any
        # OpenAI-compatible endpoint one of its models. So write a
        # per-service proxy model pointing at THIS card and hand back the
        # UI on its engine port — same zero-manual-steps rule as the other
        # harnesses. LocalAI hot-loads model configs; the engine itself is
        # left owned by its media card (not a per-service harness process).
        spec = installer.MEDIA_BACKENDS['localai']
        d = Path(os.path.expanduser(str(spec['dir'])))
        port = int(str(spec['port']))
        model_id = _service_model_id(service_key, service)
        base = _harness_base_url(service_key, service)
        name = _localai_harness_name(service_key)
        proxy = {
            'mode': 'passthrough',
            'provider': 'openai',
            'upstream_url': base.rstrip('/') + '/chat/completions',
            'upstream_model': model_id,
            'request_timeout_seconds': 600,
        }
        # Upstream key via file, not inline: the plaintext proxy.api_key is a
        # newer additive field that older LocalAI builds silently ignore (the
        # request then reaches the upstream unauthenticated — verified live).
        # api_key_file is read at backend load and works regardless of whether
        # LocalAI was already running.
        if service.get('api_key'):
            keys = d / '.manager-keys'
            keys.mkdir(parents=True, exist_ok=True)
            kf = keys / f'{name}.key'
            kf.write_text(service['api_key'])
            os.chmod(kf, 0o600)
            proxy['api_key_file'] = str(kf)
        conf = {'name': name, 'backend': 'cloud-proxy', 'proxy': proxy,
                # Without declared use cases the 5.x chat app keeps the model
                # out of its picker ("No chat model", verified live): the
                # capabilities endpoint only reports backend-inferred flags,
                # and cloud-proxy infers none. known_usecases is authoritative.
                'known_usecases': ['chat', 'llm'],
                'features': {'functions': True},
                # Trusted local upstream — keep the PII scrubber off so the
                # chat is byte-identical to talking to the engine directly.
                'pii': {'enabled': False}}
        if model_id:
            conf['parameters'] = {'model': model_id}
        # Same OpenViking long-term memory the agent harnesses get, attached
        # per-model so LocalAI's own chats and agents gain find/read/remember.
        ov = _ov_mcp_for_localai()
        if ov:
            conf['mcp'] = ov
            # Quantized local models often answer MCP calls as raw text
            # instead of a structured tool call; forcing a reasoning step
            # before tool selection makes them comply (verified live).
            conf['agent'] = {'max_iterations': 8, 'force_reasoning_tool': True}
        import yaml
        models = d / 'models'
        models.mkdir(parents=True, exist_ok=True)
        yf = models / f'{name}.yaml'
        yf.write_text(yaml.safe_dump(conf))
        if ov:
            # the OV token lives in this file now
            os.chmod(yf, 0o600)
        if not _port_listening(port):
            env = dict(os.environ)
            env['LOCALAI_MODULES'] = 'all'  # same shape as the media-card launch
            subprocess.Popen([str(d / pc.exe_name('local-ai')),
                              '--address', f'127.0.0.1:{port}'],
                             cwd=str(d), env=env, **pc.detached_kwargs(),
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(60):
            if _port_listening(port):
                break
            time.sleep(0.5)
        else:
            raise RuntimeError(f'LocalAI did not come up on :{port} — check its engine card Logs.')
        # cloud-proxy ships as a LocalAI gallery backend: install it once on
        # first use (the same call the Backends page makes). A fresh backend
        # loads on demand per model — no engine restart needed.
        if not (d / 'backends' / 'cloud-proxy').exists():
            try:
                import requests
                r = requests.post(f'http://127.0.0.1:{port}/backends/library/install',
                                  json={'sourceId': 'official-backends',
                                        'name': 'cloud-proxy', 'version': 'latest'},
                                  timeout=15)
                job = (r.json() or {}).get('status_url')
                for _ in range(60):
                    j = (requests.get(job, timeout=10).json() or {}) if job else {}
                    if j.get('processed') or j.get('phase') == 'done':
                        break
                    time.sleep(2)
            except Exception:
                pass  # the chat then reports "backend not installed"; a re-click retries
        # Chats take MCP tools from the instance connector registry, not the
        # model yaml: seed the OpenViking connector so every LocalAI chat has
        # viking memory (idempotent, best-effort).
        _seed_localai_ov_connectors(port)
        return f'http://127.0.0.1:{port}'
    raise RuntimeError(f'unknown chat harness: {kind}')


@app.route('/api/services/<service_key>/chat-harness', methods=['POST'])
def set_chat_harness(service_key):
    """Remember which chat harness this service's Chat button should open."""
    if service_key not in SERVICES:
        return jsonify({'success': False, 'message': 'Service not found'}), 404
    kind = ((request.get_json(silent=True) or {}).get('harness') or 'hermes')
    if kind not in CHAT_HARNESS_KINDS:
        return jsonify({'success': False, 'message': f'Unknown harness: {kind}'}), 400
    # Switching harnesses tears down any harness process we started for it;
    # the next Chat click brings up the newly selected one.
    _stop_harness(service_key)
    if kind == 'hermes':
        SERVICES[service_key].pop('chat_harness', None)
    else:
        SERVICES[service_key]['chat_harness'] = kind
    save_services_config()
    return jsonify({'success': True, 'harness': kind})


@app.route('/api/hermes/webapp-link', methods=['GET'])
def get_hermes_webapp_link():
    """Mint a fresh one-use sign-in link for the Hermes Webapp (port 9120) so the
    manager UI can open it in a new tab and sign that browser in.

    The Webapp authenticates each browser with a one-use launch ticket
    (``/webapp/launch#ticket=<onetime> valid ~60s), minted by the running gateway. A
    plain new tab at the base URL has no session token and shows "Sign in to
    Hermes". We ask ``hermes webapp`` for a fresh link and hand it back; the
    button opens it immediately (well inside the 60s window).

    Optional ?profile=<name> param mints the link for that profile (default:
    the active/default profile).

    Optional ?service=<service_key> param (preferred, used by the per-service
    chat buttons) resolves the right profile from the service's loader — big ->
    default, lmstudio -> its :45987 profile, strata_* -> a per-service profile that is
    created on first use and bound to that service's model/port/key.
    """
    profile = request.args.get('profile', '')
    service_key = request.args.get('service', '')
    cloud_id = request.args.get('cloud', '')
    if cloud_id:
        # Cloud card chat button: a full Hermes session against a saved cloud
        # endpoint. Same profile machinery as the service cards, but bound to
        # the provider's own URL — there is no local engine to pre-flight, so
        # the pre-flight is the provider probe itself (/v1/models).
        ep = _cloud_load().get(cloud_id)
        if ep is None:
            return jsonify({'success': False,
                            'message': f'Unknown cloud endpoint: {cloud_id}'}), 400
        probe = _cloud_probe(cloud_id)
        model = (request.args.get('model') or '').strip()[:160] or (ep.get('model') or '')
        if not model and probe and probe.get('models'):
            model = probe['models'][0]
        harness = (ep.get('chat_harness') or 'hermes')
        if not request.args.get('force'):
            if probe and not probe['ok']:
                return jsonify({'success': False, 'message':
                                f'The cloud endpoint probe failed ({probe.get("error") or "unreachable"}) — a '
                                f'chat tab on it would only ever time out. force=1 opens anyway.'}), 503
            if harness == 'hermes' and not model:
                return jsonify({'success': False, 'message':
                                'No model selected and the endpoint lists none — pick one on the card '
                                'first (force=1 to open anyway).'}), 503
        if harness != 'hermes':
            # The card picked an experimental frontend — same _start_harness
            # path the service Chat buttons use, with a pseudo-service whose
            # chat_base_url is the provider's own URL (no local engine).
            try:
                url = _start_harness(harness, f'cloud-{cloud_id}', {
                    'name': ep.get('name') or 'Cloud',
                    'api_key': ep.get('api_key') or '',
                    'model': model,
                    'chat_base_url': ep.get('base_url') or '',
                })
            except Exception as e:
                return jsonify({'success': False, 'message': str(e)}), 500
            return jsonify({'success': True, 'url': url, 'harness': harness})
        try:
            profile = _ensure_cloud_hermes_profile(cloud_id, ep, model)
        except Exception as e:
            return jsonify({'success': False,
                            'message': f'Could not prepare the chat profile: {e}'}), 500
    if service_key:
        service = SERVICES.get(service_key)
        if service is None:
            return jsonify({'success': False, 'message': f'Unknown service: {service_key}'}), 400
        # A service card can attach an experimental chat harness (OpenCode/
        # OpenClaw/OpenHands) instead of Hermes — the Chat button then opens
        # that harness's own web UI instead of a Hermes webapp tab.
        harness = (service.get('chat_harness') or 'hermes')
        if harness == 'litellm':
            # Chat THROUGH the LiteLLM gateway: the local model first, cloud
            # endpoints as fallback, plus the gateway's wire translations.
            ok, msg = _litellm_ensure_running()
            if not ok:
                return jsonify({'success': False, 'message': msg}), 503
            eport = int(service.get('default_params', {}).get('port')
                        or service.get('port') or 0)
            if eport and not _port_listening(eport) and not request.args.get('force'):
                return jsonify({'success': False, 'message':
                                f'Nothing is listening on port {eport} — start this service first '
                                '(its gateway route only exists while it runs; the chat would '
                                'silently fall back to Cloud).'}), 503
            try:
                profile = _point_hermes_profile_at_gateway(service_key, service)
            except Exception as e:
                return jsonify({'success': False,
                                'message': f'Could not bind the chat profile to the gateway: {e}'}), 500
        elif harness != 'hermes':
            try:
                url = _start_harness(harness, service_key, service)
            except Exception as e:
                return jsonify({'success': False, 'message': str(e)}), 500
            return jsonify({'success': True, 'url': url, 'harness': harness})
        else:
            try:
                if service_key.startswith('strata_'):
                    profile = _ensure_strata_hermes_profile(service_key, service)
                else:
                    profile = _ensure_hermes_profile(service_key, service)
            except Exception as e:
                return jsonify({'success': False, 'message': f'Could not prepare the chat profile: {e}'}), 500
            # A Hermes tab pointed at a server with nothing behind it reproduces
            # exactly the Dec 7 symptom: the card looks fine, the tab opens, and the
            # reply never arrives (no error, just silence). Pre-flight the engine so
            # the UI can say why instead: the engine port must be listening AND must
            # report at least one loaded model. ?force=1 opens the tab anyway
            # (history browsing), and an unknown model count (auth-only engines such
            # as the Strata desktop app) is never treated as a failure.
            if not request.args.get('force'):
                eport = int(service.get('default_params', {}).get('port')
                            or service.get('port') or 0)
                if eport and not _port_listening(eport):
                    return jsonify({'success': False, 'chat_profile': profile,
                                    'message': f'Nothing is listening on port {eport} — start this '
                                               f'service before opening a chat (force=1 to open anyway).'}), 503
                served = _engine_model_count(eport, service.get('api_key', '')) if eport else None
                if served == 0:
                    return jsonify({'success': False, 'chat_profile': profile,
                                    'message': f'The engine on port {eport} is up but has NO model '
                                               f'loaded, so a chat here can never answer. Open the card '
                                               f'log and reload the model (force=1 to open anyway).'}), 503
    try:
        # CodeQL #218-family bound: '-p <profile>' is the only request value in
        # this argv. Strict character allow-list (no '/', no metacharacters,
        # <=64 chars); on-disk existence is NOT required because strata_*
        # profiles are legitimately created on first use further below.
        #
        # CodeQL #349 (critical) was the real half of this: the validator ran and
        # its result was DISCARDED, so the raw request string is what landed in
        # argv. A check whose output is dropped is not a boundary — the validated
        # value has to be the value that gets used, which is also what ends the
        # taint flow for CodeQL (see traincenter/security.py docstring).
        from traincenter import security as _tcs
        if profile:
            try:
                profile = _tcs.safe_token(profile, 'profile')
            except _tcs.UnsafeValue:
                return jsonify({'success': False,
                                'message': f'Unknown Hermes profile: {profile}'}), 400
        env = os.environ.copy()
        env['PATH'] = env.get('PATH', '') + os.pathsep + installer.hermes_extra_path()
        if not shutil.which('hermes', path=env.get('PATH')):
            # A live cloud endpoint still needs the Hermes CLI to serve a webapp.
            # Without it Popen raises FileNotFoundError and this route answers a
            # 500 the user cannot act on (same class as the Docker-less 500s).
            return jsonify({'success': False,
                            'message': 'Hermes Agent is not installed on this machine, so it '
                                       'cannot open a webapp for a cloud endpoint.'}), 400
        if installer.hermes_webapp_renderer() is None:
            # Windows ships this way: install.ps1 puts Hermes on the box but never
            # builds the Webapp renderer (scripts/install_hermes.sh does on Linux),
            # so the CLI refused `--skip-build` and this route answered a 500 whose
            # body was raw CLI output — the same class as the Docker-less 500s. A
            # renderer that was never built is a state with a named fix.
            return jsonify({'success': False, 'needs_build': True,
                            'message': 'The Hermes Webapp has never been built on this '
                                       'machine, so there is nothing to open. Run '
                                       '"hermes webapp --build-only" in a terminal once '
                                       '(needs Node), then Chat works.'}), 503
        cmd = ['hermes', 'webapp', '--no-open', '--skip-build']
        if profile:
            cmd = ['hermes', '-p', profile, 'webapp', '--no-open', '--skip-build']
        result = subprocess.run(
            cmd,
            capture_output=True, text=True, timeout=_HERMES_CLI_T, env=env
        )
        output = (result.stdout or '') + (result.stderr or '')
        # Preferred: the one-use launch link (http://127.0.0.1:9120/webapp/launch#ticket=...
        m = re.search(r'https?://\S+/webapp/launch#[^\s]+', output)
        if not m:
            # Fallback: a plain sign-in URL (Webapp behind dashboard sign-in)
            m = re.search(r'https?://\S+', output)
        if not m:
            return jsonify({'success': False, 'message': f'No webapp link found: {output.strip()[:300]}'}), 500
        url = m.group(0)
        # A phone/LAN client cannot open 127.0.0.1 — when this request
        # arrived from a non-loopback caller (socket peer, or the proxy's
        # X-Manager-Remote stamp), hand the same one-use link back aimed
        # at this machine's LAN address instead. Serving the webapp there
        # additionally needs webapp.host bound to the LAN (hermes webapp
        # --host, which forces sign-in) and a firewall opening for the
        # port; the ticket fragment rides along unchanged either way.
        peer = (request.remote_addr or '').removeprefix('::ffff:')
        stamped = (request.headers.get('X-Manager-Remote')
                   or '').removeprefix('::ffff:')
        # 0.5.544: a registered public URL (hermes webapp register) makes
        # `hermes webapp` print the tailnet hostname; the Manager window
        # opens in-app tabs only for loopback (phishing guard in gui.py), so
        # a local Chat click was being handed to the system browser. This box
        # always reaches its own webapp directly — aim loopback callers' links
        # back at the live loopback base (path/profile/ticket kept verbatim).
        m_auth = re.match(r'https?://[^/]+', url)
        u_host = re.sub(r'(:\d+|]\d*)$', '', (m_auth.group(0)[url.index('//') + 2:]
                                              if m_auth else ''))
        if peer in ('127.0.0.1', '::1', None, '') and \
           stamped in ('127.0.0.1', '::1', None, '') and \
           u_host not in ('127.0.0.1', 'localhost', '[::1]', '::1', ''):
            base = ''
            try:
                st = subprocess.run(['hermes', 'webapp', '--status'],
                                    capture_output=True, text=True, timeout=8,
                                    env=env)
                mb = re.search(r'https?://(?:127\.0\.0\.1|localhost|\[::1\])(?::\d+)?',
                               (st.stdout or '') + (st.stderr or ''))
                base = mb.group(0) if mb else ''
            except Exception:
                base = ''
            if base and m_auth:
                url = base + url[m_auth.end():]
        if (peer and peer not in ('127.0.0.1', '::1')) or \
           (stamped and stamped not in ('127.0.0.1', '::1')):
            lan = _lan_ip()
            if lan:
                url = re.sub(
                    r'^(https?://)(?:127\.0\.0\.1|\[::1\]|localhost)(?=[:/]|$)',
                    lambda g: g.group(1) + lan, url, count=1)
        return jsonify({'success': True, 'url': url})
    except subprocess.TimeoutExpired:
        return jsonify({'success': False, 'message': 'Timed out minting the webapp link'}), 500
    except ValueError as e:
        # No Hermes CLI on this box (or a rejected profile): a sentence the user
        # can act on, not the stack trace the generic handler turns it into.
        return jsonify({'success': False, 'message': str(e)}), 400
    except Exception as e:
        # Raw exception text goes to the log, not the wire (CodeQL stack-trace
        # exposure: responses are reachable by any paired LAN device).
        app.logger.exception('webapp-link failed')
        return jsonify({'success': False,
                        'message': f'Internal error ({type(e).__name__}); see Manager log'}), 500


# --- Hermes Webapp phone sign-in (0.5.524) -----------------------------------
# Settings → Networking wants the phone-login story wired up without a
# terminal: bind the webapp host, set the sign-in credentials, and show
# what is actually serving. All three knobs are first-class `hermes` CLI
# calls (config set / webapp password / gateway restart) aimed at the
# right profile — never a shell string, and the password rides on stdin
# only (the CLI deliberately refuses argv for it). The gateway is NEVER
# restarted by a config/credential change: on this machine it hosts the
# user's live Hermes sessions, so applying is a separate, explicit
# action=restart call the UI confirms twice.
#
# Both knobs resolve to the SAME home (0.5.527): the one whose gateway
# serves the Webapp. The CLI resolves that for the bind (`_gateway_home`),
# and Hermes resolves it for sign-in by LAUNCH scope — a named profile has
# its own gate only when it runs its own gateway (gateway.standalone).
# Writing the account to a host-gateway-served profile while the bind goes
# to the root config leaves a LAN bind with no auth provider registered,
# and Hermes then refuses to serve the Webapp anywhere, loopback included.

_webapp_pending_restart = {}  # profile|'' -> {'host': target, 'argv': [restart cmd]}


def _hermes_profiles_root():
    """Root of Hermes profile dirs. One seam so tests (and odd installs)
    can point it somewhere else without patching Path.home globally.
    installer.hermes_root() handles the Windows layout (%LOCALAPPDATA%\\hermes);
    patch HERMES_HOME or monkeypatch that seam in tests."""
    return installer.hermes_root() / 'profiles'


def _hermes_profile_dir(profile, must_exist=False):
    """A profile's directory, allow-listed and confined under the profiles root.

    Several routes build this path themselves out of a service key, a saved
    cloud-endpoint name or a request body, and then read and write config.yaml,
    .env and marker files inside it. Two checks, because either alone has been
    bypassed before on this seam: the allow-list keeps the name to one path
    component (no '/', must start alphanumeric, so never '..'), and the resolved
    directory must still sit directly under the profiles root — a symlink or a
    name that survives the charset has to land there too (CodeQL #319-#333).

    Existence is NOT checked here: four callers use this to decide whether to
    create the profile, so demanding a directory would break first use. Pass
    ``must_exist=True`` at the read/delete seams that have no create path.
    """
    from traincenter import security as _tcs
    # Reject first (see installer._hermes_profile_home for why the charset alone
    # was not enough), then Werkzeug's sanitizer so the barrier is one CodeQL's
    # path-injection query recognises. No real profile id is renamed.
    name = installer._path_safe(_tcs.safe_token(profile, 'profile'))
    proot = _hermes_profiles_root().resolve()
    pdir = (proot / name).resolve()
    if pdir.parent != proot or (must_exist and not pdir.is_dir()):
        raise ValueError(f'Unknown Hermes profile: {profile}')
    return pdir


def _webapp_profile_from_args(service_key='', profile=''):
    """Resolve the request args to a hermes profile name ('' = default).
    Mirrors webapp-link's mapping so Settings shows the same gate the
    Chat-tab button the phone will actually use. The free-form profile
    arg is allow-listed here (it rides in argv); service keys resolve
    through SERVICES so they cannot carry anything."""
    if service_key:
        service = SERVICES.get(service_key)
        if service is None:
            raise ValueError(f'Unknown service: {service_key}')
        harness = (service.get('chat_harness') or 'hermes')
        if harness not in ('hermes', 'litellm'):
            raise ValueError(f'{service_key} chats through {harness}, not a Hermes webapp')
        if service_key.startswith('strata_'):
            return _ensure_strata_hermes_profile(service_key, service)
        return _ensure_hermes_profile(service_key, service)
    if profile:
        from traincenter import security as _tcs
        try:
            # Same lesson as CodeQL #349: bind the VALIDATED name, otherwise the
            # raw request string is what every caller below puts in argv.
            profile = _tcs.safe_token(profile, 'profile')
        except _tcs.UnsafeValue:
            raise ValueError(f'Unknown Hermes profile: {profile}')
        # Charset alone was not enough: safe_token allows '.', so a bare
        # '..' sailed through and resolved OUT of the profiles dir into the
        # default home (CodeQL #262). The shared seam does both halves now —
        # allow-listed name, and the resolved directory must be a real profile
        # directly under the profiles root.
        _hermes_profile_dir(profile, must_exist=True)
    return profile


def _webapp_cli_argv(profile, tail):
    """argv for a hermes CLI call, with the CLI resolved to a real path.

    Every webapp route builds its argv here, so this is the one place that can
    tell 'Hermes is not installed' apart from a crash. Handing Popen a bare
    'hermes' on a box without it raises FileNotFoundError — on the Windows test
    guest that made Settings' phone sign-in panel and the Chat sign-in button
    answer 500 'Internal error (FileNotFoundError)', because each route's own
    except turned it into a 500 the user can neither read nor act on. Same class
    as the Docker-less 500s (0.5.580). ValueError keeps the routes' existing
    400 mapping honest instead.
    """
    exe = shutil.which('hermes', path=_webapp_cli_env().get('PATH'))
    if not exe:
        raise ValueError('Hermes Agent is not installed on this machine, so its '
                         'webapp cannot be set up or signed into from here.')
    cmd = [exe]
    if profile:
        cmd += ['-p', profile]
    return cmd + tail


def _webapp_cli_env():
    env = os.environ.copy()
    env['PATH'] = env.get('PATH', '') + os.pathsep + \
        os.path.expanduser('~/.hermes/hermes-agent/.hermes/bin')
    return env


# A cold `hermes` CLI is not one fixed cost. While a Hermes source update is
# owed, its FIRST call runs the whole repair before it answers — measured 23 s
# on a 2026-12-20 boot (Node deps, the desktop packaged-app build, skills sync).
# The ceilings below were sized for the warm CLI (1-3 s), so that one-time
# repair came back as subprocess.TimeoutExpired on the Chat and webapp paths and
# the user saw a bare failure with no reason (the Next frontend logged repeated
# 'socket hang up' on /api/hermes/webapp-access). Widen them, and pay the repair
# off the request path at boot — see _hermes_cli_boot_warm.
_HERMES_CLI_T = 60          # writes: 'hermes config set ...'
_HERMES_CLI_T_READ = 45     # reads: 'config get', 'webapp --status'

HERMES_UPDATE_HINT = ('The Hermes CLI cannot answer yet on this machine — an '
                      'interrupted Hermes update has to finish first. Try again '
                      'in a minute, or run `hermes update` in a terminal.')


def _hermes_cli_cold(text):
    """True when CLI output carries Hermes's own 'unfinished update' admission."""
    return 'source update is unfinished' in (text or '')


def _webapp_cfg_get(profile, key):
    try:
        r = subprocess.run(_webapp_cli_argv(profile, ['config', 'get', key]),
                           capture_output=True, text=True, timeout=_HERMES_CLI_T_READ,
                           env=_webapp_cli_env())
    except (subprocess.TimeoutExpired, OSError, ValueError):
        # A read that cannot be answered is a read of nothing — it must not
        # abort the caller's whole status build (a cold CLI used to turn the
        # Chat panel's GET into a 500 with only a traceback in the journal).
        return ''
    if r.returncode != 0:
        return ''
    return (r.stdout or '').strip()


def _webapp_creds(profile):
    """(username, has_credential) exactly as *profile*'s own config.yaml
    holds them ('default' = the default root home). Raw read with no
    opinion about which home the serving gateway uses."""
    ba = _webapp_cfg_get(profile, 'dashboard.basic_auth')
    um = re.search(r"^username:\s*'?([^'\n]*)'?", ba, re.M)
    user = um.group(1).strip() if um else ''
    for key in ('password_hash', 'password'):
        pm = re.search(rf"^{key}:\s*'?([^'\n]*)'?", ba, re.M)
        if pm and pm.group(1).strip():
            return user or '', True
    return user or '', False


def _webapp_auth_profile(profile):
    """Which config.yaml the SERVING gateway reads for sign-in.

    Hermes gives dashboard auth to the home the gateway was LAUNCHED from,
    not to the profile whose chat is being served: a named profile runs its
    own gateway (and so uses its own gate) only after it authored
    ``gateway.standalone: true``; otherwise the default root gateway serves
    it and the profile's own credentials are ignored — the gateway logs say
    so ("Plugin 'basic' … ignoring it because dashboard auth is owned by
    launch scope …"). So the webapp BIND resolves to the root config (the
    CLI's own ``_gateway_home`` does that), and the GATE resolves the same
    way. Writing the gate into a host-served profile while ``webapp.host:
    0.0.0.0`` lands in the root config is the 0.5.526 half-state: a
    non-loopback bind with no auth provider registered makes the gateway
    refuse to serve the Webapp at all — the LAN AND the local tab."""
    if not profile or profile == 'default':
        return 'default'
    standalone = (_webapp_cfg_get(profile, 'gateway.standalone') or '').strip().lower()
    return profile if standalone in ('true', 'yes', '1', 'on') else 'default'


def _webapp_gate(profile):
    """(username, password_set, gate_home, dead_gate_home) for *profile*.

    password_set is True only for a credential the SERVING gateway will
    actually use (``_webapp_auth_profile``). A credential parked in another
    home comes back as dead_gate_home — reported, but it no longer passes
    the LAN-bind guard the way it did before 0.5.527, which is what let the
    bind go out with no provider registered."""
    auth = _webapp_auth_profile(profile)
    user, has = _webapp_creds(auth)
    if has:
        return user, True, auth, ''
    for other in [p for p in (profile, 'default') if p and p != auth]:
        o_user, o_has = _webapp_creds(other)
        if o_has:
            return o_user, False, auth, other
    return user, False, auth, ''


def _webapp_lan_reachable(port):
    """Is the Webapp actually dialable on this machine's LAN address? A
    wildcard (``0.0.0.0``) bind makes ``webapp --status`` print the LOOPBACK
    url with no address marker, so parsing 'Serving at …' alone reports a
    live LAN bind as still pending — a restart banner that never clears.
    The socket answers the question the CLI cannot."""
    if not port:
        return False
    ip = _lan_ip()
    if not ip:
        return False
    try:
        with socket.create_connection((ip, int(port)), timeout=1.5):
            return True
    except (OSError, ValueError):
        return False


def _webapp_wants_lan(root_host):
    return bool(root_host) and root_host not in ('127.0.0.1', '::1', 'localhost')


def _webapp_access_state(profile):
    """What a phone needs to know about this profile's webapp gate. All
    reads go through the hermes CLI: it resolves profile -> gateway home
    (a host-gateway-served profile's webapp lives in the default root's
    config), which the Manager cannot recompute reliably on its own. The
    sign-in gate resolves the same way — see _webapp_auth_profile."""
    out = {'success': True, 'profile': profile or 'default'}
    if not shutil.which('hermes', path=_webapp_cli_env().get('PATH')):
        # A status read has to answer rather than 500: this panel is reachable on
        # every Manager, and plenty of Managers sit on a box with no Hermes Agent.
        out['cli'] = 'missing'
        out['message'] = ('Hermes Agent is not installed on this machine, so there is no '
                          'webapp to sign a phone into. Install it, then reopen this panel.')
        return out
    cold = False
    try:
        r = subprocess.run(_webapp_cli_argv(profile, ['webapp', '--status']),
                           capture_output=True, text=True, timeout=_HERMES_CLI_T_READ,
                           env=_webapp_cli_env())
        text = (r.stdout or '') + (r.stderr or '')
    except subprocess.TimeoutExpired:
        cold = True
        text = 'error: the hermes CLI did not answer in time'
    except Exception as e:
        text = f'error: {e}'
    # 'Serving at http://0.0.0.0-spin:9120 (this machine's own clients use ...)'
    m = re.search(r'Serving at (https?://\S+)', text)
    if m:
        url = m.group(1)
        hm = re.match(r'https?://([^:/]+)(?::(\d+))?', url)
        out['serving'] = True
        out['serving_host'] = hm.group(1) if hm else ''
        out['serving_port'] = int(hm.group(2)) if hm and hm.group(2) else 9120
        out['serving_url'] = url
    else:
        out['serving'] = False
        out['status_line'] = text.strip()[:160]
    out['lan_serving'] = bool(out['serving']) and out['serving_host'] not in \
        ('127.0.0.1', '::1', 'localhost', '0.0.0.0')
    if cold or _hermes_cli_cold(text):
        # A status read that never reached the CLI must not come back as
        # 'not serving' — that tells the user to start something that is
        # already fine. Name the blocker they can actually clear.
        out['cli_cold'] = True
        out['message'] = HERMES_UPDATE_HINT
    # The host gateway reads webapp.host from the DEFAULT root's config, so
    # 'wants LAN' is judged there (for a dedicated-gateway profile this can
    # over-eagerly ask the question — harmless: the probe is a local socket
    # connect and the restart offered is the default gateway's, which is
    # exactly where that value lives).
    root_host = _webapp_cfg_get('default', 'webapp.host')
    if out['serving'] and not out['lan_serving'] and _webapp_wants_lan(root_host):
        out['lan_serving'] = _webapp_lan_reachable(out['serving_port'] or 9120)
    user, pw, gate_home, dead_home = _webapp_gate(profile)
    out['username'], out['password_set'] = user, pw
    out['gate_home'] = gate_home
    out['dead_gate_home'] = dead_home
    # Nous Portal OAuth sign-in, when registered, is a second door — there
    # is no per-user local list in Hermes: one basic-auth account per
    # gateway home, plus optional Portal. Surface its presence honestly.
    out['portal_registered'] = any(
        (_hermes_profiles_root() / (p if p else Path())
         / 'webapp' / 'sign-in-registration.json').exists()
        for p in ([profile] if profile else []))
    pending = _webapp_pending_restart.get(profile or '')
    if pending:
        # The CLI refused (or could not) restart the gateway when the host
        # was saved; hand back its own restart command instead of guessing.
        # 'lan_serving' stays whatever the socket/URL says — a saved bind
        # the gateway has not applied yet is not something a phone can dial.
        out['pending_host'] = pending['host']
        out['restart_argv'] = pending.get('argv') or []
    elif _webapp_wants_lan(root_host) and not out['lan_serving']:
        # Nothing is listening on the LAN yet while the config asks for it —
        # either the gateway restarted since (in-memory pending lost) or the
        # bind was saved and the restart refused. Derive it from the config
        # so the banner cannot be hidden by a backend restart.
        out['pending_host'] = root_host
        out['restart_argv'] = ['hermes', '-p', 'default', 'gateway', 'restart']
    out['needs_restart'] = bool(pending or out.get('pending_host'))
    return out


@app.route('/api/hermes/webapp-access', methods=['GET'])
def get_webapp_access():
    try:
        profile = _webapp_profile_from_args(request.args.get('service', ''),
                                            request.args.get('profile', ''))
        return jsonify(_webapp_access_state(profile))
    except ValueError as e:
        return jsonify({'success': False, 'message': str(e)}), 400
    except Exception as e:
        app.logger.exception('webapp-access GET failed')
        return jsonify({'success': False,
                        'message': f'Internal error ({type(e).__name__}); see Manager log'}), 500


@app.route('/api/hermes/webapp-access', methods=['POST'])
def set_webapp_access():
    data = request.get_json(silent=True) or {}
    try:
        profile = _webapp_profile_from_args(str(data.get('service') or ''),
                                            str(data.get('profile') or ''))
    except ValueError as e:
        return jsonify({'success': False, 'message': str(e)}), 400
    env = _webapp_cli_env()
    if not shutil.which('hermes', path=env.get('PATH')):
        # Nothing on this panel can work without the CLI. Say it once up front
        # rather than letting Popen raise FileNotFoundError inside whichever step
        # the user happened to press (each of those excepts answers 500).
        return jsonify({'success': False,
                        'message': 'Hermes Agent is not installed on this machine, so its '
                                   'webapp cannot be set up from here.'}), 400
    key = profile or ''

    # Explicit, double-confirmed apply: restarting the gateway interrupts
    # every live chat it hosts — deliberately its own action. The argv is
    # the CLI's own restart hint captured at save time (it names the
    # gateway profile), so a host-gateway-served profile restarts the
    # right process. force appends --yes after the UI confirmed twice.
    if data.get('action') == 'restart':
        pending = _webapp_pending_restart.get(key) or {}
        argv = pending.get('argv') or _webapp_cli_argv(profile, ['gateway', 'restart'])
        if data.get('force'):
            argv = argv + ['--yes']
        try:
            r = subprocess.run(argv, capture_output=True, text=True, timeout=120, env=env)
            out = ((r.stdout or '') + (r.stderr or '')).strip()[:300]
            ok = r.returncode == 0
            if ok:
                _webapp_pending_restart.pop(key, None)
            return jsonify({'success': ok, 'message': out or
                            ('Gateway restarted.' if ok else 'Gateway restart failed.')})
        except Exception as e:
            app.logger.exception('webapp gateway restart failed')
            return jsonify({'success': False,
                            'message': f'Internal error ({type(e).__name__}); see Manager log'}), 500

    applied, errors = [], []

    if data.get('action') == 'delete-gate':
        # 'Delete user' in Hermes terms = clear the single basic-auth
        # account (set password_hash empty through the same config CLI).
        # The account that counts lives in the SERVING gateway's home, so
        # clear that one first — and the profile's own too, otherwise a
        # dead gate survives the delete and comes back to life the day the
        # profile runs a gateway of its own. A non-loopback bind without a
        # gate makes the gateway refuse to serve the Webapp at all, so pull
        # the bind back to loopback as well.
        auth = _webapp_auth_profile(profile)
        homes = [auth] + [p for p in (profile,) if p and p != auth]
        try:
            for home in homes:
                r = subprocess.run(_webapp_cli_argv(home, ['config', 'set',
                                                              'dashboard.basic_auth.password_hash', '']),
                                   capture_output=True, text=True, timeout=_HERMES_CLI_T, env=env)
                if r.returncode != 0:
                    return jsonify({'success': False, 'message': ((r.stdout or '') + (r.stderr or '')).strip()[:200]}), 400
            subprocess.run(_webapp_cli_argv(profile, ['webapp', '--host', '127.0.0.1',
                                                      '--no-open', '--skip-build']),
                           capture_output=True, text=True, timeout=180, env=env)
            _webapp_pending_restart.pop(key, None)
            state = _webapp_access_state(profile)
            state['applied'] = ['gate-cleared']
            state['message'] = 'Sign-in account cleared; webapp bind returned to localhost.'
            return jsonify(state)
        except Exception as e:
            app.logger.exception('webapp gate clear failed')
            return jsonify({'success': False,
                            'message': f'Internal error ({type(e).__name__}); see Manager log'}), 500

    password = str(data.get('password') or '')
    username = str(data.get('username') or '').strip()
    if username and not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", username):
        errors.append('Username may only use letters, digits, dot, dash, underscore.')
    cur_user, cur_pw, cur_home, dead_home = _webapp_gate(profile)
    if username and cur_user and username != cur_user and not password:
        errors.append('Renaming the account also requires setting a new password.')
    if password and not username:
        username = cur_user or 'admin'
    if password and not errors:
        # --password-stdin: the CLI refuses credentials on argv by design;
        # the value lives only in this pipe, never in the process list.
        # Aim it at the home whose gateway actually signs people in
        # (_webapp_auth_profile): a host-gateway-served profile's own gate
        # is dead config, and writing the account there while the LAN bind
        # lands in the root config is what took the whole Webapp down.
        auth = cur_home or _webapp_auth_profile(profile)
        pw_argv = ['webapp', 'password', '--username', username, '--password-stdin']
        r = subprocess.run(_webapp_cli_argv(auth, pw_argv),
                           input=password, capture_output=True, text=True,
                           timeout=60, env=env)
        if r.returncode == 0:
            applied.append('credentials')
            out = ((r.stdout or '') + (r.stderr or ''))
            # Backstop for a profile that claims gateway.standalone but is
            # in fact served by the host gateway: the CLI names the home
            # that signs people in, so write there too rather than leave
            # the half-state behind.
            if auth != 'default' and 'signs in with that home' in out:
                r2 = subprocess.run(_webapp_cli_argv('default', pw_argv),
                                    input=password, capture_output=True, text=True,
                                    timeout=60, env=env)
                if r2.returncode == 0:
                    applied.append('credentials@default')
                else:
                    errors.append(((r2.stdout or '') + (r2.stderr or '')).strip()[:200])
        else:
            errors.append(((r.stdout or '') + (r.stderr or '')).strip()[:200])

    want_lan = data.get('lan')
    if want_lan is not None:
        target = '0.0.0.0' if want_lan else '127.0.0.1'
        # LAN binding without a sign-in gate leaves the gateway refusing to
        # serve the Webapp at all (by Hermes' own boundary rule) — refuse
        # the half-state here instead, and let the CLI write the config.
        # 'gate' means a credential in the SERVING home: credentials the
        # gateway ignores must not open this door.
        if want_lan and not password and not (cur_pw or (applied and 'credentials' in applied)):
            errors.append('Pick a username and password first — LAN serving '
                          'always requires a sign-in gate.'
                          + (f' (the saved account is in the {dead_home} config, '
                             f'which this gateway does not read for sign-in)'
                             if dead_home else ''))
        elif not errors:
            # `webapp --host` is the documented knob: it writes webapp.host
            # to whichever home the serving gateway reads, explains the
            # sign-in requirement, and restarts the gateway itself when
            # that is safe. When live sessions block the restart it prints
            # the exact command — captured into pending below so the UI's
            # restart button runs the right one.
            r = subprocess.run(_webapp_cli_argv(profile, ['webapp', '--host', target,
                                                          '--no-open', '--skip-build']),
                               capture_output=True, text=True, timeout=180, env=env)
            out = ((r.stdout or '') + (r.stderr or ''))
            applied.append('host')
            hint = re.search(r'Run (hermes[^.]*?) to serve', out)
            if hint:
                import shlex
                _webapp_pending_restart[key] = {'host': target,
                                                'argv': shlex.split(hint.group(1))}
            elif r.returncode != 0:
                errors.append(out.strip()[:200])
            else:
                # rc 0 means the CLI got the gateway serving at the new
                # address (it restarts when needed and safe).
                _webapp_pending_restart.pop(key, None)

    state = _webapp_access_state(profile)
    state['applied'] = applied
    if errors:
        state['success'] = bool(applied)
        state['message'] = '; '.join(errors)[:400]
    return jsonify(state), (200 if not errors or applied else 400)


@app.route('/api/manager/restart', methods=['POST'])
def restart_manager():
    """Restart the manager backend (vllm-manager-backend / llm-manager-backend) to reload config (e.g. services.json).

    The backend loads config/services.json only at import, so an on-disk edit is invisible
    until the backend restarts. This endpoint triggers that restart. The backend is a user
    systemd service, so the systemctl call is detached (pc.detached_kwargs) to survive the
    backend being killed by its own restart.
    """
    try:
        if pc.IS_WINDOWS:
            pc.restart_manager_windows('backend')
        else:
            # _updater_units, not _unit_names: the same MANAGER_RESTART_UNITS
            # knob the updater honours, because this route restarts the very
            # process answering it. Post-flip that process is the Rust shell
            # on :9000, and the knob is what makes this replace it instead of
            # a Flask unit that no longer exists.
            subprocess.Popen(
                ['systemctl', '--user', 'restart', *_updater_units()],
                **pc.detached_kwargs(),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        return jsonify({'success': True, 'message': 'Manager backend restarting. The UI will reconnect in a few seconds.'})
    except Exception as e:
        app.logger.exception('manager restart failed')
        return jsonify({'success': False,
                        'message': f'Failed to restart manager ({type(e).__name__}); see Manager log'}), 500


# --- Phone / LAN access ------------------------------------------------------
# Drive this Manager from a phone on the same network. Every moving part
# already exists: both systemd units load config/security.env AFTER pinning
# HOST/HOSTNAME=127.0.0.1 (a later EnvironmentFile wins over an earlier
# Environment=), the security gate already demands MANAGER_TOKEN from every
# non-local caller, and the dashboard's token-catcher turns a one-time
# ?token= open into a permanently authenticated browser. So enabling is:
# write HOST/HOSTNAME=0.0.0.0 + a generated token into security.env, restart
# both units, hand back the pairing URL (rendered as a QR on the card).
# Disabling strips those keys and clears the token IN-PROCESS immediately —
# LAN callers 403 at once; the sockets re-bind to loopback on the restart.
# A MANAGER_TOKEN set somewhere else (unit drop-in, shell) re-appears after
# a restart — this toggle owns only the security.env copy.

SECURITY_ENV_FILE = Path(__file__).resolve().parent / 'config' / 'security.env'
_PHONE_KEYS = ('HOST', 'HOSTNAME', 'MANAGER_TOKEN')


_UNIT_FAMILIES = ('vllm-manager', 'llm-manager')  # repo/installer vs AppImage install-service


def _active_unit_family():
    """Which systemd user unit family is actually live. The repo installer
    names its units vllm-manager-*, the AppImage install-service names
    them llm-manager-*; every restart path must aim at whichever exists.
    '' when neither is active (ad-hoc run)."""
    if pc.IS_WINDOWS:
        return _UNIT_FAMILIES[0]  # no units on Windows; restart_manager_windows handles it
    for fam in _UNIT_FAMILIES:
        try:
            r = subprocess.run(['systemctl', '--user', 'is-active',
                                f'{fam}-backend'],
                               capture_output=True, text=True, timeout=10)
            if (r.stdout or '').strip() == 'active':
                return fam
        except Exception:
            continue
    return ''


def _unit_names(*components):
    """Resolved unit names ('backend', 'frontend') for the live family;
    falls back to the installer family when nothing is active, which
    preserves the old no-op error surface."""
    fam = _active_unit_family() or _UNIT_FAMILIES[0]
    return [f'{fam}-{c}' for c in components]


def _updater_units():
    """Units the restart routes issue. MANAGER_RESTART_UNITS (space-separated)
    overrides the list: the Rust shell's updater reads the same knob
    (crates/manager-server/src/updater_write.rs), and once the shell owns
    :9000 the value becomes 'llm-manager-rust' — the restart has to replace
    the process that answered the route, not a Flask unit that is no longer
    running. Scoped to the two routes that restart the process answering them
    (the updater's apply/rollback and /api/manager/restart); the other restart
    callers (phone access, autostart) still mean the manager's own units. It
    also lets the parity harness point a test restart at a throwaway unit
    instead of restarting the live backend mid-test."""
    env = os.environ.get('MANAGER_RESTART_UNITS', '').split()
    return env or _unit_names('backend')


def _systemd_units_active():
    if pc.IS_WINDOWS:
        return True  # pc.restart_manager_windows handles those
    return bool(_active_unit_family())


def _read_security_env():
    kv, order = {}, []
    try:
        for line in SECURITY_ENV_FILE.read_text(encoding='utf-8').splitlines():
            s = line.strip()
            if not s or s.startswith('#') or '=' not in s:
                continue
            k, v = s.split('=', 1)
            k = k.strip()
            if k not in kv:
                order.append(k)
            kv[k] = v.strip()
    except FileNotFoundError:
        pass
    return kv, order


def _write_security_env(kv, order):
    SECURITY_ENV_FILE.parent.mkdir(parents=True, exist_ok=True)
    keys = [k for k in order if k in kv] + [k for k in kv if k not in order]
    body = ''.join(f'{k}={kv[k]}\n' for k in keys)
    tmp = SECURITY_ENV_FILE.with_name(SECURITY_ENV_FILE.name + '.tmp')
    tmp.write_text(body, encoding='utf-8')
    os.chmod(tmp, 0o600)
    os.replace(tmp, SECURITY_ENV_FILE)


def _phone_state():
    kv, order = _read_security_env()
    tok = (kv.get('MANAGER_TOKEN') or '').strip()
    enabled = bool(tok) and (kv.get('HOST') or '') == '0.0.0.0'
    return kv, order, tok, enabled


_VPNISH_IFACES = re.compile(
    r'^(proton|wg|quick|tun|tap|docker|br-|veth|virbr|br[0-9]|lxd|incus|tailscale|ts|zt|vmnet|vbox|lo|kube)',
    re.IGNORECASE)

_local_addr_ts = 0.0
_local_addr_ips = set()


def _iface_v4():
    """[(iface, ip, prefix_or_None, has_broadcast)] for this box's IPv4s.

    psutil first: `ip` is a Linux-only command, and on Windows the subprocess
    raised, the bare except swallowed it, and _local_addrs() went EMPTY. That
    made _origin_ok reject every non-loopback browser Origin, so a paired
    phone/LAN dashboard could read but each POST/PUT came back 403 'browser
    Origin is not the Manager dashboard' (measured on a real Windows install).
    """
    rows = []
    try:
        import socket as _sock
        stats = psutil.net_if_stats()
        for iface, addrs in psutil.net_if_addrs().items():
            up = bool(getattr(stats.get(iface), 'isup', True))
            for a in addrs:
                if a.family != _sock.AF_INET or not a.address:
                    continue
                prefix = None
                if getattr(a, 'netmask', None):
                    try:
                        prefix = sum(bin(int(x)).count('1')
                                     for x in a.netmask.split('.'))
                    except ValueError:
                        prefix = None
                rows.append((iface, a.address, prefix,
                             bool(getattr(a, 'broadcast', None)), up))
    except Exception:
        pass
    if rows:
        return rows
    out = []
    try:
        txt = subprocess.run(['ip', '-4', '-o', 'addr'],
                             capture_output=True, text=True,
                             timeout=5).stdout
        for line in txt.splitlines():
            parts = line.replace('\\', ' ').split()
            if len(parts) >= 4:
                ip, pfx = parts[3].split('/')[0], parts[3].partition('/')[2]
                out.append((parts[1], ip, int(pfx) if pfx.isdigit() else None,
                            'brd' in parts, True))
    except Exception:
        pass
    return out


def _local_addrs():
    """Every global IPv4 on this box (incl. VPN/containers — a browser
    origin naming any of them is this machine's own dashboard). Re-reads
    every 5 minutes so a new Wi-Fi address picks up automatically."""
    global _local_addr_ts, _local_addr_ips
    now = time.time()
    if now - _local_addr_ts > 300:
        ips = {ip for _iface, ip, _pfx, _brd, _up in _iface_v4()}
        if ips:
            _local_addr_ts = now
            _local_addr_ips = ips
    return _local_addr_ips


def _lan_ip():
    # The phone must be able to ROUTE to this address, so pick a real LAN
    # interface: skip VPN endpoints (ProtonVPN's proton0 is a /32 on the
    # default route — phones can never reach it), container bridges and
    # loopback; prefer an up, broadcast-capable RFC1918 address.
    rfc = re.fullmatch
    best = None
    for iface, ip, _pfx, brd, up in _iface_v4():
        if _VPNISH_IFACES.match(iface):
            continue
        if rfc(r'(10\.\d+\.\d+\.\d+|172\.(1[6-9]|2\d|3[01])\.\d+\.\d+'
               r'|192\.168\.\d+\.\d+)', ip):
            if brd and up:
                return ip
            if best is None:
                best = ip
    if best:
        return best
    # last resort: default-route trick (wrong behind VPNs, but something)
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('10.255.255.255', 1))
        ip = s.getsockname()[0]
        s.close()
        return ip if not ip.startswith('169.254.') else None
    except OSError:
        return None


def _phone_pairing_url(tok):
    ip = _lan_ip()
    return f'http://{ip}:{DASHBOARD_PORT}/?token={tok}' if (ip and tok) else ''


@app.route('/api/phone-access', methods=['GET'])
def phone_access_get():
    _kv, _order, tok, enabled = _phone_state()
    supported = _systemd_units_active()
    message = '' if supported else (
        'Networking needs the service install — AppImage and ad-hoc '
        'runs stay loopback-only.')
    fw_state = 'ok'
    if enabled and pc.IS_WINDOWS:
        # 'enabled' is a config fact. On Windows whether a phone can actually
        # connect is a second fact, owned by the firewall, and only the toggle's
        # POST rewrites that rule - so uninstall, a Windows update or a hand edit
        # leaves this endpoint answering enabled:true about a machine that drops
        # every LAN connection (measured on the test VM: a bare connect failure on
        # :3000 from the LAN, not even the auth wall's 403). Read it and put the
        # answer in the message this panel already shows.
        try:
            be_port, fe_port = pc.windows_manager_ports()
        except Exception:
            be_port, fe_port = int(os.environ.get('PORT') or 9000), DASHBOARD_PORT
        fw_state, fw_note = pc.lan_firewall_state(
            ports=(be_port, fe_port), watch=pc.watched_interpreters())
        if fw_note:
            message = (message + ' ' + fw_note).strip()
    return jsonify({
        'success': True,
        'enabled': enabled,
        'supported': supported,
        'firewall': fw_state,
        'token': tok if enabled else '',
        'pairing_url': _phone_pairing_url(tok) if enabled else '',
        # the sibling switch on the same card: do THIS machine's dashboards
        # need the password too? Independent of 'enabled' above — a Tailscale
        # Serve route is remote traffic either way.
        'wall_local_browser': _wall_local_browser(),
        'message': message,
    })


def _lan_fw_note(want):
    """Create (or remove) the Windows LAN firewall rules and return the note the
    Networking toggle should show. '' on Linux, where the bind needs no help.

    One helper for both the toggle path and the already-on repair, so the
    scoped rules and their wording can't drift apart. The Manager's own
    interpreter is passed as `watch`: Windows may hold a Block rule for it
    (a dismissed firewall prompt), and that rule outranks the Allow we just
    made — the note has to say so instead of the toggle claiming LAN access.
    """
    if not pc.IS_WINDOWS:
        return ''
    try:
        be_port, fe_port = pc.windows_manager_ports()
    except Exception:
        be_port, fe_port = int(os.environ.get('PORT') or 9000), DASHBOARD_PORT
    _ok, msg = pc.set_lan_firewall_rules(want, ports=(be_port, fe_port),
                                         watch=pc.watched_interpreters())
    return (' ' + msg) if msg else ''


@app.route('/api/phone-access', methods=['POST'])
def phone_access_set():
    global MANAGER_TOKEN
    body = request.get_json(silent=True) or {}
    want = bool(body.get('enabled'))
    kv, order, cur_tok, cur_enabled = _phone_state()
    if want and cur_enabled:
        # already on — just re-issue the pairing URL, no service churn. On
        # Windows the firewall rules are still (re)created here: an install
        # that turned Networking on while rule creation was broken ends up
        # bound to 0.0.0.0 with no allow rule at all, and a short-circuit that
        # skips the repair means the user can never fix it without first
        # switching Networking off and waiting for both services to re-bind.
        return jsonify({'success': True, 'enabled': True, 'token': cur_tok,
                        'pairing_url': _phone_pairing_url(cur_tok),
                        'message': ('Networking was already on.'
                                    + _lan_fw_note(True))})
    if not _systemd_units_active():
        return jsonify({'success': False, 'message':
                        'Networking needs the service install — AppImage '
                        'and ad-hoc runs stay loopback-only.'}), 400
    import secrets
    for k in _PHONE_KEYS:
        kv.pop(k, None)
    tok = ''
    if want:
        # keep an existing token so already-paired phones survive a
        # disable/enable round-trip
        tok = cur_tok or 'mk-' + secrets.token_urlsafe(24)
        kv['HOST'] = '0.0.0.0'
        kv['HOSTNAME'] = '0.0.0.0'
        kv['MANAGER_TOKEN'] = tok
        MANAGER_TOKEN = tok
    else:
        MANAGER_TOKEN = ''
        if not _peers_owner_is_shell():
            _peers_mod.configure(token='')   # shared-token probes stop
            _peers_mod.stop()                # silent: no announce/browse offline
        # shell-owned flag: nothing to stop here — the shell re-reads
        # security.env each poll tick and its probes/announcements die with
        # the token on its own.
    _write_security_env(kv, order)
    fw_note = _lan_fw_note(want)
    if pc.IS_WINDOWS:
        # Windows needs two things Linux gets for free: the launcher must learn
        # the new bind address (config/security.env, read at each start) and the
        # firewall must allow LAN callers, or the 0.0.0.0 bind just refuses
        # everything with a timeout. The rules are _lan_fw_note's job; it says
        # plainly if they failed (admin), so the toggle never looks like it
        # worked while every LAN caller times out.
        pc.restart_manager_windows('backend', delay=1)
        pc.restart_manager_windows('frontend', delay=1)
    else:
        # detached: the restart kills this very process; the sleep lets the
        # response (token + QR URL) flush to the browser first
        subprocess.Popen(
            ['bash', '-c',
             'sleep 1.5; systemctl --user restart ' +
             ' '.join(_unit_names('backend', 'frontend'))],
            **pc.detached_kwargs(), stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL)
    return jsonify({'success': True, 'enabled': want, 'token': tok,
                    'pairing_url': _phone_pairing_url(tok), 'restarting': True,
                    'message': ('Networking on — scan the QR (or open the '
                                'link) on the device. Both services restart '
                                'now; reload the dashboard after a few '
                                'seconds.'
                                if want else
                                'Networking off — LAN callers are refused '
                                'again; sockets re-bind to loopback shortly.')
                    + fw_note})


@app.route('/api/phone-access/rotate', methods=['POST'])
def phone_access_rotate():
    global MANAGER_TOKEN
    kv, order, _tok, enabled = _phone_state()
    if not enabled:
        return jsonify({'success': False,
                        'message': 'Networking is off.'}), 400
    import secrets
    tok = 'mk-' + secrets.token_urlsafe(24)
    kv['MANAGER_TOKEN'] = tok
    _write_security_env(kv, order)
    MANAGER_TOKEN = tok  # gate reads the global per-request: old tokens die now
    _peers_mod.configure(token=tok)  # future shared-token probes use the new one
    return jsonify({'success': True, 'token': tok,
                    'pairing_url': _phone_pairing_url(tok),
                    'message': 'New token issued — old pairings stop '
                               'immediately; scan the new link on phones.'})


# --- Peer Managers (LAN) ----------------------------------------------------
# Serving side: /api/peer/* is what OTHER managers may fetch — both views
# are allow-list projections (peers.project_services / hello_payload), so
# start scripts, commands and key material structurally cannot leave this
# box. The existing security gate already requires MANAGER_TOKEN from any
# non-local caller. Local side: /api/peers* drives the Network card;
# tokens never appear in those responses. Rotating the token breaks
# shared-token peering by design — set MANAGER_TOKEN to the SAME value on
# both managers (security.env) to keep auto-pair, or re-paste a pairing URL.

# --- Access info (Settings → Networking panel) ----------------------------
# One read-only bundle the UI shows when a device cannot reach this Manager:
# the live key, the address the pairing URL uses, the ports that must be
# open, and the machine's firewall kind/status with copy-paste-ready rules.
# Detection is deliberately unprivileged (config files + harmless probes):
# an admin tool must not shell out with sudo; the commands are for the user.

_FW_TS = 0.0
_FW_DATA = None


def _lan_subnet():
    """CIDR of the interface _lan_ip() chose (netmask from the same
    interface table; /24 assumed when unparseable — the UI tells the user
    to adjust)."""
    ip = _lan_ip()
    if not ip:
        return ''
    prefix = 24
    for _iface, addr, pfx, _brd, _up in _iface_v4():
        if addr == ip and pfx:
            prefix = pfx
            break
    octets = ip.split('.')
    if len(octets) != 4:
        return ''
    if prefix <= 24:
        return '.'.join(octets[:3]) + '.0/24'
    return f'{ip}/{prefix}'


def _firewall_info(api_port):
    """Best-effort host firewall picture, cached 60 s. 'commands' is what
    the user should run if a LAN device is otherwise unreachable."""
    global _FW_TS, _FW_DATA
    now = time.time()
    if _FW_DATA is not None and now - _FW_TS < 60:
        return _FW_DATA
    api_port = int(api_port or 9000)
    ports = (DASHBOARD_PORT, api_port, 9120)  # UI, API/peers, Hermes webapp
    subnet = _lan_subnet()
    src = f' from {subnet}' if subnet else ''
    kind, status, commands = 'none', 'off', []
    # Peer discovery — the "other Managers on the LAN" list — is mDNS: inbound
    # UDP 5353, link-local only. The TCP list above is what makes a LAN device
    # *reachable*; without 5353 the ports work and the peer list stays empty,
    # which reads as a bug rather than a firewall policy. Kept scoped to the
    # local subnet because that is all mDNS ever crosses.
    if pc.IS_WINDOWS:
        kind, status = 'windows', pc.win_firewall_status()
        # Print the rule the Networking toggle itself creates. The loose netsh
        # lines this panel used to show opened each port to every remote
        # address — more than the app ever asks for — and they said nothing
        # about the failure mode that actually bit a real install: an enabled
        # Block rule for python.exe (from a dismissed firewall prompt), which
        # outranks any Allow and drops LAN callers with no trace.
        create, _remove = pc.win_fw_commands(ports=ports)
        commands = [create]
        clash = pc.find_program_block_rules(pc.watched_interpreters())
        if clash:
            commands.append(pc.block_rule_note(clash).split('Run: ', 1)[-1])
        commands.append(
            'netsh advfirewall firewall add rule name="LLM-Manager mDNS" '
            'dir=in action=allow protocol=UDP localport=5353 remoteip=LocalSubnet')
    elif shutil.which('ufw'):
        enabled = None
        try:
            enabled = 'ENABLED=yes' in Path('/etc/ufw/ufw.conf').read_text(encoding='utf-8')
        except OSError:
            try:
                r = subprocess.run(['ufw', 'status'], capture_output=True,
                                   text=True, timeout=4)
                out = (r.stdout or '') + (r.stderr or '')
                enabled = 'Status: active' in out
            except Exception:
                enabled = None
        kind = 'ufw'
        status = 'on' if enabled else ('off' if enabled is False else 'unknown')
        if enabled is not False:
            commands = [f'sudo ufw allow proto tcp{src} to any port {p} '
                        f'comment "LLM-Manager"' for p in ports]
            commands.append(f'sudo ufw allow proto udp{src} to any port 5353 '
                            f'comment "LLM-Manager peers"')
    elif shutil.which('firewall-cmd'):
        running = None
        try:
            r = subprocess.run(['firewall-cmd', '--state'],
                               capture_output=True, text=True, timeout=4)
            running = (r.stdout or '').strip() == 'running'
        except Exception:
            running = None
        kind = 'firewalld'
        status = 'on' if running else ('off' if running is False else 'unknown')
        if running is not False:
            src_opt = f' source address="{subnet}"' if subnet else ''
            commands = [
                "sudo firewall-cmd --permanent --add-rich-rule='rule "
                f"family=ipv4{src_opt} port port={p} protocol=tcp'"
                for p in ports]
            commands.append(
                "sudo firewall-cmd --permanent --add-rich-rule='rule "
                f"family=ipv4{src_opt} port port=5353 protocol=udp'")
            commands.append('sudo firewall-cmd --reload')
    _FW_TS = now
    _FW_DATA = {'kind': kind, 'status': status, 'subnet': subnet,
                'commands': commands}
    return _FW_DATA


@app.route('/api/network-info', methods=['GET'])
def network_info_get():
    """Everything a remote device needs to reach this Manager, in one call.
    Behind the same gate as every other route: a LAN caller already had to
    present the token to read any of this."""
    _kv, _order, tok, enabled = _phone_state()
    api_port = int(os.environ.get('PORT') or 9000)
    return jsonify({
        'success': True,
        'enabled': enabled,
        'token': tok if enabled else '',
        'pairing_url': _phone_pairing_url(tok) if enabled else '',
        'lan_ip': _lan_ip() or '',
        'ports': [
            {'port': DASHBOARD_PORT, 'what': 'dashboard'},
            {'port': api_port, 'what': 'API + Manager peers'},
            {'port': 9120, 'what': 'Hermes Web UI chat'},
        ],
        'firewall': _firewall_info(api_port),
    })


# --- Remote access: Tailscale (0.5.531) ---
# The Manager never INSTALLS Tailscale (the daemon needs root — the panel shows
# copy-paste setup lines, same stance as the firewall rules). What it does do is
# probe live state and drive `tailscale serve`, an unprivileged daemon-socket
# call that fronts a loopback port with tailnet-only HTTPS at
# https://<machine>.<tailnet>.ts.net[:port]. Official Hermes mobile guide says
# serve, never funnel (funnel = public internet).
_TS_LOCK = threading.Lock()
_ts_cache: dict = {'t': 0.0}


def _ts_service_active(name: str) -> bool:
    """systemd says a system unit is active (False on non-POSIX / no systemd)."""
    if os.name != 'posix' or not shutil.which('systemctl'):
        return False
    try:
        p = subprocess.run(['systemctl', 'is-active', name],
                           capture_output=True, text=True, timeout=6)
        return (p.stdout or '').strip() == 'active'
    except Exception:  # noqa: BLE001
        return False


def _ts_exe() -> str:
    """Path to the tailscale CLI ('' when absent).

    PATH first — on Windows shutil.which honours PATHEXT, so a plain
    which('tailscale') finds tailscale.exe when the dir is on PATH. It is not
    always: the Windows installer can leave %PROGRAMFILES%\\Tailscale off PATH
    (the Store build certainly does), and a missed binary read as 'Tailscale is
    not installed on this machine' on a machine that had it running."""
    w = shutil.which('tailscale')
    if w:
        return w
    if pc.IS_WINDOWS:
        for base in (os.environ.get('PROGRAMFILES'), os.environ.get('PROGRAMFILES(X86)')):
            if base:
                cand = Path(base) / 'Tailscale' / 'tailscale.exe'
                if cand.is_file():
                    return str(cand)
    return ''


def _ts_run(args: list, timeout: float = 8.0) -> tuple:
    """Run one tailscale CLI probe: (returncode, merged output). 127 = no binary."""
    exe = _ts_exe()
    if not exe:
        return 127, 'tailscale binary not found'
    try:
        p = subprocess.run([exe] + list(args), capture_output=True, text=True, timeout=timeout)
        return p.returncode, ((p.stdout or '') + '\n' + (p.stderr or '')).strip()
    except Exception as e:  # noqa: BLE001 - probe endpoint, never fatal
        return 125, str(e)


def _ts_parse_status(out: str) -> dict:
    """Pure parse of `tailscale status --json` output -> {} on junk."""
    try:
        st = json.loads(out)
    except Exception:
        return {}
    if not isinstance(st, dict):
        return {}
    me = st.get('Self') or {}
    domains = [str(d) for d in (st.get('CertDomains') or []) if d]
    dns = str((me.get('DNSName') or '')).rstrip('.').lower()
    host = (domains[0].lower() if domains else dns)
    return {
        'backend': str(st.get('BackendState') or ''),
        'tailnet_host': host,
        'tailscale_ips': [str(a) for a in (st.get('TailscaleIPs') or [])],
        'hostname': str(me.get('HostName') or ''),
    }


def _ts_parse_serve(out: str) -> list:
    """Pure parse of `tailscale serve status` -> [{url, port, target}].

    Shapes seen in the wild:
      1.7x: https://host/proxy/4000:  ... 'proxies <target>' lines below.
      1.9x: 'https://host (tailnet only)' then '-- proxy http://127.0.0.1:4000'
            tree branches. Unknown shapes degrade to routes without targets.
    """
    routes, cur = [], None
    for line in out.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        m = re.match(r'^(https?://\S+)', stripped)
        if m and not re.match(r'^(\||--|->|├|└)', stripped):
            url = m.group(1).rstrip(':')
            port = ''
            pm = re.search(r':(\d+)(/|$)', url)
            if pm:
                port = pm.group(1)
            cur = {'url': url, 'port': port, 'target': ''}
            routes.append(cur)
        elif cur is not None:
            tm = re.search(r'prox(?:y|ies)\s+(?:tcp/)?(\S+)', stripped)
            if tm:
                cur['target'] = tm.group(1).rstrip('/')
    return routes


def _ts_setup_commands() -> list:
    """Install/start lines for THIS distro — copy-paste only; the daemon install
    needs root and the user unit backend must never pretend to sudo."""
    if pc.IS_WINDOWS:
        # /etc/os-release does not exist here, so the old code handed Windows
        # users 'curl ... | sh'. winget is the documented route; the Microsoft
        # Store build ships the same tailscale.exe CLI (found via _ts_exe even
        # when it is not on PATH).
        return ['winget install --id Tailscale.Tailscale -e',
                'tailscale up']
    dist = ''
    try:
        with open('/etc/os-release') as f:
            for line in f:
                if line.startswith(('ID=', 'ID_LIKE=')):
                    dist += line.split('=', 1)[1].strip().strip('"').lower() + ' '
    except Exception:
        pass
    if 'arch' in dist or 'cachy' in dist:
        return ['sudo pacman -S tailscale',
                'sudo systemctl enable --now tailscaled',
                'tailscale up']
    return ['curl -fsSL https://tailscale.com/install.sh | sh',
            'tailscale up']


def _ts_state(force: bool = False) -> dict:
    now = time.time()
    with _TS_LOCK:
        if not force and _ts_cache.get('data') and now - _ts_cache['t'] < 60:
            return _ts_cache['data']
    installed = bool(_ts_exe())
    rc, out = _ts_run(['status', '--json'])
    st = _ts_parse_status(out) if rc == 0 else {}
    daemon = ''
    if installed:
        if pc.IS_WINDOWS:
            # There is no systemd unit to ask on Windows, and _ts_service_active
            # answers False for every non-POSIX box - which made the rail report
            # "daemon inactive" (and skip serve status entirely) on a machine
            # running Tailscale fine. The CLI reaching its service IS the
            # daemon-state signal here: rc 0 means tailscaled answered, even
            # when the tailnet itself is LoggedOut/NeedsLogin (logged_in is the
            # separate field the panel already shows).
            daemon = 'active' if rc == 0 else 'inactive'
        else:
            daemon = 'active' if _ts_service_active('tailscaled') else 'inactive'
    serve = []
    if st.get('backend') == 'Running':
        rc2, out2 = _ts_run(['serve', 'status'])
        if rc2 == 0:
            serve = _ts_parse_serve(out2)
    fw_rules = []
    if installed and daemon == 'active' and shutil.which('ufw') and _ts_service_active('ufw'):
        # Default-deny INPUT drops the WireGuard handshake before tailscaled
        # ever sees it (same trap that ate phone access on this host).
        fw_rules = ['sudo ufw allow in on tailscale0',
                    'sudo ufw allow in to any port 41641 proto udp']
    data = {
        'success': True,
        'installed': installed,
        'daemon': daemon,
        'logged_in': st.get('backend') == 'Running',
        'backend': st.get('backend', ''),
        'tailnet_host': st.get('tailnet_host', ''),
        'tailscale_ips': st.get('tailscale_ips', []),
        'serve': serve,
        'serve_possible': installed and st.get('backend') == 'Running',
        'setup_commands': _ts_setup_commands() if not installed else [],
        'fw_rules': fw_rules,
    }
    with _TS_LOCK:
        _ts_cache['t'] = now
        _ts_cache['data'] = data
    return data


@app.route('/api/tailscale/status', methods=['GET'])
def tailscale_status_get():
    return jsonify(_ts_state(force=bool(request.args.get('refresh'))))


@app.route('/api/tailscale/serve', methods=['POST'])
def tailscale_serve_post():
    """Add/remove a tailnet-only HTTPS route for a local port.

    `tailscale serve` is a daemon-socket call (no root). When TLS certs are not
    yet enabled on the tailnet the CLI prints a one-click approval link — we
    surface it instead of swallowing it."""
    body = request.get_json(silent=True) or {}
    route_url = str(body.get('url') or '')  # remove: exact route URL from the panel
    raw_port = body.get('port')
    if raw_port is None and not route_url:
        return jsonify({'success': False, 'message': 'port must be an integer'}), 400
    port = 0
    if raw_port is not None:
        try:
            port = int(raw_port)
        except (TypeError, ValueError):
            return jsonify({'success': False, 'message': 'port must be an integer'}), 400
        if not (1 <= port <= 65535):
            return jsonify({'success': False, 'message': 'port out of range'}), 400
    enabled = bool(body.get('enabled'))
    if not _ts_exe():
        return jsonify({'success': False, 'message': 'tailscale is not installed on this machine'}), 409
    if enabled and port in (DASHBOARD_PORT, _backend_port()) and not _net_key_active():
        # Publishing the dashboard/API to the tailnet without a network
        # password would expose an unauthenticated admin surface: refuse and
        # let the UI collect a password first.
        return jsonify({'success': False, 'code': 'password_required',
                        'message': 'set a Manager network password before '
                                   'sharing the dashboard over the tailnet'}), 409
    if not enabled:
        # Current tailscale CLIs remove a route by its HTTPS front, silently:
        # `serve --https=<front> off` (443 covers the bare https://host route).
        # `serve remove <port>` dies with 'invalid argument format'. Resolve
        # the panel's {url} (or port) against the live route table so bare
        # routes — whose parsed front port is empty — remove cleanly too.
        front = None
        for r in _ts_state().get('serve', []):
            rp = r.get('port') or '443'
            if (route_url and r.get('url') == route_url) or \
                    (not route_url and (rp == str(port)
                                        or str(r.get('target') or '').endswith(f':{port}'))):
                front = rp
                break
        if front is None:
            front = str(port or 443)  # route table was blank; best-effort direct
        cmd = ['serve', f'--https={front}', 'off']
    else:
        # Custom HTTPS front port (443 is the default; the webui chat usually
        # owns the bare route — the dashboard route then lands on 9443).
        https_port = None
        raw_hp = body.get('https_port')
        if raw_hp:
            try:
                https_port = int(raw_hp)
                assert 1 <= https_port <= 65535
            except (TypeError, ValueError, AssertionError):
                return jsonify({'success': False, 'message': 'https_port must be an integer'}), 400
        elif port == DASHBOARD_PORT:
            if any((r.get('port') or '443') == '443'
                   for r in _ts_state().get('serve', [])):
                https_port = 9443
        cmd = ['serve'] + ([f'--https={https_port}'] if https_port else []) + ['--bg', str(port)]
    rc, out = _ts_run(cmd, timeout=30)
    with _TS_LOCK:
        _ts_cache['t'] = 0.0  # invalidate so the next GET re-probes
    ok = rc == 0
    approval = ''
    if not ok:
        m = re.search(r'https://\S+', out or '')
        approval = m.group(0) if m else ''
    return jsonify({'success': ok,
                    'message': (out or '')[:600],
                    'approval_url': approval}), (200 if ok else 502)


# ---------------------------------------------------------------------------
# Model access (0.5.533): the friend-facing half of the tailnet rail. The
# LiteLLM gateway (:4000) gets published as a served route, and per-user
# LiteLLM keys are minted/revoked through its own admin API — a friend's
# Hermes Desktop points at https://<box>.<tailnet>.ts.net (serve maps 443 -> 4000) with a personal
# key, so nothing agentic ever runs on this machine. Keys are LiteLLM-native
# (instant revoke; the gateway stores hashes, so plaintext is only ever
# returned once, at mint). The master key never leaves the backend.
# ---------------------------------------------------------------------------

def _ma_port() -> int:
    try:
        raw = (installer.MEDIA_BACKENDS.get('litellm') or {}).get('port')
        return int(str(raw) if raw is not None else 4000)
    except (TypeError, ValueError):
        return 4000


def _litellm_admin_api(path: str, payload: dict, method: str = 'POST'):
    """Call the gateway's admin endpoint with the master key.
    Returns (json_dict, error). Loopback JSON only — no request data reaches
    any argv, and the port is config-constant."""
    port = _ma_port()
    if not _port_listening(port):
        return None, 'LiteLLM gateway is not running — start it from the sidebar'
    key = _litellm_master_key(Path(os.path.expanduser('~/litellm')))
    req = urllib.request.Request(
        f'http://127.0.0.1:{port}{path}',
        data=json.dumps(payload or {}).encode() if method != 'GET' else None,
        headers={'Content-Type': 'application/json',
                 'Authorization': f'Bearer {key}'}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            return json.loads(r.read() or b'{}'), ''
    except urllib.error.HTTPError as e:
        try:
            msg = str(json.loads(e.read() or b'{}').get('detail') or e.reason)
        except Exception:  # noqa: BLE001
            msg = str(e.reason)
        return None, f'gateway refused: {msg[:300]}'
    except (urllib.error.URLError, OSError):
        return None, f'LiteLLM gateway not reachable on port {port}'


def _ma_keys_public(raw: list) -> list:
    """Pure: LiteLLM /key/list entries -> UI-safe rows (never echoes secrets;
    /key/list already returns hashed tokens)."""
    out = []
    for k in raw or []:
        if not isinstance(k, dict):
            continue
        out.append({
            'token': str(k.get('token') or ''),
            'alias': str(k.get('key_alias') or ''),
            'models': [str(m)[:128] for m in (k.get('models') or [])][:40],
            'rpm_limit': k.get('rpm_limit'),
            'tpm_limit': k.get('tpm_limit'),
            'created_at': str(k.get('created_at') or '')[:32],
        })
    return out


MA_PAIR_FILE = Path(os.path.expanduser('~/.local/share/llm-manager/model-access-pairing.json'))


def _ma_pairs_load() -> dict:
    """Server-side pairing records: token hash -> {key, alias, models, created}.
    The plaintext key can only be captured at mint (the gateway keeps hashes
    alone), so it is stored here, mode 0600, and NEVER auto-deleted — the QR
    outlives restarts, browser changes and even revokes (audit trail)."""
    try:
        d = json.loads(MA_PAIR_FILE.read_text())
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001 - missing/corrupt store means no links yet
        return {}


def _ma_pair_uri(key_plain: str, serve_url: str, models: list) -> str:
    """Pairing link Hermes mobile clients parse: tailnet URL + key + model."""
    if not key_plain or not serve_url:
        return ''
    from urllib.parse import quote
    base = serve_url.rstrip('/') + '/v1'
    m = re.match(r'https?://([^.\/]+)', serve_url)
    label = m.group(1) if m else 'llm-manager'
    ms = [str(x) for x in (models or []) if x and x != '*']
    model = ms[0] if len(ms) == 1 else ''
    payload = json.dumps({'v': 1, 'kind': 'hermes-model', 'url': base,
                          'token': key_plain, 'label': label, 'model': model})
    return ('hermes://connect?url=' + quote(base, safe='') +
            '&token=' + quote(key_plain, safe='') +
            '&label=' + quote(label, safe='') +
            '&json=' + quote(payload, safe=''))


@app.route('/api/model-access/status', methods=['GET'])
def model_access_status():
    port = _ma_port()
    running = _port_listening(port)
    ts = _ts_state()
    # match by proxy target port first (1.9x serve prints the bare host URL with
    # no :port), then by URL port (1.7x /proxy/<port> style).
    serve = next((r for r in ts.get('serve', []) if f':{port}' in (r.get('target') or '')),
                 None) or next((r for r in ts.get('serve', []) if r.get('port') == str(port)), None)
    keys, keys_error = [], ''
    db_running, db_registered = _ma_db_state()
    if running:
        # this LiteLLM build answers /key/list via GET (POST -> 405); the
        # GET fallback keeps us correct across proxy versions.
        data, keys_error = _litellm_admin_api('/key/list?return_full_key=false',
                                              {}, method='GET')
        if data is None:
            data, keys_error = _litellm_admin_api('/key/list',
                                                  {'return_full_key': False}, method='POST')
        raw = (data or {}).get('keys') or []
        # Newer builds list bare token hashes, not objects — hydrate each via
        # /key/info (bounded; the UI list is small by nature).
        if any(isinstance(k, str) for k in raw):
            full = []
            for k in raw[:50]:
                if isinstance(k, str):
                    d2, _ = _litellm_admin_api(f'/key/info?key={k}', {}, method='GET')
                    info = dict((d2 or {}).get('info') or {})
                    info['token'] = k
                    full.append(info)
                else:
                    full.append(k)
            raw = full
        if data:
            keys = _ma_keys_public(raw)
    # attach stored pairing links (server-side records survive everything; a
    # key minted before this store existed simply has no link to show)
    serve_url = (serve or {}).get('url', '')
    # Chat (Hermes webapp) on the tailnet: the serve route whose proxy target
    # is the webapp port (9120 — same constant the access gate uses). The
    # QR in the pairing popup encodes THIS so a phone camera lands straight
    # on the chat sign-in; empty when chat isn't served (popup falls back to
    # the hermes:// pairing payload).
    chat_url = next((str(r.get('url') or '') for r in ts.get('serve', [])
                     if (r.get('target') or '').endswith(':9120')), '')
    pairs = _ma_pairs_load()
    for row in keys:
        rec = pairs.get(row.get('token') or '')
        if isinstance(rec, dict) and rec.get('key'):
            row['pair_uri'] = _ma_pair_uri(str(rec['key']), serve_url,
                                           rec.get('models') or row.get('models') or [])
    with _LITELLM_SYNC_LOCK:
        route_sync = {
            'action': _LITELLM_SYNC['action'],
            'at': _LITELLM_SYNC['at'],
            'reason': _LITELLM_SYNC['reason'],
            'pending': _LITELLM_SYNC['pending'],
            'local': list(_LITELLM_SYNC_TABLE['local']),
            'cloud': list(_LITELLM_SYNC_TABLE['cloud']),
            # The one state the card has to show: the cast changed but the
            # running proxy could not be restarted, so what it serves is NOT
            # what the cast says (a stale route to a stopped port silently
            # falls through to the cloud chain).
            'stale': _LITELLM_SYNC['action'] == 'stale' and running,
        }
    return jsonify({'success': True, 'port': port, 'gateway_running': running,
                    'keys': keys, 'keys_error': keys_error,
                    'db': {'registered': db_registered, 'running': db_running,
                           'port': MA_DB_PORT},
                    'route_sync': route_sync,
                    'keepalive': _gateway_keepalive_view(),
                    'tailscale_installed': bool(ts.get('installed')),
                    'serve_possible': bool(ts.get('serve_possible')),
                    'serve_url': serve_url, 'chat_url': chat_url})


@app.route('/api/model-access/key', methods=['POST'])
def model_access_key_mint():
    """Mint one personal LiteLLM key. The plaintext comes back EXACTLY once
    (LiteLLM stores only hashes) — the UI must show/copy it immediately."""
    body = request.get_json(silent=True) or {}
    alias = str(body.get('alias') or '').strip()[:64]
    if not alias:
        return jsonify({'success': False, 'message': 'alias is required'}), 400
    payload = {'key_alias': alias}
    models = body.get('models')
    if isinstance(models, list) and models:
        payload['models'] = [str(m)[:128] for m in models[:40]]
    for field in ('rpm_limit', 'tpm_limit'):
        v = body.get(field)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
            payload[field] = int(v)
    data, err = _litellm_admin_api('/key/generate', payload)
    if not data:
        return jsonify({'success': False, 'message': err}), 409
    info = data.get('key_info') or {}
    plain = str(data.get('key') or '')
    # this LiteLLM build returns no token hash in the generate response, but
    # the listed hash is sha256(plaintext) — the UI needs it to address the
    # key afterwards (pairing link storage, revoke)
    hashed = str(info.get('token') or '') or (
        hashlib.sha256(plain.encode()).hexdigest() if plain else '')
    # keep the pairing record server-side forever (see _ma_pairs_load): this
    # is what lets the QR be re-shown any time, from any browser
    models0 = info.get('models') or payload.get('models')
    models = [str(x) for x in models0] if isinstance(models0, list) and models0 else ['*']
    if plain and hashed:
        rec = _ma_pairs_load()
        rec[hashed] = {'alias': alias, 'key': plain, 'models': models,
                       'created': datetime.now(timezone.utc).isoformat(timespec='seconds')}
        try:
            MA_PAIR_FILE.parent.mkdir(parents=True, exist_ok=True)
            MA_PAIR_FILE.write_text(json.dumps(rec, indent=1))
            os.chmod(MA_PAIR_FILE, 0o600)
        except OSError:  # nonfatal: key itself minted fine
            pass
    ts0 = _ts_state()
    serve0 = next((r for r in ts0.get('serve', []) if f':{_ma_port()}' in (r.get('target') or '')),
                  None) or next((r for r in ts0.get('serve', []) if r.get('port') == str(_ma_port())), None)
    return jsonify({'success': True, 'key': plain,
                    'token': hashed,
                    'pair_uri': _ma_pair_uri(plain, (serve0 or {}).get('url', ''), models),
                    'alias': str(info.get('key_alias') or alias),
                    'models': models})


@app.route('/api/model-access/key/delete', methods=['POST'])
def model_access_key_delete():
    """Revoke by the hashed token the status endpoint listed."""
    body = request.get_json(silent=True) or {}
    token = str(body.get('token') or '').strip()[:128]
    if not token:
        return jsonify({'success': False, 'message': 'token is required'}), 400
    data, err = _litellm_admin_api('/key/delete', {'keys': [token]})
    if not data:
        return jsonify({'success': False, 'message': err}), 409
    return jsonify({'success': True,
                    'deleted': [str(x)[:128] for x in (data.get('deleted_keys') or [token])]})


# ---------------------------------------------------------------------------
# Model access — friends. One-click friend account: the friend installs Hermes
# on THEIR machine; their agent's files/tools/terminal stay local to them.
# Per friend we mint: a LiteLLM key (model allowlist + rpm cap), a Viking proxy
# secret (scripts/viking_proxy.py strips client identity headers and pins
# X-OpenViking-Account/User to this friend on the friends-only OpenViking
# instance :1936 — the personal :1934 workspace is a different server with a
# different root key, so cross-account forgery is structurally impossible),
# and a one-shot setup script the friend runs on their own box.

FRIENDS_FILE = Path(os.path.expanduser('~/.local/share/llm-manager/friends.json'))
VIKING_PROXY_TARGET_PORT = 1935   # tailscale serve :19443 -> proxy -> :1936
VIKING_PROXY_URL_PORT = 19443


def _friends_load():
    try:
        d = json.loads(FRIENDS_FILE.read_text())
        return d if isinstance(d, list) else []
    except Exception:  # noqa: BLE001 - missing store means no friends yet
        return []


def _friends_save(rows):
    FRIENDS_FILE.parent.mkdir(parents=True, exist_ok=True)
    FRIENDS_FILE.write_text(json.dumps(rows, indent=1))
    os.chmod(FRIENDS_FILE, 0o600)


def _friend_slug(name):
    s = re.sub(r'[^a-z0-9]+', '-', str(name or '').lower()).strip('-')[:32]
    return s


# A friend standing at a different machine -- a phone, a Linux laptop, a Windows
# box with nothing to copy into -- cannot paste a 5 KB script. So the same script
# is also fetchable by one short typed line. The token in the path IS the
# credential: it hands out a LiteLLM key and the memory secret, so it is long,
# typed without ambiguity (no 0/o/1/l/i), compared in constant time, and dies when
# the friend is revoked. The URL is a password; say so in the UI.
FRIEND_DL_ALPHABET = 'abcdefghjkmnpqrstuvwxyz23456789'
FRIEND_DL_LEN = 10


def _friend_dl_token():
    return ''.join(secrets.choice(FRIEND_DL_ALPHABET) for _ in range(FRIEND_DL_LEN))


def _friend_with_dl(f, rows):
    """Older friend rows predate the link; give them one on first use."""
    if not f.get('dl'):
        f['dl'] = _friend_dl_token()
        _friends_save(rows)
    return f


def _serve_host_label(target_port):
    """'host:port' of the serve route in front of target_port, '' if unserved."""
    url = _serve_url(_ts_state(), target_port)
    return re.sub(r'^https?://', '', url).split('/')[0] if url else ''


def _friend_dl_urls(f):
    """Fetch URLs for the two script shapes. They live under /api/ on purpose:
    that is the only path the Next.js front end forwards to this backend, so it
    is the only shape that works through the tailnet dashboard URL."""
    base = _serve_url(_ts_state(), DASHBOARD_PORT)
    slug, tok = str(f.get('viking_user') or ''), str(f.get('dl') or '')
    if not base or not slug or not tok:
        return {}
    return {'windows': f'{base}/api/fs/{slug}/{tok}.ps1',
            'linux': f'{base}/api/fs/{slug}/{tok}.sh'}


def _serve_url(ts, target_port, fallback_port=''):
    """Public https URL of the serve route proxying target_port (target match
    first — 1.9x prints bare host URLs — then URL-port match for 1.7x style).
    If the matched URL lacks a :port but fallback_port says the route is not
    443, append it."""
    r = next((x for x in ts.get('serve', []) if f':{target_port}' in (x.get('target') or '')),
             None) or next((x for x in ts.get('serve', []) if x.get('port') == str(target_port)), None)
    if not r:
        return ''
    url = (r.get('url') or '').rstrip('/')
    if fallback_port and fallback_port != '443' and ':' not in url.split('//', 1)[-1].split('/', 1)[0]:
        url += ':' + fallback_port
    return url


FRIEND_SCRIPT = r"""#!/usr/bin/env bash
# Hermes friend setup for __NAME__ on __HOST__ — generated by LLM-Manager.
# Your agent runs ON THIS MACHINE; only model completions and memory calls
# travel to the host. Nothing on this machine is shared back.
set -euo pipefail

export FM_MODEL_URL="__MODEL_URL__"
export FM_MODEL_KEY="__MODEL_KEY__"
# What that model actually is, so the quant and the file never go missing:
# __MODEL_NOTE__
export FM_MODEL_NAME="__MODEL_NAME__"
export FM_VIKING_URL="__VIKING_URL__"
export FM_VIKING_KEY="__VIKING_KEY__"
export FM_VIKING_USER="__VIKING_USER__"

# 1) Tailscale: the host admin invites your account; accept this device in
#    their Tailscale admin console, then re-run this script.
if ! command -v tailscale >/dev/null; then
  curl -fsSL https://tailscale.com/install.sh | sh
fi
if ! tailscale status >/dev/null 2>&1; then
  tailscale up || true
  echo "Signed in. Ask the admin to accept this device, then run this script again."
  exit 0
fi

# 2) Hermes: install the desktop AppImage from
#    https://hermes-agent.nousresearch.com — start it ONCE, finish the setup
#    wizard (pick any provider, it gets replaced below), quit, then re-run.
HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
if [ ! -d "$HERMES_HOME" ]; then
  echo "No $HERMES_HOME yet — install Hermes, run it once, quit, re-run this."
  exit 1
fi

# 3) Point model + long-term memory at the host (replaces any existing
#    model:/memory: blocks in the default profile config).
python3 - "$HERMES_HOME" <<'PYEOF'
import os, sys, pathlib
home = pathlib.Path(sys.argv[1])
cfg = home / 'config.yaml'
text = cfg.read_text() if cfg.exists() else ''

def strip_block(t, key):
    out, skip = [], False
    for ln in t.splitlines():
        if ln.startswith(key + ':'):
            skip = True
            continue
        if skip and ln and not ln[0].isspace():
            skip = False
        if not skip:
            out.append(ln)
    return '\n'.join(out)

text = strip_block(strip_block(text, 'model'), 'memory')
text += (
    "\nmodel:\n"
    "  default: " + os.environ['FM_MODEL_NAME'] + "\n"
    "  provider: custom\n"
    "  base_url: " + os.environ['FM_MODEL_URL'] + "\n"
    "  streaming: true\n"
    "  api_key: " + os.environ['FM_MODEL_KEY'] + "\n"
    "memory:\n"
    "  provider: openviking\n"
    "  openviking:\n"
    "    endpoint: " + os.environ['FM_VIKING_URL'] + "\n"
    "    agent: hermes\n")
# Keep the file being replaced: this swaps two whole blocks of a config the
# friend may have tuned by hand, and a rewrite with no undo is not a setup
# step. Same '.bak-manager' name the Manager's own config writers use.
if cfg.exists():
    (cfg.parent / (cfg.name + '.bak-manager')).write_bytes(cfg.read_bytes())
cfg.write_text(text.lstrip('\n') + '\n')

env = home / '.env'
e = '\n'.join(l for l in (env.read_text() if env.exists() else '').splitlines()
              if not l.startswith(('OPENVIKING_API_KEY=', 'OPENVIKING_ACCOUNT=', 'OPENVIKING_USER=')))
e += ("\nOPENVIKING_API_KEY=" + os.environ['FM_VIKING_KEY'] +
      "\nOPENVIKING_ACCOUNT=" + os.environ['FM_VIKING_USER'] +
      "\nOPENVIKING_USER=" + os.environ['FM_VIKING_USER'] + "\n")
if env.exists():
    (env.parent / (env.name + '.bak-manager')).write_bytes(env.read_bytes())
env.write_text(e.lstrip('\n'))
os.chmod(env, 0o600)
print('config written: model + memory -> host (previous copies kept as *.bak-manager)')
PYEOF

# 4) memory plugin (bundled catalog; harmless if auto-installed already)
(hermes plugins install openviking && hermes plugins enable openviking) 2>/dev/null || true

echo "Done. Start Hermes: the agent runs on this machine; the model and"
echo "long-term memory run on __HOST__ under your account '__VIKING_USER__'."
"""


# The same setup for a friend on **native Windows**. A separate template, not a
# translated-on-the-fly bash script, because the two differ in kind rather than
# wording: a stock Windows box has no bash to run the first line, Hermes keeps its
# data in %LOCALAPPDATA%\hermes (not ~/.hermes — that path belongs to a WSL2
# install, where the bash script is the right one), Tailscale arrives through
# winget with PATH only refreshed for new processes, and the config edit cannot
# lean on a `python3` heredoc because the friend's Python may not be on PATH at
# all. What has to match is the RESULT, so tests/test_friend_scripts.py pins that
# both scripts write the same config.yaml and .env keys, parses the generated
# PowerShell with a real parser, and keeps the copy from claiming this is missing.
FRIEND_SCRIPT_PS = r"""# Hermes friend setup for __NAME__ on __HOST__ -- generated by LLM-Manager.
# Your agent runs ON THIS MACHINE; only model completions and memory calls
# travel to the host. Nothing on this machine is shared back.
#
# PowerShell (Windows PowerShell 5.1 or PowerShell 7), no administrator rights.
# Re-running is safe: the same two blocks are rewritten with the same values.
$ErrorActionPreference = 'Continue'   # NOT 'Stop': native tools write progress to
                                      # stderr and 5.1 turns that into an error

$ModelUrl   = '__MODEL_URL__'
$ModelKey   = '__MODEL_KEY__'
# What that model actually is, so the quant and the file never go missing:
# __MODEL_NOTE__
$ModelName  = '__MODEL_NAME__'
$VikingUrl  = '__VIKING_URL__'
$VikingKey  = '__VIKING_KEY__'
$VikingUser = '__VIKING_USER__'

# 1) Tailscale: the host admin invites your account; accept this device in their
#    Tailscale admin console, then run this script again.
$tsExe = (Get-Command tailscale -ErrorAction SilentlyContinue).Source
if (-not $tsExe) {
    # Store builds can leave the CLI off PATH; this is the documented directory
    # the Manager's own Tailscale rail falls back to.
    $candidate = Join-Path $env:PROGRAMFILES 'Tailscale\tailscale.exe'
    if (Test-Path $candidate) { $tsExe = $candidate }
}
if (-not $tsExe) {
    Write-Output 'Tailscale not found -- installing with winget, then stopping here.'
    Write-Output 'Close this window, open a NEW PowerShell window and run this script again: PATH is only refreshed for new processes.'
    winget install --id Tailscale.Tailscale -e --accept-source-agreements --accept-package-agreements
    exit 0
}
& $tsExe status | Out-Null
if ($LASTEXITCODE -ne 0) {
    & $tsExe up
    Write-Output 'Signed in. Ask the host admin to accept this device, then run this script again.'
    exit 0
}

# 2) Hermes: install the Microsoft Store / .appinstaller bundle, or run
#       powershell -Command "iex (irm https://hermesagent.com/install.ps1)"
#    then start it once, finish the setup wizard (pick any provider -- it gets
#    replaced below), quit, and run this script again.
#    Native Windows keeps its data under %LOCALAPPDATA%\hermes. A WSL2 install
#    uses ~/.hermes instead -- run the Linux/macOS script inside WSL, not this one.
# [config-step] Everything between these two markers is pure filesystem work --
# no Tailscale, no Hermes binary -- so tests/test_friend_scripts.py can extract
# it and run it under PowerShell against a throwaway Hermes folder: once with
# HERMES_HOME set (the rewrite must land, unrelated keys intact) and once with
# neither LOCALAPPDATA nor HERMES_HOME set (it must stop with a reason).
# The documented Windows data home is %LOCALAPPDATA%\hermes (what the source
# installer uses). A Store/MSIX bundle documents only "platform default", so
# probe the plausible ones and take the first that already exists: writing into
# a folder Hermes never reads is the failure that looks like success.
$HermesHome = $env:HERMES_HOME
if ([string]::IsNullOrWhiteSpace($HermesHome)) {
    $tries = @()
    if ($env:LOCALAPPDATA) { $tries += (Join-Path $env:LOCALAPPDATA 'hermes') }
    if ($env:APPDATA)      { $tries += (Join-Path $env:APPDATA 'hermes') }
    foreach ($c in $tries) { if (Test-Path $c) { $HermesHome = $c; break } }
    if ([string]::IsNullOrWhiteSpace($HermesHome)) { $HermesHome = $tries[0] }
}
if ([string]::IsNullOrWhiteSpace($HermesHome)) {
    # LOCALAPPDATA can be missing (a locked-down session, or this script pasted
    # into pwsh on another OS). The worst outcome is printing 'config written'
    # while writing nothing, because that is what a support thread cannot see.
    Write-Output 'Cannot find where Hermes keeps its data: LOCALAPPDATA/APPDATA are not set and HERMES_HOME is not either. Set HERMES_HOME to your Hermes folder and re-run.'
    exit 1
}
if (-not (Test-Path $HermesHome)) {
    Write-Output "No $HermesHome yet -- install Hermes, run it once, quit, then run this script again."
    exit 1
}
Write-Output "Hermes data folder: $HermesHome"

# 3) Point model + long-term memory at the host. Only the top-level model: and
#    memory: blocks are rewritten; the rest of config.yaml is left alone.
function Remove-TopYamlBlock {
    param([string]$Text, [string]$Key)
    $out = New-Object System.Collections.Generic.List[string]
    $skip = $false
    foreach ($line in ($Text -split "`r?`n")) {
        if ($line.StartsWith($Key + ':')) { $skip = $true; continue }
        if ($skip -and $line.Length -gt 0 -and -not [char]::IsWhiteSpace($line[0])) { $skip = $false }
        if (-not $skip) { $out.Add($line) }
    }
    return ($out -join "`n")
}

$cfg = Join-Path $HermesHome 'config.yaml'
$text = ''
if (Test-Path $cfg) { $text = Get-Content -LiteralPath $cfg -Raw }
$text = Remove-TopYamlBlock -Text (Remove-TopYamlBlock -Text $text -Key 'model') -Key 'memory'
$text = $text.TrimStart("`r", "`n")
# Built by concatenation, not interpolation: a value containing $ would otherwise
# be read again as PowerShell. The leading newline is load-bearing and the TrimEnd
# feeds it: the block strip above leaves a different number of trailing newlines
# depending on where the last block sat (PowerShell keeps the empty element after a
# final newline, the bash script's splitlines drops it), so without TrimEnd the
# second run glues `model:` onto the last surviving line and TrimEnd+one separator
# makes the result byte-identical to what the Linux friend's script writes --
# including the blank line Python leaves at EOF, mirrored below.
$text = ($text.TrimEnd("`r", "`n") + "`nmodel:`n" + "  default: " + $ModelName + "`n" +
         "  provider: custom`n" + "  base_url: " + $ModelUrl + "`n" +
         "  streaming: true`n" + "  api_key: " + $ModelKey + "`n" +
         "memory:`n" + "  provider: openviking`n" + "  openviking:`n" +
         "    endpoint: " + $VikingUrl + "`n" + "    agent: hermes`n"
        ).TrimStart("`r", "`n") + "`n"
# The .env half is built in memory first so both files reach disk in one step.
$envFile = Join-Path $HermesHome '.env'
$keep = @()
if (Test-Path $envFile) {
    $keep = @(Get-Content -LiteralPath $envFile |
        Where-Object { $_ -notmatch '^OPENVIKING_(API_KEY|ACCOUNT|USER)=' })
}
$keep = $keep + @("OPENVIKING_API_KEY=" + $VikingKey,
                  'OPENVIKING_ACCOUNT=' + $VikingUser,
                  'OPENVIKING_USER=' + $VikingUser)
$envText = ($keep -join "`n") + "`n"
# WriteAllText is UTF-8 with no BOM. Set-Content -Encoding utf8 on Windows
# PowerShell 5.1 writes a BOM, and a BOM on line one breaks YAML and .env alike.
# One try for both writes: a folder this account cannot write to has to end the
# script with the reason, not print 'config written' after writing nothing.
# Keep the files being replaced. This rewrites two whole blocks of a config the
# friend may have tuned by hand, and a rewrite with no undo is not a setup step.
# Same '.bak-manager' name the Manager's own config writers use, and it rides in
# the same try: a folder this account cannot write to still ends with a reason.
try {
    if (Test-Path $cfg) { Copy-Item -LiteralPath $cfg -Destination ($cfg + '.bak-manager') -Force }
    if (Test-Path $envFile) { Copy-Item -LiteralPath $envFile -Destination ($envFile + '.bak-manager') -Force }
    [System.IO.File]::WriteAllText($cfg, $text)
    [System.IO.File]::WriteAllText($envFile, $envText)
} catch {
    Write-Output ('Could not write the Hermes config: ' + $_.Exception.Message)
    exit 1
}
# No chmod equivalent here on purpose: the profile folder is ACL'd to your user
# and admins, which is what 0600 means on the other platform.
Write-Output 'config written: model + memory -> host (previous copies kept as *.bak-manager)'
# [/config-step]

# 4) Memory plugin (bundled catalog; harmless if it was auto-installed already).
$hermes = (Get-Command hermes -ErrorAction SilentlyContinue).Source
if (-not $hermes) {
    $candidate = Join-Path $env:LOCALAPPDATA 'hermes\bin\hermes.exe'
    if (Test-Path $candidate) { $hermes = $candidate }
}
if ($hermes) {
    & $hermes plugins install openviking | Out-Null
    & $hermes plugins enable openviking | Out-Null
} else {
    Write-Output 'hermes is not on PATH yet -- open a NEW terminal (the installer updates your User PATH) and run:'
    Write-Output '    hermes plugins install openviking ; hermes plugins enable openviking'
}

Write-Output ''
Write-Output 'Done. Start Hermes: the agent runs on this machine; the model and'
# The host label and the account name are substituted text, so they go in
# single-quoted pieces: inside a double-quoted PowerShell string a $ in one of
# them would expand as a variable and the sentence would come out wrong (or
# empty) on the user's screen.
Write-Output ('long-term memory run on ' + '__HOST__' + ' under your account ' + '__VIKING_USER__' + '.')
"""


def _ps_literal(value):
    """Make a generated value safe inside a PowerShell single-quoted string
    ('' doubling). A newline in one of these would end the statement, so it is
    refused rather than smuggled in.

    The value is also reduced to printable ASCII. Windows PowerShell 5.1 reads a
    BOM-less UTF-8 .ps1 as the ANSI codepage, so a friend named with an em dash
    or a curly apostrophe arrives at the parser as the right-double-quote
    character, which IS a quote in the PowerShell grammar and unbalances the
    generated script on the user's machine - the exact failure
    tests/test_windows_script_hygiene.py exists for on-disk. A display name is
    cosmetic here, so it loses the decoration rather than the script."""
    s = str(value if value is not None else '')
    if '\n' in s or '\r' in s:
        return 'ERROR'
    s = ''.join(ch if 32 <= ord(ch) < 127 else ' ' for ch in s)
    return s.replace("'", "''")


def _model_name_siblings(names):
    """Every name the chosen cards answer to, readable one FIRST.

    A key's allowlist and the name a client types have to agree, and a card now
    has two published names: the readable one a person should type, and the
    internal svc- name that every script written before this already spells. A
    key that allows both survives the rename, the old script, and the new
    readable name — instead of failing as a puzzling 'model not allowed' next to
    a key that looks perfectly fine."""
    want = [str(n) for n in (names or [])]
    if '*' in want:
        return want
    try:
        _local, _cloud, meta = _litellm_router_config()
    except Exception:
        return want
    alias_of = {n: m['alias_of'] for n, m in meta.items() if m.get('alias_of')}
    svc_to_alias = {}
    for alias, svc in alias_of.items():
        svc_to_alias.setdefault(svc, alias)
    out = []
    for n in want:
        if n in alias_of:
            # Asked by the readable name: keep it first, since the setup script
            # bakes the first entry as the name to type.
            cand = [n, alias_of[n]]
        elif n in svc_to_alias:
            # Asked by the internal name (every key minted before readable names
            # existed): the readable one goes in front, same reason.
            cand = [svc_to_alias[n], n]
        else:
            cand = [n]
        for c in cand:
            if c and c not in out:
                out.append(c)
    return out


def _model_legend_for(names):
    """One line per model name, saying what it actually is: the card's label, the
    model string (which carries the quant), the id the engine answers with (a
    GGUF card answers with the FILE NAME), and the port.

    The friend's setup script is the only one of these documents that leaves the
    machine, and a name like 'main' tells a stranger nothing about what they are
    calling — the readable name has to arrive WITH the metadata, not instead of
    it. Joined onto one line because it lands inside a script comment."""
    try:
        _, _, meta = _litellm_router_config()
    except Exception:
        return 'route list was not readable here - ask the Manager owner'
    want = list(names or [])
    if '*' in want:
        want = [n for n, m in meta.items() if not m.get('internal')]
    lines = []
    for n in want:
        m = meta.get(n)
        if not m:
            continue
        bits, seen = [], set()
        for v in (m.get('label'), m.get('model')):
            v = str(v or '').strip()
            # A card's name is usually its model string plus a suffix, and the
            # comment line has to stay readable at a glance.
            if v and v not in seen and not any(v in b for b in bits):
                seen.add(v)
                bits.append(v)
        if m.get('served'):
            bits.append(f'served as {m["served"]}')
        for fp in (m.get('files') or []):
            bits.append(f'file {fp}')
        if m.get('port'):
            bits.append(f'port {m["port"]}')
        elif m.get('kind') == 'cloud':
            bits.append('cloud endpoint')
        lines.append(f'{n} = ' + '; '.join(bits))
    return ' | '.join(lines) or 'no route matched those names - ask the Manager owner'


def _friend_default_model_name(models):
    """The model name the setup script bakes into the friend's config.

    A wildcard allow-list used to emit the literal 'MODEL-NAME', which LiteLLM
    rejects with 400 on the friend's first chat — and /v1/models lists nothing
    for friend keys, so nothing auto-corrects it. The router table is built
    from LIVE Manager state (only listening cards get routes), so the loaded
    model is knowable here: pick the running card's readable alias, then its
    svc- name, then any other non-internal route, and only then fall back to
    the placeholder comment the friend can edit."""
    if models and str(models[0]) != '*':
        return str(models[0])
    try:
        _, _, meta = _litellm_router_config()
    except Exception:
        return 'MODEL-NAME'
    for cands in ([n for n, m in meta.items() if m.get('kind') == 'service' and not m.get('internal')],
                  [n for n, m in meta.items() if m.get('kind') == 'service'],
                  [n for n, m in meta.items() if not m.get('internal')]):
        if cands:
            return cands[0]
    return 'MODEL-NAME'


def _friend_script_text(f, host_label, platform='linux'):
    ts = _ts_state()
    model_url = _serve_url(ts, _ma_port(), str((next((x for x in ts.get('serve', []) if f':{_ma_port()}' in (x.get('target') or '')), {}) or {}).get('port') or '')) or f'http://CHOOSE-LAN-IP:{_ma_port()}/v1'
    if model_url and not model_url.endswith('/v1'):
        model_url += '/v1'
    viking_url = _serve_url(ts, VIKING_PROXY_TARGET_PORT, str(VIKING_PROXY_URL_PORT))
    models = f.get('models') or ['*']
    values = {'__NAME__': f.get('name') or '',
              '__HOST__': host_label,
              '__MODEL_URL__': model_url,
              '__MODEL_KEY__': f.get('litellm_key') or 'ERROR',
              '__MODEL_NAME__': _friend_default_model_name(models),
              # Readable name is only useful if the quant and the file come with
              # it; this lands in a script comment, so it is forced to one line.
              '__MODEL_NOTE__': _model_legend_for(models).replace('\n', ' '),
              '__VIKING_URL__': viking_url or 'https://HOST:19443',
              '__VIKING_KEY__': f.get('secret') or 'ERROR',
              '__VIKING_USER__': f.get('viking_user') or ''}
    # One generator, two platforms. The Windows form has to double single quotes
    # because its values sit inside PowerShell single-quoted strings, where the
    # bash form's double quotes make that unnecessary.
    windows = str(platform or '').lower() in ('windows', 'win', 'win32', 'powershell', 'ps')
    if windows:
        values = {k: _ps_literal(v) for k, v in values.items()}
    out = FRIEND_SCRIPT_PS if windows else FRIEND_SCRIPT
    for key, val in values.items():
        out = out.replace(key, val)
    return out


@app.route('/api/model-access/friends', methods=['GET'])
def model_access_friends_list():
    return jsonify({'success': True, 'friends': [
        {'id': f.get('id'), 'name': f.get('name'), 'viking_user': f.get('viking_user'),
         'models': f.get('models') or [], 'rpm': f.get('rpm'),
         'created': f.get('created'), 'has_key': bool(f.get('litellm_key'))}
        for f in _friends_load()]})


@app.route('/api/model-access/friend', methods=['POST'])
def model_access_friend_mint():
    body = request.get_json(silent=True) or {}
    name = str(body.get('name') or '').strip()[:48]
    slug = _friend_slug(name)
    if not slug:
        return jsonify({'success': False, 'message': 'name is required'}), 400
    rows = _friends_load()
    if any(f.get('viking_user') == slug for f in rows):
        return jsonify({'success': False, 'message': f'a friend named {slug} already exists'}), 409
    models = body.get('models')
    models = [str(m)[:128] for m in models if m][:20] if isinstance(models, list) and models else ['*']
    # Both names of a card go on the key: the setup script bakes the readable
    # one, and the internal name keeps working for anything configured before
    # the readable name existed.
    models = _model_name_siblings(models)
    rpm = body.get('rpm')
    rpm = int(rpm) if isinstance(rpm, (int, float)) and not isinstance(rpm, bool) and rpm > 0 else 30
    payload = {'key_alias': f'friend-{slug}', 'models': models, 'rpm_limit': rpm}
    data, err = _litellm_admin_api('/key/generate', payload)
    if not data:
        return jsonify({'success': False, 'message': err}), 409
    plain = str(data.get('key') or '')
    hashed = str((data.get('key_info') or {}).get('token') or '') or (
        hashlib.sha256(plain.encode()).hexdigest() if plain else '')
    import secrets as _secrets
    f = {'id': 'fr-' + _secrets.token_hex(4), 'name': name, 'viking_user': slug,
         'secret': 'fk-' + _secrets.token_urlsafe(24), 'litellm_key': plain,
         'litellm_hash': hashed, 'models': models, 'rpm': rpm,
         'dl': _friend_dl_token(),
         'created': datetime.now(timezone.utc).isoformat(timespec='seconds')}
    rows.append(f)
    _friends_save(rows)
    host_label = _serve_host_label(_ma_port()) or 'this machine'
    return jsonify({'success': True,
                    'friend': {k: f[k] for k in ('id', 'name', 'viking_user', 'models', 'rpm', 'created')},
                    'dl_urls': _friend_dl_urls(f),
                    'script': _friend_script_text(f, host_label)})


@app.route('/api/model-access/friend/revoke', methods=['POST'])
def model_access_friend_revoke():
    body = request.get_json(silent=True) or {}
    fid = str(body.get('id') or '').strip()[:32]
    rows = _friends_load()
    f = next((x for x in rows if x.get('id') == fid), None)
    if not f:
        return jsonify({'success': False, 'message': 'friend not found'}), 404
    if f.get('litellm_hash'):
        _litellm_admin_api('/key/delete', {'keys': [f['litellm_hash']]})
    _friends_save([x for x in rows if x.get('id') != fid])
    return jsonify({'success': True, 'id': fid})


@app.route('/api/model-access/friend/script', methods=['GET'])
def model_access_friend_script():
    fid = str(request.args.get('id') or '').strip()[:32]
    rows = _friends_load()
    f = next((x for x in rows if x.get('id') == fid), None)
    if not f:
        return jsonify({'success': False, 'message': 'friend not found'}), 404
    f = _friend_with_dl(f, rows)
    # ?platform=windows hands the friend a PowerShell script; anything else keeps
    # the bash one (a WSL2 friend wants bash, and this script says so).
    return jsonify({'success': True,
                    'dl_urls': _friend_dl_urls(f),
                    'script': _friend_script_text(
                        f, _serve_host_label(DASHBOARD_PORT) or 'the LLM-Manager host',
                        request.args.get('platform', 'linux'))})


@app.route('/api/fs/<slug>/<spec>', methods=['GET'])
def friend_script_fetch(slug, spec):
    """The friend's setup script, fetched by one line they can type. No Manager
    login by design: the path token is the credential, so it is the whole check --
    constant-time, and revoked with the friend. Use `.ps1` on Windows, `.sh`
    anywhere else (a WSL2 friend wants the bash one)."""
    tok, _, ext = str(spec or '').partition('.')
    platform = {'ps1': 'windows', 'sh': 'linux', 'bash': 'linux'}.get(ext.lower())
    if platform is None:
        # Same shape as a wrong token: do not confirm that the slug exists.
        return jsonify({'success': False, 'message': 'not found'}), 404
    rows = _friends_load()
    want = str(slug or '')
    f = next((x for x in rows if x.get('viking_user') == want
              or _friend_slug(x.get('name')) == want), None)
    if not f:
        return jsonify({'success': False, 'message': 'not found'}), 404
    f = _friend_with_dl(f, rows)
    if not hmac.compare_digest(str(f.get('dl') or ''), tok):
        return jsonify({'success': False, 'message': 'not found'}), 404
    resp = Response(_friend_script_text(f, _serve_host_label(DASHBOARD_PORT)
                                        or 'the LLM-Manager host', platform),
                    content_type='text/plain; charset=utf-8')
    # A response carrying an API key must not sit in a proxy or browser cache.
    resp.headers['Cache-Control'] = 'no-store'
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    return resp


# ---------------------------------------------------------------------------
# Model access — key store container (0.5.533). LiteLLM >=1.80 refuses virtual
# keys without PostgreSQL ('Database not connected' on every /key/* call), so
# the Model access panel can provision one: a single postgres:16-alpine
# container, loopback-only, Manager-owned volume, fully optional — nothing is
# created until the user clicks 'Set up key store'. Mirrors the radiance/
# searxng container pattern; every docker argv element is a constant (the
# password reaches postgres through a mounted file, never the command line).

MA_DB_CONTAINER = 'llm-manager-keys'
MA_DB_VOLUME = 'llm-manager-keys-data'
MA_DB_PORT = 5434
MA_DB_IMAGE = 'postgres:16-alpine'


def _ma_db_password(d):
    """Stable random password for the keys DB, kept in a 600 file."""
    kf = d / 'db.key'
    try:
        if kf.exists():
            k = (kf.read_text() or '').strip()
            if k:
                return k
    except OSError:
        pass
    import secrets
    k = secrets.token_urlsafe(24)
    try:
        d.mkdir(parents=True, exist_ok=True)
        kf.write_text(k)
        os.chmod(kf, 0o600)
    except OSError:
        pass
    return k


def _ma_db_state():
    """(running, registered) for the keys DB container."""
    try:
        return _docker_container_state(MA_DB_CONTAINER)
    except Exception:  # noqa: BLE001 — no docker at all is a normal state
        return False, False


def _ma_db_url():
    return ('postgresql://litellm:'
            f'{_ma_db_password(Path(os.path.expanduser("~/litellm")))}'
            f'@127.0.0.1:{MA_DB_PORT}/litellm')


def _ma_db_ensure():
    """Bring the keys DB up if it is registered. (running, message)."""
    running, registered = _ma_db_state()
    if running:
        return True, ''
    if not registered:
        return False, 'key store not set up'
    subprocess.run(['docker', 'start', MA_DB_CONTAINER], capture_output=True,
                   timeout=60)
    for _ in range(30):
        if _port_listening(MA_DB_PORT):
            return True, ''
        time.sleep(1)
    return False, f'key store did not come up on port {MA_DB_PORT}'


def _ma_db_up_env():
    """Extra env for a gateway launch: DATABASE_URL when a keys DB exists.
    A registered-but-stopped DB is started first; if that fails the gateway
    still boots (master-key mode) and the panel shows the DB error."""
    _running, registered = _ma_db_state()
    if not registered:
        return {}
    ok, _msg = _ma_db_ensure()
    return {'DATABASE_URL': _ma_db_url()} if ok else {}


def _ma_bounce_gateway(start_if_absent=False):
    """Restart the proxy so it picks up (or drops) DATABASE_URL.
    setup passes start_if_absent — there the whole point is a live
    keys-capable gateway; stop/start of the DB never conjures one."""
    pids = _find_media_backend_pids('litellm')
    if not pids:
        if start_if_absent:
            _litellm_ensure_running()
        return
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    time.sleep(2)
    _litellm_ensure_running()


@app.route('/api/model-access/db', methods=['POST'])
def model_access_db():
    action = str((request.get_json(silent=True) or {}).get('action') or '')
    d = Path(os.path.expanduser('~/litellm'))
    if action == 'setup':
        if shutil.which('docker') is None:
            return jsonify({'success': False,
                            'message': 'Docker is not installed — needed for the key store'}), 400
        _running, registered = _ma_db_state()
        if registered:
            return jsonify({'success': False, 'message': 'key store already set up'}), 400
        _ma_db_password(d)  # creates the file before the container mounts it
        subprocess.run(['docker', 'rm', '-f', MA_DB_CONTAINER],
                       capture_output=True, timeout=30)
        cmd = ['docker', 'run', '-d', '--name', MA_DB_CONTAINER,
               '--restart', 'unless-stopped',
               '-e', 'POSTGRES_USER=litellm',
               '-e', 'POSTGRES_DB=litellm',
               '-e', 'POSTGRES_PASSWORD_FILE=/run/secrets/db.key',
               '-v', f'{d / "db.key"}:/run/secrets/db.key:ro',
               '-v', f'{MA_DB_VOLUME}:/var/lib/postgresql/data',
               '-p', f'127.0.0.1:{MA_DB_PORT}:5432', MA_DB_IMAGE]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if r.returncode != 0:
            return jsonify({'success': False,
                            'message': (r.stderr or r.stdout or 'docker run failed')[-500:]}), 500
        ok, msg = _ma_db_ensure()
        if not ok:
            return jsonify({'success': False, 'message': msg}), 500
        _ma_bounce_gateway(start_if_absent=True)
        return jsonify({'success': True,
                        'message': 'key store ready — personal keys enabled'})
    if action in ('start', 'stop'):
        _running, registered = _ma_db_state()
        if not registered:
            return jsonify({'success': False, 'message': 'no key store to control'}), 400
        verb = 'start' if action == 'start' else 'stop'
        r = subprocess.run(['docker', verb, MA_DB_CONTAINER],
                           capture_output=True, text=True, timeout=120)
        if r.returncode != 0:
            return jsonify({'success': False,
                            'message': (r.stderr or r.stdout or f'docker {verb} failed')[-300:]}), 500
        _ma_bounce_gateway()
        return jsonify({'success': True})
    if action == 'remove':
        subprocess.run(['docker', 'rm', '-f', MA_DB_CONTAINER],
                       capture_output=True, timeout=60)
        subprocess.run(['docker', 'volume', 'rm', MA_DB_VOLUME],
                       capture_output=True, timeout=60)
        (d / 'db.key').unlink(missing_ok=True)
        _ma_bounce_gateway()
        return jsonify({'success': True})
    return jsonify({'success': False, 'message': f'unknown action: {action}'}), 400


import peers as _peers_mod  # noqa: E402


@app.route('/api/peer/hello')
def peer_hello():
    return jsonify(_peers_mod.hello_payload())


@app.route('/api/peer/services')
def peer_services():
    rows = {}
    for key, svc in SERVICES.items():
        st = check_service_status(key)
        dp = svc.get('default_params', {})
        rows[key] = {'name': svc.get('name'),
                     'port': dp.get('port', svc.get('port', 8000)),
                     'loader': svc.get('loader'),
                     'model': svc.get('model'),
                     'full_name': svc.get('full_name') or svc.get('model'),
                     'status': st.get('status')}
    return jsonify({'success': True,
                    'services': _peers_mod.project_services(rows)})


@app.route('/api/peers')
def peers_list():
    return jsonify(_peers_mod.snapshot())


@app.route('/api/peers/pair', methods=['POST'])
def peers_pair():
    body = request.get_json(silent=True) or {}
    r = _peers_mod.pair_url(str(body.get('url') or ''))
    return jsonify(r), (200 if r.get('success') else 400)


@app.route('/api/peers/add', methods=['POST'])
def peers_add():
    body = request.get_json(silent=True) or {}
    r = _peers_mod.add_manual(str(body.get('url') or ''))
    return jsonify(r), (200 if r.get('success') else 400)


@app.route('/api/peers/<pid>/forget', methods=['POST'])
def peers_forget(pid):
    return jsonify({'success': _peers_mod.forget(pid)})


@app.route('/api/peers/<pid>/retry', methods=['POST'])
def peers_retry(pid):
    r = _peers_mod.retry(pid)
    return jsonify(r), (200 if r.get('success') else 404)


# --- Whole-stack backup / restore ---
# The stack's mutable state is: config JSON files (not the backups dir itself,
# not the media-thumbs cache) + the loader-generated per-service scripts + the
# pinned VERSION file. Models, backends and venvs are deliberately NOT in a
# snapshot — they are re-installable from the installer cards, and including
# them would make backups gigabytes. A snapshot is the restore point for
# config-level accidents (bad services.json edit, wiped config, moving the
# Manager's settings to a machine that already has the backends installed).
import tarfile
import tempfile
import io

BOOT_TIME = time.time()
BACKUP_DIR = CONFIG_DIR / 'backups'
BACKUP_KEEP_AUTO = 14           # rolling auto snapshots kept on disk
BACKUP_MAX_AGE_S = 24 * 3600    # a snapshot fresher than this counts as "recent"

def _backup_targets():
    """Every file a stack snapshot covers, as absolute paths."""
    root = Path(__file__).resolve().parent
    files = [p for p in sorted(CONFIG_DIR.glob('*.json'))
             if p.name != 'shim_test_config.json']
    gen = root / 'scripts' / 'generated'
    if gen.is_dir():
        files += [p for p in sorted(gen.iterdir()) if p.is_file()]
    ver = root / 'VERSION'
    if ver.exists():
        files.append(ver)
    return files

def _backup_arc(p, root):
    """Archive path for one snapshot member. The config tree can live outside
    the repo (LLM_MANAGER_CONFIG_DIR); those members are stored under the
    stable 'config/' prefix so restore can always map them back."""
    try:
        return p.relative_to(root).as_posix()
    except ValueError:
        return 'config/' + p.relative_to(CONFIG_DIR).as_posix()

def _backup_manifest(tag, names):
    host = os.uname().nodename if hasattr(os, 'uname') else ''
    return json.dumps({'created': datetime.now().isoformat(timespec='seconds'),
                       'tag': tag, 'host': host,
                       'version': _manager_version(), 'files': names},
                      indent=1).encode()

def make_stack_backup(tag='manual'):
    """Tar+gzip the stack's state into config/backups/. Returns the archive path."""
    root = Path(__file__).resolve().parent
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime('%Y%m%dT%H%M%S')
    out = BACKUP_DIR / f'stack-{ts}-{tag}.tar.gz'
    n = 2
    while out.exists():  # two snapshots in one clock second must not clobber
        out = BACKUP_DIR / f'stack-{ts}-{tag}-{n}.tar.gz'
        n += 1
    names = [_backup_arc(p, root) for p in _backup_targets()]
    with tarfile.open(out, 'w:gz') as tf:
        for p in _backup_targets():
            # Read bytes into memory first: the totals/power pollers rewrite
            # these files every few seconds, and a file that changes size
            # mid-add aborts the whole tar. Bytes also guarantee a consistent
            # snapshot of each file.
            arc = _backup_arc(p, root)
            data = p.read_bytes()
            info = tarfile.TarInfo(arc)
            info.size = len(data)
            info.mtime = int(p.stat().st_mtime)
            tf.addfile(info, io.BytesIO(data))
        mdata = _backup_manifest(tag, names)
        info = tarfile.TarInfo('manifest.json')
        info.size = len(mdata)
        tf.addfile(info, io.BytesIO(mdata))
        return out

def _prune_stack_backups():
    """Keep only the newest BACKUP_KEEP_AUTO auto snapshots (manual ones are
    the user's artifacts and never auto-pruned)."""
    autos = sorted(BACKUP_DIR.glob('stack-*-auto.tar.gz'))
    for old in autos[:-BACKUP_KEEP_AUTO]:
        try:
            old.unlink()
        except OSError:
            pass
    for old in sorted(BACKUP_DIR.glob('stack-*-pre-update.tar.gz'))[:-5]:
        try:
            old.unlink()
        except OSError:
            pass

def _maybe_auto_backup():
    """Rolling safety net: one snapshot per day on rotation (keep 14)."""
    try:
        if BACKUP_DIR.is_dir():
            fresh = [p for p in BACKUP_DIR.glob('stack-*.tar.gz')
                     if time.time() - p.stat().st_mtime < BACKUP_MAX_AGE_S]
            if fresh:
                return
        make_stack_backup('auto')
        _prune_stack_backups()
    except Exception as e:
        # Never fatal, but never invisible either — lands in the manager journal.
        print(f"stack auto-backup failed: {e}", flush=True)

@app.route('/api/backup')
def download_stack_backup():
    """Fresh whole-stack snapshot, served as a file download."""
    try:
        out = make_stack_backup('manual')
        return send_file(out, as_attachment=True, download_name=out.name)
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500

@app.route('/api/backups')
def list_stack_backups():
    items = []
    if BACKUP_DIR.is_dir():
        for p in sorted(BACKUP_DIR.glob('stack-*.tar.gz'), reverse=True):
            st = p.stat()
            items.append({'name': p.name, 'size': st.st_size,
                          'created': int(st.st_mtime)})
    return jsonify({'success': True, 'backups': items})

def _within(root, path):
    r, p = str(root), str(path)
    return p == r or p.startswith(r.rstrip('/\\') + os.sep)

def _config_member_dest(name, config_dir=None):
    """Where a 'config/...' archive member may land, or None if it would escape.

    Joining is not a guard: Path('/cfg') / '/etc/x' yields '/etc/x' — an
    absolute remainder drops the left side — and a Windows drive remainder
    ('C:/x') resets the join on Windows the same way. So 'config//tmp/x' had no
    '..' component, passed the allowlist, and was written anywhere the backend
    could write (GHSA-3f7w-jpfj-cxv5). Resolve the destination and require the
    result to stay under the config root; realpath catches a link already sitting
    in the config tree pointing out of it.
    """
    cfg = Path(config_dir) if config_dir is not None else CONFIG_DIR
    rel = name[len('config/'):]
    if not rel or rel.startswith(('/', '\\')):
        return None
    if len(rel) > 1 and rel[1] == ':' and rel[0].isalpha():
        return None                      # Windows drive-absolute ('C:/...')
    root = os.path.abspath(str(cfg))
    dest = os.path.normpath(os.path.join(root, rel))
    if not _within(root, dest):
        return None
    real_root = os.path.realpath(root)
    if not _within(real_root, os.path.realpath(dest)):
        return None
    return Path(dest)

# Restore only ever accepts paths a snapshot itself produces; anything else in
# an archive (symlinks, ../ tricks, absolute paths) rejects the whole restore.
def _check_backup_members(tf):
    for m in tf.getmembers():
        if m.isdir():
            continue
        n = m.name
        # Windows-built archives (pre-as_posix writers) carry backslash
        # separators; normalize for the allowlist so those snapshots remain
        # restorable, and '..' traversal checks see the real hierarchy.
        n = n.replace('\\', '/')
        # Symlinks/hardlinks have no place in a snapshot and would make
        # filter='data' abort mid-extraction (partial restore) — reject the
        # whole archive up front instead.
        if m.issym() or m.islnk():
            return False, m.name
        if n in ('manifest.json', 'VERSION') or n.startswith('config/'):
            if '..' not in n.split('/'):
                # '..' is not the only escape: 'config//tmp/x' has no '..' and
                # re-roots on join. Resolve config members before accepting them.
                if not n.startswith('config/') or _config_member_dest(n) is not None:
                    continue
        if n.startswith('scripts/generated/') and '..' not in n.split('/'):
            continue
        return False, n
    return True, ''

@app.route('/api/backup/restore', methods=['POST'])
def restore_stack_backup():
    """Restore config + generated scripts from a stack archive — either an
    uploaded file (multipart 'file') or a saved snapshot ({'name': ...}).

    The current state is snapshotted first (tag 'pre-restore') so a bad
    restore is itself undoable. services.json in the archive must parse before
    anything is touched. The backend restarts right after responding so the
    restored services.json takes effect (it is read only at import).
    """
    root = Path(__file__).resolve().parent
    tmp = None
    try:
        f = request.files.get('file')
        if f:
            fd, tmp = tempfile.mkstemp(suffix='.tar.gz')
            os.close(fd)
            f.save(tmp)
            src = Path(tmp)
        else:
            name = (request.get_json(silent=True) or {}).get('name', '')
            src = (BACKUP_DIR / name).resolve()
            if not name.startswith('stack-') or src.parent != BACKUP_DIR.resolve() or not src.is_file():
                return jsonify({'success': False, 'message': 'No such snapshot.'}), 404
        with tarfile.open(src, 'r:gz') as tf:
            ok, bad = _check_backup_members(tf)
            if not ok:
                return jsonify({'success': False,
                                'message': f'Archive contains unexpected path: {bad}'}), 400
            try:
                with tf.extractfile('config/services.json') as fh:
                    json.load(fh)
            except KeyError:
                return jsonify({'success': False,
                                'message': 'Archive has no config/services.json.'}), 400
            except ValueError:
                return jsonify({'success': False,
                                'message': 'Archive services.json is not valid JSON.'}), 400
            guard = make_stack_backup('pre-restore')
            # filter='data' blocks traversal/absolute-path members as a second
            # net on top of _check_backup_members. The manifest is metadata,
            # not stack state — extract the rest, keep the repo root clean.
            members = [m for m in tf.getmembers() if m.name != 'manifest.json']
            # Config members go under CONFIG_DIR, which may live OUTSIDE the
            # repo (LLM_MANAGER_CONFIG_DIR shared tree) — extractall relative
            # to the repo root would miss it, and mapping it with '../' paths
            # trips filter='data'. Write those members directly instead.
            # Names are normalized to '/' (Windows writers) both for the
            # routing below and for extractall, so a member never lands as a
            # single file with embedded backslashes on Linux.
            for m in members:
                m.name = m.name.replace('\\', '/')
            other = [m for m in members if not m.name.startswith('config/')]
            tf.extractall(str(root), members=other, filter='data')
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            for m in members:
                if not m.isfile() or not m.name.startswith('config/'):
                    continue
                # Second net: the destination is resolved, not joined, and must
                # still be inside CONFIG_DIR (_check_backup_members already
                # rejected escaping archives before anything was written).
                dest = _config_member_dest(m.name)
                if dest is None:
                    return jsonify({'success': False,
                                    'message': f'Archive contains unexpected path: {m.name}'}), 400
                dest.parent.mkdir(parents=True, exist_ok=True)
                src = tf.extractfile(m)
                if src is not None:
                    with src, open(dest, 'wb') as out:
                        out.write(src.read())
        def _restart_after_restore():
            time.sleep(1.0)
            if pc.IS_WINDOWS:
                # Same branch the self-update path uses: windows\manager.ps1
                # restarts the scheduled task, and this thread dies with the
                # backend it is restarting.
                pc.restart_manager_windows('backend')
                return
            subprocess.Popen(['systemctl', '--user', 'restart', *_unit_names('backend')],
                             **pc.detached_kwargs(),
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        threading.Thread(target=_restart_after_restore, daemon=True,
                         name='restore-restart').start()
        return jsonify({'success': True, 'guard': guard.name,
                        'message': 'Stack restored. Manager backend restarting to apply it.'})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


# ------------------------------------------------------- Watchdog & alerts
# One background supervisor for the managed services. Three jobs:
#   1. Crash recovery — a service that was running and died without anyone
#      pressing Stop gets restarted through the normal start path (same
#      guards, saved params), with capped backoff; after too many tries it
#      gives up and says so instead of thrashing the GPU.
#   2. Alerts — crash / out-of-memory / low-disk notes pushed to a webhook:
#      an ntfy topic, a Slack or Discord hook, or any URL that takes a POST.
#      No configuration = silent; the recovery still runs.
#   3. Log janitor — service logs grow unbounded while a service stays up;
#      oversized logs are capped in place, newest tail kept.
# Everything here is best-effort and in-memory: a manager restart forgets
# restart counters on purpose (a fresh start is a fresh slate).

WATCHDOG = {}                       # key -> supervisor state (see _watchdog_tick)
WATCHDOG_LOCK = threading.Lock()
ALERTS_FILE = CONFIG_DIR / 'alerts.json'
ALERT_HISTORY = deque(maxlen=30)    # last alerts raised (shown in the UI)
ALERT_MAX_AGE_S = 7 * 86400         # alerts older than this age out of history
ALERT_COOLDOWN = {}                 # tag -> last ts, stops alert spam
RESTART_WINDOW_S = 1800             # restart counting window (30 min)
RESTART_MAX = 5                     # auto-restarts per window, then give up
LOG_MAX_BYTES = 12 * 1024 * 1024    # rotate a log once it passes this...
LOG_KEEP_BYTES = 6 * 1024 * 1024    # ...keeping the newest half

# F.2: with MANAGER_WATCHDOG_OWNER=shell the Rust shell runs the crash
# supervisor and cannot see this process's WATCHDOG dict, so the Stop hooks
# mirror the stop-intent into this small file (the shell reads it per tick).
WD_STOP_TS_FILE = CONFIG_DIR / 'watchdog_stop_ts.json'


def _watchdog_owner_is_shell():
    return (os.environ.get('MANAGER_WATCHDOG_OWNER') or '').strip().lower() == 'shell'


def _wd_stop_ts_persist(key, ts):
    """Best-effort cross-process stop intent (see WD_STOP_TS_FILE)."""
    if not _watchdog_owner_is_shell():
        return
    try:
        try:
            data = json.loads(WD_STOP_TS_FILE.read_text())
            if not isinstance(data, dict):
                data = {}
        except (OSError, ValueError):
            data = {}
        data[str(key)] = float(ts)
        tmp = WD_STOP_TS_FILE.with_name(WD_STOP_TS_FILE.name + '.tmp')
        tmp.write_text(json.dumps(data))
        os.replace(tmp, WD_STOP_TS_FILE)
    except OSError:
        pass


OOM_PATTERNS = ('out of memory', 'outofmemory', 'oom killer', 'killed process',
                'cuda out of memory', 'hip out of memory', 'not enough space on card',
                'std::bad_alloc', 'cannot allocate')


def _alerts_cfg():
    try:
        cfg = json.loads(ALERTS_FILE.read_text())
    except Exception:
        cfg = {}
    return {'enabled': bool(cfg.get('enabled')),
            'webhook_url': (cfg.get('webhook_url') or '').strip(),
            'disk_min_gb': float(cfg.get('disk_min_gb') or 10),
            'log_errors': bool(cfg.get('log_errors', True))}


def _send_alert(tag, title, body):
    """Best-effort notification. Same tag = 60 s cooldown so one flapping
    service cannot spam a phone. History keeps the last alerts even when no
    webhook is configured (so the UI dialog can show them)."""
    cfg = _alerts_cfg()
    now = time.time()
    with WATCHDOG_LOCK:
        if now - ALERT_COOLDOWN.get(tag, 0) < 60:
            return False
        ALERT_COOLDOWN[tag] = now
        ALERT_HISTORY.appendleft({'ts': int(now), 'title': title, 'body': body})
    if not cfg['enabled'] or not cfg['webhook_url']:
        return False
    text = f'LLM-Manager: {title} — {body}'
    url = cfg['webhook_url']
    try:
        # Host-checked webhook routing (never substring-match a URL: an
        # attacker-registered 'hooks.slack.com.evil.test' must not be treated
        # as Slack and receive the alert payload).
        u = urllib.parse.urlsplit(url)
        host = (u.hostname or '').lower()
        if host == 'hooks.slack.com' or host.endswith('.hooks.slack.com'):
            payload, ctype = json.dumps({'text': text}), 'application/json'
        elif (host == 'discord.com' or host.endswith('.discord.com')) \
                and u.path.startswith('/api/webhooks'):
            payload, ctype = json.dumps({'content': text}), 'application/json'
        else:  # ntfy topics and most DIY hooks take a plain-text POST body
            payload, ctype = text, 'text/plain'
        req = urllib.request.Request(url, data=payload.encode(),
                                     headers={'Content-Type': ctype})
        urllib.request.urlopen(req, timeout=8)
        return True
    except Exception as e:
        # A webhook URL IS a credential (slack/ntfy embed the token in it) —
        # mask it if the exception text came back carrying it.
        msg = str(e).replace(url, url[:4] + '…')
        print(f'alert webhook failed: {msg}', flush=True)
        return False


def log_issue(tag, msg, title=None):
    """One sink for non-fatal internal failures: always journals a
    WARNING[...] line, and also rings the alert bell (history + webhook)
    unless log_errors is off in the alert settings. _send_alert's 60 s
    per-tag cooldown dedups repeating failures so a flapping subsystem
    cannot flood the history or a phone."""
    print(f'WARNING[{tag}]: {msg}', flush=True)
    try:
        if _alerts_cfg().get('log_errors', True):
            _send_alert(f'log-{tag}', title or f'Manager problem: {tag}',
                        str(msg)[:400])
    except Exception:
        pass


def _exc_text(e):
    import traceback as _tb
    return ''.join(_tb.format_exception(type(e), e, e.__traceback__))[-1000:]


def _thread_excepthook(args):
    if args.exc_value is not None:
        name = args.thread.name if args.thread else '?'
        log_issue('thread-' + name, _exc_text(args.exc_value),
                  title=f'Background thread "{name}" crashed')


threading.excepthook = _thread_excepthook


def _sys_excepthook(t, v, tb):
    import traceback as _tb
    _tb.print_exception(t, v, tb)
    log_issue('fatal', _exc_text(v) if v else str(t),
              title='Manager backend hit a fatal error')


sys.excepthook = _sys_excepthook


from traincenter.security import UnsafeValue  # noqa: E402


@app.errorhandler(UnsafeValue)
def _bad_user_input(e):
    """A security validator rejected user-supplied junk: 400, not 500."""
    return jsonify({'success': False, 'message': str(e)}), 400


@app.errorhandler(Exception)
def _alert_unhandled(e):
    """Any route exception that escaped its own try/used to vanish into a
    500 page; now it lands in the journal AND the alert bell. HTTP status
    codes (404 etc.) pass through untouched."""
    from werkzeug.exceptions import HTTPException
    if isinstance(e, HTTPException):
        return e
    ep = request.endpoint or 'unknown'
    log_issue('route-' + ep, _exc_text(e), title=f'Unhandled error in /{ep}')
    return jsonify({'success': False,
                    'message': f'Internal error ({type(e).__name__}) — '
                               'details in the manager log and alerts'}), 500


def _log_cause(service_key):
    """Last-ditch forensics from the service's own log tail: classify the
    likely death and grab the last readable line for the notification."""
    try:
        svc = SERVICES.get(service_key) or {}
        log = _resolve_log_file(svc)
        if not log or not os.path.exists(log):
            return 'exited (no log)', ''
        with open(log, 'rb') as f:
            f.seek(max(0, os.path.getsize(log) - 65536))
            tail = f.read().decode('utf-8', 'replace')
        low = tail.lower()
        cause = 'out-of-memory' if any(p in low for p in OOM_PATTERNS) else 'exited'
        errline = ''
        for line in reversed(tail.strip().splitlines()):
            line = line.strip()
            if line and len(line) < 300:
                errline = line
                break
        return cause, errline
    except Exception:
        return 'exited', ''


def _rotate_log_tail(path):
    """Cap an actively-appended log IN PLACE: newest LOG_KEEP_BYTES kept with
    a dropped-bytes marker. The service holds the fd open, so this is a
    copytruncate — the file goes sparse, which costs no real disk."""
    try:
        size = os.path.getsize(path)
        if size <= LOG_MAX_BYTES:
            return 0
        with open(path, 'rb+') as f:
            f.seek(size - LOG_KEEP_BYTES)
            tail = f.read()
            nl = tail.find(b'\n')
            if 0 <= nl < 400:      # don't start the kept region mid-line
                tail = tail[nl + 1:]
            marker = ('\n[... log rotated: %d older bytes dropped ...]\n'
                      % (size - len(tail))).encode()
            f.seek(0)
            f.write(marker + tail)
            f.truncate(len(marker) + len(tail))
        return size
    except OSError:
        return 0


def _log_janitor_scan():
    import glob as _glob
    n = 0
    pats = [os.path.expanduser('~/logs/*.log'),
            os.path.expanduser('~/.lmstudio/server-logs/*/*.log')]
    for pat in pats:
        for p in _glob.glob(pat):
            try:
                # st_blocks = real blocks on disk — immune to the sparseness
                # a previous copytruncate leaves behind.
                # Windows has no st_blocks: fall back to the file size.
                st = os.stat(p)
                on_disk = st.st_blocks * 512 if hasattr(st, 'st_blocks') else st.st_size
                if on_disk > LOG_MAX_BYTES and _rotate_log_tail(p):
                    n += 1
            except OSError:
                pass
    return n


def _watchdog_restart(key, name, attempt):
    """Restart through the normal /api start path — same guards, same saved
    params as pressing Start on the card. Loopback call, so loopback exemption
    applies exactly like a CLI/script caller."""
    port = int(os.environ.get('PORT', '9000'))
    ok = False
    try:
        req = urllib.request.Request(
            f'http://127.0.0.1:{port}/api/service/{key}/start',
            data=b'{}', method='POST',
            headers={'Content-Type': 'application/json'})
        with urllib.request.urlopen(req, timeout=180) as r:
            ok = bool(json.loads(r.read()).get('success'))
    except Exception as e:
        log_issue('watchdog', f'auto-restart of {key} failed: {e}', title='Watchdog could not restart a service')
    print(f'watchdog: {name} auto-restart attempt {attempt}: '
          f'{"ok" if ok else "FAILED"}', flush=True)
    if not ok:
        _send_alert(f'restart-{key}', f'{name}: auto-restart failed',
                    'the service is down — open its log to see why.')


def _watchdog_tick(janitor_due):
    now = time.time()
    # The tick reads card policy (restart_on_crash) and rebuilds start state
    # from SERVICES; the Rust shell can have rewritten the file since the last
    # HTTP request, so sync before deciding anything about a card.
    sync_services_with_disk()
    # Low disk: model downloads and logs fail silently until it is too late.
    cfg = _alerts_cfg()
    try:
        free_gb = shutil.disk_usage(os.path.expanduser('~')).free / 1e9
        if free_gb < cfg['disk_min_gb']:
            _send_alert('disk', 'Low disk space',
                        f'only {free_gb:.0f} GB free at home — model downloads '
                        'and logs will start failing.')
    except OSError:
        pass
    for key in list(SERVICES.keys()):
        try:
            running = check_service_status(key, force=True)['status'] == 'running'
        except Exception:
            continue
        w = WATCHDOG.setdefault(key, {
            'prev_running': running, 'stop_ts': 0.0,
            'restarts': deque(maxlen=RESTART_MAX + 2),
            'gaveup': False, 'wd_restarted': False, 'last_cause': ''})
        # A user Stop is still settling (engines take minutes to release):
        # don't mistake the dying process for a crash.
        if w['stop_ts'] and now - w['stop_ts'] < 120:
            w['prev_running'] = running
            continue
        if running:
            if w['wd_restarted']:
                # It came up because WE restarted it: a service that runs for
                # a few seconds and dies again is still crash-looping, so the
                # restart counter is kept, not cleared.
                w['wd_restarted'] = False
            elif w['gaveup']:
                w['gaveup'] = False          # user resurrected it manually
                w['restarts'].clear()        # -> fresh slate for the counters
            w['prev_running'] = True
            continue
        if not w['prev_running']:
            continue                          # was and still is stopped
        # A running service died without a Stop: crash.
        cause, errline = _log_cause(key)
        w['last_cause'] = cause
        name = (SERVICES.get(key) or {}).get('name') or key
        svc = SERVICES.get(key) or {}
        extra = f' Last log line: {errline}' if errline else ''
        if svc.get('restart_on_crash', True):
            w['restarts'] = deque((t for t in w['restarts'] if now - t < RESTART_WINDOW_S),
                                  maxlen=RESTART_MAX + 2)
            if len(w['restarts']) < RESTART_MAX:
                w['restarts'].append(now)
                w['wd_restarted'] = True
                attempt = len(w['restarts'])
                print(f'watchdog: {name} crashed ({cause}) — auto-restart '
                      f'{attempt}/{RESTART_MAX}', flush=True)
                _send_alert(f'crash-{key}', f'{name} crashed',
                            f'{cause} — auto-restarting (attempt {attempt}/{RESTART_MAX}).{extra}')
                threading.Thread(target=_watchdog_restart,
                                 args=(key, name, attempt),
                                 daemon=True, name=f'wd-restart-{key}').start()
            elif not w['gaveup']:
                w['gaveup'] = True
                _send_alert(f'gaveup-{key}', f'{name} keeps crashing',
                            f'gave up after {RESTART_MAX} restarts in 30 min '
                            f'({cause}) — check its log.{extra}')
        else:
            _send_alert(f'stopped-{key}', f'{name} stopped unexpectedly',
                        f'{cause} (auto-restart is off for this card).{extra}')
        w['prev_running'] = running
    if janitor_due:
        n = _log_janitor_scan()
        if n:
            print(f'watchdog: rotated {n} oversized log(s)', flush=True)


def _watchdog_loop():
    time.sleep(25)   # let boot settle before supervising anything
    tick = 0
    while True:
        try:
            # Janitor rides along every 60 ticks (~15 min), no second thread.
            _watchdog_tick(janitor_due=(tick % 60 == 0))
            # The model rail every friend and paired device dials dies with the
            # gateway and nothing else notices, so this loop is its supervisor
            # too (~every 60 s; the probe is 2 file reads + a port check).
            if tick % 4 == 0:
                _gateway_keepalive('watchdog')
            # Viking in manager mode has no systemd Restart=always behind it, so
            # this loop is its supervisor; the notes it returns are what the
            # alert bell and the card need to show, not a silent print.
            # (G.4: with MANAGER_OPENVIKING_OWNER=shell the Rust shell is the
            # supervisor — exactly one process may restart the children.)
            if not _openviking_owner_is_shell():
                for _note in installer.openviking_supervise():
                    log_issue('openviking', _note, title='OpenViking supervised')
        except Exception as e:
            log_issue('watchdog-tick', f'tick failed: {e}', title='Watchdog tick failed')
        tick += 1
        time.sleep(15)


def _watchdog_lite_loop():
    """F.2: runs while the Rust shell owns the card supervisor, keeping the
    subsystems that stayed backend-side on the same cadence as
    _watchdog_loop: the gateway rail every friend and paired device dials
    (~every 60 s) and — unless G.4 moved it — OpenViking supervision
    (~every 15 s). Card restarts, the log janitor and the disk alert do NOT
    run here: the shell owns them under MANAGER_WATCHDOG_OWNER=shell."""
    time.sleep(25)
    tick = 0
    while True:
        try:
            if tick % 4 == 0:
                _gateway_keepalive('watchdog')
            if not _openviking_owner_is_shell():
                for _note in installer.openviking_supervise():
                    log_issue('openviking', _note, title='OpenViking supervised')
        except Exception as e:  # noqa: BLE001  (the loop must never die)
            log_issue('watchdog-tick', f'tick failed: {e}', title='Watchdog tick failed')
        tick += 1
        time.sleep(15)


def _watchdog_view(key):
    """Per-card crash-supervisor snapshot for the UI (None until first tick)."""
    w = WATCHDOG.get(key)
    if not w:
        return None
    now = time.time()
    return {'restarts': sum(1 for t in w['restarts'] if now - t < RESTART_WINDOW_S),
            'gaveup': w['gaveup'], 'last_cause': w['last_cause'],
            'restart_on_crash': bool((SERVICES.get(key) or {}).get('restart_on_crash', True))}


@app.route('/api/alerts')
def get_alerts():
    with WATCHDOG_LOCK:
        # Age out stale alerts: appendleft keeps newest first, so the oldest
        # sit at the right end — drop them until the tail is recent enough.
        cutoff = time.time() - ALERT_MAX_AGE_S
        while ALERT_HISTORY and ALERT_HISTORY[-1].get('ts', 0) < cutoff:
            ALERT_HISTORY.pop()
        hist = list(ALERT_HISTORY)
    return jsonify({'success': True, 'config': _alerts_cfg(), 'history': hist})


@app.route('/api/alerts/raise', methods=['POST'])
def raise_alert_from_shell():
    """F.2: the Rust shell's watchdog raises alerts into the ONE history
    through this route (cooldown/webhook semantics are _send_alert's).
    Loopback-only: the shell calls from this same machine; a remote caller
    must not get a free alert bell."""
    if request.remote_addr not in ('127.0.0.1', '::1'):
        return jsonify({'success': False, 'message': 'loopback only'}), 403
    data = request.get_json(silent=True) or {}
    tag = str(data.get('tag') or 'shell')[:64]
    title = str(data.get('title') or 'Manager alert')[:200]
    body = str(data.get('body') or '')[:1000]
    sent = _send_alert(tag, title, body)
    return jsonify({'success': True, 'sent': bool(sent)})


@app.route('/api/service/<service_key>/stop-harness', methods=['POST'])
def stop_harness_from_shell(service_key):
    """G: the shell-owned Stop runs the card down, but the chat harness
    processes were launched by THIS process and their handles live here —
    the shell bounces the harness half back through this route. Loopback
    only, same rule as /api/alerts/raise."""
    if request.remote_addr not in ('127.0.0.1', '::1'):
        return jsonify({'success': False, 'message': 'loopback only'}), 403
    _stop_harness(service_key)
    return jsonify({'success': True})


@app.route('/api/gateway/routes-changed', methods=['POST'])
def gateway_routes_changed_from_shell():
    """G: a card Stop also retires its svc-<key> gateway route. The table
    sync and the rail keepalive are this process's (they ride the debounced
    _litellm_routes_may_have_changed); the shell just rings the bell."""
    if request.remote_addr not in ('127.0.0.1', '::1'):
        return jsonify({'success': False, 'message': 'loopback only'}), 403
    data = request.get_json(silent=True) or {}
    # The verdict is part of the answer now: the shell's /api/gateway/name (Q.7)
    # replies with the same `bounce`/`bounce_reason` pair this process's own
    # gateway_name_set returns, and `scheduled=False` is a real answer — this
    # ring folded into a sync that is already debouncing.
    scheduled, reason = _litellm_routes_may_have_changed(str(data.get('reason') or ''))
    return jsonify({'success': True, 'scheduled': scheduled, 'reason': reason})


@app.route('/api/alerts', methods=['POST'])
def set_alerts():
    data = request.get_json(silent=True) or {}
    cfg = _alerts_cfg()
    if 'enabled' in data:
        cfg['enabled'] = bool(data['enabled'])
    if 'webhook_url' in data:
        cfg['webhook_url'] = str(data['webhook_url']).strip()
    if 'disk_min_gb' in data:
        try:
            cfg['disk_min_gb'] = max(1.0, min(500.0, float(data['disk_min_gb'])))
        except (TypeError, ValueError):
            pass
    if 'log_errors' in data:
        cfg['log_errors'] = bool(data['log_errors'])
    if cfg['webhook_url'] and not cfg['webhook_url'].lower().startswith('http'):
        return jsonify({'success': False,
                        'message': 'webhook_url must start with http:// or https://'}), 400
    try:
        ALERTS_FILE.parent.mkdir(parents=True, exist_ok=True)
        ALERTS_FILE.write_text(json.dumps(cfg, indent=2) + '\n')
        # webhook_url embeds the provider token (slack path / ntfy topic) —
        # keep the file owner-only.
        try:
            os.chmod(ALERTS_FILE, 0o600)
        except OSError:
            pass
    except OSError as e:
        return jsonify({'success': False, 'message': str(e)}), 500
    test_sent = False
    if data.get('test'):
        test_sent = _send_alert('test', 'Test alert',
                                'the alert path works — this is LLM-Manager.')
    cleared = False
    if data.get('clear_history'):
        with WATCHDOG_LOCK:
            ALERT_HISTORY.clear()
            ALERT_COOLDOWN.clear()
        cleared = True
    return jsonify({'success': True, 'config': cfg, 'test_sent': test_sent,
                    'cleared': cleared})


# ---------------------------------------------------------------------------
# Cloud endpoints (0.5.382) — the Cloud card's backend. A provider is just
# {name, base_url (OpenAI-compatible), api_key, default model}; there is NO
# local process, so nothing here touches SERVICES, start/stop scripts, the
# watchdog or the GPU budget. Endpoints live in config/cloud.json (gitignored
# — it stores API keys) and chat is PROXIED through the backend: the browser
# never sees the key and provider CORS never applies. The global _security_gate
# already covers these routes (loopback-or-token, Origin/CSRF walls).
# ---------------------------------------------------------------------------
CLOUD_FILE = CONFIG_DIR / 'cloud.json'
CLOUD_MAX_ENDPOINTS = 12
_CLOUD_PROBE_CACHE = {}    # eid -> (monotonic_ts, probe dict)
_CLOUD_PROBE_RUNNING = set()  # eids with a probe thread still in flight
CLOUD_PROBE_TIMEOUT = 8.0  # hard ceiling on a probe, DNS included (see _cloud_probe)

# Known OpenAI-compatible cloud providers. A preset means "paste a key and go"
# — the model list ALWAYS comes from the live probe (GET base/v1/models),
# never from a static table, so presets can never go stale. key_page is the
# URL the UI links for minting a key. Every entry must actually serve
# /chat/completions and /models under base_url (Anthropic's OpenAI-compat
# surface qualifies). Extend freely.
CLOUD_PROVIDERS = [
    {'id': 'google',     'label': 'Google Gemini',
     'base_url': 'https://generativelanguage.googleapis.com/v1beta/openai/v1',
     'key_page': 'https://aistudio.google.com/api-keys'},
    {'id': 'openai',     'label': 'OpenAI',
     'base_url': 'https://api.openai.com/v1',
     'key_page': 'https://platform.openai.com/api-keys'},
    {'id': 'anthropic',  'label': 'Anthropic (Claude)',
     'base_url': 'https://api.anthropic.com/v1',
     'key_page': 'https://console.anthropic.com/settings/keys'},
    {'id': 'deepseek',   'label': 'DeepSeek',
     'base_url': 'https://api.deepseek.com/v1',
     'key_page': 'https://platform.deepseek.com/api_keys'},
    {'id': 'xai',        'label': 'xAI (Grok)',
     'base_url': 'https://api.x.ai/v1',
     'key_page': 'https://console.x.ai'},
    {'id': 'mistral',    'label': 'Mistral',
     'base_url': 'https://api.mistral.ai/v1',
     'key_page': 'https://console.mistral.ai'},
    {'id': 'groq',       'label': 'Groq',
     'base_url': 'https://api.groq.com/openai/v1',
     'key_page': 'https://console.groq.com/keys'},
    {'id': 'cerebras',   'label': 'Cerebras',
     'base_url': 'https://api.cerebras.ai/v1',
     'key_page': 'https://cloud.cerebras.ai'},
    {'id': 'openrouter', 'label': 'OpenRouter',
     'base_url': 'https://openrouter.ai/api/v1',
     'key_page': 'https://openrouter.ai/keys'},
    {'id': 'together',   'label': 'Together',
     'base_url': 'https://api.together.xyz/v1',
     'key_page': 'https://api.together.xyz/settings/api-keys'},
]


def _cloud_provider_for(base_url):
    host = (base_url or '').split('//')[-1].split('/')[0].lower()
    for p in CLOUD_PROVIDERS:
        if host == p['base_url'].split('//')[-1].split('/')[0].lower():
            return p['id']
    return 'custom'


def _cloud_load():
    try:
        raw = json.loads(CLOUD_FILE.read_text())
    except Exception:
        raw = {}
    return {k: v for k, v in raw.items() if isinstance(v, dict)} if isinstance(raw, dict) else {}


def _cloud_save(endpoints):
    CLOUD_FILE.parent.mkdir(parents=True, exist_ok=True)
    CLOUD_FILE.write_text(json.dumps(endpoints, indent=2) + '\n')
    # Endpoint records carry the provider api keys — owner-only.
    try:
        os.chmod(CLOUD_FILE, 0o600)
    except OSError:
        pass


def _cloud_norm_base(url):
    """Normalize to an OpenAI-compatible base ending in /v1."""
    u = (url or '').strip().rstrip('/')
    if not u.endswith('/v1'):
        u += '/v1'
    return u


# ---------------------------------------------------------------------------
# LiteLLM gateway (media backend 'litellm', :4000). The Manager generates its
# routing table from its own state: every RUNNING service becomes a model
# 'svc-<key>' (probed live at /v1/models for the exact served id) and every
# saved Cloud endpoint becomes 'cloud-<eid>', wired as the fallback chain for
# each local route — chat stays on the GPU and only pays cloud APIs when the
# local model fails. Regenerated before every start and via
# POST /api/litellm/router. The file embeds cloud keys, so it is written 0600,
# and a generated master key (~/litellm/manager.key) keeps the proxy from
# being an open relay for every API key it fronts.
# ---------------------------------------------------------------------------

_LITELLM_MODEL_PREFIX = {'anthropic': 'anthropic'}


def _litellm_master_key(d):
    kf = d / 'manager.key'
    try:
        if kf.exists():
            k = (kf.read_text() or '').strip()
            if k:
                return k
    except OSError:
        pass
    import secrets
    k = 'sk-mgr-' + secrets.token_hex(16)
    try:
        d.mkdir(parents=True, exist_ok=True)
        kf.write_text(k)
        kf.chmod(0o600)
    except OSError:
        pass  # unwritable dir surfaces later as a failed start
    return k


def _litellm_served_models(port, api_key=''):
    """Model ids a running OpenAI-compatible engine advertises ([] if none)."""
    try:
        headers = {'Authorization': f'Bearer {api_key}'} if api_key else {}
        req = urllib.request.Request(f'http://127.0.0.1:{port}/v1/models', headers=headers)
        with urllib.request.urlopen(req, timeout=2.5) as r:
            data = json.loads(r.read())
        return [m.get('id') for m in (data or {}).get('data', []) if m.get('id')]
    except Exception:
        return []


def _gateway_slug(v):
    """A public model name a person can read off a chat client: lowercase,
    path-safe, and it KEEPS the quant token — 'Qwen3.8-Flash-Next IQ3_S' becomes
    qwen3.8-flash-next-iq3_s. The readable name is not allowed to lose what is
    actually running; that is the whole point of the metadata in `route_meta`."""
    s = re.sub(r'[^\w.+-]+', '-', str(v or '').strip().lower()).strip('-.')
    return s[:48]


def _litellm_router_config():
    """(local_entries, cloud_entries, route_meta) — the gateway's model_list from
    live Manager state, plus what each route actually is.

    Every running card gets TWO names. `svc-<key>` is the internal one: existing
    keys, friend configs, Hermes `gw` profiles and the /api/litellm/router
    summary already reference it, and dropping it mid-session would break a
    friend's chat for a rename. Alongside it sits a readable name — the card's
    own `gateway_name` if it set one, otherwise its model string slugged — which
    is what a person types. Both point at the same deployment, so the route-sync
    bounce that applies a changed cast applies both.

    `route_meta` is the Manager-side answer to 'which model, which quant, which
    file, which port'. LiteLLM's /v1/models only ever lists ids, so the
    explanation has to live with the thing that generated the table."""
    local, cloud, meta = [], [], {}
    used = set()
    for eid, ep in _cloud_load().items():
        model = (ep.get('model') or '').strip()
        if not model:
            continue
        base = _cloud_norm_base(ep.get('base_url') or '')
        prefix = _LITELLM_MODEL_PREFIX.get(_cloud_provider_for(base), 'openai')
        if prefix == 'anthropic' and base.endswith('/v1'):
            base = base[:-len('/v1')]  # the Anthropic SDK wants the bare host
        name = f'cloud-{eid}'
        cloud.append({'model_name': name,
                      'litellm_params': {'model': f'{prefix}/{model}',
                                         'api_base': base,
                                         'api_key': ep.get('api_key') or 'EMPTY'}})
        used.add(name)
        meta[name] = {'kind': 'cloud', 'endpoint': eid,
                      'label': str(ep.get('name') or model), 'model': model}
    for key, s in SERVICES.items():
        try:
            port = int((s.get('default_params') or {}).get('port') or s.get('port') or 0)
        except (TypeError, ValueError):
            port = 0
        if not port or not installer._port_listening(port, ttl=0):
            continue
        api_key = s.get('api_key') or ''
        ids = _litellm_served_models(port, api_key)
        mid = ids[0] if ids else (s.get('model') or key)
        params = {'model': f'openai/{mid}',
                  'api_base': f'http://127.0.0.1:{port}/v1',
                  'api_key': api_key or 'EMPTY'}
        svc = f'svc-{key}'  # two cards serving the same model stay distinct
        local.append({'model_name': svc, 'litellm_params': dict(params)})
        used.add(svc)
        info = {'kind': 'service', 'card': key,
                'label': str(s.get('name') or s.get('model') or key),
                'model': str(s.get('model') or ''),
                # The id the engine itself answers with. For llama.cpp-style cards
                # that IS the file name, which is why it is worth carrying:
                # 'qwen3.8-27b-iq3_xxs.gguf' says more than any alias can.
                'served': str(mid), 'port': port,
                'loader': str(s.get('loader') or ''),
                'files': [f for f in (str((s.get('default_params') or {}).get('model_path') or ''),
                                      str(s.get('model_file') or '')) if f]}
        meta[svc] = dict(info, internal=True)
        alias = _gateway_slug(s.get('gateway_name') or s.get('model') or key)
        # An alias never shadows anything: the internal name, a cloud route, or
        # another card's alias. A silent collision would send someone's chat to
        # the wrong machine, which is exactly the confusion the naming is for.
        if alias and alias not in used:
            local.append({'model_name': alias, 'litellm_params': dict(params)})
            used.add(alias)
            meta[alias] = dict(info, alias_of=svc)
    return local, cloud, meta


def _litellm_router_yaml(d):
    """(yaml_text, summary, error) — the exact table the proxy WOULD load,
    without touching the disk. Split out of the writer so a caller can decide
    whether the change is worth applying at all (see _litellm_sync_routes)."""
    import yaml
    local, cloud, meta = _litellm_router_config()
    if not local and not cloud:
        return None, None, ('Nothing to route: no service is running and no cloud endpoint '
                            'is saved. Start a service (or add one in the Cloud card), '
                            'then start the gateway.')
    cfg = {'model_list': local + cloud,
           'litellm_settings': {'drop_params': True},
           'general_settings': {'master_key': _litellm_master_key(d),
                                # Spend logs stay metadata-only. Both default to
                                # False in the vendored proxy, but this table is
                                # generated on every change: pinning it means a
                                # LiteLLM upgrade cannot quietly start writing
                                # other people's prompts into the key store, and a
                                # provider error that echoes its own request body
                                # lands in the row redacted.
                                'store_prompts_in_spend_logs': False,
                                'redact_tokens_in_spend_logs': True}}
    if local and cloud:
        cloud_names = [c['model_name'] for c in cloud]
        cfg['router_settings'] = {'num_retries': 1,
                                  'fallbacks': [{e['model_name']: cloud_names}
                                                for e in local]}
    text = yaml.safe_dump(cfg, sort_keys=False)
    return text, {'local': [e['model_name'] for e in local],
                  'cloud': [c['model_name'] for c in cloud],
                  'fallbacks': bool(local and cloud),
                  # A legend for the names above: the card behind each route, its
                  # quant-bearing model string, the id the engine answers with
                  # (for a GGUF card that IS the file name), and the port. Names
                  # without this is how a quant quietly stops meaning anything.
                  'routes': [dict(meta.get(e['model_name']) or {}, name=e['model_name'])
                             for e in local + cloud]}, None


def _litellm_write_router(d):
    """Generate <dir>/config.yaml from live state. Returns (summary, error)."""
    text, summary, err = _litellm_router_yaml(d)
    if err:
        return None, err
    try:
        d.mkdir(parents=True, exist_ok=True)
        out = d / 'config.yaml'
        out.write_text(text)
        out.chmod(0o600)
    except OSError as e:
        return None, f'Could not write {d / "config.yaml"}: {e}'
    summary['path'] = str(out)
    return summary, None


def _litellm_ensure_running():
    """Regenerate routes and make sure the proxy is listening on its port.
    Returns (ok, message). Used by the chat-harness flow and the regenerate
    endpoint — the media Start button keeps its own (GPU-picking) path."""
    spec = installer.MEDIA_BACKENDS['litellm']
    port = spec['port']
    d = Path(os.path.expanduser(spec['dir']))
    if not installer.detect_media_backend('litellm')['installed']:
        return False, 'LiteLLM is not installed — install it from the Backend Installers first.'
    summary, err = _litellm_write_router(d)
    if err:
        return False, err
    if installer._port_listening(port, ttl=0):
        return True, (f"{len(summary['local'])} local + {len(summary['cloud'])} cloud routes")
    built = _media_backend_cmd('litellm', d, port)
    if not built or not built[0]:
        return False, ('LiteLLM not found — install it from the Backend Installers, '
                       'or install litellm[proxy] yourself (pip/pipx/uv) so the '
                       '"litellm" launcher is discoverable.')
    cmd, cwd, extra_env = built
    env = dict(os.environ)
    # venv/bin on PATH: prisma's generate step shells out to
    # prisma-client-py, which only resolves from inside the venv.
    env['PATH'] = str(Path(cmd[0]).parent) + os.pathsep + env.get('PATH', '')
    for var in ('PYTHONPATH', 'VIRTUAL_ENV', 'PYTHONUNBUFFERED'):
        env.pop(var, None)
    env.update(extra_env)
    log_dir = Path.home() / 'logs'
    log_dir.mkdir(exist_ok=True)
    try:
        with open(log_dir / 'litellm.log', 'ab') as lf:
            proc = subprocess.Popen(cmd, stdout=lf, stderr=subprocess.STDOUT,
                                    env=env, cwd=cwd, **pc.detached_kwargs())
    except Exception as e:
        return False, f'Failed to launch LiteLLM: {e}'
    installer.LAUNCHED_MEDIA_PIDS['litellm'] = proc.pid
    installer.MEDIA_RUN_SINCE['litellm'] = time.time()
    for _ in range(120):  # first boot with a keys DB runs prisma migrations
        if installer._port_listening(port, ttl=0):
            return True, 'started'
        if proc.poll() is not None:
            break
        time.sleep(0.5)
    return False, f'LiteLLM proxy did not come up on :{port} — check ~/logs/litellm.log'


def _litellm_taken_names(exclude_card=''):
    """Names already spoken for — the live routes AND the names saved cards would
    take the moment they start.

    Checking only live routes would let two cards claim the same readable name
    while one of them is stopped, and one alias would then vanish on collision
    the instant it ran — which reads as a naming bug rather than a clash the
    person could have fixed at the form. LiteLLM's rule makes this worth being
    strict about: two model_list entries with one name are a load-balancing pair,
    so a collision would split a friend's chat across two machines."""
    names = set()
    try:
        local, cloud, _meta = _litellm_router_config()
        names |= {e['model_name'] for e in local + cloud}
    except Exception:
        pass
    for key, s in SERVICES.items():
        if key == exclude_card:
            continue
        names.add(f'svc-{key}')
        want = _gateway_slug(s.get('gateway_name') or s.get('model') or key)
        if want:
            names.add(want)
    try:
        names |= {f'cloud-{eid}' for eid in _cloud_load()}
    except Exception:
        pass
    return names


@app.route('/api/gateway/name', methods=['POST'])
def gateway_name_set():
    """Set the readable name a card is published under, alongside its internal
    `svc-<key>`.

    Additive on purpose: keys, Hermes `gw` profiles and setup scripts already out
    there spell the internal name, and a rename that removes it breaks them
    mid-session. Left unset, the name is derived from the card's own model string,
    which already carries the quant (Qwen3.8-Flash-Next IQ3_S ->
    qwen3.8-flash-next-iq3_s); a hand-picked name like `main` is allowed, and the
    quant/file metadata stays visible either way — in the Model access card's
    legend and in the friend script's comment. The proxy re-reads its table on
    the route-sync bounce, same as any other cast change."""
    body = request.json or {}
    key = str(body.get('card') or '').strip()
    s = SERVICES.get(key)
    if s is None:
        return jsonify({'success': False, 'message': f'No such service: {key}'}), 404
    raw = str(body.get('name') or '').strip()
    if not raw:
        s.pop('gateway_name', None)  # back to the derived name
        slug = ''
    else:
        slug = _gateway_slug(raw)
        if slug.startswith('svc-') or slug.startswith('cloud-'):
            return jsonify({'success': False,
                            'message': 'svc- and cloud- are reserved for the internal '
                                       'routes; use a plain name like main.'}), 400
        if not slug:
            return jsonify({'success': False, 'message': 'That name has no usable characters.'}), 400
        if slug in _litellm_taken_names(exclude_card=key):
            return jsonify({'success': False,
                            'message': f'"{slug}" is already a route here. Two models with '
                                       'one name would split traffic between them.'}), 409
        s['gateway_name'] = slug
    save_services_config()
    changed, reason = _litellm_routes_may_have_changed(f'gateway name for {key}')
    return jsonify({'success': True, 'card': key, 'name': slug,
                    'derived': _gateway_slug(s.get('model') or key),
                    'internal': f'svc-{key}', 'bounce': changed, 'bounce_reason': reason})


@app.route('/api/chat/models')
def chat_models():
    """What the chat drawer may call, with the metadata that makes a name mean
    something.

    The picker used to be built client-side from /api/services, which knows card
    names but not what the gateway is actually publishing this second — and a
    chat against a name the gateway is not serving is a dead input box. So the
    list comes from the live route table, and every row carries the quant-bearing
    model string, the id the engine answers with (the file name on a GGUF card),
    the port and the internal svc- name. A short name is only an improvement if
    the detail is one glance away instead of buried."""
    spec = installer.MEDIA_BACKENDS['litellm']
    raw_port = spec.get('port')
    gport = int(raw_port) if isinstance(raw_port, (int, str)) else 4000
    try:
        local, cloud, meta = _litellm_router_config()
    except Exception as e:
        return jsonify({'success': False, 'message': f'Route table unreadable: {e}'}), 500
    models = []
    # A card usually appears once, under its readable name. Its internal svc-
    # row is skipped only when an alias actually exists — a card whose alias
    # collided has nothing else to be called, and dropping it from the picker
    # would hide a model that is running fine.
    aliased = {m.get('alias_of') for m in meta.values() if m.get('alias_of')}
    for e in local + cloud:
        m = meta.get(e['model_name']) or {}
        if m.get('internal') and e['model_name'] in aliased:
            continue  # the alias row carries the same card; do not list it twice
        row = {'id': e['model_name'], 'kind': m.get('kind') or 'service',
               'label': m.get('label') or e['model_name'],
               'model': m.get('model') or '', 'served': m.get('served') or '',
               'files': m.get('files') or [], 'loader': m.get('loader') or '',
               'internal': m.get('alias_of') or e['model_name'],
               'running': True}
        if m.get('kind') == 'cloud':
            row.pop('files', None)
            row['endpoint'] = m.get('endpoint')
        else:
            row['port'] = m.get('port')
            row['card'] = m.get('card')
        models.append(row)
    # Saved but not currently running: worth showing (greyed) so the picker
    # explains why a model is missing rather than silently dropping it.
    published = {m['internal'] for m in models}
    stopped = []
    for key, s in SERVICES.items():
        svc = f'svc-{key}'
        if svc in published:
            continue
        stopped.append({'id': _gateway_slug(s.get('gateway_name') or s.get('model') or key) or svc,
                        'internal': svc, 'card': key,
                        'label': str(s.get('name') or s.get('model') or key),
                        'model': str(s.get('model') or ''),
                        'loader': str(s.get('loader') or ''), 'running': False})
    return jsonify({'success': True,
                    'gateway': {'base_url': f'http://127.0.0.1:{gport}/v1',
                                'online': installer._port_listening(gport, ttl=0)},
                    'models': models, 'stopped': stopped})


# --- route freshness: keep a RUNNING gateway in step with the cast ---------
# The proxy reads its route table when it starts, and LiteLLM will not add or
# drop models on a live proxy without a database (verified against the vendored
# 1.113: POST /model/new answers "Set `STORE_MODEL_IN_DB='True'` in your env"),
# so a changed cast can only be applied by a fast restart. Doing it
# automatically matters more than it looks: a route left pointing at a STOPPED
# port does not merely fail, it trips the cloud FALLBACK chain — a friend on
# the tailnet quietly pays for a cloud model after a local Stop, and a card
# started after the gateway has no route at all. So: hash the table, act only
# on a real change, debounce bursts (Stop->Start, a watchdog restart storm),
# never bounce when there is nothing to route, and ring the alert bell instead
# of dying quietly in a background thread.

_LITELLM_SYNC_LOCK = threading.Lock()
_LITELLM_SYNC = {'hash': '', 'at': 0.0,
                 'action': '', 'reason': '', 'pending': False, 'gen': 0}
# The route names from the last sync, for the card (model names only — never
# the keys that sit next to them in the generated config).
_LITELLM_SYNC_TABLE = {'local': [], 'cloud': []}
_LITELLM_SYNC_DEBOUNCE_S = 5.0


def _litellm_bounce(reason=''):
    """Restart the proxy so it loads the freshly written config.yaml. SIGTERM,
    wait for the port to drop, escalate to the hard kill where one exists (there
    is no SIGKILL on Windows, and os.kill there terminates regardless — see
    pc.SIG_KILL): a proxy that never went down would keep serving the OLD table
    while every caller believes the new one is live. Returns (ok, message)."""
    spec = installer.MEDIA_BACKENDS['litellm']

    def _kill(sig):
        for pid in _find_media_backend_pids('litellm'):
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass

    def _gone(seconds):
        deadline = time.time() + seconds
        while time.time() < deadline and installer._port_listening(spec['port'], ttl=0):
            time.sleep(0.3)
        return not installer._port_listening(spec['port'], ttl=0)

    _kill(pc.SIG_TERM)
    if not _gone(6):
        _kill(pc.SIG_KILL)
        if not _gone(6):
            return False, ('the gateway ignored SIGTERM and the escalation kill — '
                           'it is still routing the old table')
    return _litellm_ensure_running()


def _litellm_sync_routes(reason=''):
    """Apply the live cast to the gateway: write config.yaml, and restart the
    proxy ONLY when the table actually changed. Returns (action, info) with
    action in 'unchanged' | 'written' | 'restarted' | 'skip'."""
    spec = installer.MEDIA_BACKENDS['litellm']
    if not installer.detect_media_backend('litellm')['installed']:
        return 'skip', 'LiteLLM is not installed'
    d = Path(os.path.expanduser(spec['dir']))
    text, summary, err = _litellm_router_yaml(d)
    if err:
        # Nothing to route (every card stopped and no cloud saved): a proxy with
        # no models cannot be started or reloaded, so leave it exactly as it is.
        return 'skip', err
    h = hashlib.sha256(text.encode('utf-8')).hexdigest()
    with _LITELLM_SYNC_LOCK:
        seen = _LITELLM_SYNC['hash']
    if seen != h:
        try:
            # A Manager restart forgets what it last synced, but the file on
            # disk IS what the running proxy loaded — adopting it here keeps a
            # backend restart from bouncing a gateway that is already correct.
            if (d / 'config.yaml').read_text(encoding='utf-8') == text:
                seen = h
        except OSError:
            pass
    if seen == h:
        with _LITELLM_SYNC_LOCK:
            _LITELLM_SYNC.update(hash=h, at=time.time(),
                                 action='unchanged', reason=reason)
            _LITELLM_SYNC_TABLE.update(local=summary['local'], cloud=summary['cloud'])
        return 'unchanged', summary
    running = installer._port_listening(spec['port'], ttl=0)
    s, werr = _litellm_write_router(d)
    if werr:
        log_issue('litellm-routes', werr, title='Gateway routes could not be written')
        return 'skip', werr
    with _LITELLM_SYNC_LOCK:
        _LITELLM_SYNC.update(hash=h, at=time.time(),
                             action='written', reason=reason)
        _LITELLM_SYNC_TABLE.update(local=s['local'], cloud=s['cloud'])
    if not running:
        return 'written', s  # nothing to bounce; the gateway's next Start loads it
    ok, msg = _litellm_bounce(reason)
    with _LITELLM_SYNC_LOCK:
        _LITELLM_SYNC['action'] = 'restarted' if ok else 'stale'
    if not ok:
        log_issue('litellm-routes',
                  f'routes changed ({reason}) but the gateway could not restart: {msg}',
                  title='Gateway routes are stale')
        return 'skip', msg
    print(f'litellm: routes refreshed ({reason}) — {len(s["local"])} local + '
          f'{len(s["cloud"])} cloud', flush=True)
    # The table just changed under the chat profiles that name it literally.
    _gateway_profile_routes_refresh(reason=reason)
    return 'restarted', s


def _litellm_routes_may_have_changed(reason=''):
    """The hook for a service Start / Stop / remove: never runs on the request
    path, and a burst of flips collapses into ONE sync (the debounce window is
    also what lets a Stop->Start settle before the table is judged).

    Returns `(scheduled, reason)`: `scheduled` is False when a sync is already
    pending and this flip folded into it. `/api/gateway/name` answers that as
    `bounce`/`bounce_reason`, so it needs the verdict and not a bare None."""
    with _LITELLM_SYNC_LOCK:
        if _LITELLM_SYNC['pending']:
            return False, reason
        _LITELLM_SYNC['pending'] = True
        gen = _LITELLM_SYNC['gen'] = _LITELLM_SYNC['gen'] + 1

    def _run():
        time.sleep(_LITELLM_SYNC_DEBOUNCE_S)
        with _LITELLM_SYNC_LOCK:
            # Clear only OUR schedule. A worker from an earlier schedule can
            # still be inside its debounce when a newer one starts (the earlier
            # test reset pending, or a sync that raced a fresh flip); letting it
            # clear pending would let that newer sync's next flip schedule a
            # second sync inside the window, defeating the collapse.
            if _LITELLM_SYNC['gen'] == gen:
                _LITELLM_SYNC['pending'] = False
        try:
            action, info = _litellm_sync_routes(reason)
            if action == 'skip' and isinstance(info, str) and info:
                print(f'litellm: routes not refreshed ({reason}): {info}', flush=True)
        except Exception as e:
            # Forget the remembered hash so the next flip retries rather than
            # staying stuck on a half-applied table.
            with _LITELLM_SYNC_LOCK:
                _LITELLM_SYNC['hash'] = ''
            log_issue('litellm-routes', f'auto-refresh failed ({reason}): {e}',
                      title='Gateway routes could not refresh')
        # A card Start / Stop is also the moment the rail gains or loses its
        # model, so this thread re-checks whether the proxy should exist at all.
        # Deliberately here and not in the caller: a launch waits up to 60 s for
        # the port, and that must never be added to a Start request's latency.
        try:
            _gateway_keepalive(reason or 'routes')
        except Exception as e:  # noqa: BLE001  (keepalive must never break sync)
            log_issue('litellm-routes', f'rail keepalive check failed: {e}',
                      title='Model rail check failed')

    threading.Thread(target=_run, daemon=True, name='litellm-routes').start()
    return True, reason


# --- Gateway keepalive: the rail is other people's only path to a model -----
# Route sync deliberately never conjures a stopped proxy (the 'written' branch
# in _litellm_sync_routes), which is right for a solo operator: the proxy costs
# ~800 MB and every local Hermes profile dials its engine port directly, so
# nothing local notices whether it is up. It stops being right the moment the
# Manager publishes the rail — a paired phone or a friend's Hermes has NO other
# endpoint — and after a reboot they both get a bare 502 from tailscale while
# the box looks perfectly healthy. So keep the proxy up exactly when somebody
# else depends on it, and stay out of the RAM otherwise.
_GATEWAY_KEEP = {'fails': 0, 'attempts': 0, 'last_try': 0.0, 'suppressed': False,
                 'reason': ''}
_GATEWAY_KEEP_LOCK = threading.Lock()
_GATEWAY_KEEP_COOLDOWN_S = 120.0


def _gateway_demand():
    """(bool, reason) — does anything OTHER than this dashboard need :4000 up?

    Friends and paired devices are the whole list: their base URL is the tailnet
    rail, which proxies to this port and has no fallback. Saved cloud endpoints
    do NOT count — they are what the gateway falls back TO, not a caller — and
    neither does a running card, because every locally bound Hermes profile
    points at the engine directly."""
    n_friends = n_pair = 0
    try:
        n_friends = len(_friends_load() or [])
    except Exception:  # noqa: BLE001  (a malformed friends.json means no demand)
        pass
    try:
        n_pair = len(json.loads(MA_PAIR_FILE.read_text(encoding='utf-8')) or {})
    except (OSError, ValueError):
        pass
    bits = []
    if n_friends:
        bits.append(f'{n_friends} friend' + ('s' if n_friends != 1 else ''))
    if n_pair:
        bits.append(f'{n_pair} paired device' + ('s' if n_pair != 1 else ''))
    return bool(bits), ' + '.join(bits)


def _gateway_keepalive(reason=''):
    """Start the gateway when there is demand and nobody is listening on its
    port. Cheap enough for a watchdog tick (two small file reads + a port
    probe), with a launch cooldown so a proxy that will not come up does not
    become a launch loop, and a one-off alert instead of a per-minute one.
    A manual Stop is honoured for the rest of the session — seamless must not
    mean unkillable — and the next Manager start re-arms it.
    Returns (action, note) with action in off|suppressed|up|cooldown|started|failed."""
    want, why = _gateway_demand()
    _GATEWAY_KEEP['reason'] = why
    if not want:
        return 'off', 'no friends or paired devices on the rail'
    if _GATEWAY_KEEP['suppressed']:
        return 'suppressed', 'gateway stopped by hand this session'
    spec = installer.MEDIA_BACKENDS['litellm']
    if installer._port_listening(spec['port'], ttl=0):
        return 'up', why
    now = time.time()
    since = now - _GATEWAY_KEEP['last_try']
    if since < _GATEWAY_KEEP_COOLDOWN_S:
        return 'cooldown', f'{int(since)}s since the last launch attempt'
    if not _GATEWAY_KEEP_LOCK.acquire(blocking=False):
        return 'busy', 'another keepalive pass is launching it'
    try:
        _GATEWAY_KEEP['last_try'] = now
        _GATEWAY_KEEP['attempts'] += 1
        ok, msg = _litellm_ensure_running()
    finally:
        _GATEWAY_KEEP_LOCK.release()
    if not ok:
        _GATEWAY_KEEP['fails'] += 1
        if _GATEWAY_KEEP['fails'] in (1, 10, 50):
            log_issue('litellm-routes',
                      f'model rail is down ({why}, {reason}): {msg}',
                      title='Model rail is down')
        return 'failed', msg
    _GATEWAY_KEEP['fails'] = 0
    print(f'litellm: rail kept up for {why} ({reason})', flush=True)
    return 'started', why


def _gateway_keepalive_view():
    """UI view of the keepalive decision, so 'is this thing needed?' is
    answerable from the Model access card instead of by experiment."""
    want, why = _gateway_demand()
    port = installer.MEDIA_BACKENDS['litellm']['port']
    return {'demand': want, 'reason': why, 'suppressed': _GATEWAY_KEEP['suppressed'],
            'fails': _GATEWAY_KEEP['fails'], 'attempts': _GATEWAY_KEEP['attempts'],
            'cooldown_s': int(max(0.0, _GATEWAY_KEEP_COOLDOWN_S
                                  - (time.time() - _GATEWAY_KEEP['last_try']))),
            'listening': installer._port_listening(port)}


def _hermes_profiles_boot_check(profiles_root=None):
    """Re-point every EXISTING card-bound Hermes profile at its card's current
    endpoint and key, instead of waiting for someone to click that card's Chat
    button — the only other place that re-bind happens. Deliberately narrow:
    port and key only. It does NOT touch model.default, because with the engine
    asleep its served id is only a guess and overwriting a good value with a
    guess would be a new bug rather than a fix. Profiles that do not exist yet
    are left alone (creating them at boot would surprise a fresh install), the
    '' profile (the user's own default) is never touched from here, and
    gateway-bound profiles need nothing — the gateway port never moves.
    Idempotent: _apply_profile_settings only shells out when a value actually
    differs, and a key whose hash marker no longer matches is re-verified
    against the live card (the silent 401 class)."""
    root = Path(profiles_root) if profiles_root else (installer.hermes_root() / 'profiles')
    for key, service in list(SERVICES.items()):
        try:
            profile = _hermes_profile_for_service(key, service)
            if not profile:
                continue
            pdir = root / profile
            if not (pdir / 'config.yaml').exists():
                continue
            port = _service_api_port(key, service)
            if not port:
                continue
            api_key = service.get('api_key', '')
            if api_key:
                _write_profile_env(pdir, 'HERMES_MODEL_API_KEY', api_key)
            _apply_profile_settings(profile, pdir, [
                ('model.base_url', f'http://127.0.0.1:{port}/v1'),
                ('model.api_key', api_key),
            ], _hermes_env())
        except Exception as e:
            log_issue('hermes-profiles',
                      f'could not re-check {profile} against card {key}: {e}',
                      title='A chat profile points at the wrong endpoint')


def _point_hermes_profile_at_gateway(service_key, service):
    """Bind a Hermes chat profile to the LiteLLM GATEWAY instead of the engine:
    base_url :4000/v1, model 'svc-<key>', the gateway's master key. That is
    what gives the chat local-first-with-cloud-fallback routing (and the
    /v1/messages + /v1/responses translation for other clients). Always a
    dedicated gw_<service> profile — the user's default/main profile is never
    silently re-pointed through the gateway."""
    profile = f'gw_{service_key}'[:60]
    pdir = _hermes_profile_dir(profile)
    env = _hermes_env()
    created = not (pdir / 'config.yaml').exists()
    if created:
        r = subprocess.run(['hermes', 'profile', 'create', profile, '--no-alias'],
                           capture_output=True, text=True, timeout=60, env=env)
        if r.returncode != 0:
            raise RuntimeError(f'hermes profile create failed: {(r.stdout + r.stderr).strip()[:300]}')
    spec = installer.MEDIA_BACKENDS['litellm']
    key = _litellm_master_key(Path(os.path.expanduser(spec['dir'])))
    _write_profile_env(pdir, 'HERMES_MODEL_API_KEY', key)
    settings = [
        ('model.default', f'svc-{service_key}'),
        ('model.provider', 'custom'),
        ('model.base_url', f"http://127.0.0.1:{spec['port']}/v1"),
        # Literal, not ${HERMES_MODEL_API_KEY}: see
        # _ensure_strata_hermes_profile — a ref can resolve to a cached secret
        # that is older than the .env, and the gateway answers HTTP 401.
        ('model.api_key', key),
        ('model.context_length', '0'),
    ]
    _apply_profile_settings(profile, pdir, settings, env, force=created)
    if created:
        _apply_vcc_auto(profile)
        _apply_ov_auto(profile)
        _apply_searxng_auto(profile, pdir, env)
    return profile


# Profiles the refresh has already complained about, so a permanently orphaned
# gw_ profile rings the alert once per process instead of on every route sync.
_GATEWAY_PROFILE_WARNED = set()


def _gateway_profile_routes_refresh(profiles_root=None, reason=''):
    """Re-point gateway-bound chat profiles at routes that exist right now.

    A `gw_<card>` profile names its model literally (`svc-<card>`) because Hermes
    matches model.default against the /v1/models list the gateway answers — a name
    that is not in that table is not a stale label, it is a chat that cannot start
    at all. Route names move when a card is removed or the cast is rebuilt, so the
    profiles get checked against the table after a route bounce and at boot.

    Deliberately narrow: it repairs only the case with one possible answer (the
    profile is named after a card that currently HAS a route). A card that is
    merely stopped still owns its name, and an orphaned profile's owner may want
    any route at all — guessing there would silently move someone's chat to a
    different model, so it gets reported instead."""
    root = Path(profiles_root) if profiles_root else (installer.hermes_root() / 'profiles')
    if not root.is_dir():
        return []
    try:
        local, cloud, _meta = _litellm_router_config()
    except Exception:
        return []
    names = {e['model_name'] for e in local + cloud}
    if not names:
        return []  # nothing to route right now; a table this empty proves nothing
    fixed = []
    for pdir in sorted(root.iterdir()):
        profile = pdir.name
        if not profile.startswith('gw_') or not (pdir / 'config.yaml').exists():
            continue
        want = f'svc-{profile[3:]}'
        if want not in names:
            if profile not in _GATEWAY_PROFILE_WARNED:
                _GATEWAY_PROFILE_WARNED.add(profile)
                log_issue('litellm-routes',
                          f'the chat profile "{profile}" asks for {want}, which the gateway '
                          f'is not routing ({reason or "check"}). Start its card, or point '
                          f'the profile at a model the gateway does route.',
                          title='A chat profile asks for a route that is not published')
            continue
        try:
            import yaml
            cfg = yaml.safe_load((pdir / 'config.yaml').read_text(encoding='utf-8')) or {}
        except Exception:
            continue
        model_cfg = cfg.get('model') if isinstance(cfg.get('model'), dict) else {}
        current = (model_cfg or {}).get('default')
        if str(current or '') == want:
            continue
        # Idempotent by construction: _apply_profile_settings shells out only when
        # a value actually differs.
        _apply_profile_settings(profile, pdir, [('model.default', want)], _hermes_env())
        fixed.append(profile)
    if fixed:
        print(f'litellm: re-pointed {len(fixed)} gateway chat profile(s) '
              f'({", ".join(fixed)})', flush=True)
    return fixed


def _cloud_public(eid, ep):
    """What the UI may see — the API key itself NEVER leaves the backend."""
    key = ep.get('api_key') or ''
    return {'id': eid, 'name': ep.get('name', ''), 'base_url': ep.get('base_url', ''),
            'provider': ep.get('provider') or _cloud_provider_for(ep.get('base_url', '')),
            'model': ep.get('model', ''), 'has_key': bool(key),
            'chat_harness': ep.get('chat_harness') or 'hermes',
            'key_hint': ('…' + key[-4:]) if len(key) > 4 else ('set' if key else '')}


# Google's /models returns 60+ entries: TTS, native-audio, image, transcription,
# embeddings, music, robotics, agent/preview experiments, and dated snapshots
# from older generations. A chat card only ever calls text chat/completions,
# so we keep the current-generation chat families and label free vs paid
# (Google's free tier covers the flash families + aliases and open gemma; pro
# and the codenamed frontier models are paid). Unknown models default to paid
# so a free key never gets a "free" badge it can't honor. Non-Google
# providers are listed verbatim — curation rules here are Google-specific.
_GOOGLE_BASE_MARK = 'generativelanguage.googleapis.com'
_GOOGLE_NONCHAT = ('-tts', 'audio', '-image', 'image-', 'transcribe',
                   'translate', 'embedding', 'lyria', 'robotics', 'genie-',
                   'antigravity', 'aqa', 'deep-research', 'decision-',
                   'nano-banana', 'computer-use', '-live', 'live-')
_GOOGLE_OLD_GEN = ('gemini-1.', 'gemini-2.')  # pre-3.x: previous generation
_GOOGLE_DATED = re.compile(r'-\d{2}-\d{4}$')  # -04-2026 style snapshot
# Gemini 4 codenames are paid, except Hydrogen which shipped on the Free tier
# (Oct 2026). Keep this list in sync with the limits table below.
_GOOGLE_FREE_EXTRA = ('gemini-4-hydrogen',)
# Free-tier quotas as (requests per minute, requests per day) — Google sets no
# hourly cap, only per-minute and per-day. These are the published example
# Free-tier quotas as of Dec 2026 (scriptbyai.com/gemini-api-free-tier-limits,
# cross-checked against activepieces.com and Google's own docs which moved the
# live per-project numbers behind AI Studio). Aliases inherit their current
# target's quota; 3.5-flash/3.7-flash are deprecated shims onto 3.6/3.8.
_GOOGLE_FREE_LIMITS = {
    'models/gemini-3.1-flash-lite': (10, 500),
    'models/gemini-3.1-flash-lite-preview': (10, 500),
    'models/gemini-3.5-flash-lite': (10, 500),
    'models/gemini-flash-lite-latest': (10, 500),
    'models/gemini-3.5-flash': (5, 20),
    'models/gemini-3.6-flash': (5, 20),
    'models/gemini-3.7-flash': (5, 20),
    'models/gemini-3.8-flash': (5, 20),
    'models/gemini-flash-latest': (5, 20),
    'models/gemini-4-hydrogen': (5, 20),
}


_GENERIC_NONCHAT = ('whisper', '-tts', 'tts-', 'embedding', 'moderation',
                    'dall-e', '-image', 'image-', 'audio', 'transcribe',
                    'rerank', 'realtime', 'speech', 'ocr')


def _cloud_curate_models(provider: str, base_url: str, ids: list):
    if not provider or provider == 'custom':
        provider = _cloud_provider_for(base_url)
    if provider == 'google':
        kept = []
        for m in ids:
            low = m.lower()
            if any(p in low for p in _GOOGLE_NONCHAT):
                continue
            if any(p in low for p in _GOOGLE_OLD_GEN):
                continue
            if _GOOGLE_DATED.search(low):
                continue
            kept.append(m)
        tiers = {}
        limits = {}
        for m in kept:
            low = m.lower()
            free = ('flash-lite' in low or 'gemma' in low
                    or ('flash' in low and 'pro' not in low and 'omni' not in low)
                    or any(p in low for p in _GOOGLE_FREE_EXTRA))
            tiers[m] = 'free' if free else 'paid'
            if free and m in _GOOGLE_FREE_LIMITS:
                rpm, rpd = _GOOGLE_FREE_LIMITS[m]
                limits[m] = {'rpm': rpm, 'rpd': rpd}
        return kept, tiers, limits
    # other providers: strip obviously non-chat families from the live list;
    # tiers only where the provider has an unambiguous convention
    # (OpenRouter marks no-cost variants with a ':free' suffix)
    kept = [m for m in ids
            if not any(p in m.lower() for p in _GENERIC_NONCHAT)]
    tiers = {}
    if provider == 'openrouter':
        tiers = {m: ('free' if m.endswith(':free') else 'paid') for m in kept}
    return kept, tiers, {}


def _cloud_probe(eid, force=False):
    """Health: GET {base}/models. Cached 10 s so a dashboard poll storm cannot
    hammer a provider. Returns None for an unknown id.

    NEVER blocks the caller longer than CLOUD_PROBE_TIMEOUT: the request runs
    on a bounded daemon thread. urlopen's own timeout covers connect + read
    but NOT the DNS lookup — with the VPN/network not up at boot, resolution
    alone could pin a web worker far longer, which is what hitched the
    dashboard at startup. Now a dead network just reports 'timed out'; the
    Cloud card's Connect button (and the chat-launch pre-flight) retry on
    demand, and nothing probes on its own anymore."""
    ep = _cloud_load().get(eid)
    if ep is None:
        return None
    hit = _CLOUD_PROBE_CACHE.get(eid)
    if not force and hit and time.monotonic() - hit[0] < 10:
        return hit[1]
    if eid in _CLOUD_PROBE_RUNNING:
        # button-mashing must not stack hung probe threads on one provider
        return hit[1] if hit else {'ok': False, 'models': [], 'latency_ms': None,
                                   'error': 'probe already running'}
    out = {'ok': False, 'models': [], 'latency_ms': None, 'error': ''}
    box = {}

    def _fetch():
        try:
            req = urllib.request.Request((ep.get('base_url') or '') + '/models')
            if ep.get('api_key'):
                req.add_header('Authorization', 'Bearer ' + ep['api_key'])
            t0 = time.monotonic()
            with urllib.request.urlopen(req, timeout=6) as r:
                data = json.loads(r.read().decode('utf-8', 'replace'))
            ids = sorted({m.get('id') for m in (data.get('data') or [])
                          if isinstance(m, dict) and m.get('id')})
            ids, tiers, limits = _cloud_curate_models(
                ep.get('provider') or '', ep.get('base_url') or '', ids)
            box['out'] = dict(out, ok=True, models=ids[:200], model_tiers=tiers,
                              model_limits=limits,
                              latency_ms=int((time.monotonic() - t0) * 1000))
        except urllib.error.HTTPError as e:
            box['out'] = dict(out, error=f'HTTP {e.code}')
        except Exception as e:
            box['out'] = dict(out, error=str(e)[:180])

    _CLOUD_PROBE_RUNNING.add(eid)
    try:
        th = threading.Thread(target=_fetch, daemon=True, name=f'cloud-probe-{eid}')
        th.start()
        th.join(CLOUD_PROBE_TIMEOUT)
    finally:
        _CLOUD_PROBE_RUNNING.discard(eid)
    if 'out' in box:
        out = box['out']
    else:
        out['error'] = (f'timed out after {CLOUD_PROBE_TIMEOUT:.0f}s — '
                        'network/DNS unresponsive (VPN not up yet?)')
    _CLOUD_PROBE_CACHE[eid] = (time.monotonic(), out)
    return out


def _ensure_cloud_hermes_profile(eid, ep, model_id):
    """Create + configure a Hermes profile bound to a cloud endpoint, so the
    Cloud card's chat button opens a full Hermes session (tools, memory,
    sessions) against a provider that has no local process. Mirrors
    _ensure_hermes_profile, but base_url is the provider's own URL and the API
    key rides in the profile .env. The profile name is picked once and saved
    back into cloud.json, so renaming the endpoint can't orphan the chat."""
    eps = _cloud_load()
    profile = (ep.get('hermes_profile') or '').strip()
    if not profile:
        slug = _profile_slug(ep.get('name') or '') or eid[:8]
        taken = {(e.get('hermes_profile') or '') for k, e in eps.items() if k != eid}
        profile = f'cloud-{slug}-{eid[:6]}' if f'cloud-{slug}' in taken else f'cloud-{slug}'
    pdir = _hermes_profile_dir(profile)
    env = _hermes_env()
    created = not (pdir / 'config.yaml').exists()
    if created:
        r = subprocess.run(['hermes', 'profile', 'create', profile, '--no-alias'],
                           capture_output=True, text=True, timeout=60, env=env)
        if r.returncode != 0:
            raise RuntimeError(f'hermes profile create failed: {(r.stdout + r.stderr).strip()[:300]}')
    ak = ep.get('api_key') or ''
    if ak:
        _write_profile_env(pdir, 'HERMES_MODEL_API_KEY', ak)
    settings = [
        ('model.default', model_id),
        ('model.provider', 'custom'),
        ('model.base_url', ep.get('base_url') or ''),
        # Literal: see _ensure_strata_hermes_profile on ${...} refs and stale
        # cached secrets.
        ('model.api_key', ak),
        ('model.context_length', '0'),
    ]
    _apply_profile_settings(profile, pdir, settings, env, force=created)
    if created:
        _apply_vcc_auto(profile)
        _apply_ov_auto(profile)
        _apply_searxng_auto(profile, pdir, env)
    if eps.get(eid) is not None and (eps[eid].get('hermes_profile') or '') != profile:
        eps[eid]['hermes_profile'] = profile
        _cloud_save(eps)
    return profile


@app.route('/api/cloud')
def cloud_list():
    eps = _cloud_load()
    probes = {}
    for eid in eps:
        hit = _CLOUD_PROBE_CACHE.get(eid)
        probes[eid] = hit[1] if hit and time.monotonic() - hit[0] < 60 else None
    return jsonify({'success': True,
                    'endpoints': [_cloud_public(k, v) for k, v in eps.items()],
                    'providers': CLOUD_PROVIDERS,
                    'probes': probes, 'max': CLOUD_MAX_ENDPOINTS})


@app.route('/api/cloud/add', methods=['POST'])
def cloud_add():
    data = request.get_json(silent=True) or {}
    name = str(data.get('name') or '').strip()[:60]
    base = str(data.get('base_url') or '').strip()
    provider = str(data.get('provider') or '').strip().lower()
    preset = next((p for p in CLOUD_PROVIDERS if p['id'] == provider), None)
    if preset and not base:
        base = preset['base_url']   # preset means "paste a key and go"
    if not name and preset:
        name = preset['label']
    key = str(data.get('api_key') or '').strip()[:400]
    model = str(data.get('model') or '').strip()[:120]
    if model.startswith('models/'):
        model = model[len('models/'):]  # Google's list ids carry the prefix
    if not name:
        return jsonify({'success': False, 'message': 'name required'}), 400
    if not re.match(r'^https?://[^\s/]+', base):
        return jsonify({'success': False,
                        'message': 'base_url must start with http:// or https://'}), 400
    eps = _cloud_load()
    if len(eps) >= CLOUD_MAX_ENDPOINTS:
        return jsonify({'success': False,
                        'message': f'cloud endpoint limit reached ({CLOUD_MAX_ENDPOINTS})'}), 400
    eid = 'c' + os.urandom(4).hex()
    eps[eid] = {'name': name, 'base_url': _cloud_norm_base(base), 'api_key': key,
                'model': model, 'added': time.time(),
                'provider': preset['id'] if preset else _cloud_provider_for(base)}
    try:
        _cloud_save(eps)
    except OSError as e:
        return jsonify({'success': False, 'message': str(e)}), 500
    # A new cloud endpoint is also a new route (and a new fallback target for
    # every local one), so a running gateway needs it, not just the file.
    _litellm_routes_may_have_changed(f'cloud endpoint added: {eid}')
    return jsonify({'success': True, 'id': eid, 'endpoint': _cloud_public(eid, eps[eid])})


@app.route('/api/cloud/remove', methods=['POST'])
def cloud_remove():
    data = request.get_json(silent=True) or {}
    eid = str(data.get('id') or '')
    eps = _cloud_load()
    if eid not in eps:
        return jsonify({'success': False, 'message': 'endpoint not found'}), 404
    removed = eps[eid]
    del eps[eid]
    try:
        _cloud_save(eps)
    except OSError as e:
        return jsonify({'success': False, 'message': str(e)}), 500
    _CLOUD_PROBE_CACHE.pop(eid, None)
    # Mirror card removal: drop the endpoint's bound Hermes chat profile
    # (it holds the provider API key in .env + chat history). Best-effort —
    # if the delete fails the profile just becomes an ordinary orphan the
    # Profiles card can clean up.
    profile = (removed.get('hermes_profile') or '').strip()
    if profile:
        try:
            subprocess.run(['hermes', 'profile', 'delete', profile, '-y'],
                           capture_output=True, text=True, timeout=30, env=_hermes_env())
        except Exception:
            pass
    # The endpoint's route (and its slot in every local model's fallback list)
    # is gone too — a running proxy still routing it would hand chats a dead
    # upstream.
    _litellm_routes_may_have_changed(f'cloud endpoint removed: {eid}')
    return jsonify({'success': True})


@app.route('/api/cloud/set', methods=['POST'])
def cloud_set():
    """Update a saved cloud endpoint: default model and/or the chat frontend
    its Launch button opens. Mirrors /api/services/<key>/chat-harness; before
    this the only way to change an endpoint's model was remove + re-add."""
    data = request.get_json(silent=True) or {}
    eid = str(data.get('id') or '')
    eps = _cloud_load()
    ep = eps.get(eid)
    if ep is None:
        return jsonify({'success': False, 'message': 'endpoint not found'}), 404
    if data.get('model') is not None:
        m = str(data.get('model') or '').strip()[:120]
        # Google's /models lists ids as 'models/<name>'; normalize the
        # redundant prefix so the stored default always equals a bare chat
        # model name. Names with meaningful slashes (meta-llama/…) are kept.
        if m.startswith('models/'):
            m = m[len('models/'):]
        ep['model'] = m
    if data.get('harness') is not None:
        kind = str(data.get('harness') or 'hermes')
        if kind not in CHAT_HARNESS_KINDS:
            return jsonify({'success': False,
                            'message': f'Unknown harness: {kind}'}), 400
        # Switching frontends tears down any harness process we started for
        # this card; the next Launch brings up the newly selected one.
        _stop_harness(f'cloud-{eid}')
        if kind == 'hermes':
            ep.pop('chat_harness', None)
        else:
            ep['chat_harness'] = kind
    try:
        _cloud_save(eps)
    except OSError as e:
        return jsonify({'success': False, 'message': str(e)}), 500
    _CLOUD_PROBE_CACHE.pop(eid, None)
    return jsonify({'success': True, 'endpoint': _cloud_public(eid, ep)})


@app.route('/api/cloud/probe/<eid>')
def cloud_probe_route(eid):
    r = _cloud_probe(eid, force=request.args.get('force') == '1')
    if r is None:
        return jsonify({'success': False, 'message': 'endpoint not found'}), 404
    return jsonify({'success': True, **r})


@app.route('/api/cloud/chat', methods=['POST'])
def cloud_chat():
    """Server-side proxy to {base}/chat/completions. History is trimmed hard
    (last 32 msgs, 16k chars each) so the card can never be talked into
    forwarding a megabyte prompt, and the key stays in the backend."""
    data = request.get_json(silent=True) or {}
    ep = _cloud_load().get(str(data.get('id') or ''))
    if ep is None:
        return jsonify({'success': False, 'message': 'endpoint not found'}), 404
    raw_msgs = data.get('messages')
    if not isinstance(raw_msgs, list) or not raw_msgs:
        return jsonify({'success': False, 'message': 'messages required'}), 400
    msgs = [{'role': str(m.get('role') or 'user')[:16],
             'content': str(m.get('content') or '')[:16000]}
            for m in raw_msgs[-32:] if isinstance(m, dict)]
    model = str(data.get('model') or ep.get('model') or '').strip()[:160]
    if not model:
        return jsonify({'success': False,
                        'message': 'no model chosen — pick one (the endpoint advertises none if the probe failed)'}), 400
    payload = {'model': model, 'messages': msgs}
    try:
        mt = data.get('max_tokens')
        if mt:
            payload['max_tokens'] = max(1, min(8192, int(mt)))
    except (TypeError, ValueError):
        pass
    try:
        req = urllib.request.Request(
            (ep.get('base_url') or '') + '/chat/completions',
            data=json.dumps(payload).encode('utf-8'), method='POST',
            headers={'Content-Type': 'application/json'})
        if ep.get('api_key'):
            req.add_header('Authorization', 'Bearer ' + ep['api_key'])
        with urllib.request.urlopen(req, timeout=90) as r:
            out = json.loads(r.read().decode('utf-8', 'replace'))
        choice = (out.get('choices') or [{}])[0]
        content = ((choice.get('message') or {}).get('content'))
        if content is None:
            content = choice.get('text') or ''
        return jsonify({'success': True, 'content': str(content)[:32000],
                        'model': out.get('model') or model,
                        'usage': out.get('usage') or {},
                        'finish_reason': choice.get('finish_reason') or ''})
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode('utf-8', 'replace')[:300]
        except Exception:
            body = ''
        return jsonify({'success': False,
                        'message': f'provider returned HTTP {e.code}: {body}'}), 502
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)[:200]}), 502


@app.route('/api/watchdog')
def watchdog_state():
    return jsonify({'success': True,
                    'services': {k: _watchdog_view(k) for k in SERVICES},
                    'log_max_mb': LOG_MAX_BYTES // (1024 * 1024)})


@app.route('/api/service/<service_key>/settings', methods=['POST'])
def set_service_settings(service_key):
    """Per-card supervisor knobs (currently: restart_on_crash). Persisted to
    services.json so the choice survives restarts and manager updates."""
    if service_key not in SERVICES:
        return jsonify({'success': False, 'message': 'Service not found'}), 404
    data = request.get_json(silent=True) or {}
    if 'restart_on_crash' in data:
        SERVICES[service_key]['restart_on_crash'] = bool(data['restart_on_crash'])
    save_services_config()
    return jsonify({'success': True,
                    'restart_on_crash': bool(SERVICES[service_key].get('restart_on_crash', True))})


# --- LLM Manager self-updater (GitHub) ---
REPO_DIR = Path(__file__).resolve().parent
VERSION_FILE = REPO_DIR / 'VERSION'

def _git(args, timeout=30):
    """Run a git command in the repo dir. Returns (ok, output)."""
    try:
        r = subprocess.run(['git'] + args, cwd=str(REPO_DIR),
                           capture_output=True, text=True, timeout=timeout)
        return r.returncode == 0, (r.stdout + r.stderr).strip()
    except Exception as e:
        return False, str(e)

def _manager_version():
    """Current manager version (line 1 of the repo VERSION file; default 0.5.0)."""
    try:
        lines = VERSION_FILE.read_text().strip().splitlines()
        return (lines[0].strip() if lines else '') or '0.5.0'
    except Exception:
        return '0.5.0'

def _manager_version_date():
    """Date the current version was first pushed (line 2 of VERSION; '')."""
    try:
        lines = VERSION_FILE.read_text().strip().splitlines()
        return lines[1].strip() if len(lines) > 1 else ''
    except Exception:
        return ''

BUILD_STAMP_FILE = REPO_DIR / 'BUILD_STAMP'

def _manager_build():
    """Which commit and clock hour this build was cut from ('' if unstamped).

    VERSION says what release was intended; it cannot say what was actually
    shipped. Both packages are cut from a commit — the AppImage writes
    BUILD_STAMP next to app.py, and the Windows package (a `git archive` of HEAD,
    so no .git inside) stamps it into the zip — which is what makes 'is this box
    on the build I think it is?' answerable from a dashboard we are not standing
    in front of. A source checkout has no stamp and answers ''."""
    try:
        return BUILD_STAMP_FILE.read_text().strip()[:64]
    except Exception:
        return ''

def _bump_version():
    """Bump the patch version in the VERSION file (0.5.0 -> 0.5.1) and
    stamp it with today's date (when this version first lands)."""
    parts = _manager_version().split('.')
    try:
        parts[-1] = str(int(parts[-1]) + 1)
    except ValueError:
        return _manager_version()
    new = '.'.join(parts)
    try:
        VERSION_FILE.write_text(new + '\n' + date.today().isoformat() + '\n')
    except Exception:
        pass
    return new

@app.route('/api/manager/version')
def manager_version():
    """The manager version + date shown in the sidebar footer."""
    return jsonify({'version': _manager_version(), 'date': _manager_version_date(),
                    'build': _manager_build()})


# ---------------------------------------------------------------- Hermes style
# The Hermes desktop app, CLI and TUI all repaint from the active profile's
# display.skin (gateway skin watchers push changes live, ~1 s).  The desktop
# app pulls the skin over IPC from the profile it is connected to, so setting
# it in each profile's config covers every surface on this machine.

_HERMES_SKIN_CACHE = {'at': 0.0, 'skins': []}


def _hermes_bin():
    """The hermes CLI, by absolute path (the backend service PATH does not
    include the install dirs, so a bare 'hermes' would not resolve)."""
    b = shutil.which('hermes')
    if b:
        return b
    for cand in pc.hermes_bin_candidates():
        if os.path.exists(cand):
            return cand
    return None


def _hermes_profile_homes():
    """Every Hermes home on this box: the default plus each profile."""
    base = installer.hermes_root()
    homes = [base]
    pdir = base / 'profiles'
    if pdir.is_dir():
        homes += [p for p in sorted(pdir.iterdir()) if p.is_dir()]
    return homes


def _profile_name(home):
    """'default' for the root home, the dir name for profiles/*."""
    return 'default' if home == installer.hermes_root() else home.name


def _hermes_skins():
    """Built-in + custom Hermes skins (name, description). Cached for an hour."""
    import time as _time
    now = _time.time()
    if now - _HERMES_SKIN_CACHE['at'] < 3600 and _HERMES_SKIN_CACHE['skins']:
        return _HERMES_SKIN_CACHE['skins']
    skins, seen = [], set()
    binpath = _hermes_bin()
    if binpath:
        env = dict(os.environ, HERMES_HOME=str(installer.hermes_root()))
        try:
            p = subprocess.run([binpath, 'skin', 'list'],
                               capture_output=True, text=True, timeout=30, env=env)
            for line in (p.stdout or '').splitlines():
                line = line.strip().lstrip('*').strip()
                if not line:
                    continue
                parts = line.split(None, 2)
                if len(parts) >= 2 and parts[1] == 'builtin' and parts[0] not in seen:
                    seen.add(parts[0])
                    skins.append({'name': parts[0],
                                  'description': parts[2] if len(parts) > 2 else ''})
        except Exception:
            pass
    # Custom skins from every profile's skins/ dir (the CLI list only shows
    # the one profile its HERMES_HOME points at).
    for home in _hermes_profile_homes():
        sdir = home / 'skins'
        if sdir.is_dir():
            for f in sorted(sdir.glob('*.y*ml')):
                if f.stem not in seen:
                    seen.add(f.stem)
                    skins.append({'name': f.stem, 'description': 'Custom skin'})
    if skins:
        _HERMES_SKIN_CACHE.update(at=now, skins=skins)
    return skins


def _hermes_active_skins():
    """The active skin per profile (display.skin from each config.yaml)."""
    out = {}
    for home in _hermes_profile_homes():
        cfg = home / 'config.yaml'
        if not cfg.exists():
            continue
        try:
            m = re.search(r'^\s*skin:\s*(\S+)', cfg.read_text(errors='ignore'), re.M)
        except Exception:
            continue
        out[_profile_name(home)] = m.group(1) if m else 'default'
    return out


@app.route('/api/theme/hermes', methods=['GET'])
def theme_hermes():
    """Hermes style options: every available skin plus the active skin per
    profile.  The desktop app repaints live when a profile's skin changes."""
    return jsonify({'success': True,
                    'skins': _hermes_skins(),
                    'active': _hermes_active_skins()})


@app.route('/api/theme/hermes', methods=['POST'])
def theme_hermes_set():
    """Set the active Hermes skin on every profile (default + profiles/*).
    The gateways' skin watchers repaint the desktop / CLI / TUI live (~1 s),
    so no restart is needed."""
    name = (request.get_json(silent=True) or {}).get('skin') or ''
    valid = {s['name'] for s in _hermes_skins()}
    if name not in valid:
        return jsonify({'success': False,
                        'error': 'Unknown skin: %r' % name}), 400
    binpath = _hermes_bin()
    if not binpath:
        return jsonify({'success': False, 'error': 'hermes CLI not found'}), 500
    results = []
    for home in _hermes_profile_homes():
        if not (home / 'config.yaml').exists():
            continue
        env = dict(os.environ, HERMES_HOME=str(home))
        try:
            p = subprocess.run([binpath, 'config', 'set', 'display.skin', name],
                               capture_output=True, text=True, timeout=60, env=env)
            ok = p.returncode == 0
            detail = ''
            if not ok:
                detail = ((p.stderr or p.stdout) or '').strip()[:200]
        except Exception as e:
            ok = False
            detail = str(e)[:200]
        results.append({'profile': _profile_name(home), 'ok': ok, 'detail': detail})
    return jsonify({'success': all(r['ok'] for r in results), 'results': results})


# --- "is there a newer build?" for installs that have no git to ask ----------
# The updater above only works on a git checkout. The AppImage payload is a
# read-only squashfs and the Windows package is unpacked files, so on those
# installs the only honest answer comes from this project's own releases.
# (The Strata check in installer.py is a different product's release feed — do
# not point this at it.)
RELEASE_REPO = 'SliverFold/LLM-Manager'
RELEASE_TTL = 6 * 3600
_release_cache: dict = {'at': 0.0, 'data': None}


def _release_repo():
    """Which repo holds our releases: this checkout's origin when there is one,
    so a fork never compares itself against someone else's tags. The AppImage has
    no .git, so it falls back to the baked slug."""
    ok, url = _git(['config', '--get', 'remote.origin.url'])
    if ok and url:
        m = re.search(r'[:/]([^/]+)/([^/]+?)(?:\.git)?/?$', str(url).strip())
        if m and m.group(1) and m.group(2):
            return f'{m.group(1)}/{m.group(2)}'
    return RELEASE_REPO


def _version_tuple(v):
    """0.5.571 / v0.5.571 / 0.5 -> a comparable tuple ('' when unparseable)."""
    nums = re.findall(r'\d+', str(v or ''))
    return tuple(int(n) for n in nums[:3]) if nums else ()


def _release_latest(force=False):
    """(payload, error) — the newest published release of THIS project.

    Same two-step shape the Strata check learned the hard way: api.github.com
    403s from some residential IPs, and the auth-free /releases/latest redirect
    still yields the tag by following its 302 to /releases/tag/<TAG>. Cached in
    memory because this feeds a header chip, not a control; the UI can force."""
    now = time.time()
    if not force and _release_cache['data'] and now - _release_cache['at'] < RELEASE_TTL:
        return _release_cache['data'], None
    slug = _release_repo()
    rel = None
    try:
        req = urllib.request.Request(
            f'https://api.github.com/repos/{slug}/releases/latest',
            headers={'User-Agent': 'vllm-model-manager'})
        with urllib.request.urlopen(req, timeout=15) as r:
            rel = json.load(r)
    except Exception as e:
        try:
            req = urllib.request.Request(
                f'https://github.com/{slug}/releases/latest',
                headers={'User-Agent': 'vllm-model-manager'})
            with urllib.request.urlopen(req, timeout=15) as r:
                tag = r.geturl().rstrip('/').rsplit('/', 1)[-1]
            if tag:
                rel = {'tag_name': tag, 'name': tag,
                       'html_url': f'https://github.com/{slug}/releases/tag/{tag}'}
        except Exception as e2:
            return None, f'GitHub is not reachable ({str(e)[:120]} / {str(e2)[:120]})'
        if rel is None:
            return None, f'GitHub answered but named no release ({str(e)[:120]})'
    tag = str(rel.get('tag_name') or '')
    # The release workflows stamp a `label` on each asset ("Linux - portable
    # AppImage…", "Windows - one-line installer (run this)"), so the platform
    # names travel with the asset instead of living in a third list here.
    assets = [{'name': str(a.get('name') or ''),
               'label': str(a.get('label') or ''),
               'size': int(a.get('size') or 0),
               'url': str(a.get('browser_download_url') or '')}
              for a in (rel.get('assets') or []) if a.get('name')]
    data = {'tag': tag,
            'version': tag[1:] if tag.startswith('v') else tag,
            'name': str(rel.get('name') or tag),
            'date': str(rel.get('published_at') or '')[:10],
            'url': str(rel.get('html_url') or f'https://github.com/{slug}/releases/latest'),
            'assets': assets,
            'notes': str(rel.get('body') or '')[:4000]}
    _release_cache.update({'at': now, 'data': data})
    return data, None


@app.route('/api/updater/mode')
def updater_mode():
    """Self-update availability. The AppImage payload is a read-only squashfs
    (no git checkout), so the updater only makes sense on the installer/repo
    install. The frontend hides the Update Manager button when this says no."""
    appimage = bool(os.environ.get('APPIMAGE')) or '/.mount_' in str(Path(REPO_DIR).resolve())
    git_checkout = (Path(REPO_DIR) / '.git').exists()
    return jsonify({'success': True, 'self_update': git_checkout and not appimage,
                    'appimage': appimage, 'git_checkout': git_checkout})

@app.route('/api/updater/check')
def updater_check():
    """Compare the local checkout against origin/main on GitHub.

    Returns the local commit, whether updates are available, the list of
    new upstream commits (newest first), and a diffstat summary.

    Two shapes. With a git checkout it is the commit comparison above. For an
    AppImage or the unpacked Windows package — no git to ask — it answers from
    the project's published releases instead, so the button can tell someone
    'a newer build exists, here is which file' instead of vanishing. The shell
    that knows the truth passes ?shape=release (the AppImage window attaches to
    a repo backend whose own .git would otherwise lie about it); ?force=1 skips
    the 6 h cache."""
    args = request.args
    forced = str(args.get('force') or '').lower() in ('1', 'true', 'yes')
    appimage = bool(os.environ.get('APPIMAGE')) or '/.mount_' in str(Path(REPO_DIR).resolve())
    if (str(args.get('shape') or '').lower() == 'release' or appimage
            or not (Path(REPO_DIR) / '.git').exists()):
        data, err = _release_latest(force=forced)
        if err:
            return jsonify({'success': False, 'shape': 'release', 'message': err}), 502
        cur = _manager_version()
        latest = _version_tuple(data['version'])
        return jsonify({
            'success': True,
            'shape': 'release',
            'version': cur,
            'latest': data,
            # Only a real version bump counts as 'newer': comparing an
            # unparseable tag against a parsed version would nag forever.
            'up_to_date': bool(latest) and latest <= _version_tuple(cur),
        })
    ok, out = _git(['fetch', '--quiet', 'origin', 'main'], timeout=60)
    if not ok:
        return jsonify({'success': False, 'message': f'git fetch failed: {out[:300]}'}), 500
    ok, local = _git(['rev-parse', 'HEAD'])
    ok_remote, remote = _git(['rev-parse', 'origin/main'])
    if not (ok and ok_remote):
        return jsonify({'success': False, 'message': 'This is not a git checkout with a HEAD — run the updater from the repo clone.'}), 500
    if local == remote:
        return jsonify({'success': True, 'up_to_date': True, 'commit': local[:8], 'version': _manager_version()})
    ok, commits = _git(['log', '--pretty=format:%h %s', 'HEAD..origin/main'])
    ok, diffstat = _git(['diff', '--stat', 'HEAD..origin/main'])
    ok, behind = _git(['rev-list', '--count', 'HEAD..origin/main'])
    ok, ahead = _git(['rev-list', '--count', 'origin/main..HEAD'])
    return jsonify({
        'success': True,
        'up_to_date': False,
        'commit': local[:8],
        'remote_commit': remote[:8],
        'behind': int(behind or 0),
        'ahead': int(ahead or 0),
        # Capped: a big pending jump makes these lists enormous (a 133 KB check
        # payload was measured), and the card shows a screenful anyway.
        'commits': installer.cap_update_list(commits.splitlines()),
        'diffstat': installer.cap_update_list(diffstat.splitlines()),
        'version': _manager_version(),
    })

@app.route('/api/updater/apply', methods=['POST'])
def updater_apply():
    """Apply updates: git pull --ff-only, rebuild + redeploy the frontend,
    then restart the backend service (detached — it kills this process)."""
    # A release-shaped install (Windows installer, zip, AppImage) has no .git
    # and often no git at all. Without this guard the calls below answer with
    # the OS error string — measured on a real Windows install as
    # "git pull failed (fast-forward only): [WinError 2] The system cannot
    # find the file specified" — and a settings snapshot gets written for a
    # pull that was never going to happen.
    if not _is_git_checkout():
        return jsonify({'success': False,
                        'message': 'This install is not a git checkout, so there is no update to '
                                   'pull. Update it by re-running install-manager.ps1 (Windows) or '
                                   'install.sh (Linux) instead.'}), 400
    # Record the commit currently running as the rollback point (the updater
    # is the only thing that moves this checkout, so "the commit before the
    # last pull" is exactly the last-good code state). Settings are snapshotted
    # too: if an update's migrations write config the old code can't read, the
    # paired stack-*-pre-update snapshot restores it.
    ok_head, head_sha = _git(['rev-parse', 'HEAD'])
    if ok_head and head_sha:
        try:
            hist = _load_update_history()
            hist.append({'sha': head_sha, 'version': _manager_version(),
                         'date': datetime.now().isoformat(timespec='seconds')})
            _save_update_history(hist)
        except Exception as e:
            log_issue('update', f'update-history record failed: {e}')
    try:
        make_stack_backup('pre-update')
        _prune_stack_backups()
    except Exception as e:
        log_issue('update', f'pre-update stack snapshot failed: {e}')
    # Discard any local (uncommitted) version bump so the pull can't conflict
    # with it; we re-bump after the pull.
    _git(['checkout', '--', 'VERSION'])
    ok, out = _git(['pull', '--ff-only', '--quiet', 'origin', 'main'], timeout=120)
    if not ok:
        return jsonify({'success': False, 'message': f'git pull failed (fast-forward only): {out[:300]}'}), 400
    # Bump the patch version to mark this local update (0.5.0 -> 0.5.1 -> 0.5.2 ...).
    version = _bump_version()
    # Rebuild + redeploy the frontend (build.sh restarts the frontend service).
    build_ok, build_out = _rebuild_frontend()
    # Restart the backend service so it loads the new code. Detached: the
    # restart kills this process, so the response must already be on its way.
    restart = _request_backend_restart()
    message = ('Update applied — the UI is reloading.' if build_ok
               else _build_warning(f'Update applied to {version}', build_out))
    if restart['failed']:
        message = _restart_warning(message, restart)
    return jsonify({'success': True,
                    'message': message,
                    'version': version, 'build': build_out[-500:],
                    'build_failed': not build_ok, 'restart': restart})

def _rebuild_frontend():
    """Rebuild + redeploy the dashboard; build.sh/build.ps1 also restart the
    frontend service. Returns (ok, output).

    The exit code is the whole point. On a git checkout whose frontend has no
    node_modules, build.ps1's 'npx next build' pulls a throwaway next out of the
    npm cache and dies on 'Could not find the Next.js package' -- and both
    updater routes used to answer 'Update applied — the UI is reloading.'
    regardless, because the build ran inside an except arm that only caught
    exceptions, never a non-zero exit. The code underneath really did move, so
    the user gets a backend on one commit and a stale or blank dashboard from
    another, with a success toast on top. Report the split instead.
    """
    try:
        if pc.IS_WINDOWS:
            r = pc.run_script(str(REPO_DIR / 'frontend' / 'build.ps1'), timeout=600)
        else:
            r = subprocess.run(['bash', 'build.sh'], cwd=str(REPO_DIR / 'frontend'),
                               capture_output=True, text=True, timeout=600)
        return r.returncode == 0, (r.stdout + r.stderr).strip()
    except Exception as e:
        return False, str(e)


def _build_warning(kind, build_out):
    """Message for a code change that landed but whose dashboard did not."""
    return (f'{kind}, but the dashboard build failed — the code is updated and '
            'the service restarted, while the UI may still show the previous '
            'version or a blank page. Re-run frontend/build (it needs '
            'frontend/node_modules) to finish the update. '
            f'Last build output: {build_out[-300:]}')


RESTART_CONFIRM_SECS = 3.0


def _request_backend_restart():
    """Ask for the backend restart and report what was actually observable.

    The restart kills this process, so it has to be detached -- which also makes
    every caller blind. Both updater routes used to answer '... the UI is
    reloading' because a Popen had been issued: on the Windows guest a rollback
    moved HEAD, promised a reload, and the process serving :9000 was the same
    pid 60 seconds later. Nobody can watch their own replacement, but a restart
    that fails immediately (missing script, no .venv beside the checkout,
    unknown systemd unit) is catchable, so wait briefly and report which of the
    two happened instead of asserting the optimistic one.
    """
    log = CONFIG_DIR / 'last_restart.log'
    units = _updater_units()
    command = (r'windows\manager.ps1 restart -Component backend' if pc.IS_WINDOWS
               else 'systemctl --user restart ' + ' '.join(units))
    try:
        out_fh = open(log, 'w', encoding='utf-8', errors='replace')
        if pc.IS_WINDOWS:
            proc = pc.restart_manager_windows('backend', delay=1, log_file=str(log))
        else:
            proc = subprocess.Popen(
                ['systemctl', '--user', 'restart', *units],
                **pc.detached_kwargs(), stdout=out_fh, stderr=subprocess.STDOUT)
    except Exception as e:
        return {'requested': False, 'failed': True, 'command': command,
                'detail': 'could not launch: %s' % str(e)[:200]}
    if proc is None:
        return {'requested': False, 'failed': True, 'command': command,
                'detail': 'the restart helper returned no process'}
    deadline = time.time() + RESTART_CONFIRM_SECS
    while time.time() < deadline:
        time.sleep(0.4)
        rc = proc.poll()
        if rc is None:
            continue
        if rc == 0:
            return {'requested': True, 'failed': False, 'command': command,
                    'detail': 'restart command finished cleanly'}
        try:
            out = Path(log).read_text(errors='replace')[-400:].strip()
        except Exception:
            out = ''
        return {'requested': False, 'failed': True, 'command': command,
                'detail': ('exit %d %s' % (rc, out or '(no output captured)')).strip()}
    return {'requested': True, 'failed': False, 'command': command,
            'detail': 'still running after %ss: the restart was issued, not confirmed'
                      % int(RESTART_CONFIRM_SECS)}


def _restart_warning(base, restart):
    """The code moved; the running service did not. Say that in the message."""
    return (f'{base} The BACKEND RESTART FAILED: {restart.get("detail")}. The code on disk '
            'changed while the running service did not, so the dashboard will keep showing '
            f'the old build until it is restarted by hand ({restart.get("command")}).')


# --- Updater rollback ---------------------------------------------------------
# The updater only ever fast-forwards this checkout, so the pre-pull commit is
# a safe rollback target: git reset --hard back to it, and the next update
# fast-forwards forward again. The history lives in config/ (a settings file,
# so it rides in every stack backup); its own entries are re-restored by the
# rollback's settings-restore step, then trimmed to points strictly older than
# the target so repeated rollbacks step back update by update.
UPDATE_HISTORY_FILE = CONFIG_DIR / 'update_history.json'

def _load_update_history():
    try:
        data = json.loads(UPDATE_HISTORY_FILE.read_text())
        return data if isinstance(data, list) else []
    except Exception:
        return []

def _save_update_history(hist):
    try:
        UPDATE_HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
        UPDATE_HISTORY_FILE.write_text(json.dumps(hist[-10:], indent=2))
    except Exception as e:
        log_issue('update', f'update-history save failed: {e}')

def _rollback_target():
    """Newest recorded pre-update commit that isn't the current HEAD."""
    ok, head = _git(['rev-parse', 'HEAD'])
    if not ok:
        return None
    for h in reversed(_load_update_history()):
        sha = h.get('sha') or ''
        if sha and sha != head:
            return h
    return None

def _is_git_checkout():
    """True when this install is a real git checkout AND git is runnable.

    git is not a dependency of the Manager, and the release-shape installs
    (Windows via install-manager.ps1, the AppImage, the zip) ship no .git at
    all. _git() reports such a failure as its stdout, so callers that ignore
    its ok flag hand an OS error string to the UI - which is how
    /api/updater/rollback-info once answered {"commit": "[WinErro"}.
    """
    ok, out = _git(['rev-parse', '--git-dir'])
    return bool(ok) and out.strip() != ''


@app.route('/api/updater/rollback-info')
def updater_rollback_info():
    ok, head = _git(['rev-parse', 'HEAD'])
    target = _rollback_target() if ok else None
    return jsonify({
        'success': True,
        'available': bool(target),
        'target': target,
        # None, never an error string: the UI and any script reading this
        # expect a commit hash or nothing.
        'commit': ((head or '').strip())[:8] if ok else None,
        'git_checkout': bool(ok),
        'version': _manager_version(),
    })

@app.route('/api/updater/rollback', methods=['POST'])
def updater_rollback():
    """Roll the code back to the commit recorded before the last update.

    Current settings are deliberately KEPT (a pre-rollback stack snapshot is
    taken first, and reset --hard's collateral damage under config/ is undone
    from it afterwards) — the usual reason to roll back is bad code, not bad
    settings. If an update's config migrations break the older code, a
    stack-*-pre-update snapshot restores those too."""
    if not _is_git_checkout():
        return jsonify({'success': False,
                        'message': 'This install is not a git checkout, so there is nothing to '
                                   'roll back. Update it by re-running install-manager.ps1 '
                                   '(Windows) or install.sh (Linux) instead.'}), 400
    target = _rollback_target()
    if not target:
        return jsonify({'success': False,
                        'message': 'No recorded pre-update commit to roll back to.'}), 400
    sha = target['sha']
    ok, _ = _git(['cat-file', '-e', sha + '^{commit}'])
    if not ok:
        return jsonify({'success': False,
                        'message': 'The recorded commit is no longer in this checkout.'}), 400
    ok, _ = _git(['merge-base', '--is-ancestor', sha, 'HEAD'])
    if not ok:
        return jsonify({'success': False,
                        'message': 'The recorded commit is not an ancestor of HEAD.'}), 400
    try:
        snap_path = make_stack_backup('pre-rollback')
    except Exception as e:
        return jsonify({'success': False,
                        'message': f'Could not snapshot settings first: {e}'}), 500
    ok, out = _git(['reset', '--hard', sha], timeout=60)
    if not ok:
        return jsonify({'success': False, 'message': f'git reset failed: {out[:300]}'}), 500
    # reset --hard also reverted runtime state under config/ — put the
    # current settings back from the snapshot taken a second ago (VERSION is
    # left at the rolled-back commit's value so the footer matches the code).
    try:
        with tarfile.open(snap_path, 'r:gz') as tf:
            members = [m for m in tf.getmembers()
                       if m.isfile() and m.name not in ('manifest.json', 'VERSION')]
            tf.extractall(REPO_DIR, members=members, filter='data')
    except Exception as e:
        log_issue('rollback', f'settings restore failed: {e}')
    # Trim history to points strictly older than the new HEAD.
    trimmed = []
    for h in _load_update_history():
        ok_a, _ = _git(['merge-base', '--is-ancestor', h.get('sha') or '', sha])
        if ok_a:
            trimmed.append(h)
    _save_update_history(trimmed)
    # Rebuild + redeploy the frontend, then restart the backend detached —
    # same shape as updater_apply (the restart kills this process), including
    # its Windows arms: without them a rollback on a Windows box reports
    # 'Rolled back — the UI is reloading' while build.sh and systemctl both
    # failed inside their except arms and the running code stayed where it was.
    build_ok, build_out = _rebuild_frontend()
    restart = _request_backend_restart()
    message = ('Rolled back — the UI is reloading.' if build_ok
               else _build_warning(f'Rolled back to {sha[:8]}', build_out))
    if restart['failed']:
        message = _restart_warning(message, restart)
    return jsonify({'success': True,
                    'message': message,
                    'to_version': target.get('version'), 'to_commit': sha[:8],
                    'build': build_out[-500:], 'build_failed': not build_ok,
                    'restart': restart})

def _resolve_log_file(service):
    """Resolve a service's log file, with loader-specific fallbacks.
    LM Studio (llmster daemon) writes rolling date logs to
    ~/.lmstudio/server-logs/YYYY/*.log — its configured log_file is never
    written by the start script, so fall back to the newest of those."""
    lf = service.get('log_file')
    if lf and os.path.exists(lf):
        return lf
    if (service.get('loader') or '').lower() == 'lmstudio':
        try:
            newest = max(
                glob.glob(os.path.expanduser('~/.lmstudio/server-logs/*/*.log')),
                key=os.path.getmtime, default=None)
            if newest:
                return newest
        except Exception:
            pass
    return lf

@app.route('/api/service/<service_key>/logs')
def get_logs(service_key):
    """Get service logs"""
    if service_key not in SERVICES:
        return jsonify({'success': False, 'message': 'Service not found'}), 404

    service = SERVICES[service_key]
    lines = request.args.get('lines', 100, type=int)
    log_file = _resolve_log_file(service)

    try:
        if log_file and os.path.exists(log_file):
            return jsonify({'success': True, 'logs': tail_file(log_file, lines)})
        else:
            return jsonify({'success': False, 'message': 'Log file does not exist'})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})

# The manager's own log = its systemd user journal (the units install no
# stdout redirect and the app writes no log file). Keys are the button's
# choices; the unit names are a fixed allowlist, never user input.
def _log_units():
    fam = _active_unit_family() or _UNIT_FAMILIES[0]
    return {'backend': f'{fam}-backend', 'frontend': f'{fam}-frontend'}

@app.route('/api/manager/logs')
def get_manager_logs():
    """Tail the manager's own log (backend or frontend unit) for the
    'Getting started' → Logs button."""
    _units = _log_units()
    unit = _units.get(request.args.get('unit', 'backend'))
    if not unit:
        return jsonify({'success': False,
                        'message': f"Unknown unit (choose {' or '.join(_units)})"}), 400
    lines = min(max(request.args.get('lines', 300, type=int) or 300, 20), 2000)
    if pc.IS_WINDOWS:
        component = 'frontend' if 'frontend' in unit else 'backend'
        path = pc.manager_log_path(component)
        try:
            with open(path, encoding='utf-8', errors='replace') as f:
                tail = deque(f, maxlen=lines)
        except FileNotFoundError:
            return jsonify({'success': False, 'message':
                            f'No log at {path} - the manager was not started by windows\\launcher.ps1.'})
        return jsonify({'success': True,
                        'logs': ''.join(tail).strip() or 'No log entries yet for this unit.'})
    if shutil.which('journalctl') is None:
        return jsonify({'success': False, 'message':
                        'The manager log lives in the systemd user journal (journalctl), '
                        'which is not available on this system.'})
    try:
        result = subprocess.run(
            ['journalctl', '--user', '-u', unit, '--no-pager', '-o', 'short-iso', '-n', str(lines)],
            capture_output=True, text=True, timeout=10)
        if result.returncode != 0:
            return jsonify({'success': False,
                            'message': (result.stderr or result.stdout or 'journalctl failed').strip()})
        return jsonify({'success': True,
                        'logs': result.stdout.strip() or 'No log entries yet for this unit.'})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})

# --- Diagnostics bundle -----------------------------------------------------
# One-click "export everything a bug report needs" (Settings → Diagnostics).
# Secrets get explicit treatment: key files are never bundle members, and
# every text member passes through _diag_redact(), which substitutes the
# manager's own generated keys, webhook URLs, and common key shapes.
DIAG_LOG_LINES = 2000               # per-unit log tail included in the bundle

def _diag_secret_values():
    """Live secret strings to strip from bundle text: every generated key
    file, api_key fields in services.json, litellm master key, alert webhook."""
    vals = set()

    def add(s):
        s = (s or '').strip()
        if len(s) >= 8:
            vals.add(s)

    try:
        for kf in Path(CONFIG_DIR / '.manager-keys').glob('*.key'):
            add(kf.read_text())
    except Exception:
        pass
    try:
        lk = Path.home() / 'litellm' / 'manager.key'
        if lk.exists():
            add(lk.read_text())
    except Exception:
        pass
    try:
        add(_alerts_cfg().get('webhook_url'))
    except Exception:
        pass

    def walk(node):
        if isinstance(node, dict):
            for k, v in node.items():
                if isinstance(v, str) and re.search(r'key|token|secret', str(k), re.I):
                    add(v)
                else:
                    walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    try:
        walk(json.loads(CONFIG_FILE.read_text()))
    except Exception:
        pass
    return vals


def _diag_redact(text, secrets):
    """Replace known secrets plus common key/webhook shapes in any text
    member of the bundle."""
    for s in secrets:
        text = text.replace(s, '[REDACTED-KEY]')
    text = re.sub(r'sk-[A-Za-z0-9_\-]{16,}', '[REDACTED-KEY]', text)
    text = re.sub(r'(?i)(["\']?(?:api[_-]?key|authorization|token)["\']?\s*[:=]\s*["\'])[^"\']+',
                  r'\1[REDACTED-KEY]', text)
    text = re.sub(r'https://hooks\.[^\s"\']+', '[REDACTED-WEBHOOK]', text)
    return text


def _manager_log_tail(unit, lines):
    """Tail the manager's own log by unit name — same sources as
    /api/manager/logs (Windows file logs / systemd user journal)."""
    if pc.IS_WINDOWS:
        component = 'frontend' if 'frontend' in unit else 'backend'
        try:
            with open(pc.manager_log_path(component), encoding='utf-8', errors='replace') as f:
                return ''.join(deque(f, maxlen=lines))
        except Exception as e:
            return f'(no log at manager_log_path: {e})'
    if shutil.which('journalctl') is None:
        return '(journalctl unavailable — manager log not readable here)'
    try:
        r = subprocess.run(['journalctl', '--user', '-u', unit, '--no-pager',
                            '-o', 'short-iso', '-n', str(lines)],
                           capture_output=True, text=True, timeout=10)
        return r.stdout or (r.stderr or 'journalctl failed').strip()
    except Exception as e:
        return f'(journalctl failed: {e})'


def _diag_memory_text(proc_path='/proc/meminfo'):
    """RAM numbers for the diagnostics bundle.

    /proc/meminfo on Linux; psutil anywhere the file is absent (Windows has no
    /proc, and a Windows report with no memory numbers cannot rule out OOM).
    """
    try:
        return '\n'.join(Path(proc_path).read_text().splitlines()[:5])
    except Exception:
        pass
    try:
        vm = psutil.virtual_memory()
        sm = psutil.swap_memory()
        gib = 2 ** 30
        return '\n'.join([
            f'total={vm.total / gib:.1f} GiB',
            f'available={vm.available / gib:.1f} GiB',
            f'used_percent={vm.percent}',
            f'swap_total={sm.total / gib:.1f} GiB',
            f'swap_used={sm.used / gib:.1f} GiB ({sm.percent}%)',
        ])
    except Exception:
        return None


@app.route('/api/diagnostics/bundle', methods=['GET', 'POST'])
def diagnostics_bundle():
    """Zip up manager logs, config, alerts, and system info for bug reports.
    POST with JSON {client_log} also embeds the browser console tail."""
    import io as _io
    import zipfile as _zip
    import platform as _uname

    secrets = _diag_secret_values()
    members = []

    def member(name, text):
        members.append((name, _diag_redact(str(text), secrets).encode('utf-8', 'replace')))

    git_ok, git_sha = _git(['rev-parse', 'HEAD'], timeout=10)
    meta = {
        'version': _manager_version(),
        'version_date': _manager_version_date(),
        'git': git_sha if git_ok else '(git unavailable)',
        # A packaged install has no .git, so 'git unavailable' is the normal
        # answer there; the stamp the packages carry is what pins the commit.
        'build': _manager_build() or '(unstamped build)',
        'captured_at': time.strftime('%Y-%m-%dT%H:%M:%S%z'),
        'python': sys.version,
        'platform': ' '.join(p for p in _uname.uname() if p),
        'cpu_count': os.cpu_count(),
        'manager_dir': str(REPO_DIR),
        # Which interpreter is actually serving (a uv-created venv on Windows
        # trampolines to the base Python, so the path the launcher used is not
        # the path that owns the port).
        'executable': sys.executable,
        'prefix': sys.prefix,
    }
    try:
        # 'kind'/'state'/'port' are not keys a generated card carries, so the old
        # summary was three nulls on every real install. Read the shape the cards
        # do have, and ask the same status probe the dashboard uses.
        summary = {}
        for k, v in SERVICES.items():
            dp = v.get('default_params') or {}
            entry = {'loader': v.get('loader') or v.get('kind'),
                     'port': dp.get('port', v.get('port')),
                     'model': v.get('model')}
            try:
                st = check_service_status(k)
                entry['status'] = st.get('status')
                if st.get('pid'):
                    entry['pid'] = st.get('pid')
            except Exception as se:
                entry['status_error'] = str(se)
            summary[k] = entry
        meta['services'] = summary
    except Exception as e:
        meta['services_error'] = str(e)
    member('meta.json', json.dumps(meta, indent=2))

    member('logs/manager-backend.log',
           _manager_log_tail(_log_units()['backend'], DIAG_LOG_LINES))
    member('logs/manager-frontend.log',
           _manager_log_tail(_log_units()['frontend'], DIAG_LOG_LINES))

    try:
        member('config/services.json', CONFIG_FILE.read_text())
    except Exception as e:
        member('config/services.json', f'(unreadable: {e})')
    try:
        member('config/alerts.json', json.dumps(
            {'config': _alerts_cfg(), 'history': list(ALERT_HISTORY)}, indent=2))
    except Exception as e:
        member('config/alerts.json', f'(unreadable: {e})')

    gen = []
    try:
        # loaders/base.py names the generated start/stop scripts '.ps1' on
        # Windows and '.sh' elsewhere, so a '*.sh'-only glob put '(none)' in
        # every Windows bug report -- exactly the launcher lines those reports
        # need. Generated *.key / *.pid files stay out on purpose (key material).
        gen_dir = REPO_DIR / 'scripts' / 'generated'
        gen_paths = sorted({p for pat in ('*.sh', '*.ps1')
                            for p in gen_dir.glob(pat)})
        for sp in gen_paths:
            txt = sp.read_text(errors='replace')
            gen.append(f'=== {sp.name} ===\n' + '\n'.join(txt.splitlines()[:200]))
    except Exception as e:
        gen.append(f'(generated scripts unreadable: {e})')
    member('config/generated-scripts.txt', '\n\n'.join(gen) or '(none)')

    gpu = []
    nv = _nvidia_csv(['name', 'driver_version', 'memory.total'])
    if nv:
        gpu.append('nvidia-smi:\n' + '\n'.join(nv))
    rs = _rocm_smi()
    try:
        r = subprocess.run([rs, '--showproductname', '--showmeminfo', 'vram'],
                           capture_output=True, text=True, timeout=10)
        if r.returncode == 0 and r.stdout.strip():
            gpu.append('rocm-smi:\n' + r.stdout)
    except Exception:
        pass
    if not gpu:
        gpu.append('(no nvidia-smi/rocm-smi output)')
    member('system/gpu.txt', '\n\n'.join(gpu))
    mem_txt = _diag_memory_text()
    if mem_txt:
        member('system/meminfo.txt', mem_txt)

    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        client_log = str(data.get('client_log', ''))[-200_000:]
        if client_log:
            member('logs/client-console.txt', client_log)

    buf = _io.BytesIO()
    with _zip.ZipFile(buf, 'w', _zip.ZIP_DEFLATED) as zf:
        for name, blob in members:
            zf.writestr(name, blob)
    buf.seek(0)
    fname = f'llm-manager-diagnostics-{_manager_version()}-{time.strftime("%Y%m%d-%H%M%S")}.zip'
    return send_file(buf, mimetype='application/zip', as_attachment=True, download_name=fname)


def _median(vals):
    """Median of a small deque/list - robust to stray calibration samples."""
    v = sorted(vals)
    n = len(v)
    if not n:
        return None
    return float(v[n // 2]) if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2.0



def _vllm_metrics_payload(service_key, auth_key=None):
    """Build the vLLM metrics payload (dict) for a running service. Returns (payload, error).

    auth_key: bearer token for backends that require API auth on /metrics
    (Radiance). vLLM/Paiton expose it open, so this stays None for them.
    """
    service = SERVICES[service_key]
    port = service.get('default_params', {}).get('port', 8000)
    headers = {}
    if auth_key:
        headers['Authorization'] = f'Bearer {auth_key}'
    try:
        req = urllib.request.Request(f'http://127.0.0.1:{port}/metrics', headers=headers)
        with urllib.request.urlopen(req, timeout=3) as r:
            data, buckets = _parse_prom(r.read().decode())
    except Exception as e:
        return None, f'Failed to fetch vLLM metrics: {e}'

    gen = data.get('vllm:generation_tokens_total', 0)
    prompt = data.get('vllm:prompt_tokens_total', 0)
    # Prefix-cache hits: these prompt tokens were NOT prefilled (loaded from
    # the KV cache), so they must be excluded from every prefill-speed
    # calculation. Counting them inflates the rate by the cache-hit ratio —
    # with 96% hits, a real ~2K tok/s showed up as ~52K tok/s.
    # Radiance reports the same counter as radiance:attn_cached_tokens_total.
    cached = data.get('vllm:prompt_tokens_cached_total')
    if cached is None:
        cached = data.get('radiance:attn_cached_tokens_total', 0)
    ttft_hist = data.get('vllm:time_to_first_token_seconds') or {}
    ttft_sum_now = ttft_hist.get('sum') or 0
    ttft_count_now = ttft_hist.get('count') or 0
    state = VLLM_STATE.setdefault(service_key, {
        'gen_samples': deque(maxlen=150),
        'prefill_samples': deque(maxlen=150),
        # Calibration samples for the two prefill rates, appended per
        # completion. They persist across workload churn and engine
        # restarts - fresh-prefill and cache-read speed are hardware
        # facts, not properties of the last 10 minutes.
        'calib_fresh': deque(maxlen=60),
        'calib_cache': deque(maxlen=60),
        'prefill_avg_last': None,
        # radiance: cache-hit tokens seen at lookups not yet matched by a
        # completion (see the pending_cached logic below)
        'pending_cached': 0.0,
        # baseline counters for restart detection + the cumulative
        # prefill mass (see the prefill_avg logic below)
        'pf_base': None,
        # calibrated prefill rates (fresh tok/s, cache-read tok/s)
        'r_fresh': None,
        'r_cache': None,
    })

    # Live rates from consecutive polls + rolling windows for hi/lo
    now = time.time()
    prev = VLLM_STATE.get(service_key, {}).get('prev')
    live_rate = None
    live_prefill = None
    if prev and now > prev['ts']:
        dt = now - prev['ts']
        p_delta = prompt - prev.get('prompt', 0)
        c_delta = cached - prev.get('cached', 0)
        # Radiance records prefix-cache hits at REQUEST START (the lookup)
        # but prompt/TTFT at request COMPLETION, so the two counter streams
        # are offset by the request's duration. A naive per-poll (p - c)
        # delta misattributes the cached tokens to the wrong interval: the
        # lookup poll reads deeply negative, the completion poll reads
        # inflated by the full (mostly cached) prompt — the window average
        # swung between ~200 and ~26K tok/s, or negative outright (the
        # -396 the user saw). Buffer lookups in pending_cached until their
        # completions land so each request's fresh tokens pair with its
        # own TTFT. (Standard vLLM records both counters at completion, so
        # for it c_delta lands with p_delta and pending stays ~0.)
        if c_delta > 0:
            state['pending_cached'] = state.get('pending_cached', 0.0) + c_delta
        pending = state.get('pending_cached', 0.0)
        fresh_delta = max(0.0, p_delta - pending) if p_delta > 0 else 0.0
        # Clamped: a counter reset between polls (engine restart) would
        # otherwise inject a huge negative sample into the rolling window.
        live_rate = max(0.0, (gen - prev['gen']) / dt)
        ttft_delta = ttft_sum_now - prev.get('ttft_sum', 0)
        live_prefill = max(0.0, fresh_delta / dt)
        if p_delta > 0:
            state['pending_cached'] = max(0.0, pending - p_delta)
            # Per-completion calibration input: this completion window's
            # fresh tokens, its matched cached portion and summed TTFT
            # (pending_cached already defers radiance's cache lookup
            # until the completion lands). Medians downstream keep a
            # strayed mixed sample (two completions landing in one poll
            # interval) from poisoning the calibration.
            if fresh_delta > 0 and ttft_delta >= 0:
                f, c, s = fresh_delta, min(pending, p_delta), ttft_delta
                if f + c >= 100 and s > 0.05:
                    if c / (f + c) < 0.05:
                        state['calib_fresh'].append((f + c) / s)
                    elif (c / (f + c) > 0.6 and state['r_fresh']
                          and s - f / state['r_fresh'] > 0.05):
                        state['calib_cache'].append(c / (s - f / state['r_fresh']))
    if state['calib_fresh']:
        state['r_fresh'] = _median(state['calib_fresh'])
    if state['calib_cache']:
        state['r_cache'] = _median(state['calib_cache'])
    r_cache = state['r_cache']
    # Prefill speed = how fast NON-CACHED prompt tokens get prefilled -
    # the machine's real prefill throughput. A naive fresh/TTFT average
    # collapses to a few hundred tok/s on cache-heavy multi-turn traffic
    # (the user's 4000 -> 500): each turn's TTFT is mostly the time to
    # READ its ~100K cached prefix, which yields zero fresh tokens. So
    # calibrate two rates (r_fresh from nearly-fresh requests where
    # prompt/TTFT is almost pure fresh speed; r_cache solved from
    # cache-heavy ones via TTFT ~= F/r_fresh + C/r_cache) and subtract
    # the cache-read time out of the TTFT mass:
    #     prefill_avg = F_cum / (TTFT_cum - C_cum / r_cache)
    # over ALL counters since engine start (pf_base). The mass only
    # grows, so the average converges. It used to be a 10-minute rolling
    # window whose calibration was rebuilt from whatever requests that
    # window happened to hold: at 96% cache hits a nearly-fresh request
    # is rare, so whenever the last one aged out the correction silently
    # switched OFF and the card dropped to ~800; when a new one landed
    # it jumped back to ~1800 (the user's 1800 -> 1000 -> 800 -> 1500).
    # Guards: the correction applies only when it consumes <90% of the
    # TTFT mass (else calibration drifted -> uncorrected, the safe low
    # side); radiance's lookup-vs-completion offset can transiently push
    # cached mass above prompt mass, so clamp. Idle traffic just holds
    # the last value instead of decaying it.
    base = state.get('pf_base')
    if base is None:
        state['pf_base'] = base = {'prompt': prompt, 'cached': cached,
                                   'ttft': ttft_sum_now}
    elif (prompt < base['prompt'] or cached < base['cached']
          or ttft_sum_now < base['ttft']):
        # A counter went backwards: the engine restarted and reset its
        # histograms - rebase the cumulative mass and flush the pending
        # buffer (old lookups can never pair with a new engine's
        # completions). The calibrations survive: same hardware.
        state['pf_base'] = base = {'prompt': prompt, 'cached': cached,
                                   'ttft': ttft_sum_now}
        state['pending_cached'] = 0.0
    f_cum = max(0.0, (prompt - base['prompt']) - (cached - base['cached']))
    c_cum = max(0.0, cached - base['cached'])
    s_cum = max(0.0, ttft_sum_now - base['ttft'])
    pure = s_cum
    if r_cache and c_cum > 0 and c_cum / r_cache < 0.9 * s_cum:
        pure = s_cum - c_cum / r_cache
    if f_cum >= 3000 and pure >= 3:
        state['prefill_avg_last'] = f_cum / pure
    prefill_avg = state.get('prefill_avg_last')
    # Radiance batch-updates its token counters at request completion, so the
    # counter-delta rates above read 0 mid-generation, then spike to thousands
    # of tok/s right after each request ends (and fresh_prompt deltas can go
    # negative). When the engine exposes its own live rate gauges, prefer those.
    decode_gauge = data.get('radiance:decode_tokens_per_second')
    prefill_gauge = data.get('radiance:prefill_tokens_per_second')
    if decode_gauge is not None or prefill_gauge is not None:
        running = int(data.get('vllm:num_requests_running', 0) or 0)
        if decode_gauge is not None:
            live_rate = decode_gauge if running > 0 else 0.0
        if prefill_gauge is not None:
            live_prefill = prefill_gauge if running > 0 else 0.0
    if live_rate is not None:
        state['gen_samples'].append(live_rate)
    if live_prefill is not None:
        state['prefill_samples'].append(live_prefill)
    live_max = max(state['gen_samples']) if state['gen_samples'] else None
    live_min = min(state['gen_samples']) if state['gen_samples'] else None
    prefill_max = max(state['prefill_samples']) if state['prefill_samples'] else None
    prefill_min = min(state['prefill_samples']) if state['prefill_samples'] else None
    VLLM_STATE[service_key]['prev'] = {'ts': now, 'gen': gen, 'prompt': prompt, 'cached': cached, 'ttft_sum': ttft_sum_now, 'ttft_count': ttft_count_now}

    e2e = data.get('vllm:e2e_request_latency_seconds', {})
    ttft = data.get('vllm:time_to_first_token_seconds', {})
    e2e_sum = e2e.get('sum') or 0
    ttft_sum = ttft.get('sum') or 0

    # Avg generation throughput = total generated tokens / pure generation (decode) time.
    # Prefer the engine's own request_decode_time_seconds counter (Radiance and
    # modern vLLM expose it) — it is pure decode time by definition. The
    # e2e - TTFT fallback is NOT equivalent on Radiance: its e2e also carries
    # queue, finalization and spec-verification time, so e2e - TTFT ran ~55%
    # higher than the real decode time and the card showed ~75 tok/s where
    # the engine was decoding at ~115 (the user's "always half" report).
    # e2e - TTFT still strips prefill for backends without the decode counter.
    decode_sum = data.get('vllm:request_decode_time_seconds', {}).get('sum') or 0
    if decode_sum:
        gen_time = decode_sum
    elif e2e_sum:
        gen_time = e2e_sum - ttft_sum
    else:
        gen_time = 0
    if gen_time > 0:
        avg_rate = gen / gen_time
    elif e2e_sum:
        avg_rate = gen / e2e_sum
    else:
        avg_rate = None

    # TTFT (prefill speed): avg + histogram min/max
    ttft_avg = ttft.get('sum', 0) / ttft['count'] if ttft.get('count') else None
    ttft_min, ttft_max = None, None
    b = sorted(buckets.get('vllm:time_to_first_token_seconds', []))
    total = ttft.get('count', 0)
    if b and total:
        prev_le = 0.0
        for le, c in b:
            if c > 0 and ttft_min is None:
                ttft_min = prev_le  # lower bound of first non-empty bucket
            if le == float('inf'):
                break
            if c < total:
                ttft_max = le  # upper bound of last non-empty finite bucket
            prev_le = le

    # Prefix-cache hit rate. Only trust the counters while they agree
    # (cached ≤ prompt) — radiance's lookup/completion offset (see
    # pending_cached above) makes the raw pair transiently disagree;
    # the engine's own gauge is the fallback.
    cache_pct = cached / prompt * 100 if prompt and 0 <= cached <= prompt else None
    if cache_pct is None:
        # Fallback: Radiance exposes the hit rate directly as a gauge
        hit_rate = data.get('vllm:gpu_prefix_cache_hit_rate')
        if hit_rate is not None:
            cache_pct = hit_rate * 100

    return {
        'prompt_tokens': int(prompt),
        'generation_tokens': int(gen),
        # Cumulative cached-input counter (vLLM/paiton/radiance all expose
        # it; already included in prompt_tokens) — feeds the period-average
        # cache-hit rate in the totals ledger.
        'cached': int(cached),
        'live_tokens_per_sec': round(live_rate, 1) if live_rate is not None else None,
        'live_max': round(live_max, 1) if live_max is not None else None,
        'live_min': round(live_min, 1) if live_min is not None else None,
        'prefill_avg': round(prefill_avg, 0) if prefill_avg is not None else None,
        'live_prefill': round(live_prefill, 0) if live_prefill is not None else None,
        'prefill_max': round(prefill_max, 0) if prefill_max is not None else None,
        'prefill_min': round(prefill_min, 0) if prefill_min is not None else None,
        'avg_tokens_per_sec': round(avg_rate, 1) if avg_rate is not None else None,
        'ttft_avg_s': round(ttft_avg, 2) if ttft_avg is not None else None,
        'ttft_min_s': round(ttft_min, 2) if ttft_min is not None else None,
        'ttft_max_s': round(ttft_max, 2) if ttft_max is not None else None,
        'cache_hit_pct': round(cache_pct, 1) if cache_pct is not None else None,
        'requests_running': int(data.get('vllm:num_requests_running', 0)),
        'requests_waiting': int(data.get('vllm:num_requests_waiting', 0)),
    }, None


def _ollama_metrics(port):
    """Ollama live stats: loaded models + VRAM (/api/ps) and version (/api/version)."""
    out = {'loader': 'ollama', 'loaded_models': []}
    # Gate both probes on the listener table: a stopped ollama card would
    # otherwise pay the full 3 s timeout twice per metrics refresh (closed
    # loopback ports are not refused on Windows -- see _port_listening).
    if not _port_listening(port, ttl=3.0):
        out['detail'] = f'nothing listening on port {port}'
        return out
    try:
        with urllib.request.urlopen(f'http://localhost:{port}/api/ps', timeout=3) as r:
            ps = json.loads(r.read().decode())
        for m in ps.get('models', []):
            out['loaded_models'].append({
                'name': m.get('name'),
                'size_gb': round(m.get('size', 0) / 1024 ** 3, 2),
                'vram_gb': round(m.get('size_vram', 0) / 1024 ** 3, 2),
            })
    except Exception as e:
        out['detail'] = f'/api/ps unavailable: {e}'
    try:
        with urllib.request.urlopen(f'http://localhost:{port}/api/version', timeout=3) as r:
            out['version'] = json.loads(r.read().decode()).get('version')
    except Exception:
        pass
    return out


def _lmstudio_lms_bin():
    """Path to the lms CLI (LM Studio's own control plane)."""
    if pc.IS_WINDOWS:
        from loaders.lmstudio_windows import windows_lms_binary
        return windows_lms_binary()
    for cand in (os.environ.get('LMS_BIN'),
                 str(Path.home() / '.lmstudio' / 'bin' / 'lms')):
        if cand and os.path.exists(cand) and os.access(cand, os.X_OK):
            return cand
    return shutil.which('lms')


def _lmstudio_daemon_present():
    """Is LM Studio's daemon resident on this host — headless llmster, or the
    GUI binary acting as one? Answered with a psutil walk, never an `lms`
    call: every lms command auto-starts the daemon, so this is the one
    question that must be answerable without asking LM Studio itself."""
    names = {'llmster', 'lm-studio', 'LM Studio'}
    try:
        for p in psutil.process_iter(['name']):
            if (p.info.get('name') or '') in names:
                return True
    except Exception:
        return True  # enumeration failed: keep the old (CLI-probe) behaviour
    return False


def _lmstudio_ps_json():
    """`lms ps --json` — models currently loaded + live generation state.
    Returns parsed JSON (a list when nothing is loaded), or None if the CLI
    is missing / LM Studio is unreachable."""
    lms = _lmstudio_lms_bin()
    if not lms:
        return None
    if not pc.IS_WINDOWS and not _lmstudio_daemon_present():
        # `lms ps` against a downed daemon is not a read-only probe: the CLI
        # starts llmster itself. Proven 2026-12-24 — while a stopped lmstudio
        # card was being polled (dashboard metrics + the work-timer loop,
        # both status-blind), `lms daemon down` was undone ~20 s later by the
        # backend itself: daemon reborn in the backend's cgroup, silently,
        # ~1 GiB, with no watchdog print and no lmstudio.log write. Answer
        # "unreachable" without touching the CLI; _lmstudio_metrics then
        # falls back to the port check, which also honestly says no.
        # Windows keeps its existing path untouched.
        return None
    try:
        proc = subprocess.run([lms, 'ps', '--json'], capture_output=True,
                              text=True, timeout=6)
    except (OSError, subprocess.TimeoutExpired):
        return None
    text = (proc.stdout or '') + (proc.stderr or '')
    for opener, closer in (('[', ']'), ('{', '}')):
        start = text.find(opener)
        end = text.rfind(closer)
        if start != -1 and end > start:
            try:
                return json.loads(text[start:end + 1])
            except ValueError:
                continue
    return None


def _lmstudio_normalize_ps(ps):
    """(loaded_models, requests_running, requests_waiting) from lms ps --json.
    `lms ps` only lists models that are loaded, so every entry is a loaded
    model; state/generation fields vary by version, so read defensively."""
    items = ps
    if isinstance(ps, dict):
        for key in ('models', 'data', 'items'):
            if isinstance(ps.get(key), list):
                items = ps[key]
                break
    if not isinstance(items, list):
        return [], 0, 0
    loaded, running, waiting = [], 0, 0
    for m in items:
        if not isinstance(m, dict):
            continue
        name = (m.get('id') or m.get('name') or m.get('model')
                or m.get('modelIdentifier') or '')
        quant = m.get('quantization') or ''
        entry = {'name': name}
        if quant:
            entry['quant'] = quant
        loaded.append(entry)
        state = str(m.get('state') or m.get('status') or '').lower()
        generating = (m.get('generating') is True
                      or m.get('isGenerating') is True
                      or state in ('generating', 'predicting', 'processing'))
        for k in ('activePredictions', 'activeRequests', 'runningRequests'):
            if isinstance(m.get(k), (int, float)):
                running += int(m[k])
                break
        else:
            if generating:
                running += 1
        for k in ('queuedPredictions', 'queue', 'requestsQueued', 'waitingRequests'):
            if isinstance(m.get(k), (int, float)):
                waiting += int(m[k])
                break
    return loaded, running, waiting


def _lmstudio_requests_window(seconds=900):
    """Per-request events from the metrics collector's JSONL (recent window).
    Each record: {ts, event: input|output, model, stats?} — stats only on
    completed outputs (tokensPerSecond, timeToFirstTokenSec, …)."""
    file = Path.home() / 'logs' / 'lmstudio_requests.jsonl'
    if not file.is_file():
        return []
    cutoff = time.time() * 1000 - seconds * 1000
    recs = []
    try:
        with open(file) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if (r.get('ts') or 0) >= cutoff:
                    recs.append(r)
    except OSError:
        return []
    return recs


# LM Studio never reports prefix-cache hits (its stats object has no cache
# counter), but cached tokens are loaded from the KV cache, not prefilled —
# counting them inflates the prefill rate by the cache-hit ratio (96% hits
# turned a real ~2K tok/s into ~52K on the vLLM path). Assume a cache-hit
# rate for this backend and count only the fresh part of each prompt.
# Per-card override: default_params.cache_hit_assumption (0 disables).
LMSTUDIO_CACHE_HIT_ASSUMPTION = 0.97


def _lmstudio_metrics(service):
    """LM Studio live stats — pulled straight from LM Studio's own developer-
    mode interfaces (no proxy, no CSV):
      * `lms ps --json` — loaded models, live generation state, queue
      * the metrics collector (~/.logs/lmstudio_requests.jsonl) — measured
        per-request stats from `lms log stream --source model --stats --json`
    'Live' throughput is the most recent measured request while generation
    is in progress, 0 when idle (honest, not a stale number)."""
    out = {'loader': 'lmstudio', 'loaded_models': [],
           'requests_running': 0, 'requests_waiting': 0}
    generating = False

    # Cache-hit assumption (see LMSTUDIO_CACHE_HIT_ASSUMPTION): published so
    # the card can label its "not reported" cache row with the assumption
    # behind the prefill numbers. 0 disables the note.
    try:
        assumption = float((service.get('default_params') or {}).get(
            'cache_hit_assumption', LMSTUDIO_CACHE_HIT_ASSUMPTION))
    except (TypeError, ValueError):
        assumption = LMSTUDIO_CACHE_HIT_ASSUMPTION
    assumption = min(max(assumption, 0.0), 1.0)
    if assumption > 0:
        out['cache_assumption_pct'] = round(assumption * 100)

    ps = _lmstudio_ps_json()
    if ps is not None:
        models, running, waiting = _lmstudio_normalize_ps(ps)
        out['loaded_models'] = models
        out['requests_running'] = running
        out['requests_waiting'] = waiting
        generating = running > 0
    else:
        # CLI unavailable: fall back to the server's model list.
        port = service.get('default_params', {}).get('port', 45987)
        try:
            if not _port_listening(port, ttl=3.0):
                raise urllib.error.URLError(f'nothing listening on port {port}')
            with urllib.request.urlopen(
                    f'http://localhost:{port}/v1/models', timeout=3) as r:
                for m in json.loads(r.read().decode()).get('data', []):
                    out['loaded_models'].append({'name': m.get('id')})
        except Exception as e:
            out['detail'] = f'lms ps and local server unavailable: {e}'

    # Per-request stats from the collector (last 15 minutes).
    recs = _lmstudio_requests_window()
    inputs = [r for r in recs if r.get('event') == 'input']
    outputs = [r for r in recs
               if r.get('event') == 'output' and isinstance(r.get('stats'), dict)]
    last_input_ts = max((r.get('ts') or 0) for r in inputs) if inputs else 0
    last_output_ts = max((r.get('ts') or 0) for r in outputs) if outputs else 0
    if not generating and last_input_ts > last_output_ts \
            and (time.time() * 1000 - last_input_ts) < 120000:
        generating = True  # request started, not yet complete

    if outputs:
        tps = [r['stats'].get('tokensPerSecond') or 0 for r in outputs]
        out['avg_tokens_per_sec'] = round(sum(tps) / len(tps), 1)
        ttfts = [r['stats'].get('timeToFirstTokenSec') for r in outputs
                 if isinstance(r['stats'].get('timeToFirstTokenSec'),
                               (int, float))]
        if ttfts:
            out['ttft_avg_s'] = round(sum(ttfts) / len(ttfts), 2)
            out['ttft_min_s'] = round(min(ttfts), 2)
            out['ttft_max_s'] = round(max(ttfts), 2)
        last_tps = outputs[-1]['stats'].get('tokensPerSecond') or 0
        out['live_tokens_per_sec'] = round(last_tps, 1) if generating else 0.0
        # Prefill speed: per-request promptTokensCount / timeToFirstTokenSec
        # (TTFT is dominated by prompt processing), token-weighted Σtokens/ΣTTFT
        # over the 15-min window — same shape as the llama.cpp card's
        # Σtokens/Σprompt-eval-time. 'Avg' only once the window holds a real
        # amount of prompt work (same 3000-token/500ms guard) so a single tiny
        # request can't produce a noisy headline number; 'Live' is the most
        # recent completed request's rate while generating, 0 when idle —
        # mirroring live_tokens_per_sec.
        pf = [(r['stats'].get('promptTokensCount') or 0,
               r['stats'].get('timeToFirstTokenSec') or 0) for r in outputs]
        pf = [(n, s) for n, s in pf if n > 0 and s > 0.005]
        if pf:
            # Cache-hit assumption: only the fresh (non-cached) part of each
            # prompt was actually prefilled, so scale token counts by
            # (1 - assumption). Per-card override via default_params.
            fresh = 1.0 - assumption
            pf_tok = sum(n for n, _s in pf)
            pf_s = sum(s for _n, s in pf)
            if pf_tok >= 3000 and pf_s >= 0.5:
                out['prefill_avg'] = round(pf_tok * fresh / pf_s, 1)
            out['live_prefill'] = (round(pf[-1][0] * fresh / pf[-1][1], 1)
                                   if generating else 0.0)
        out['total_requests'] = len(outputs)
    elif generating:
        out['live_tokens_per_sec'] = 0.0
        out['detail'] = ('generation in progress — stats arrive when the '
                         'request completes')
    return out


# llama-server's per-request timing lines (written to the service log by the
# manager's start script). Live progress while a request is in flight, final
# per-request rates when it completes:
_LLAMA_RE_SLOT = re.compile(r': id\s*(\d+) \|')
_LLAMA_RE_LAUNCH = re.compile(r'launch_slot_: id\s*(\d+)')
_LLAMA_RE_RELEASE = re.compile(r'release: id\s*(\d+)')
_LLAMA_RE_PROMPT_PROG = re.compile(
    r'prompt processing, n_tokens =\s*\d+, progress =\s*[\d.]+, t =\s*[\d.]+ s / ([\d.]+) tokens per second')
_LLAMA_RE_DECODE = re.compile(
    r'n_gen =\s*\d+, tg =\s*[\d.]+ t/s, tg_3s =\s*([\d.]+) t/s')
_LLAMA_RE_PROMPT_EVAL = re.compile(
    r'prompt eval time =\s*([\d.]+) ms /\s+(\d+) tokens')
_LLAMA_RE_EVAL = re.compile(
    r'(?<!prompt )eval time =\s*([\d.]+) ms /\s+(\d+) tokens')

# Incremental per-service sampling state for the llama.cpp log parser:
# byte offset already consumed + rolling (tokens, ms, epoch_ts) windows.
LLAMA_METRIC_STATE = {}


def _llama_line_ts(ln):
    """llama.cpp log-clock seconds — the prefix is M.SS.mmm.uuu, or None."""
    m = re.match(r'(\d+)\.(\d+)\.(\d+)(?:\.(\d+))?\s', ln)
    return int(m.group(1)) * 60 + int(m.group(2)) if m else None


def _llama_cpp_metrics(service_key, service):
    """llama.cpp live stats — parsed from the service log's per-request timing
    lines (llama-server logs live progress while a request is in flight and the
    final rates when it completes):
      prompt processing, … t = T s / R tokens per second   live prefill rate
      n_gen = G, tg = R t/s, tg_3s = R t/s                 live decode rate
      prompt eval time = … (… R tokens per second)         completed prefill
      eval time = … (… R tokens per second)                completed decode
      launch_slot_: id S | … processing task   /   release: id S
    Same shape as the LM Studio collector: 'Live' is the in-flight rate while a
    slot is busy (the last completed request's rate when no progress line has
    arrived yet), 0 when idle; averages span the recent requests in the log
    tail. Read-only — the log is the manager's own start-script redirect, so
    this needs no extra flags and no restart to enable."""
    out = {'loader': 'llama_cpp', 'loaded_models': []}
    name = service.get('name', '')
    model = name.replace(' (llama.cpp)', '').strip()
    if model:
        out['loaded_models'].append({'name': model})

    lines = []
    log_file = service.get('log_file')
    if log_file:
        try:
            with open(log_file, 'rb') as f:
                f.seek(0, os.SEEK_END)
                f.seek(max(0, f.tell() - 256 * 1024))
                lines = f.read().decode('utf-8', 'replace').splitlines()
        except OSError:
            lines = []
    lines = lines[-500:]

    # Completed-request samples for the averages: parse ONLY the log bytes
    # appended since the last poll (byte-offset tracked per service) and
    # accumulate (tokens, ms) into rolling 15-minute windows. The old code
    # averaged the per-request RATES visible in the log tail — a small
    # unweighted mean whose membership changed every poll, so 'Avg Prefill'
    # bounced between 300 and 2500 tok/s instead of moving as an average
    # should. Now: token-weighted Σtokens/Σtime over the whole window, which
    # only drifts as fast as traffic actually changes, plus a cumulative
    # request count that never shrinks.
    st = LLAMA_METRIC_STATE.setdefault(service_key, {
        'off': 0, 'ino': None,
        'pwin': deque(maxlen=3000), 'gwin': deque(maxlen=3000),
        'mwin': deque(maxlen=600),
        'req_total': 0, 'prefill_avg_last': None, 'gen_avg_last': None,
    })
    if log_file:
        try:
            with open(log_file, 'rb') as f:
                stat = os.fstat(f.fileno())
                if st['ino'] != stat.st_ino:
                    # New file (service restarted with a fresh log): re-seed
                    # the offset at the tail so the first poll backfills recent
                    # requests without re-reading a multi-MB log.
                    st['ino'] = stat.st_ino
                    st['off'] = max(0, stat.st_size - 262144)
                if st['off'] > stat.st_size:
                    st['off'] = 0  # log truncated in place
                f.seek(st['off'])
                chunk = f.read()
                cut = chunk.rfind(b'\n')
                if cut != -1:
                    new = chunk[:cut + 1]
                    st['off'] += len(new)
                    ts_now = time.time()
                    for ln in new.decode('utf-8', 'replace').splitlines():
                        m = _LLAMA_RE_PROMPT_EVAL.search(ln)
                        if m:
                            st['pwin'].append((int(m.group(2)), float(m.group(1)), ts_now))
                            st['req_total'] += 1
                            continue
                        m = _LLAMA_RE_EVAL.search(ln)
                        if m:
                            st['gwin'].append((int(m.group(2)), float(m.group(1)), ts_now))
        except OSError:
            pass

    busy = set()        # slots with a launch and no release in the window
    slot_last = {}      # slot id -> last seen log-clock seconds
    slot_dec = {}       # slot id -> latest live decode rate (tg_3s)
    slot_pref = {}      # slot id -> latest live prefill rate
    gen_rates = []
    now = 0
    for ln in lines:
        ts = _llama_line_ts(ln)
        if ts is not None:
            now = ts
        m = _LLAMA_RE_LAUNCH.search(ln)
        if m:
            busy.add(m.group(1))
            if ts is not None:
                slot_last[m.group(1)] = ts
            continue
        m = _LLAMA_RE_RELEASE.search(ln)
        if m:
            busy.discard(m.group(1))
            slot_dec.pop(m.group(1), None)
            slot_pref.pop(m.group(1), None)
            continue
        m = _LLAMA_RE_SLOT.search(ln)
        sid = m.group(1) if m else None
        if sid is not None and ts is not None:
            slot_last[sid] = ts
        m = _LLAMA_RE_PROMPT_PROG.search(ln)
        if m:
            if sid is not None:
                slot_pref[sid] = float(m.group(1))
            continue
        m = _LLAMA_RE_DECODE.search(ln)
        if m:
            if sid is not None:
                slot_dec[sid] = float(m.group(1))
            continue
        m = _LLAMA_RE_PROMPT_EVAL.search(ln)
        if m:
            continue  # averages come from the incremental windows, not the tail
        m = _LLAMA_RE_EVAL.search(ln)
        if m:
            _ms, _n = float(m.group(1)), int(m.group(2))
            if _ms > 0:
                gen_rates.append(_n / _ms * 1000.0)

    # A slot stuck in 'busy' (e.g. the server died mid-request) only counts as
    # generating while its last log line is recent on the server clock.
    if now:
        busy = {s for s in busy if slot_last.get(s, now) >= now - 120}
    generating = bool(busy)

    out['requests_running'] = len(busy)
    out['requests_waiting'] = 0
    if generating:
        dec = max((slot_dec.get(s, 0.0) for s in busy), default=0.0)
        pref = max((slot_pref.get(s, 0.0) for s in busy), default=0.0)
        fallback = gen_rates[-1] if gen_rates else 0.0
        out['live_tokens_per_sec'] = round(dec if dec > 0 else fallback, 1)
        out['live_prefill'] = round(pref, 1)
    else:
        out['live_tokens_per_sec'] = 0.0
        out['live_prefill'] = 0.0
    # Averages: token-weighted over the rolling 15-minute windows (idle adds
    # no samples, so the average holds its last value instead of collapsing).
    cutoff = time.time() - 900
    for w in (st['pwin'], st['gwin']):
        while w and w[0][2] < cutoff:
            w.popleft()
    p_tok = sum(n for n, _ms, _ts in st['pwin'])
    p_ms = sum(ms for _n, ms, _ts in st['pwin'])
    if p_tok >= 3000 and p_ms >= 500:
        st['prefill_avg_last'] = p_tok / (p_ms / 1000.0)
    g_tok = sum(n for n, _ms, _ts in st['gwin'])
    g_ms = sum(ms for _n, ms, _ts in st['gwin'])
    if g_tok >= 100 and g_ms >= 100:
        st['gen_avg_last'] = g_tok / (g_ms / 1000.0)
    if st['gen_avg_last'] is not None:
        out['avg_tokens_per_sec'] = round(st['gen_avg_last'], 1)
    elif gen_rates:
        out['avg_tokens_per_sec'] = round(sum(gen_rates) / len(gen_rates), 1)
    if st['prefill_avg_last'] is not None:
        out['prefill_avg'] = round(st['prefill_avg_last'], 1)
    out['total_requests'] = st['req_total']

    # Prometheus counters — llama-server's --metrics endpoint (the loader now
    # adds the flag by default, probed against the binary's --help). Logs give
    # per-request RATES but nothing about prefix-cache reuse or lifetime token
    # totals; these counters do. Windowed like everything else: cache_hit_pct
    # is delta(cached)/delta(prompt) over the last 15 min so it drifts slowly
    # instead of jumping. The gauges replace the log-derived busy-slot guess
    # with exact running/queued counts.
    out['cache_reported'] = False
    try:
        port = (service.get('port')
                or service.get('default_params', {}).get('port') or 8010)
        if not _port_listening(port, ttl=3.0):
            # Stopped card or --metrics off: a connect to a closed port is
            # not refused on Windows, it waits out this 1.5 s on every
            # refresh (see _port_listening). The table answers instantly and
            # the verdict below is the same as a failed fetch.
            return out
        with urllib.request.urlopen(f'http://127.0.0.1:{port}/metrics', timeout=1.5) as r:
            pdata, _ = _parse_prom(r.read().decode())
        out['cache_reported'] = True  # --metrics live: cache buckets named
        prompt_c = pdata.get('llamacpp:prompt_tokens_total')
        cached_c = pdata.get('llamacpp:prompt_tokens_cached_total')
        gen_c = pdata.get('llamacpp:tokens_predicted_total')
        if prompt_c is not None:
            out['prompt_tokens'] = int(prompt_c) + int(cached_c or 0)
        if gen_c is not None:
            out['generation_tokens'] = int(gen_c)
        if prompt_c is not None and cached_c is not None:
            w = st['mwin']
            ts_now = time.time()
            if not w or (w[-1][1], w[-1][2]) != (prompt_c, cached_c):
                w.append((ts_now, prompt_c, cached_c))
            while w and w[0][0] < ts_now - 900:
                w.popleft()
            if len(w) >= 2:
                # llama.cpp's own HELP text: prompt_tokens_total counts
                # ONLY NON-cached tokens ("excluding cached tokens"), so
                # the honest denominator is fresh+cached, never dc/fresh.
                df = w[-1][1] - w[0][1]
                dc = w[-1][2] - w[0][2]
                tot = df + dc
                if tot > 0:
                    out['cache_hit_pct'] = round(dc / tot * 100, 1)
                    out['cache_read'] = int(dc)
                    out['cache_write'] = int(df)
        proc = pdata.get('llamacpp:requests_processing')
        defer = pdata.get('llamacpp:requests_deferred')
        if proc is not None:
            out['requests_running'] = int(proc)
        if defer is not None:
            out['requests_waiting'] = int(defer)
    except Exception:
        pass  # no --metrics (older binary / docker start): log parsing alone
    return out


@app.route('/api/service/<service_key>/vllm_metrics')
def get_vllm_metrics(service_key):
    """Fetch live vLLM Prometheus metrics for a service (per-GPU throughput)."""
    if service_key not in SERVICES:
        return jsonify({'success': False, 'message': 'Service not found'}), 404
    status = check_service_status(service_key)
    if not status or status.get('status') != 'running':
        return jsonify({'success': False, 'message': 'Service is not running'})
    payload, err = _vllm_metrics_payload(service_key)
    if err:
        return jsonify({'success': False, 'message': err})
    return jsonify({'success': True, 'loader': 'vllm', **payload})


STRATA_STATE = {}
_STRATA_SNAP_CACHE = {}   # port -> (ts, monitor snapshot)


def _strata_bin():
    """Path to the strata terminal CLI (its `monitor` subcommand gives the
    live engine snapshot the metrics payload is built from)."""
    for cand in (os.environ.get('STRATA_BIN'),
                 str(Path.home() / '.local' / 'bin' / 'strata')):
        if cand and os.path.exists(cand) and os.access(cand, os.X_OK):
            return cand
    return shutil.which('strata')


def _strata_metrics(service_key, service):
    """Live stats for a Strata service — one `strata monitor --once --json`
    snapshot per poll (bearer key via STRATA_API_KEY), shaped into the vLLM
    payload so the throughput chart works unchanged:
      live tok/s / prefill  -> the engine's own rate gauges (rates.*)
      avg tok/s             -> Σ output_tokens / Σ decode_ms over completions
      prefill avg           -> same cache-corrected calibration as vLLM:
                               Strata's prompt_ms includes prefix-cache reads,
                               so raw fresh/TTFT collapses on cache-heavy chat
                               traffic — same failure mode, same fix
      TTFT avg/min/max      -> first_engine_token_s per completed request
      cache hit %           -> Σ reused / Σ prompt_tokens
      running / waiting     -> work.active / work.queued + work.waiting
    The monitor's `recent` list holds the last ~12 completions; at a 2s poll
    every completion is caught before it ages out (same catch-as-you-go
    accounting as the llama.cpp log parser).
    """
    port = service.get('default_params', {}).get('port', 8080)
    key = service.get('api_key', '')
    binp = _strata_bin()
    if not binp:
        raise RuntimeError('strata CLI not found — install Strata to get monitor metrics')
    # Dedupe concurrent consumers (services poll + expanded card poll fire
    # together): a <1s window reuses one monitor snapshot, while the 2s UI
    # polls still fetch fresh data so catch-as-you-go completion accounting
    # is unaffected.
    _sn = _STRATA_SNAP_CACHE.get(port)
    if _sn and time.time() - _sn[0] < 0.8:
        snap = _sn[1]
    else:
        env = os.environ.copy()
        env['STRATA_API_KEY'] = key
        res = subprocess.run(
            [binp, 'monitor', '--once', '--json',
             '--credential-env', 'STRATA_API_KEY',
             '--url', f'http://127.0.0.1:{port}', '--timeout', '3'],
            capture_output=True, text=True, timeout=8, env=env)
        snap = json.loads(res.stdout)
        _STRATA_SNAP_CACHE[port] = (time.time(), snap)
    if not snap.get('ok'):
        raise RuntimeError(f"strata monitor: {snap.get('error') or 'snapshot not ok'}")
    s = snap['snapshot']
    model = (s.get('model') or {}).get('id') or ''
    models = [model] if model else []

    st = STRATA_STATE.setdefault(service_key, {
        'seen': set(),
        'sum_out': 0.0, 'sum_decode': 0.0,
        'sum_prompt': 0.0, 'sum_cached': 0.0, 'sum_ttft': 0.0,
        'ttfts': deque(maxlen=2000),
        'calib_fresh': deque(maxlen=60), 'calib_cache': deque(maxlen=60),
        'gen_samples': deque(maxlen=150), 'prefill_samples': deque(maxlen=150),
        'prefill_avg_last': None,
        'r_fresh': None, 'r_cache': None, 'model_last': None,
    })
    if model:
        if st['model_last'] is None:
            st['model_last'] = model
        elif model != st['model_last']:
            # Model (re)loaded into the service: prefill/decode rates
            # change with it - restart the cumulative mass and
            # calibrations instead of blending two models' speeds.
            st['model_last'] = model
            st['seen'] = set()
            st['sum_out'] = st['sum_decode'] = 0.0
            st['sum_prompt'] = st['sum_cached'] = st['sum_ttft'] = 0.0
            for _dq in ('ttfts', 'calib_fresh', 'calib_cache',
                        'gen_samples', 'prefill_samples'):
                st[_dq].clear()
            st['prefill_avg_last'] = None
            st['r_fresh'] = st['r_cache'] = None

    now = time.time()
    for r in s.get('recent') or []:
        rid = r.get('id')
        if not rid or rid in st['seen']:
            continue
        st['seen'].add(rid)
        pr = r.get('prompt_tokens') or 0
        ca = min(r.get('reused') or 0, pr)
        st['sum_out'] += r.get('output_tokens') or 0
        st['sum_decode'] += (r.get('decode_ms') or 0) / 1000.0
        st['sum_prompt'] += pr
        st['sum_cached'] += ca
        ttft = r.get('first_engine_token_s')
        if ttft is not None and pr > 0:
            st['ttfts'].append(ttft)
            st['sum_ttft'] += ttft
            # Per-request calibration - exact request-level numbers here,
            # no poll-delta mixing. Filters/derivation: see
            # _vllm_metrics_payload.
            f = max(0, pr - ca)
            if pr >= 100 and ttft > 0.05:
                if ca / pr < 0.05:
                    st['calib_fresh'].append(pr / ttft)
                elif (ca / pr > 0.6 and st['r_fresh']
                      and ttft - f / st['r_fresh'] > 0.05):
                    st['calib_cache'].append(ca / (ttft - f / st['r_fresh']))
    if st['calib_fresh']:
        st['r_fresh'] = _median(st['calib_fresh'])
    if st['calib_cache']:
        st['r_cache'] = _median(st['calib_cache'])
    # Cache-corrected prefill speed over ALL completions caught since
    # the service came under observation (the mass only grows; the old
    # 10-minute rolling window churned the calibration away and made the
    # card oscillate). Derivation in _vllm_metrics_payload.
    r_cache = st['r_cache']
    f_cum = st['sum_prompt'] - st['sum_cached']
    s_cum = st['sum_ttft']
    pure = s_cum
    if r_cache and st['sum_cached'] > 0 \
            and st['sum_cached'] / r_cache < 0.9 * s_cum:
        pure = s_cum - st['sum_cached'] / r_cache
    if f_cum >= 3000 and pure >= 3:
        st['prefill_avg_last'] = f_cum / pure

    rates = s.get('rates') or {}
    live = rates.get('answer_tok_s')
    live_pf = rates.get('prefill_tok_s')
    if live is not None:
        st['gen_samples'].append(live)
    if live_pf is not None:
        st['prefill_samples'].append(live_pf)

    work = s.get('work') or {}
    totals = s.get('totals') or {}
    ttfts = list(st['ttfts'])
    avg_rate = st['sum_out'] / st['sum_decode'] if st['sum_decode'] > 0 else None
    return {
        'loader': 'strata',
        'models': models, 'detail': model,
        'prompt_tokens': int(totals.get('prompt_tokens') or 0),
        'generation_tokens': int(totals.get('output_tokens') or 0),
        # Strata's totals block has no cumulative cached counter, but every
        # completion caught since the first poll contributes its `reused`
        # tokens to st['sum_cached'] (reused ⊂ prompt_tokens, same
        # semantics as vLLM's prompt_tokens_cached_total).
        'cached': int(st['sum_cached']),
        'live_tokens_per_sec': round(live, 1) if live is not None else None,
        'live_max': round(max(st['gen_samples']), 1) if st['gen_samples'] else None,
        'live_min': round(min(st['gen_samples']), 1) if st['gen_samples'] else None,
        'avg_tokens_per_sec': round(avg_rate, 1) if avg_rate is not None else None,
        'prefill_avg': round(st['prefill_avg_last'], 0) if st['prefill_avg_last'] else None,
        'live_prefill': round(live_pf, 0) if live_pf is not None else None,
        'prefill_max': round(max(st['prefill_samples']), 0) if st['prefill_samples'] else None,
        'prefill_min': round(min(st['prefill_samples']), 0) if st['prefill_samples'] else None,
        'ttft_avg_s': round(sum(ttfts) / len(ttfts), 2) if ttfts else None,
        'ttft_min_s': round(min(ttfts), 2) if ttfts else None,
        'ttft_max_s': round(max(ttfts), 2) if ttfts else None,
        'cache_hit_pct': round(st['sum_cached'] / st['sum_prompt'] * 100, 1) if st['sum_prompt'] else None,
        'requests_running': int(work.get('active') or 0),
        'requests_waiting': int((work.get('queued') or 0) + (work.get('waiting') or 0)),
    }


def _hermes_env():
    """Env for calling the hermes CLI from the manager backend."""
    env = os.environ.copy()
    env['PATH'] = env.get('PATH', '') + os.pathsep + os.path.expanduser('~/.hermes/hermes-agent/.hermes/bin')
    return env


def _profile_slug(name):
    """Derive a valid Hermes profile name (lowercase, hyphens/underscores, max 64
    chars) from a model file name or display name — e.g. 'Qwen3.5-9B-Q4_K_M.gguf'
    -> 'qwen3-5-9b-q4_k_m'."""
    s = (name or '').strip().lower()
    s = re.sub(r'\.(gguf|safetensors|bin)$', '', s)
    s = re.sub(r'[^a-z0-9_]+', '-', s)
    s = re.sub(r'-+', '-', s)
    s = s.strip('-')
    return s[:64]


def _hermes_profile_for_service(service_key, service=None):
    """Map a manager service key to the Hermes profile whose chat talks to that
    service's model (the manager's per-service chat buttons open a Hermes Webapp
    tab bound to the right profile). Each service card gets its OWN profile —
    no shared llama.cpp profile:
      paiton_qwen3_8_27b_big_brain -> '' (the active/default profile — Qwen3.8-27B on :8000)
      lmstudio_<model>             -> the model's full GGUF file name, slugified
                                     (e.g. qwen3-5-9b-q4_k_m) — one profile per card
      paiton_<other>               -> 'paiton-<model-slug>' (one profile per Paiton service)
      vllm_<model>                 -> 'vllm-<model-slug>' (one profile per vLLM service)
      strata_*                     -> 'strata-<family>-<model>' (experimental; unchanged)
    """
    if service_key in ('big', 'paiton_qwen3_8_27b_big_brain'):
        return ''
    service = service or {}
    loader = service.get('loader')
    model = service.get('model') or ''
    # LM Studio: one profile per card, named by the model's full GGUF file name
    # (e.g. Qwen3.5-9B-Q4_K_M.gguf -> qwen3-5-9b-q4_k_m). The file name comes
    # from the loader's lms ls metadata (LM Studio-specific backend logic).
    if loader == 'lmstudio' and model:
        try:
            from loaders.lmstudio import LMStudioLoader
            full = LMStudioLoader()._model_full_filename(model)
            if full:
                return _profile_slug(full)
        except Exception:
            pass
    # paiton/vllm/strata: keep the existing per-card naming.
    if service_key.startswith('strata_'):
        return 'strata-' + service_key[len('strata_'):].replace('_', '-')
    if service_key.startswith('paiton_'):
        return 'paiton-' + service_key[len('paiton_'):].replace('_', '-')
    if service_key.startswith('vllm_'):
        return 'vllm-' + service_key[len('vllm_'):].replace('_', '-')
    if service_key.startswith('radiance_'):
        return 'radiance-' + service_key[len('radiance_'):].replace('_', '-')
    if service_key.startswith('llama_cpp_'):
        # Dec 7: without this branch a llama.cpp card and an LM Studio card that
        # point at the SAME .gguf both fall through to _profile_slug(model) and
        # land on one shared profile (qwen3-8-27b-ud-iq3_xxs). Whichever card
        # was opened last overwrote model.base_url for both, so the LM Studio
        # chat was silently talking to the llama.cpp port 8004 — a stopped
        # engine — and Hermes never answered. One profile per card, always.
        return 'llama-cpp-' + _profile_slug(model or service_key[len('llama_cpp_'):])
    # Fallback: slugify the model display name or the service key.
    if model:
        return _profile_slug(model)
    return _profile_slug(service_key)


def _service_model_id(service_key, service):
    """The model ID the service's server actually serves (used as the profile's
    model.default). For LM Studio that is the descriptive identifier the loader
    serves under (e.g. 'Qwen3.5 9B (Q4_K_M)'), not the model key."""
    if service.get('loader') == 'lmstudio':
        if pc.IS_WINDOWS:
            from loaders.lmstudio_windows import instance_id
            return instance_id(service_key)
        # Live truth first: llmster serves the model under its own identifier,
        # and the identifier from `lms ls` (or worse, the bare .gguf file name)
        # can be stale when the model was re-imported or the library path moved.
        # A Hermes profile whose model.default does not match what the server
        # serves produces a chat that never answers, with no visible error.
        port = service.get('default_params', {}).get('port') or service.get('port')
        if port:
            try:
                import requests
                r = requests.get(f'http://127.0.0.1:{port}/v1/models',
                                 headers={'Authorization': f"Bearer {service.get('api_key','')}"},
                                 timeout=3)
                data = (r.json() or {}).get('data') or []
                # Only accept a live id that is recognisably THIS card's model —
                # two LM Studio cards share one engine on :45987, so the single
                # loaded model may belong to the other card and must not be
                # adopted here (that would bind the chat to the wrong model).
                def _norm(s):
                    return re.sub(r'[^a-z0-9]', '', (s or '').lower())
                want = _norm(service.get('model', ''))
                for cand in [m.get('id') for m in data if m.get('id')]:
                    c = _norm(cand)
                    if c and want and (c in want or want in c):
                        return cand
            except Exception:
                pass
        try:
            from loaders.lmstudio import LMStudioLoader
            ident = LMStudioLoader()._model_identifier(service.get('model', ''))
            if ident:
                return ident
        except Exception:
            pass
    # Radiance: the server serves the model under the .rad file's basename
    # (e.g. qwen3.8-27b-mxfp4), which is the key in the generated radiance.yaml.
    if service.get('loader') == 'radiance':
        try:
            from installer import RADIANCE_MODELS
            cfg = RADIANCE_MODELS.get(service.get('model', ''))
            if cfg:
                return cfg['file'].rsplit('.', 1)[0]
        except Exception:
            pass
    # Strata serves under its own lowercased id (e.g. qwen3.8-flash-next-iq3_s),
    # not the card display name — ask the running server what it actually loaded.
    if service.get('loader') == 'strata':
        try:
            import requests
            port = service.get('default_params', {}).get('port') or service.get('port') or 8080
            r = requests.get(f'http://127.0.0.1:{port}/v1/models',
                             headers={'Authorization': f"Bearer {service.get('api_key','')}"},
                             timeout=3)
            data = (r.json() or {}).get('data') or []
            if data and data[0].get('id'):
                return data[0]['id']
        except Exception:
            pass
    return service.get('model', '')


def _write_private(path, text):
    """Write a file that other accounts must not read, with the mode set BEFORE
    the secret is in it.

    `write_text()` then `chmod()` leaves a window where the file already exists at
    the umask's mode, and `_write_profile_env` had neither, so a Hermes profile's
    endpoint key sat at 0644 -- readable by every account on the box -- from the
    moment it was saved (CodeQL alert 278). Opening with O_CREAT mode 0600 and
    fchmod-ing the descriptor means there is never a readable version, and an
    existing file written by an older build is pulled in at the same time.
    Windows: the mode bit maps to the read-only flag and is decorative here --
    the protection is the per-user %USERPROFILE% ACL -- so this is best-effort
    and must not fail the write.
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        f = os.fdopen(fd, 'w', encoding='utf-8')
        fd = -1  # the file object owns the descriptor from here on
        with f:
            f.write(text)
    finally:
        if fd != -1:
            os.close(fd)


def _tighten_secret_files():
    """Put the mode back on secret files an older build left readable.

    New writes are private from the first byte; this repairs what is already on
    disk, which is what actually helps a machine that has been running the Manager
    for months. Quiet when there is nothing to fix, and it reports through the
    alert path rather than staying silent, because a file that WAS world-readable
    is worth knowing about.
    """
    fixed = []
    try:
        homes = _hermes_profile_homes()
    except Exception:
        return []
    for home in homes:
        for name in ('.env', 'config.yaml'):
            f = home / name
            try:
                if f.is_file() and (f.stat().st_mode & 0o077):
                    os.chmod(f, 0o600)
                    fixed.append(str(f))
            except OSError:
                continue
    if fixed:
        log_issue('security',
                  'tightened to 0600: ' + ', '.join(fixed[:8])
                  + ('' if len(fixed) <= 8 else f' (+{len(fixed) - 8} more)'),
                  title='Some secret files were readable by other accounts')
    return fixed


def _write_profile_env(pdir, var, value):
    """Set/replace a key in a profile's .env file (idempotent)."""
    env_file = pdir / '.env'
    line = f'{var}={value}'
    try:
        text = env_file.read_text() if env_file.exists() else ''
        if var in text:
            text = re.sub(rf'^{var}=.*$', line, text, flags=re.M)
        else:
            text = (text + ('\n' if text and not text.endswith('\n') else '')) + line + '\n'
        _write_private(env_file, text)
    except Exception as e:
        raise RuntimeError(f'could not write profile .env: {e}')


def _service_profile_map():
    """service key -> Hermes profile name (same naming as the per-card rules),
    for UIs that follow the active service card (e.g. the VCC installer)."""
    out = {}
    for k, s in list(SERVICES.items()):
        try:
            p = _hermes_profile_for_service(k, s)
        except Exception:
            p = ''
        if p:
            out[k] = p
    return out


def _live_profile_names():
    """Hermes profiles owned by something live: service cards AND cloud
    endpoints (cloud Chat profiles are claimed in cloud.json, not SERVICES —
    reading only SERVICES made them look orphaned after every chat)."""
    live = set()
    for k, s in list(SERVICES.items()):
        try:
            p = _hermes_profile_for_service(k, s)
        except Exception:
            p = ''
        if p:
            live.add(p)
    for ep in _cloud_load().values():
        p = (ep.get('hermes_profile') or '').strip()
        if p:
            live.add(p)
    return live


def _apply_vcc_auto(profile):
    """VCC auto-apply policy (Hermes Profiles card): when on, a freshly
    created profile gets the VCC plugin (local copy from an installed
    profile — no network) and context.engine=vcc before its first chat.
    Only NEW profiles are touched: an existing profile's engine — possibly
    chosen per-profile with /vcc — is never overridden. Best-effort: a chat
    must never fail because a compaction policy could not be applied."""
    try:
        from loaders.base import load_platform_config
        if (load_platform_config().get('vcc_auto_engine') or '') != 'vcc':
            return
        installer.copy_vcc_plugin(profile)
        installer.set_vcc_engine('vcc', profile)
    except Exception:
        pass


def _apply_ov_auto(profile):
    """OpenViking auto-wire policy: when the host has OpenViking installed,
    fresh Hermes profiles get wired into it automatically (plugin copied from
    a profile that has it, memory.provider=openviking, OPENVIKING_* env from
    ov.conf) before their first chat. New profiles do NOT inherit plugins, so
    without this they silently run with no long-term memory at all. Only NEW
    profiles are touched here — an existing profile's provider choice is its
    own. Best-effort: a chat must never fail because memory wiring failed."""
    try:
        installer.provision_openviking(profile)
    except Exception:
        pass


# Vendor env vars that make Hermes' extract ladder pick that vendor ahead of
# searxng (the rungs in tools/web_tools.py::_autodetect_backend). Keep in sync
# with that ladder: if Hermes adds a rung, a profile holding the new key would
# get an unnecessary keenable pin.
_EXTRACT_CAPABLE_ENV = ('TAVILY_API_KEY', 'PERPLEXITY_API_KEY', 'EXA_API_KEY',
                        'PARALLEL_API_KEY', 'KEENABLE_API_KEY',
                        'FIRECRAWL_API_KEY', 'FIRECRAWL_API_URL')


def _searxng_extract_pin_needed(pdir, env):
    """True when wiring searxng would silently break web_extract.

    Hermes resolves the EXTRACT backend separately from search. With no
    web.extract_backend pin it autodetects (tools/web_tools.py::
    _autodetect_backend), and that ladder walks keyed vendors first and then
    reaches SEARXNG_URL — which is search-only — BEFORE the keyless free tier,
    so the keyless rung is never reached. Result: every web_extract returns
    "SearXNG is a search-only backend and cannot extract URL content" (a typed
    config error raised before any call, so Hermes' keyless rescue never fires).
    Measured 2026-12-21: writing the pin restored extraction of the exact URL
    that had refused, with no API key.

    A pin is only needed when nothing else could serve extract. If the user has
    a key for an extract-capable vendor, the ladder already beats searxng, and
    pinning keenable would clobber the better choice — so stay out of the way.
    The one rung this cannot see from outside Hermes is the managed Nous Tool
    Gateway; a profile on that route gets a needless keenable pin and the user
    (or a later Hermes install) can clear it with 'hermes config set
    web.extract_backend'. Deliberate: probing gateway readiness would mean
    importing Hermes internals into the Manager.
    """
    if any((env or {}).get(k) for k in _EXTRACT_CAPABLE_ENV):
        return False
    try:
        for line in (pdir / '.env').read_text(encoding='utf-8').splitlines():
            name, _, value = line.partition('=')
            if value.strip() and name.strip() in _EXTRACT_CAPABLE_ENV:
                return False
    except Exception:
        pass  # no profile .env: nothing is claiming extract
    return True


def _apply_searxng_auto(profile, pdir, env):
    """SearXNG auto-wire: if the Manager-managed SearXNG container is answering,
    a fresh Hermes profile gets SEARXNG_URL in its .env and
    web.search_backend=searxng, so harness chats search through the local
    instance instead of the keyless scraping fallback. Measured 2026-12-21:
    14 raw results in ~0.8 s, zero API cost, all URLs direct (an end-to-end
    probe with the card's engine defaults returned 20 of 25 results as unusable
    relative /go/v1 links — see scripts/install_searxng.sh for the engine set
    that probe selected). It also pins web.extract_backend when no extract-capable
    vendor is configured, because the search wiring alone breaks extraction
    (see _searxng_extract_pin_needed). Only NEW profiles are touched, so a search
    backend the user picked by hand is never overwritten. Best-effort: a chat must
    never fail because search wiring failed."""
    try:
        st = installer.detect_searxng()
        if not (st.get('installed') and st.get('running') and st.get('api_ok')):
            return
        _write_profile_env(pdir, 'SEARXNG_URL',
                           f'http://127.0.0.1:{installer.SEARXNG_PORT}')
        settings = [('web.search_backend', 'searxng')]
        if _searxng_extract_pin_needed(pdir, env):
            settings.append(('web.extract_backend', 'keenable'))
        _apply_profile_settings(profile, pdir, settings, env)
    except Exception:
        pass


def _ensure_hermes_profile(service_key, service):
    """Create + configure a Hermes profile for a paiton/vllm/lmstudio service on
    first use, so the chat button can open a Hermes chat bound to this service's
    model/port. Idempotent: an existing profile is left in place and its model
    settings are re-synced to the service (so a model swap is picked up)."""
    profile = _hermes_profile_for_service(service_key, service)
    if not profile:
        return profile  # the default profile (the user's main profile) — already configured
    pdir = _hermes_profile_dir(profile)
    env = _hermes_env()
    created = not (pdir / 'config.yaml').exists()
    if created:
        r = subprocess.run(['hermes', 'profile', 'create', profile, '--no-alias'],
                           capture_output=True, text=True, timeout=60, env=env)
        if r.returncode != 0:
            raise RuntimeError(f'hermes profile create failed: {(r.stdout + r.stderr).strip()[:300]}')
    # Bind the profile to the port a chat client can actually talk to (the shim
    # listener only when the shim is live for this card, else the engine port).
    # Hermes used to hard-wire engine_port + 1000-era assumptions elsewhere; a
    # profile pointed at a dead listener produces a chat that never answers.
    port = _service_api_port(service_key, service)
    api_key = service.get('api_key', '')
    model_id = _service_model_id(service_key, service)
    # For LM Studio: pin the context_length to the service's saved value
    # (LM Studio doesn't report it in /v1/models, so auto-detect falls back
    # to a default). For vLLM/Paiton: 0 = auto-detect from the live server.
    loader_key = service.get('loader') or 'vllm'
    if loader_key == 'lmstudio':
        ctx = service.get('default_params', {}).get('context_length', 0)
        ctx_val = str(ctx) if ctx else '0'
    else:
        ctx_val = '0'
    if api_key:
        _write_profile_env(pdir, 'HERMES_MODEL_API_KEY', api_key)
    settings = [
        ('model.default', model_id),
        ('model.provider', 'custom'),
        ('model.base_url', f'http://127.0.0.1:{port}/v1' if port else ''),
        # Literal: see _ensure_strata_hermes_profile on ${...} refs and stale
        # cached secrets.
        ('model.api_key', api_key),
        ('model.context_length', ctx_val),
    ]
    _apply_profile_settings(profile, pdir, settings, env, force=created)
    if created:
        _apply_vcc_auto(profile)
        _apply_ov_auto(profile)
        _apply_searxng_auto(profile, pdir, env)
    return profile


def _strata_model_id(service_key, service):
    """The model ID Strata serves for this service: live from /v1/models when the
    service is running, else derived from the key (strata_<family>_<model> ->
    <family>-<model>, e.g. strata_inkling_2_mini_sq_15 -> inkling-2-mini-sq-15)."""
    port = service.get('default_params', {}).get('port')
    api_key = service.get('api_key', '')
    if port:
        try:
            req = urllib.request.Request(
                f'http://127.0.0.1:{port}/v1/models',
                headers={'Authorization': f'Bearer {api_key}'}
            )
            with urllib.request.urlopen(req, timeout=3) as r:
                data = json.loads(r.read())
            ids = [m.get('id') for m in data.get('data', []) if m.get('id')]
            if ids:
                return ids[0]
        except Exception:
            pass  # service not running — fall back to the key-derived name
    return service_key[len('strata_'):].replace('_', '-')


def _ensure_strata_hermes_profile(service_key, service):
    """Create + configure a Hermes profile for a Strata service on first use, so the
    chat button can open a Hermes chat bound to this service's model. Idempotent:
    an existing profile is left in place but its model/port settings are re-synced
    to the service on every open — like _ensure_hermes_profile does."""
    profile = _hermes_profile_for_service(service_key, service)
    if not profile:
        return profile
    pdir = _hermes_profile_dir(profile)
    env = _hermes_env()
    created = not (pdir / 'config.yaml').exists()
    if created:
        r = subprocess.run(['hermes', 'profile', 'create', profile, '--no-alias'],
                           capture_output=True, text=True, timeout=60, env=env)
        if r.returncode != 0:
            raise RuntimeError(f'hermes profile create failed: {(r.stdout + r.stderr).strip()[:300]}')
    # No early return for existing profiles: ports drift (a card is re-ported,
    # or the profile predates the shared config tree), and a profile created
    # under one Manager used to freeze its port forever: after the other took
    # over, Hermes chatted to a dead listener, retried into silence, and the
    # chat never answered. The settings block below re-binds base_url/model
    # on every open instead.
    # Health-gated like every other chat client: only hand Hermes the shim
    # listener when the shim is genuinely serving this card (see
    # _service_api_port); otherwise use the engine port itself.
    port = _service_api_port(service_key, service)
    api_key = service.get('api_key', '')
    # The key goes into the profile's .env as well as the config, for anything
    # else that reads the profile (strata monitor, a hand-written ref).
    if api_key:
        _write_profile_env(pdir, 'HERMES_MODEL_API_KEY', api_key)
    # model.api_key is written LITERAL, not as '${HERMES_MODEL_API_KEY}'. Hermes
    # resolves such refs through the profile's cached secret scope, and that
    # snapshot can be older than the file: this machine kept answering with a key
    # from a request dump dated Dec 4 while the .env held the current one, so
    # every chat to the card died with HTTP 401 "missing or wrong API key".
    # The card is the source of truth (its start script bakes that exact key into
    # the container), so hand Hermes the same bytes.
    # NOTE: model.context_length is pinned to 0 (not omitted) — 0 = "use whatever
    # the model reports" (auto-detect from the live /v1/models). A static value
    # would override the detection and go stale whenever the service's context
    # param changes. The fresh-profile template defaults to 245K, so it must be
    # explicitly zeroed.
    settings = [
        ('model.default', _strata_model_id(service_key, service)),
        ('model.provider', 'custom'),
        ('model.base_url', f'http://127.0.0.1:{port}/v1' if port else ''),
        ('model.api_key', api_key),
        ('model.context_length', '0'),
    ]
    _apply_profile_settings(profile, pdir, settings, env, force=created)
    if created:
        _apply_vcc_auto(profile)
        _apply_ov_auto(profile)
        _apply_searxng_auto(profile, pdir, env)
    return profile


def _verify_hermes_key_ref(profile, pdir, api_key, env):
    """Make sure the profile actually sends THIS card's key.

    A ${VAR} ref that resolves to a cached snapshot, or a secret store that kept
    an older key, both look like a wrong key on the model server (HTTP 401, and
    silence in the chat) rather than a setup fault. Ask Hermes what it resolves
    to; if it is not this card's key, put the literal key back.
    """
    try:
        r = subprocess.run(['hermes', '-p', profile, 'config', 'get', '--raw', 'model.api_key'],
                           capture_output=True, text=True, timeout=_HERMES_CLI_T, env=env)
        got = (r.stdout or '').strip()
    except Exception:
        return
    if got == api_key:
        return
    subprocess.run(['hermes', '-p', profile, 'config', 'set', 'model.api_key', api_key],
                   capture_output=True, text=True, timeout=_HERMES_CLI_T, env=env)


def _apply_profile_settings(profile, pdir, settings, env, force=False):
    """Idempotent 'hermes config set' with a ZERO-CLI steady state.

    Every chat-row click used to fire one cold 'hermes config set' per setting
    (5) plus a key verify (1) plus the webapp ticket (1) — seven Python cold
    starts of ~1.35 s each: opening a chat took 10-25 s (measured 2026-12-10).
    Now the profile's config.yaml is parsed in-process (µs) and we shell out
    ONLY for values that actually differ.

    api_key is special: 'hermes config set model.api_key <literal>' does NOT
    write config.yaml (the file keeps its ${HERMES_MODEL_API_KEY} ref) — the
    literal lands in Hermes's secret scope and 'config get --raw' resolves
    THAT. So file comparison can never prove the key is current; instead we
    keep a tiny state file (pdir/'.llm-manager-key') with the hash of the key
    we last SET via CLI. 'force=True' (profile just created, or the hash
    differs) writes the literal and then runs _verify_hermes_key_ref — the
    Dec-4 stale-cached-secret guard still runs exactly when it matters.
    """
    import yaml
    wanted = {k: str(v) for k, v in settings if v}
    api_val = wanted.pop('model.api_key', None)
    try:
        cfg = yaml.safe_load((pdir / 'config.yaml').read_text(encoding='utf-8')) or {}
    except Exception:
        cfg = {}
    changed = []
    for key, val in wanted.items():
        node = cfg
        for part in key.split('.'):
            node = node.get(part) if isinstance(node, dict) else None
        cur = node if isinstance(node, (str, int, float, bool)) else None
        if cur is None or str(cur) != val:
            changed.append((key, val))
    for key, val in changed:
        subprocess.run(['hermes', '-p', profile, 'config', 'set', key, val],
                       capture_output=True, text=True, timeout=_HERMES_CLI_T, env=env)
    if api_val is None:
        return
    key_hash = hashlib.sha256(api_val.encode('utf-8')).hexdigest()
    marker = pdir / '.llm-manager-key'
    try:
        current = (marker.read_text(encoding='utf-8').strip() == key_hash) and not force
    except Exception:
        current = False
    if not current:
        subprocess.run(['hermes', '-p', profile, 'config', 'set', 'model.api_key', api_val],
                       capture_output=True, text=True, timeout=_HERMES_CLI_T, env=env)
        _verify_hermes_key_ref(profile, pdir, api_val, env)
        try:
            marker.write_text(key_hash + '\n', encoding='utf-8')
        except Exception:
            pass


def _svc_cache_avg(service_key):
    """Period-average prefix-cache hit rate for one service: its lifetime
    folded cached/input from the totals ledger (both only count folds from
    polls where the engine reported a cached counter). None when no such
    fold exists yet."""
    if _ledger_owner_is_shell():
        # The shell rewrites totals.json; RAM would be frozen at whatever
        # this process first read, so serve the cache average from disk.
        try:
            with open(TOTALS_STATE_FILE, 'r', encoding='utf-8') as f:
                s = (json.load(f).get('svc') or {}).get(service_key)
        except Exception:
            s = None
    else:
        with TOTALS_LOCK:
            s = (_load_totals().get('svc') or {}).get(service_key)
    if not s:
        return None
    inp = int(s.get('input', 0))
    return round(int(s.get('cached', 0)) / inp * 100, 1) if inp > 0 else None


# ---------------------------------------------------------------------------
# metrics shim — universal throughput capture for backends silent about
# their own metrics (see shim.py). One shim process, enrolled per service;
# cards opt in with metrics_shim: true (default ON for lmstudio/ollama,
# OFF for loaders with native telemetry — vllm/paiton/radiance/strata/
# llama_cpp all report cache buckets natively). Externally-launched engines
# (the LM Studio runtime owns its port) can't be port-swapped: the shim
# listens on port+1000 and clients must route through it — the payload
# carries shim_hint so the gap is visible, not guessed.
SHIM_ADMIN_PORT = 9010
# Wall-clock time of the last shim spawn from this process, so a shim that
# cannot bind (ports still held, or a foreign holder we will not kill) does not
# get respawned once per status poll — each doomed spawn fought the previous
# one for 9010 and the log filled with EADDRINUSE.
_SHIM_LAST_SPAWN = 0.0
# Whether the "Rust shim requested, binary missing" warning was already
# printed (the ensure path runs on boot and on every metrics route).
_SHIM_RUST_WARNED = False
SHIM_LOCK = threading.Lock()


def _shim_enabled_for(service):
    flag = service.get('metrics_shim')
    if flag is None:
        return (service.get('loader') or '') in ('lmstudio', 'ollama')
    return bool(flag)


def _shim_targets():
    out = []
    seen_up = {}   # upstream endpoint -> shim key (cards sharing one engine
                   # port share one listener; stats look up by port)
    used_ports = set()
    for key, svc in SERVICES.items():
        if not _shim_enabled_for(svc):
            continue
        port = int(svc.get('port') or svc.get('default_params', {}).get('port') or 0)
        if not port:
            continue
        up = (svc.get('shim_upstream_host', '127.0.0.1'), port)
        if up in seen_up:
            continue
        public = int(svc.get('shim_port') or port + 1000)
        while public in used_ports:
            public += 1
        used_ports.add(public)
        seen_up[up] = key
        out.append({'key': key, 'public_port': public,
                    'upstream_host': up[0], 'upstream_port': port})
    return out


def _shim_stats():
    try:
        with urllib.request.urlopen(f'http://127.0.0.1:{SHIM_ADMIN_PORT}/stats',
                                    timeout=1.0) as r:
            return json.loads(r.read().decode())
    except Exception:
        return None


# --- Phase C: the same shim, in Rust -----------------------------------------
# crates/manager-shim is a drop-in for shim.py (same shim_config.json, same
# listeners, same /stats, same SIGTERM-then-flush), so the swap is a launch
# decision, not a supervision change: _ensure_shim still spawns it detached,
# reaps stale holders by PORT and restarts it when cards change. That is why
# the flag picks a BINARY instead of turning the shim off — an env var that
# silently left GGUF cards with no metrics would be the worst kind of default.
#   LLM_MANAGER_RUST_SHIM   unset/0    shim.py (default)
#                           1          find the shipped Rust binary, fall back
#                                      to shim.py if it is not there
#                           external   someone else runs `manager shim`
#                                      (systemd/launcher): we only write the
#                                      targets file and never touch the ports
#                           <path>     run exactly this binary
RUST_SHIM_BIN_ENV = 'MANAGER_BIN'


def _rust_shim_candidates():
    """Where a shipped Rust `manager` binary can be, in precedence order.
    Mirrors the packaging paths: AppImage payload (runtime/manager/manager),
    an installed tree (install root holds manager.exe on Windows), a dev
    checkout (target/release/)."""
    exe = 'manager.exe' if os.name == 'nt' else 'manager'
    shim_exe = 'manager-shim.exe' if os.name == 'nt' else 'manager-shim'
    home = os.path.expanduser('~')
    state = (os.environ.get('LLM_MANAGER_STATE_DIR')
             or os.path.join(home, '.local', 'share', 'llm-manager'))
    cands = [os.environ.get(RUST_SHIM_BIN_ENV),
             os.path.join(state, 'runtime', 'manager', exe),
             str(REPO_DIR / 'runtime' / 'manager' / exe),
             str(REPO_DIR / 'target' / 'release' / exe),
             str(REPO_DIR / 'target' / 'release' / shim_exe),
             str(REPO_DIR / exe)]
    cands += [p for p in (shutil.which('manager'), shutil.which('manager-shim')) if p]
    return cands


def _rust_shim_mode():
    """(mode, binary): 'off' | 'external' | 'binary' | 'missing'."""
    val = (os.environ.get('LLM_MANAGER_RUST_SHIM') or '').strip()
    if not val or val == '0':
        return 'off', None
    if val == 'external':
        return 'external', None
    if val == '1':
        for cand in _rust_shim_candidates():
            if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
                return 'binary', cand
        return 'missing', None
    val = os.path.expanduser(val)
    return ('binary', val) if (os.path.isfile(val) and os.access(val, os.X_OK)) else ('missing', val)


def _shim_spawn_argv(cfg_path, pid_path):
    """argv for the shim process — the Rust binary when the swap resolved to
    one, shim.py otherwise. Same CLI both sides (shim_selftest proves it)."""
    mode, binary = _rust_shim_mode()
    if mode == 'binary':
        return [binary, 'shim', '--config', str(cfg_path),
                '--admin', str(SHIM_ADMIN_PORT), '--pidfile', str(pid_path)]
    return [sys.executable, str(REPO_DIR / 'shim.py'), '--config', str(cfg_path),
            '--admin', str(SHIM_ADMIN_PORT), '--pidfile', str(pid_path)]


def _is_shim_cmdline(cmd):
    """Does this command line belong to a metrics shim (so its ports may be
    reaped / adopted)? Matches `python shim.py ...` and the Rust
    `manager shim ...` / `manager-shim ...`. It must NEVER match the Rust
    shell — `manager shell` owns the dashboard port and killing it would take
    the UI down — and never an engine that legitimately owns its port."""
    parts = [str(c) for c in cmd]
    if any('shim.py' in p for p in parts):
        return True
    for i, part in enumerate(parts):
        base = os.path.basename(part).lower()
        if base in ('manager-shim', 'manager-shim.exe'):
            return True
        if base in ('manager', 'manager.exe'):
            return any(a == 'shim' for a in parts[i + 1:])
    return False


def _ensure_shim():
    """(Re)start the shim so it matches current card config. Boot + lazy."""
    global _SHIM_LAST_SPAWN
    if os.environ.get('LLM_MANAGER_NO_SHIM'):
        # Second-instance guard: _ensure_shim reaps by PORT and rewrites
        # config/shim_config.json, so a backend started on a spare port (smoke
        # test, dev run, CI) would SIGTERM the shim the LIVE backend owns and
        # repoint chat clients at its own upstreams. Opt out with
        # LLM_MANAGER_NO_SHIM=1 when running another instance.
        return
    with SHIM_LOCK:
        mode, rust_bin = _rust_shim_mode()
        if mode == 'external':
            # Someone outside this process (a systemd unit, the Windows
            # launcher) runs `manager shim`. Keep writing the targets file so
            # card changes reach it, but never spawn anything or reap the
            # ports that shim owns.
            targets = _shim_targets()
            if targets:
                cfg_path = CONFIG_DIR / 'shim_config.json'
                cfg_path.parent.mkdir(parents=True, exist_ok=True)
                cfg_path.write_text(json.dumps(targets))
            return
        if mode == 'missing':
            # The swap was asked for but the binary is not in any shipped
            # place. Fail toward the card still having numbers: log it loudly
            # once and stay on shim.py instead of going dark. (Once, because
            # _ensure_shim runs on boot AND inline on every metrics route.)
            global _SHIM_RUST_WARNED
            if not _SHIM_RUST_WARNED:
                _SHIM_RUST_WARNED = True
                print(f'[shim] LLM_MANAGER_RUST_SHIM is set but no Rust binary '
                      f'was found{f" (looked for {rust_bin})" if rust_bin else ""}'
                      f' — staying on shim.py', flush=True)
        targets = _shim_targets()
        pid = None
        pid_path = REPO_DIR / 'shim.pid'
        try:
            pid = int(pid_path.read_text().strip())
        except Exception:
            pass
        alive = _shim_stats()
        if targets:
            cfg_path = CONFIG_DIR / 'shim_config.json'
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            cfg_path.write_text(json.dumps(targets))
            want = {t['key'] for t in targets}
            if alive is None or set(alive) != want:
                if alive is None and time.time() - _SHIM_LAST_SPAWN < 6.0:
                    # We just spawned one and it is not answering /stats yet.
                    # Retrying on the next poll instead of hammering: each
                    # extra spawn fights the previous one for 9010 and logs
                    # EADDRINUSE, and a shim that could not bind now (Dec 7:
                    # 46987 + 9010 were held by the shim from before the
                    # reboot) cannot bind on attempt two either.
                    return
                if pid:
                    try:
                        os.kill(pid, pc.SIG_TERM)
                        for _ in range(12):
                            time.sleep(0.25)
                            if not pc.pid_alive(pid):
                                break
                        else:
                            os.kill(pid, pc.SIG_KILL)
                            time.sleep(0.3)
                    except Exception:
                        pass
                # The pidfile only ever names the LAST shim the manager
                # started, so it cannot find a shim that outlived a backend
                # restart — they are spawned detached (pc.detached_kwargs():
                # its own session on POSIX, its own process group with a hidden
                # console on Windows), so a unit stop leaves them running (the
                # journal says exactly that:
                # "Unit process 1127 (python) remains running after unit
                # stopped"). Such a shim keeps the admin port and the public
                # listeners, and every newer shim then dies with EADDRINUSE
                # (twice in ~/logs/metrics_shim.log) while chat clients stay
                # pointed at the old one and its dead upstream. Reap by PORT,
                # not by pidfile: kill whatever is LISTENing on the ports this
                # shim needs — but only processes that are themselves shim.py,
                # never an engine that legitimately owns its port.
                for p in [SHIM_ADMIN_PORT] + [t['public_port'] for t in targets]:
                    for holder in _port_holder_pids(p):
                        if holder == pid:
                            continue
                        try:
                            cmd = psutil.Process(holder).cmdline()
                        except Exception:
                            continue
                        if not _is_shim_cmdline(cmd):
                            continue
                        try:
                            os.kill(holder, signal.SIGTERM)
                        except Exception:
                            pass
                time.sleep(0.6)
                _SHIM_LAST_SPAWN = time.time()
                log = os.path.expanduser('~/logs/metrics_shim.log')
                os.makedirs(os.path.dirname(log), exist_ok=True)
                try:
                    subprocess.Popen(
                        _shim_spawn_argv(cfg_path, REPO_DIR / 'shim.pid'),
                        stdout=open(log, 'a'), stderr=subprocess.STDOUT,
                        **pc.detached_kwargs())
                except Exception as e:
                    # The metrics routes call this inline (ollama and lmstudio
                    # cards), and the boot thread calls it unsupervised. Neither
                    # should turn a spawn problem into a 500 or a traceback: the
                    # card just falls back to the engine's own numbers.
                    print(f'[shim] could not start the metrics shim: {e}', flush=True)
                    return
                for _ in range(20):
                    if _shim_stats() is not None:
                        break
                    time.sleep(0.25)
            else:
                # /stats says the shim is exactly right for the current cards.
                # But is it OURS? Today shim.pid contained 1127 — a process
                # that had been dead for days — while a shim from before the
                # reboot answered on 9010 and owned 46987. Every other path
                # (Stop, restart, the reap above) finds the shim through that
                # file, so a stale file means the real holder can never be
                # killed and no future spawn can get its ports. Re-adopt it:
                # write the pid of whoever is actually listening.
                tracked = False
                if pid:
                    tracked = pc.pid_alive(pid)
                if not tracked:
                    for holder in _port_holder_pids(SHIM_ADMIN_PORT):
                        try:
                            cmd = psutil.Process(holder).cmdline()
                        except Exception:
                            continue
                        if _is_shim_cmdline(cmd):
                            try:
                                pid_path.write_text(str(holder))
                                print(f'shim: pidfile was stale ({pid}), re-adopted the '
                                      f'shim holding {SHIM_ADMIN_PORT} ({holder})', flush=True)
                            except Exception:
                                pass
                            break
        elif pid and alive is not None:
            try:
                os.kill(pid, signal.SIGTERM)
            except Exception:
                pass


def _shim_stats_for(service_key):
    stats = _shim_stats()
    if not stats:
        return None
    if service_key in stats:
        return stats[service_key]
    # Cards sharing one engine port share one shim listener — find it by
    # upstream port instead of by owning key.
    svc = SERVICES.get(service_key) or {}
    port = int(svc.get('port') or svc.get('default_params', {}).get('port') or 0)
    for st in stats.values():
        if (st.get('shim') or {}).get('upstream') == str(port):
            return st
    return None


def _service_api_port(service_key, service):
    """The port a chat client (web chat, OpenClaw, Agent Canvas, OpenCode)
    should be pointed at: the metrics shim's listener when the shim is
    genuinely serving this card, otherwise the engine port itself.

    The previous test everywhere was "is something listening on engine_port +
    1000", which is not safe. The shim is spawned detached
    (pc.detached_kwargs() — its own session on POSIX, its own process group
    with a hidden console on Windows) and was only ever killed by the pid written in
    shim.pid, so one can outlive a manager restart and keep holding 46987 +
    9010 while the engine behind it is gone — and a shim whose bind failed used
    to sit there doing nothing. Handing that port to a chat client produces a
    connection that answers with *nothing*: no error the user can act on, just
    silence, while every card still looks healthy. So both ends have to be up
    before the shim is used: the shim's own /stats must list this card, its
    listener must actually be bound, and the engine port behind it must be
    answering. (Dec 7: chat through 46987 never answered while llmster on
    45987 had no model loaded at all.)"""
    port = int(service.get('default_params', {}).get('port')
               or service.get('port') or 8000)
    if not _shim_enabled_for(service):
        return port
    st = _shim_stats_for(service_key)
    if not st:
        return port          # nothing answering /stats: nothing to proxy through
    shim_port = int((st.get('shim') or {}).get('public_port') or 0)
    if not shim_port:
        shim_port = int(service.get('metrics_shim_port')
                        or service.get('shim_port') or (port + 1000))
    if not _port_listening(shim_port) or not _port_listening(port):
        return port
    return shim_port


_MODEL_COUNT_CACHE = {}   # port -> (monotonic_ts, count)


def _engine_model_count(port, api_key=''):
    """How many models the OpenAI server on `port` currently serves, or None
    when it did not answer. A live engine process is not a loaded model: LM
    Studio keeps llmster/llama-server up after a failed load ('unable to
    allocate ROCm0 buffer', 'Model not found'), and the card then reads green
    while /v1/models comes back empty and every chat request gets nothing.
    (Dec 7: three cards failed their load this way after a reboot and all
    looked 'running'.)

    Cached per port for a few seconds: the status poller runs over every
    running card, and a busy engine can take its time answering — the dashboard
    must not pay a 2 s timeout per card every cycle just to learn something
    that changes once per model load."""
    hit = _MODEL_COUNT_CACHE.get(port)
    if hit is not None and time.monotonic() - hit[0] < 4.0:
        return hit[1]
    count = None
    try:
        req = urllib.request.Request(f'http://127.0.0.1:{port}/v1/models')
        if api_key:
            req.add_header('Authorization', f'Bearer {api_key}')
        with urllib.request.urlopen(req, timeout=2) as r:
            data = json.loads(r.read().decode())
        models = data.get('data')
        count = len(models) if isinstance(models, list) else 0
    except Exception:
        count = None
    _MODEL_COUNT_CACHE[port] = (time.monotonic(), count)
    return count


def _merge_shim(payload, st, timings=False):
    """Overlay shim-measured stats on a loader's metrics payload. Only keys
    the shim actually observed are copied. With timings=False the loader's
    own tok/s/TTFT stay primary (lmstudio); with timings=True the shim fills
    them only where the loader is silent."""
    keys = ['prompt_tokens', 'generation_tokens', 'total_requests',
            'cache_hit_pct', 'cache_hit_avg_pct', 'cache_read',
            'prefill_avg', 'prefill_min', 'prefill_max']
    if timings:
        keys += ['ttft_min_s', 'ttft_avg_s', 'ttft_max_s']
    for k in keys:
        if st.get(k) is not None:
            payload[k] = st[k]
    if st.get('prefill_last') is not None \
            and payload.get('live_prefill') in (None, 0):
        payload['live_prefill'] = st['prefill_last']
    if timings:
        for k in ('live_tokens_per_sec', 'avg_tokens_per_sec'):
            if st.get(k) is not None and payload.get(k) in (None, 0):
                payload[k] = st[k]
    elif st.get('avg_tokens_per_sec') is not None \
            and 'avg_tokens_per_sec' not in payload:
        payload['avg_tokens_per_sec'] = st['avg_tokens_per_sec']
    payload['sources'] = st.get('sources') or {}


@app.route('/api/service/<service_key>/shim', methods=['POST'])
def set_service_shim(service_key):
    """Throughput-card toggle: enrol/withdraw a service from the metrics
    shim. Persists to the service config and restarts the shim so listeners
    match. Cards sharing an engine port share one listener — the toggle
    applies to the clicked card's flag; the listener stays up if ANY card on
    that port is enabled."""
    if service_key not in SERVICES:
        return jsonify({'success': False, 'message': 'unknown service'}), 404
    data = request.get_json(silent=True) or {}
    on = bool(data.get('on'))
    SERVICES[service_key]['metrics_shim'] = on
    save_services_config()
    try:
        _ensure_shim()
    except Exception:
        pass
    return jsonify({'success': True, 'on': on})


@app.route('/api/shim/ensure-from-shell', methods=['POST'])
def ensure_shim_from_shell():
    """Q.13: the Rust shell answers the throughput card's shim toggle now, but
    the shim PROCESS stays here — _ensure_shim reaps the listener by PORT,
    writes config/shim_config.json, debounces spawns by 6 s and honours
    LLM_MANAGER_NO_SHIM / LLM_MANAGER_RUST_SHIM=external, all of which decide
    about another process's ports. So the shell writes the card flag and rings
    this bell. Loopback only, same rule as /api/alerts/raise."""
    if request.remote_addr not in ('127.0.0.1', '::1'):
        return jsonify({'success': False, 'message': 'loopback only'}), 403
    try:
        _ensure_shim()
    except Exception:
        pass
    return jsonify({'success': True})


@app.route('/api/service/<service_key>/metrics')
def get_service_metrics(service_key):
    """Unified live stats for any service — dispatches on the service's loader.

    vllm/paiton/radiance -> rich throughput; ollama/lmstudio -> loaded models +
    VRAM; llama_cpp -> throughput from its service log (per-request timing).
    """
    if service_key not in SERVICES:
        return jsonify({'success': False, 'message': 'Service not found'}), 404
    service = SERVICES[service_key]
    loader_key = service.get('loader') or 'vllm'
    status = check_service_status(service_key)
    if not status or status.get('status') != 'running':
        return jsonify({'success': False, 'message': 'Service is not running', 'loader': loader_key})
    try:
        if loader_key in ('vllm', 'paiton', 'radiance'):
            payload, err = _vllm_metrics_payload(service_key, auth_key=service.get('api_key'))
            if err:
                return jsonify({'success': False, 'message': err, 'loader': loader_key})
            _accumulate_tokens(service_key,
                               int(payload.get('prompt_tokens') or 0),
                               int(payload.get('generation_tokens') or 0),
                               payload.get('cached'))
            payload['cache_hit_avg_pct'] = _svc_cache_avg(service_key)
            payload['cache_reported'] = True
            return jsonify({'success': True, 'loader': loader_key, **payload})
        if loader_key == 'strata':
            payload = _strata_metrics(service_key, service)
            _accumulate_tokens(service_key,
                               int(payload.get('prompt_tokens') or 0),
                               int(payload.get('generation_tokens') or 0),
                               payload.get('cached'))
            payload['cache_hit_avg_pct'] = _svc_cache_avg(service_key)
            payload['cache_reported'] = True
            return jsonify({'success': True, **payload})
        if loader_key == 'ollama':
            port = service.get('default_params', {}).get('port', 11434)
            payload = dict(_ollama_metrics(port))
            st = _shim_stats_for(service_key)
            if st is None and _shim_enabled_for(service):
                _ensure_shim()
                st = _shim_stats_for(service_key)
            if st:
                _merge_shim(payload, st, timings=True)
                payload['cache_reported'] = bool(st.get('cache_reported'))
            else:
                payload['cache_reported'] = False
            payload['shim_on'] = _shim_enabled_for(service)
            return jsonify({'success': True, **payload})
        if loader_key == 'lmstudio':
            payload = _lmstudio_metrics(service)
            # Shim overlay: LM Studio's own collector already measures
            # tok/s and TTFT; the shim adds what LM Studio never reports —
            # token totals and cache buckets (only when the engine's own
            # usage names them — silent means labeled, never averaged in).
            shim = _shim_stats_for(service_key)
            if shim is None:
                _ensure_shim()
                shim = _shim_stats_for(service_key)
            if shim:
                _merge_shim(payload, shim)
                payload['cache_reported'] = bool(shim.get('cache_reported'))
            else:
                payload['cache_reported'] = False
            pub = int(service.get('shim_port')
                      or (int(service.get('port')
                              or service.get('default_params', {}).get('port')
                              or 45987) + 1000))
            payload['shim_hint'] = (f'route client traffic through '
                                    f':{pub} for shim capture')
            payload['shim_on'] = _shim_enabled_for(service)
            return jsonify({'success': True, **payload})
        if loader_key == 'llama_cpp':
            return jsonify({'success': True, **_llama_cpp_metrics(service_key, service)})
        return jsonify({'success': True, 'loader': loader_key,
                        'detail': f'No live metrics for loader {loader_key}'})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e), 'loader': loader_key})

# ---------------------------------------------------------------------------
# Per-service power / energy accounting (watt-hours for the current session)
# Watts = sum of the live power draw of the service's GPUs (up to 4 cards),
# split N ways on a card shared with N-1 other RUNNING manager services —
# the whole card's draw belongs to them together, not to each one, so two
# models on one card must not report the card's watts twice.
# Watt-hours are integrated on every poll: the gap since the last sample is
# counted at the current draw (an estimate, so a closed dashboard or a backend
# restart doesn't lose time). The session resets when the service restarts
# (detected via uptime_seconds < elapsed time since session start).
# ---------------------------------------------------------------------------
import threading
POWER_STATE_FILE = CONFIG_DIR / 'power_usage.json'
POWER_LOCK = threading.Lock()

# Running manager services per card, for splitting shared-card power.
# Recomputed at most every 30s: start/stop is rare compared to the 2s poll,
# so the lag is invisible (a just-started service counts its card whole for
# up to 30s, then the split kicks in — bounded and self-correcting).
_CARD_SHARES = {'ts': 0.0, 'shares': {}}

def _card_share_counts(max_age=30.0):
    """{card: number of distinct running manager services using it}.

    Deduped by PID: two service cards can share one process_pattern (e.g. the
    llama.cpp and LM Studio IQ3 cards both match 'llama-server ... IQ3_XXS'),
    and one physical process must count once, not once per card claiming it.
    """
    now = time.time()
    if now - _CARD_SHARES['ts'] > max_age:
        shares = {}
        seen_pids = set()
        for key, service in SERVICES.items():
            if not service:
                continue
            try:
                sgpus = {int(g) for g in (service.get('default_params') or {}).get('gpus') or []}
            except (TypeError, ValueError):
                continue
            if not sgpus:
                continue
            st = check_service_status(key) or {}
            if st.get('status') != 'running':
                continue
            pid = st.get('pid')
            if pid:
                if pid in seen_pids:
                    continue
                seen_pids.add(pid)
            for g in sgpus:
                shares[g] = shares.get(g, 0) + 1
        _CARD_SHARES['ts'] = now
        _CARD_SHARES['shares'] = shares
    return _CARD_SHARES['shares']

# ---------------------------------------------------------------------------
# CPU package power (RAPL) — shown next to the GPU draw on the power row.
# Unlike GPUs the machine has ONE CPU package, so its watts are measured
# system-wide; the service's slice is an ESTIMATE: package_watts ×
# (service cores / machine-busy cores) over the poll gap — the same
# N-way-split philosophy as a card shared between running services.
# Needs the RAPL energy counter readable by users (one-time setup:
# scripts/enable_cpu_power.sh installs a udev rule); degrades gracefully
# to GPU-only when it isn't. energy_uj wraps at max_energy_range_uj, so
# the delta is taken modulo the range.
# ---------------------------------------------------------------------------
CPU_POWER_STATE: dict = {'ts': None, 'uj': None, 'watts': None, 'note': None}
DOCKER_CPU_CACHE: dict = {'ts': 0.0, 'cpus': {}, 'ok': False}
PROC_STAT_CACHE: dict = {'ts': None, 'busy_jiffies': None}


def _rapl_package_zone():
    """Powercap zone for the whole CPU package, whichever driver made it.
    Intel AND AMD both expose zones as 'intel-rapl:N' (AMD's kernel driver
    keeps that naming), but match on each zone's 'name' attribute so any
    powercap driver works. Multi-socket boards: package-0 = socket 0.
    Sub-zones ('core', 'dram', ...) never match 'package-0'."""
    base = Path('/sys/class/powercap')
    try:
        zones = sorted(d for d in base.iterdir() if (d / 'name').exists())
    except OSError:
        return None
    for d in zones:
        try:
            if (d / 'name').read_text().strip() == 'package-0':
                return d
        except OSError:
            continue
    return None


def _read_cpu_package_watts():
    """System-wide CPU package watts from RAPL (energy_uj delta).
    Returns (watts|None, note|None). First poll seeds the baseline."""
    st = CPU_POWER_STATE
    now = time.time()
    rapl = _rapl_package_zone()
    if rapl is None:
        st.update(watts=None, note='no-rapl')
        return None, 'no-rapl'
    try:
        uj = int((rapl / 'energy_uj').read_text().strip())
        mx = int((rapl / 'max_energy_range_uj').read_text().strip())
    except FileNotFoundError:
        st.update(watts=None, note='no-rapl')
        return None, 'no-rapl'
    except PermissionError:
        st.update(watts=None, note='unreadable')
        return None, 'unreadable'
    except Exception as e:
        st.update(watts=None, note=str(e))
        return None, str(e)
    watts = None
    if st['ts'] is not None and now > st['ts'] and mx > 0:
        d = (uj - st['uj']) % mx
        w = d / (now - st['ts']) / 1e6
        if 0.0 <= w <= 600.0:  # implausible = bad wrap/clock jump -> drop
            watts = round(w, 1)
    st.update(ts=now, uj=uj, watts=watts, note=None)
    return watts, None


def _cpu_busy_cores(max_age=2.0):
    """Cores the whole machine is busy on (cores = 100% CPU on one core),
    from /proc/stat deltas. None until a baseline exists."""
    try:
        with open('/proc/stat') as f:
            vals = [int(x) for x in f.readline().split()[1:]]
        busy = sum(vals) - vals[3] - (vals[4] if len(vals) > 4 else 0)  # minus idle+iowait
    except Exception:
        return None
    now = time.time()
    st = PROC_STAT_CACHE
    cores = None
    if st['busy_jiffies'] is not None and now > st['ts']:
        cores = max(0.05, (busy - st['busy_jiffies']) / (now - st['ts']) / 100.0)
    st['ts'], st['busy_jiffies'] = now, busy
    return cores


def _docker_cpu_cores(container, max_age=5.0):
    """CPU cores used by one docker container, from one cached
    `docker stats --no-stream` pass (all containers in a single call).
    5s staleness is invisible for its only job — estimating a service's
    share of CPU package watts over the 5s power-integration gap."""
    if not container:
        return None
    now = time.time()
    st = DOCKER_CPU_CACHE
    if now - st['ts'] > max_age:
        try:
            out = subprocess.run(
                ['docker', 'stats', '--no-stream', '--format', '{{.Name}}\t{{.CPUPerc}}'],
                capture_output=True, text=True, timeout=6).stdout
            cpus = {}
            for ln in out.splitlines():
                name, _, perc = ln.partition('\t')
                try:
                    cpus[name.strip()] = float(perc.strip().rstrip('%')) / 100.0
                except ValueError:
                    pass
            st['cpus'] = cpus
            st['ok'] = True
        except Exception:
            pass  # keep the previous snapshot, refresh next poll
        st['ts'] = now
    return st['cpus'].get(container)


_PROC_CPU_CACHE: dict = {}  # pattern -> {'ts': float, 'jiffies': int}


def _proc_cpu_cores(pattern):
    """CPU cores used by host processes matching pattern — for non-container
    services (LM Studio, llama.cpp) whose draw docker stats can't see. Sums
    utime+stime deltas of /proc/<pid>/stat between polls, converted to cores
    (100 jiffies = 1 core-second). None until a delta exists."""
    if not pattern:
        return None
    try:
        rx = pc.process_regex(pattern)
    except re.error:
        return None
    me = os.getpid()
    jiffies = 0
    found = False
    for pid, cmd in _proc_snapshot():
        if pid == me or not rx.search(cmd):
            continue
        found = True
        try:
            with open(f'/proc/{pid}/stat') as f:
                rest = f.read().rsplit(')', 1)[1].split()
            jiffies += int(rest[11]) + int(rest[12])  # utime + stime
        except (OSError, ValueError, IndexError):
            continue
    if not found:
        _PROC_CPU_CACHE.pop(pattern, None)
        return None
    now = time.time()
    st = _PROC_CPU_CACHE.get(pattern)
    _PROC_CPU_CACHE[pattern] = {'ts': now, 'jiffies': jiffies}
    if st and now > st['ts']:
        d = jiffies - st['jiffies']
        if d >= 0:
            return max(0.05, d / 100.0 / (now - st['ts']))
    return None


def _load_power_state():
    if POWER_STATE_FILE.exists():
        try:
            with open(POWER_STATE_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            return {}
    return {}

def _save_power_state(state):
    try:
        with open(POWER_STATE_FILE, 'w', encoding='utf-8') as f:
            json.dump(state, f, indent=2)
    except Exception as e:
        print(f"Failed to save power state: {e}")

def get_service_power(service_key):
    service = SERVICES.get(service_key)
    if not service:
        return None
    try:
        gpus = [int(g) for g in (service.get('default_params') or {}).get('gpus') or []]
    except (TypeError, ValueError):
        gpus = []
    status = check_service_status(service_key) or {}
    running = status.get('status') == 'running'
    now = time.time()
    gpu_info = get_gpu_info()
    shares = _card_share_counts()
    per_gpu = []
    for g in gpu_info:
        if g['index'] in gpus:
            # A card shared with N running manager services counts its draw
            # N ways, not once per service (that double-counted power,
            # session Wh and the persistent energy total).
            n = max(1, shares.get(g['index'], 1))
            draw = 0.0 if not running else g.get('power_draw', 0)
            per_gpu.append({
                'index': g['index'],
                'name': g['name'],
                'watts': draw / n,
                'shared': n > 1,
                'share': n,
            })
    gpu_watts = sum(p['watts'] for p in per_gpu)
    # CPU package power (RAPL): the package's whole-machine draw is
    # measured; the service's slice is estimated from its share of the
    # CPU time actually being spent (containers via docker stats; host
    # processes like LM Studio/llama.cpp via /proc jiffies deltas on their
    # process_pattern; services with neither get no slice). Session Wh and
    # the energy totals now charge GPU + CPU slice together.
    cpu_pkg, cpu_note = _read_cpu_package_watts()
    cpu_share = None
    if running and cpu_pkg is not None:
        cores_used = _docker_cpu_cores(service.get('container_name'))
        if cores_used is None:
            cores_used = _proc_cpu_cores(service.get('process_pattern'))
        busy = _cpu_busy_cores()
        if cores_used is not None and busy:
            cpu_share = round(cpu_pkg * min(1.0, cores_used / busy), 1)
    watts = gpu_watts + (cpu_share or 0.0)
    with POWER_LOCK:
        state = _load_power_state().get(service_key)
        # With the shell owning power_usage.json there is no session to
        # integrate here: report the shell's on-disk state as-is.
        if running and not _ledger_owner_is_shell():
            uptime = status.get('uptime_seconds')
            # Service restarted since the last sample (uptime shorter than the
            # recorded session) -> bank that session's active time, then start
            # a fresh session.
            if state and uptime is not None and uptime < now - state.get('session_start_ts', now):
                # Carry the cumulative total forward: banked_secs is the
                # service's lifetime active time across all past sessions.
                carried_banked = state.get('banked_secs', 0.0) + state.get('live_secs', 0.0)
                state = None
            else:
                carried_banked = 0.0
            if not state:
                state = {'wh': 0.0, 'last_ts': now, 'session_start_ts': now,
                         'live_secs': 0.0, 'banked_secs': carried_banked}
            else:
                gap = max(0.0, now - state['last_ts'])
                state['wh'] += watts * gap / 3600.0
                # WORK time for this session: the same gap integration as Wh,
                # but charged only when the service was actually generating —
                # requests in flight at this sample or the previous one, or
                # tokens completed in between (_note_work, from the 5 s
                # poller). Idle running time adds nothing, so the totals
                # "in use" figure means working time, not uptime (the service
                # card's Uptime counter still shows plain uptime).
                worked = (state.get('last_running', 0) or state.get('last_delta', 0)
                          or state.get('prev_running', 0))
                if worked:
                    state['live_secs'] = state.get('live_secs', 0.0) + gap
                state['prev_running'] = state.get('last_running', 0)
                state['last_running'] = 0
                state['last_delta'] = 0
                state['last_ts'] = now
            _save_power_state({**_load_power_state(), service_key: state})
        result_state = state
    _accumulate_energy(service_key, watts)
    return {
        'success': True,
        'running': running,
        'gpus': gpus,
        'per_gpu': per_gpu,
        'watts': watts,
        'gpu_watts': round(gpu_watts, 1),
        # CPU: package watts measured (needs scripts/enable_cpu_power.sh),
        # cpu_watts is THIS service's estimated slice of it.
        'cpu_watts': cpu_share,
        'cpu_pkg_watts': cpu_pkg,
        'cpu_note': cpu_note,
        # The kernel restricts energy_uj to root (CVE-2020-8694 / PLATYPUS).
        # When the counter exists but is locked, hand the UI the one-time
        # command behind the card's "Enable CPU power" button.
        'cpu_setup_cmd': (str(REPO_DIR / 'scripts' / 'enable_cpu_power.sh')
                          if cpu_note == 'unreadable' else None),
        'watt_hours': (result_state or {}).get('wh', 0.0),
        'session_start_ts': (result_state or {}).get('session_start_ts'),
        'uptime_seconds': status.get('uptime_seconds'),
        # This session's work-gated generation time (the totals card's
        # "Generation time", per-service): seconds the engine was actually
        # generating since the session started, not plain uptime.
        'gen_secs': (result_state or {}).get('live_secs', 0.0),
    }

@app.route('/api/service/<service_key>/power')
def get_service_power_endpoint(service_key):
    if service_key not in SERVICES:
        return jsonify({'success': False, 'message': 'Service not found'}), 404
    try:
        return jsonify(get_service_power(service_key))
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})

# ---------------------------------------------------------------------------
# Cumulative generation ledger: tokens + energy since the manager's first
# run on this host. Poll-driven, like the power card: every time a service's
# metrics or power endpoint is polled, the delta since the last sample is
# folded into the persistent totals (config/totals.json). Engine counters
# reset to 0 on a service restart -> a negative delta re-baselines instead
# of subtracting, so totals only ever grow. First sighting of a service
# baselines WITHOUT counting: its counters cover a window we did not
# observe, and under-counting is cheaper than double-counting.
# ---------------------------------------------------------------------------
TOTALS_STATE_FILE = CONFIG_DIR / 'totals.json'
TOTALS_LOCK = threading.Lock()
_LOGS_DIR = Path.home() / 'logs'

# The ledger lives in RAM for the process lifetime: disk is read exactly
# once (first call) and then only written, never read back. The 5-s poller
# mutates RAM constantly; disk flushes at most once every TOTALS_FLUSH_EVERY
# seconds and always on shutdown (SIGTERM/SIGINT handler + atexit). A hard
# crash without a clean stop loses at most one flush interval — and only
# tokens the engine also (re)started inside that window, because the disk
# baseline is BEHIND RAM: on reload the next delta re-diffs from the older
# baseline and banks exactly the missed amount (never double-counts).
# First mutation after a process start flushes immediately (LAST_FLUSH=0),
# so a crash within the first 5 minutes still loses nothing.
TOTALS_RAM = None          # in-RAM ledger
TOTALS_DIRTY = False       # RAM has changes since the last disk write
TOTALS_LAST_FLUSH = 0.0    # wall time of the last disk write
TOTALS_FLUSH_EVERY = 300   # seconds between disk writes (5 min)
# Ledger ownership (Rust shell port, phase F): with MANAGER_LEDGER_OWNER=shell
# the Rust shell on :3000 owns totals.json AND power_usage.json — it runs the
# 5 s sampling loop, writes both ledgers, and answers the totals routes. This
# backend then acts as data source only: the compute routes (metrics, power)
# still answer for it, but every ledger WRITE below is skipped so exactly one
# process ever writes those files. Unset/anything else = today's behaviour.
# The flag is read from security.env (both units load it via EnvironmentFile=);
# flipping it requires restarting the backend unit so in-RAM state matches.

def _ledger_owner_is_shell():
    return (os.environ.get('MANAGER_LEDGER_OWNER') or '').strip().lower() == 'shell'

# Peer discovery/pairing ownership (Rust shell port, phase P): with
# MANAGER_PEERS_OWNER=shell the Rust shell runs the peers module — it owns
# config/peers.json, the outbound probe loop and mDNS — so this backend must
# not also poll or write that store. The SERVING side (/api/peer/hello,
# /api/peer/services) deliberately stays here: inbound probes arrive on the
# API port directly, and they answer from this process's live identity +
# service rows, which no shell could know better than we can. instance.id is
# the one shared file; both sides respect an existing line, so the identity
# cannot fork. Unset/anything else = today's behaviour (Windows, no-flag
# Linux: this module keeps doing everything).
def _peers_owner_is_shell():
    return (os.environ.get('MANAGER_PEERS_OWNER') or '').strip().lower() == 'shell'


# MANAGER_OPENVIKING_OWNER=shell (phase G.4): the Rust shell owns the OpenViking
# cluster — it answers the toggle/mode/autostart routes, runs the manager-mode
# children (and adopts them from the pid file across its own restarts), and
# supervises them with the five-per-half-hour cap. This backend then stands
# both of its hands off: the watchdog loop skips openviking_supervise() and the
# atexit handler does not stop the children (they belong to the shell's
# lifetime now). Unset/anything else = today's behaviour, unchanged.
def _openviking_owner_is_shell():
    return (os.environ.get('MANAGER_OPENVIKING_OWNER') or '').strip().lower() == 'shell'
# ComfyUI history diffing (_comfyui_track_history): scan the newest N
# prompts per cycle; cap the persisted seen-id set (oldest dropped first).
COMFYUI_HISTORY_MAX_ITEMS = 200
COMFYUI_SEEN_CAP = 4096

def _seed_install_date():
    """The manager's first footprint on this host: the oldest file in ~/logs
    (created when it first ran a model), else now. Persisted on first write
    and never changed after."""
    try:
        oldest = None
        for p in _LOGS_DIR.iterdir():
            if p.is_file():
                mt = p.stat().st_mtime
                if oldest is None or mt < oldest:
                    oldest = mt
        if oldest is not None:
            return datetime.fromtimestamp(oldest).isoformat(timespec='seconds')
    except OSError:
        pass
    return datetime.now().isoformat(timespec='seconds')

def _load_totals():
    """The ledger, kept in RAM for the process lifetime: disk is read exactly
    once (first call), then RAM is the single source of truth. MUST be called
    with TOTALS_LOCK held (all callers do)."""
    global TOTALS_RAM
    if TOTALS_RAM is None:
        if TOTALS_STATE_FILE.exists():
            try:
                with open(TOTALS_STATE_FILE, 'r', encoding='utf-8') as f:
                    TOTALS_RAM = json.load(f)
            except Exception:
                TOTALS_RAM = None
        if TOTALS_RAM is None:
            TOTALS_RAM = {
                'install_date': _seed_install_date(),
                'totals': {'input': 0, 'output': 0, 'wh': 0.0},
                'baselines': {},
                'last_updated': None,
            }
    # Backfill the ComfyUI media counters for ledgers written before they
    # existed (empty seen set + baselined=False = first scan baselines).
    TOTALS_RAM.setdefault('comfyui', {'images': 0, 'videos': 0, 'audio': 0,
                                      'seen': {}, 'baselined': False})
    # Same for the media-backend generations (see _media_backends_track_totals).
    TOTALS_RAM.setdefault('mb', {'images': 0, 'videos': 0, 'audio': 0,
                                 'seen': {}})
    # Cached-input counter (prefix-cache hits accumulated like tokens).
    # Absent in ledgers written before it existed: 'input' from those
    # engines already INCLUDES cached tokens (vLLM/Strata semantics), so
    # backfilling 0 keeps the ratio honest-but-lower until the first
    # live samples arrive rather than fabricating a history.
    TOTALS_RAM.setdefault('totals', {}).setdefault('cached', 0)
    return TOTALS_RAM

def _save_totals():
    """Flush the RAM ledger to disk (atomic tmp+rename). MUST be called with
    TOTALS_LOCK held."""
    global TOTALS_DIRTY, TOTALS_LAST_FLUSH
    if TOTALS_RAM is None:
        return
    try:
        TOTALS_RAM['last_updated'] = time.strftime('%Y-%m-%dT%H:%M:%S')
        tmp = TOTALS_STATE_FILE.with_name(TOTALS_STATE_FILE.name + '.tmp')
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(TOTALS_RAM, f, indent=2)
        os.replace(tmp, TOTALS_STATE_FILE)
        TOTALS_LAST_FLUSH = time.time()
        TOTALS_DIRTY = False
    except Exception as e:
        print(f"Failed to save totals state: {e}")

def _totals_maybe_flush():
    """Flush if dirty and the 5-minute budget has elapsed. MUST be called
    with TOTALS_LOCK held."""
    if TOTALS_DIRTY and time.time() - TOTALS_LAST_FLUSH >= TOTALS_FLUSH_EVERY:
        _save_totals()

def _totals_flush_now(reason):
    """Force a disk write of any pending RAM changes (shutdown path)."""
    try:
        with TOTALS_LOCK:
            if TOTALS_RAM is not None and TOTALS_DIRTY:
                _save_totals()
                print(f'totals: flushed to disk ({reason})', flush=True)
    except Exception as e:
        log_issue('totals', f'flush failed ({reason}): {e}')

def _child_care_enabled():
    """True when this backend should unload its model services on death.

    Default is OFF everywhere (0.5.442): models cost minutes to load, run
    detached, and users were surprised when closing the window evicted
    them. The durable policy is the dashboard-settings key
    'child_care_on_stop' (checkbox next to Unload-all); the env var
    LLM_MANAGER_CHILD_CARE (1/0) overrides it for scripts and old unit
    files. Models are always evictable explicitly: dashboard Unload-all,
    'AppImage stop --all', or POST /api/stop_all.
    """
    env = os.environ.get("LLM_MANAGER_CHILD_CARE", "").strip().lower()
    if env in ("1", "true", "yes", "on"):
        return True
    if env in ("0", "false", "no", "off"):
        return False
    try:
        return bool(_load_settings().get("child_care_on_stop", False))
    except Exception:
        return False


def _child_care_shutdown():
    """Kill the models/containers/venvs this manager started (best effort).

    Registered unconditionally — the policy can flip at runtime via the
    settings checkbox, so re-check it at call time."""
    if not _child_care_enabled():
        return
    try:
        results = _stop_all_local(shutdown=True)
        touched = [k for k, v in results.items() if v.get("message") != "not running"]
        if touched:
            print(f"child-care: unloaded {len(touched)} service(s) on shutdown: "
                  f"{', '.join(touched)}", flush=True)
    except Exception as e:
        print(f"child-care: stop-all failed on shutdown: {e}", flush=True)


atexit.register(_child_care_shutdown)  # gate lives inside the handler (toggle is live)


def _openviking_child_care_shutdown():
    """In manager mode the Manager IS the service, so it owes the same exit
    behaviour systemd would give: children stop with it. In service mode nothing
    here touches them -- a memory server that answers after the dashboard closes
    is the point of that mode, and stopping it on exit would break the promise.
    Deliberately NOT behind the child-care toggle: that setting is about GPU model
    containers; this is about which owner a chosen mode implies.
    (G.4: with MANAGER_OPENVIKING_OWNER=shell the children are the SHELL's —
    its own atexit stops them; stopping them here would fight the new owner.)
    """
    try:
        if _openviking_owner_is_shell():
            return
        if installer.openviking_mode() != 'manager':
            return
        ok, err, stopped = installer.openviking_children_stop()
        if stopped:
            names = ', '.join(stopped)
            print(f'openviking: stopped Manager-owned children on shutdown: {names}',
                  flush=True)
        if err:
            log_issue('openviking', f'child shutdown incomplete: {err}')
    except Exception as e:
        print(f'openviking: child shutdown failed: {e}', flush=True)


atexit.register(_openviking_child_care_shutdown)


def _totals_signal_handler(signum, frame):
    # SIGTERM (systemctl stop/restart) and SIGINT would otherwise kill the
    # process without running atexit handlers — flush, then exit clean.
    _totals_flush_now(f'signal {signum}')
    if _child_care_enabled():
        _child_care_shutdown()
    os._exit(0)

# Flush on every exit path: SIGTERM/SIGINT (systemctl stop/restart) and
# plain interpreter exit (atexit). Module level, not __main__, so the
# wiring holds no matter how the app is launched.
try:
    signal.signal(signal.SIGTERM, _totals_signal_handler)
    signal.signal(signal.SIGINT, _totals_signal_handler)
except ValueError:
    pass  # imported from a non-main thread — atexit still covers the flush
atexit.register(_totals_flush_now, 'exit')

def _accumulate_tokens(service_key, prompt_tokens, generation_tokens,
                       cached_tokens=None):
    """Fold the delta of a vLLM-style engine's cumulative token counters
    (prompt_tokens_total / generation_tokens_total / prompt_tokens_cached_total)
    into the persistent totals. Counters reset to 0 when the engine
    (re)starts, so a negative delta means a restart: re-baseline, count
    nothing, never subtract. Returns the delta that was folded in (0 on
    first sample / restart) — the work timer uses it to know the engine
    actually finished work.
    cached_tokens: engine's cumulative cache-hit (cached input) counter,
    already included in prompt_tokens (vLLM/Strata semantics). None when
    the engine does not expose one — then nothing is folded for cache and
    no baseline is committed, so a later appearance re-baselines instead
    of swallowing the engine's whole lifetime counter.
    """
    global TOTALS_DIRTY
    if _ledger_owner_is_shell():
        return 0
    delta = 0
    cached_new = int(cached_tokens) if cached_tokens is not None else None
    with TOTALS_LOCK:
        state = _load_totals()
        base = state['baselines'].get(service_key)
        new_base = {'input': prompt_tokens, 'output': generation_tokens,
                    # Engines without a cached counter (None every poll) keep
                    # whatever the baseline had, so the token fold never
                    # depends on a counter that will never arrive.
                    'cached': cached_new if cached_new is not None
                    else (base.get('cached') if base else None),
                    'watts_ts': base.get('watts_ts') if base else None}
        if base is None:
            state['baselines'][service_key] = new_base
        else:
            d_in = prompt_tokens - base.get('input', 0)
            d_out = generation_tokens - base.get('output', 0)
            base_cached = base.get('cached')
            d_cached = (cached_new - base_cached
                        if cached_new is not None and base_cached is not None
                        else None)
            # Engine restart / counter reset (negative delta), or the first
            # cached sample for this baseline: re-baseline, fold nothing.
            if (d_in < 0 or d_out < 0
                    or (d_cached is not None and d_cached < 0)
                    or (cached_new is not None and base_cached is None)):
                state['baselines'][service_key] = new_base  # engine restarted
            else:
                delta = d_in + d_out
                state['totals']['input'] += d_in
                state['totals']['output'] += d_out
                if d_cached:
                    state['totals']['cached'] = int(
                        state['totals'].get('cached', 0)) + d_cached
                # Cache-aware input: only fold this engine's input into the
                # cache-hit denominator when the engine actually reports a
                # cached counter. Engines without one (llama.cpp slots...)
                # would otherwise dilute the hit rate toward 0.
                if cached_new is not None and d_in:
                    state['totals']['input_ca'] = int(
                        state['totals'].get('input_ca', 0)) + d_in
                # Per-service lifetime counters (cleared only by the totals
                # reset) so each service's throughput card can show its own
                # period-average cache hit rate for cross-engine comparison.
                if d_in or d_out or d_cached:
                    svc = state.setdefault('svc', {}).setdefault(
                        service_key, {'input': 0, 'output': 0, 'cached': 0})
                    svc['output'] = int(svc.get('output', 0)) + d_out
                    if cached_new is not None and d_in:
                        svc['input'] = int(svc.get('input', 0)) + d_in
                    if d_cached:
                        svc['cached'] = int(svc.get('cached', 0)) + d_cached
                state['baselines'][service_key] = new_base
        TOTALS_DIRTY = True
        _totals_maybe_flush()
    return delta

def _accumulate_energy(service_key, watts):
    """Integrate watts x time into the persistent energy total. Same
    estimate the power card uses: a gap since the last sample counts at the
    current draw, so a closed dashboard or backend restart doesn't lose
    time. watts is 0 while the service is down, so stopped time adds
    nothing. The gap is capped at 6h at the current draw (clock jumps)."""
    global TOTALS_DIRTY
    if _ledger_owner_is_shell():
        return
    now = time.time()
    with TOTALS_LOCK:
        state = _load_totals()
        base = state['baselines'].get(service_key) or {}
        gap = now - base['watts_ts'] if base.get('watts_ts') else 0.0
        if gap > 0:
            state['totals']['wh'] += watts * min(gap, 6 * 3600) / 3600.0
        state['baselines'][service_key] = {**base, 'watts_ts': now}
        TOTALS_DIRTY = True
        _totals_maybe_flush()

def _active_work_seconds():
    """Total WORK seconds across services from the power ledger — banked
    (completed sessions) plus the live session for services that still exist
    (orphaned states from deleted cards would otherwise count their last
    live_secs forever — a small stale value). MUST NOT be called with
    POWER_LOCK held."""
    total = 0.0
    try:
        with POWER_LOCK:
            power_all = _load_power_state()
        for key, st in (power_all or {}).items():
            if not isinstance(st, dict):
                continue
            total += float(st.get('banked_secs') or 0.0)
            if key in SERVICES and (st.get('live_secs') or 0.0) > 0:
                total += float(st['live_secs'])
    except Exception:
        pass
    return total

@app.route('/api/totals')
def get_totals():
    """Cumulative generation since the manager's first run on this host:
    input/output tokens from the engines' cumulative counters, energy from
    the power polls. Cost is added by the frontend from its $/kWh setting
    (dashboard settings, /api/settings; localStorage is a cache)."""
    with TOTALS_LOCK:
        state = _load_totals()
        _totals_maybe_flush()  # a dashboard read also moves the flush clock
    install_ts = None
    try:
        install_ts = datetime.fromisoformat(state.get('install_date') or '').timestamp()
    except ValueError:
        pass
    days = (time.time() - install_ts) / 86400.0 if install_ts else 0.0
    # A fresh install/reset has a near-zero span: without a floor, the first
    # hours divide a small total by 0.002 days (240M/day right after a
    # reset) and the hour-based cost average divides by ~0 and vanishes.
    # Floor every rate denominator at one full day: the first 24h show "what
    # we have so far", and the true averages take over after that.
    day_span = max(days, 1.0)
    week_span = max(days / 7.0, 1.0 / 7.0)
    month_span = max(days / 30.0, 1.0 / 30.0)
    # Work time: how long the services were actually generating (requests in
    # flight or tokens completing), from the power ledger's work-gated
    # session timer. The active-day/week averages divide by THIS, not
    # wall-clock or plain uptime: idle nights and idle-running models must
    # not dilute the per-day throughput. Fresh installs floor at one day,
    # exactly like the wall-clock averages.
    active_seconds = _active_work_seconds()
    active_day_span = max(active_seconds / 86400.0, 1.0)
    active_week_span = max(active_seconds / (7 * 86400.0), 1.0 / 7.0)
    active_month_span = max(active_seconds / (30 * 86400.0), 1.0 / 30.0)
    tot = state.get('totals', {}) or {}
    cu = state.get('comfyui') or {}
    mb = state.get('mb') or {}
    input_tokens = int(tot.get('input', 0))
    output_tokens = int(tot.get('output', 0))
    total_tokens = input_tokens + output_tokens
    # Period-average prefix-cache hit rate: cached (reused) input tokens
    # over cache-aware input — inputs folded from engines that report a
    # cached counter (vLLM/paiton/radiance/Strata). Engines without one
    # are excluded from the denominator instead of diluting the rate.
    # vLLM/Strata prompt counters already include the cached portion.
    cached_tokens = int(tot.get('cached', 0))
    input_cache_aware = int(tot.get('input_ca', 0))
    cache_hit_pct = (round(cached_tokens / input_cache_aware * 100, 1)
                     if input_cache_aware > 0 else None)
    # Frozen snapshots of previously reset periods — they never update;
    # only the live ledger keeps counting.
    archives = []
    for a in state.get('archives', []) or []:
        ai = int(a.get('input', 0))
        ao = int(a.get('output', 0))
        archives.append({
            'start': a.get('start'),
            'end': a.get('end'),
            'input': ai,
            'output': ao,
            'total': ai + ao,
            'wh': round(float(a.get('wh', 0.0)), 2),
            'ci': int(a.get('ci', 0)),
            'cv': int(a.get('cv', 0)),
            'ca': int(a.get('ca', 0)),
        })
    return jsonify({
        'success': True,
        'install_date': state.get('install_date'),
        'input_tokens': input_tokens,
        'output_tokens': output_tokens,
        'total_tokens': total_tokens,
        'cached_tokens': cached_tokens,
        'input_tokens_cache_aware': input_cache_aware,
        'cache_hit_pct': cache_hit_pct,
        'watt_hours': round(float(tot.get('wh', 0.0)), 2),
        # Media row = every engine that leaves files on disk: ComfyUI's
        # history diff + the media-backend output diff ledger. (Radiance
        # and Paiton return media in the API response — nothing to count.)
        'comfyui_images': int(cu.get('images', 0)) + int(mb.get('images', 0)),
        'comfyui_videos': int(cu.get('videos', 0)) + int(mb.get('videos', 0)),
        'comfyui_audio': int(cu.get('audio', 0)) + int(mb.get('audio', 0)),
        'avg_tokens_per_day': round(total_tokens / day_span) if install_ts else 0,
        'avg_tokens_per_week': round(total_tokens / week_span) if install_ts else 0,
        'avg_input_per_day': round(input_tokens / day_span) if install_ts else 0,
        'avg_output_per_day': round(output_tokens / day_span) if install_ts else 0,
        'avg_input_per_week': round(input_tokens / week_span) if install_ts else 0,
        'avg_output_per_week': round(output_tokens / week_span) if install_ts else 0,
        'avg_input_per_month': round(input_tokens / month_span) if install_ts else 0,
        'avg_output_per_month': round(output_tokens / month_span) if install_ts else 0,
        # Time-in-use based averages: same totals, divided by the time the
        # services were actually running instead of wall-clock since install.
        'active_seconds': round(active_seconds),
        'avg_input_per_active_day': round(input_tokens / active_day_span),
        'avg_output_per_active_day': round(output_tokens / active_day_span),
        'avg_input_per_active_week': round(input_tokens / active_week_span),
        'avg_output_per_active_week': round(output_tokens / active_week_span),
        'avg_input_per_active_month': round(input_tokens / active_month_span),
        'avg_output_per_active_month': round(output_tokens / active_month_span),
        'days': round(days, 3),
        'services_tracked': sorted(state.get('baselines', {}).keys()),
        'last_updated': state.get('last_updated'),
        'archives': archives,
    })

@app.route('/api/totals/reset', methods=['POST'])
def reset_totals():
    """Wipe the cumulative ledger: zero tokens/energy and restart the install
    date from now, so the per-day/per-week averages count from a clean slate.
    The per-service baselines are deliberately kept — they are diffing
    plumbing, and keeping them means nothing generated between the reset and
    the next poll is lost. Work time (the work-gated session timer in the
    power ledger) IS a totals-card stat, so it is zeroed too.

    Zeroing is irreversible, so both ledgers (totals + power usage) are
    snapshotted to config/backups/ first — a mistaken reset (button or a
    stray call) can be undone by copying the newest pair back."""
    global TOTALS_DIRTY
    try:
        bdir = TOTALS_STATE_FILE.parent / 'backups'
        bdir.mkdir(exist_ok=True)
        stamp = datetime.now().strftime('%Y%m%dT%H%M%S')
        for src in (TOTALS_STATE_FILE, POWER_STATE_FILE):
            try:
                if Path(src).exists():
                    shutil.copy2(src, bdir / f'{Path(src).stem}-{stamp}{Path(src).suffix}')
            except OSError:
                pass
        for old in sorted(bdir.glob('*-*'))[:-20]:   # keep the newest 20
            if old.name.startswith('stack-'):       # stack archives: own retention
                continue
            old.unlink(missing_ok=True)
    except Exception:
        pass
    with TOTALS_LOCK:
        state = _load_totals()
        # Archive the finished period before wiping it. Frozen snapshot:
        # archives never update — only the live ledger keeps counting.
        # Skipped when there is nothing worth keeping (immediate double reset).
        old = state.get('totals', {}) or {}
        cu = state['comfyui']
        mb = state['mb']
        ci = int(cu.get('images', 0)) + int(mb.get('images', 0))
        cv = int(cu.get('videos', 0)) + int(mb.get('videos', 0))
        ca = int(cu.get('audio', 0)) + int(mb.get('audio', 0))
        aw = _active_work_seconds()
        if int(old.get('input', 0)) or int(old.get('output', 0)) or float(old.get('wh', 0.0)) > 0 or ci or cv or ca or aw > 0:
            state.setdefault('archives', []).append({
                'start': state.get('install_date'),
                'end': datetime.now().isoformat(timespec='seconds'),
                'input': int(old.get('input', 0)),
                'output': int(old.get('output', 0)),
                'cached': int(old.get('cached', 0)),
                'ica': int(old.get('input_ca', 0)),
                'wh': round(float(old.get('wh', 0.0)), 2),
                'ci': ci, 'cv': cv, 'ca': ca,
                'aw': round(aw),
            })
        state['totals'] = {'input': 0, 'output': 0, 'wh': 0.0,
                           'cached': 0, 'input_ca': 0}
        # Per-service cache averages restart with the period too.
        state['svc'] = {}
        # ComfyUI media counters: zero them, but KEEP the seen set — the
        # diffing plumbing, exactly like the per-service baselines above.
        # Dropping it would make the next scan re-baseline the (persisted)
        # ComfyUI history AND swallow anything generated between the reset
        # and the next poll.
        cu['images'] = cu['videos'] = cu['audio'] = 0
        # Media-backend counters: same rule — zero the totals, keep the
        # per-slug 'seen' samples so the next poll diffs from where it
        # left off instead of swallowing anything made in between.
        mb['images'] = mb['videos'] = mb['audio'] = 0
        state['install_date'] = datetime.now().isoformat(timespec='seconds')
        # Work time: zero the work-gated session timer in the power ledger
        # (banked + live). Sessions keep counting fresh from now; the
        # power card's per-service session Wh is untouched — that one is
        # about the current session's power, not a cumulative stat.
        with POWER_LOCK:
            power_all = _load_power_state()
            for st in power_all.values():
                if isinstance(st, dict):
                    st['banked_secs'] = 0.0
                    st['live_secs'] = 0.0
                    st['prev_running'] = 0
            if power_all:
                _save_power_state(power_all)
        # Mark dirty so the flush below actually writes (the accumulators
        # are the only other thing that sets it).
        TOTALS_DIRTY = True
    # Flush OUTSIDE the lock: _totals_flush_now acquires TOTALS_LOCK itself —
    # calling it from inside the `with` above self-deadlocks the request
    # thread (threading.Lock is not re-entrant) and wedges every later
    # ledger request behind it.
    _totals_flush_now('user reset')
    return jsonify({'success': True, 'install_date': state['install_date']})

@app.route('/api/totals/archives', methods=['DELETE'])
def clear_totals_archives():
    """Delete every archived period. The live ledger is untouched — only the
    frozen snapshots from earlier resets go away."""
    global TOTALS_DIRTY
    with TOTALS_LOCK:
        state = _load_totals()
        removed = len(state.get('archives', []) or [])
        state['archives'] = []
        # Mark dirty so the flush below actually writes.
        TOTALS_DIRTY = True
    # Flush OUTSIDE the lock — _totals_flush_now acquires TOTALS_LOCK itself.
    _totals_flush_now('archives cleared')
    return jsonify({'success': True, 'removed': removed})

@app.route('/api/totals/archives/<int:index>', methods=['DELETE'])
def delete_totals_archive(index):
    """Delete one archived period by index (0 = oldest). Out-of-range
    indexes are rejected so a stale click (the list shrank after another
    delete) can never remove the wrong row."""
    global TOTALS_DIRTY
    with TOTALS_LOCK:
        state = _load_totals()
        archives = state.get('archives', []) or []
        if not (0 <= index < len(archives)):
            return jsonify({'success': False, 'error': 'archive not found'})
        archives.pop(index)
        state['archives'] = archives
        TOTALS_DIRTY = True
    _totals_flush_now('archive deleted')
    return jsonify({'success': True})

# ---------------------------------------------------------------------------
# Dashboard settings (config/dashboard-settings.json): browser-independent
# persistence for UI values that used to live in localStorage only. Some
# browser setups wipe localStorage between launches (private windows,
# per-origin storage on a changing IP), which re-triggered the welcome
# dialog and reset the $/kWh rate every time. The backend is now the
# source of truth; the frontend keeps localStorage as a fast initial value
# and offline fallback.
# Keys: welcome_shown (bool), cost_per_kwh (float).
# ---------------------------------------------------------------------------
SETTINGS_FILE = CONFIG_DIR / 'dashboard-settings.json'
SETTINGS_LOCK = threading.Lock()

def _load_settings():
    try:
        if SETTINGS_FILE.exists():
            with open(SETTINGS_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
    except Exception as e:
        print(f'Failed to load dashboard settings: {e}')
    return {}

def _save_settings(settings):
    # One temp per writer: dashboard settings are written from request threads
    # and the updater thread, and a shared name lets two dumps interleave into
    # one document before replace() promotes it.
    _write_json_atomic(SETTINGS_FILE, settings, indent=2)

@app.route('/api/settings')
def get_settings():
    """Dashboard settings (see SETTINGS_FILE)."""
    with SETTINGS_LOCK:
        return jsonify(_load_settings())

@app.route('/api/settings', methods=['POST'])
def update_settings():
    """Merge known dashboard settings (welcome_shown: bool, cost_per_kwh:
    float, currency: str, model_map_expanded: [str], child_care_on_stop:
    bool). Unknown keys are ignored so future keys never 400 old builds."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'success': False, 'error': 'invalid JSON body'}), 400
    with SETTINGS_LOCK:
        settings = _load_settings()
        if 'welcome_shown' in data:
            settings['welcome_shown'] = bool(data['welcome_shown'])
        if 'child_care_on_stop' in data:
            settings['child_care_on_stop'] = bool(data['child_care_on_stop'])
        if 'cost_per_kwh' in data:
            try:
                settings['cost_per_kwh'] = float(data['cost_per_kwh'])
            except (TypeError, ValueError):
                return jsonify({'success': False,
                                'error': 'cost_per_kwh must be a number'}), 400
        if 'currency' in data:
            c = data['currency']
            # Fixed set of supported currencies (see frontend/lib/currency.ts).
            # Unknown values are ignored, not 400'd, so a stale client or a
            # typo can never break a settings save.
            if isinstance(c, str) and c in ('USD', 'CNY', 'EUR', 'JPY', 'KRW', 'RUB',
                                            'BRL', 'MXN', 'GBP', 'CAD', 'AUD'):
                settings['currency'] = c
        if 'model_map_expanded' in data:
            # Location keys the user expanded in the Model Map — a list of
            # strings; anything else is ignored.
            v = data['model_map_expanded']
            if isinstance(v, list) and all(isinstance(k, str) for k in v):
                settings['model_map_expanded'] = v
        try:
            _save_settings(settings)
        except Exception as e:
            return jsonify({'success': False, 'error': str(e)}), 500
        return jsonify(settings)

def _comfyui_track_history():
    """Count ComfyUI generations by diffing /api/history across cycles.
    ComfyUI records every COMPLETED prompt in its history, and saved files
    are stored per node, typed: images / videos / audio (each entry = one
    saved file). First sighting baselines WITHOUT counting (same rule as
    the token ledger): the very first scan marks all pre-existing prompts
    seen, so the ledger only counts generations completed while tracking.
    New prompt_ids thereafter count their output files. The seen set is
    persisted with the ledger — ComfyUI 0.4x persists its history in its
    own SQLite DB, so without it a manager or ComfyUI restart would
    re-count the whole old history. Runs from the 5-s background poller,
    so it works with the dashboard closed, and a backend restart banks
    the catch-up count on its first pass."""
    import requests
    servers = _find_comfyui_servers()
    if not servers:
        return
    history = {}
    for _port, _pid in servers:
        try:
            h = requests.get(f'http://127.0.0.1:{_port}/api/history',
                             params={'max_items': COMFYUI_HISTORY_MAX_ITEMS},
                             timeout=5).json()
            if isinstance(h, dict):
                history.update(h)
        except Exception:
            continue
    if not history:
        return
    global TOTALS_DIRTY
    with TOTALS_LOCK:
        state = _load_totals()
        cu = state['comfyui']
        seen = cu.setdefault('seen', {})
        baselined = bool(cu.get('baselined'))
        di = dv = da = 0
        added = 0
        for pid, entry in history.items():
            if pid in seen:
                continue
            seen[pid] = 1
            added += 1
            if not baselined:
                continue  # first scan: baseline only, count nothing
            outputs = (entry or {}).get('outputs') or {}
            if not isinstance(outputs, dict):
                continue
            for node_out in outputs.values():
                if not isinstance(node_out, dict):
                    continue
                # Classify by the SAVED ARTIFACT, not the output key:
                # VHS VideoCombine (and ComfyUI's newer SaveVideo) put mp4s
                # under 'images' with a video flag, so key-based counting
                # booked every video render into the image counter.
                for _key in ('images', 'videos', 'audio'):
                    for e in (node_out.get(_key) or []):
                        fn, vflag = '', False
                        if isinstance(e, dict):
                            fn = str(e.get('filename') or '').lower()
                            vflag = bool(e.get('video'))
                        elif isinstance(e, str):
                            fn = e.lower()
                        ext = fn[fn.rfind('.'):] if '.' in fn else ''
                        if vflag or ext in ('.mp4', '.webm', '.mkv', '.mov', '.avi', '.m4v'):
                            dv += 1
                        elif ext in ('.wav', '.mp3', '.flac', '.ogg', '.m4a', '.opus', '.aac'):
                            da += 1
                        else:
                            di += 1
        cu['baselined'] = True
        cu['images'] = int(cu.get('images', 0)) + di
        cu['videos'] = int(cu.get('videos', 0)) + dv
        cu['audio'] = int(cu.get('audio', 0)) + da
        # Bound the seen set (dict insertion order = first-seen order).
        while len(seen) > COMFYUI_SEEN_CAP:
            seen.pop(next(iter(seen)))
        if added:
            TOTALS_DIRTY = True
            _totals_maybe_flush()

def _media_backends_track_totals():
    """Bank media-backend generations (InvokeAI, WanGP, Fugue, LocalAI,
    KoboldCpp, ...) into the totals ledger. The media card's per-engine
    counters are since-last-start file scans; the ledger needs cumulative,
    so each poll DIFFS every installed backend's counts against the
    previous sample. First sighting baselines without counting (same rule
    as the ComfyUI history diff). Counts dropping — a backend restart
    re-baselines its scan, or the user cleaned its outputs — just
    re-baselines: never negative, and generations cannot happen while a
    backend is down, so nothing is lost between samples. Runs from the
    5-s poller with the dashboard closed. Radiance/Paiton return media
    in the API response (no server-side files), so they contribute
    nothing here by design."""
    try:
        stats = installer.media_backends_output_totals()
    except Exception:
        return
    if not stats:
        return
    global TOTALS_DIRTY
    with TOTALS_LOCK:
        state = _load_totals()
        mb = state['mb']
        seen = mb.setdefault('seen', {})
        counted = False
        for slug, s in stats.items():
            prev = seen.get(slug)
            seen[slug] = dict(s)
            if prev is None:
                continue
            for k in ('images', 'videos', 'audio'):
                cur, old = int(s.get(k, 0)), int(prev.get(k, 0))
                if cur > old:
                    mb[k] = int(mb.get(k, 0)) + (cur - old)
                    counted = True
        if counted:
            TOTALS_DIRTY = True
            _totals_maybe_flush()

def _note_work(key, running, delta):
    """Record this sample's WORK signal for a running service: whether
    requests were in flight at sample time and/or tokens completed since the
    previous sample. get_service_power charges the session's work time using
    the current and previous signals — so the interval is billed as work if
    the engine was busy at either end of it or finished something inside it.
    Idle running time (model loaded, no requests) never counts. Creates the
    session state if the first sample arrives before get_service_power did."""
    if _ledger_owner_is_shell():
        return
    now = time.time()
    with POWER_LOCK:
        all_state = _load_power_state()
        st = all_state.get(key)
        if not st:
            st = {'wh': 0.0, 'last_ts': now, 'session_start_ts': now,
                  'live_secs': 0.0, 'banked_secs': 0.0}
            all_state[key] = st
        st['last_running'] = 1 if running else 0
        st['last_delta'] = 1 if delta else 0
        _save_power_state(all_state)

def _bank_stopped_session(key):
    """Bank the live session's time-in-use for a service that is no longer
    running. get_service_power only integrates while a service is up, so a
    stopped service's final live_secs sits unbaked until the 5-s poller sees
    it down and calls this; once banked, live_secs is 0 and the call is a
    no-op until the service runs again. The caller already knows the status
    (no extra process probe here)."""
    if _ledger_owner_is_shell():
        return
    with POWER_LOCK:
        all_state = _load_power_state()
        st = all_state.get(key)
        if not st or st.get('live_secs', 0.0) <= 0.0:
            return
        st['banked_secs'] = st.get('banked_secs', 0.0) + st['live_secs']
        st['live_secs'] = 0.0
        _save_power_state(all_state)

def _totals_poll_once():
    """Sample every running service once: bank token deltas into the ledger,
    note the work signal (requests in flight / tokens completed), integrate
    energy and work time (same path the power card uses). Also diffs
    ComfyUI's history for new image/video/audio generations.
    Returns the number of services sampled."""
    if _ledger_owner_is_shell():
        return 0
    n = 0
    for key, service in list(SERVICES.items()):
        try:
            loader_key = service.get('loader') or 'vllm'
            status = check_service_status(key)
            if not status or status.get('status') != 'running':
                _bank_stopped_session(key)
                continue
            if loader_key in ('vllm', 'paiton', 'radiance'):
                payload, err = _vllm_metrics_payload(key, auth_key=service.get('api_key'))
                if err or payload is None:
                    continue
                p_tokens = int(payload.get('prompt_tokens') or 0)
                g_tokens = int(payload.get('generation_tokens') or 0)
                t_delta = _accumulate_tokens(key, p_tokens, g_tokens,
                                             payload.get('cached'))
                get_service_power(key)  # integrates energy, calls _accumulate_energy
                _note_work(key, int(payload.get('requests_running') or 0), t_delta > 0)
                n += 1
            elif loader_key in ('lmstudio', 'llama_cpp'):
                # No cumulative counters, but the log/slot parse knows which
                # slots are busy right now — the work signal for the timer.
                try:
                    lm = (_llama_cpp_metrics(key, service) if loader_key == 'llama_cpp'
                          else _lmstudio_metrics(service)) or {}
                    _note_work(key, int(lm.get('requests_running') or 0), False)
                except Exception:
                    _note_work(key, 0, False)
                get_service_power(key)  # background energy + work integration
                n += 1
            elif loader_key == 'strata':
                # strata monitor exposes cumulative prompt/output totals plus
                # work.active — same shape as the vLLM branch, so token
                # accounting and the work timer work the same way.
                try:
                    payload = _strata_metrics(key, service)
                except Exception:
                    continue
                p_tokens = int(payload.get('prompt_tokens') or 0)
                g_tokens = int(payload.get('generation_tokens') or 0)
                t_delta = _accumulate_tokens(key, p_tokens, g_tokens,
                                             payload.get('cached'))
                get_service_power(key)  # integrates energy, calls _accumulate_energy
                _note_work(key, int(payload.get('requests_running') or 0), t_delta > 0)
                n += 1
        except Exception:
            continue
    try:
        _comfyui_track_history()
        _media_backends_track_totals()
    except Exception as e:
        log_issue('totals', f'comfyui track failed: {e}')
    _ledger_snapshot()
    return n

LEDGER_SNAPSHOT_INTERVAL = 1800  # seconds between background ledger snapshots

def _ledger_snapshot(force=False):
    """Rolling safety copies of both ledgers (totals + power usage) into
    config/backups/. A stray process rewriting those files (a dev test
    flushing an in-memory map over the real path) or a crash can otherwise
    silently destroy hours of accrued work-time/token history. Snapshots are
    taken every 30 min (first one right after boot); recovery = copy the
    newest pair back and restart the backend. Shares the prune budget with
    the reset snapshots (newest 20 files)."""
    global _LEDGER_SNAPSHOT_NEXT
    now = time.time()
    if not force and now < _LEDGER_SNAPSHOT_NEXT:
        return
    _LEDGER_SNAPSHOT_NEXT = now + LEDGER_SNAPSHOT_INTERVAL
    try:
        bdir = TOTALS_STATE_FILE.parent / 'backups'
        bdir.mkdir(exist_ok=True)
        stamp = datetime.now().strftime('%Y%m%dT%H%M')
        for src in (TOTALS_STATE_FILE, POWER_STATE_FILE):
            if Path(src).exists():
                shutil.copy2(src, bdir / f'{Path(src).stem}-{stamp}{Path(src).suffix}')
        for old in sorted(bdir.glob('*-*'))[:-20]:
            # Never touch whole-stack archives — they have their own retention
            # (_prune_stack_backups) and would otherwise fall off the end of
            # this 20-file budget within a day or two of snapshots.
            if old.name.startswith('stack-'):
                continue
            old.unlink(missing_ok=True)
    except Exception as e:
        log_issue('ledger', f'snapshot failed: {e}')

_LEDGER_SNAPSHOT_NEXT = 0.0

TOTALS_POLL_INTERVAL = 5  # seconds

def _totals_background_poller():
    """Keep the ledger accumulating while the dashboard is closed. The
    throughput cards only poll the SELECTED service, and an engine (re)start
    between polls wipes its counters — sampling every running service every
    5 seconds caps the uncountable window at about one interval. Per cycle
    this is ~6 name-filtered `docker ps` calls plus one /metrics fetch and a
    rocm-smi per running service: a few hundred ms, trivial at 5 s. First
    pass runs immediately, so a backend restart banks the catch-up delta
    right away. Daemon thread: dies with the backend process."""
    print(f'totals poller: sampling running services every {TOTALS_POLL_INTERVAL}s', flush=True)
    last_n, last_err = -1, None
    while True:
        try:
            n = _totals_poll_once()
            # Journal hygiene: this cycle runs every 5 s, so an unconditional
            # line is ~430k lines/month of noise that buries real errors (it
            # was 65% of the backend journal). Log only on state change.
            if n != last_n:
                print(f'totals poller: sampling {n} running service(s)', flush=True)
                last_n = n
            last_err = None
        except Exception as e:
            err = str(e)
            if err != last_err:  # a persistent failure would otherwise repeat every 5 s
                print(f'totals poller: {e}', flush=True)
                last_err = err
        time.sleep(TOTALS_POLL_INTERVAL)

@app.route('/api/service/<service_key>/chat')
def get_service_chat(service_key):
    """Serve a minimal self-contained web chat that talks to the service's model
    (OpenAI-compatible /v1/chat/completions on the service's port)."""
    if service_key not in SERVICES:
        return jsonify({'success': False, 'message': 'Service not found'}), 404
    service = SERVICES[service_key]
    # Metric-silent card with the shim on: chat through the SHIM port so this
    # chat's tokens show up on the Throughput card. Transparent proxy, so the
    # chat behaves identically — but only while the shim is demonstrably
    # serving this card (its /stats lists it, its listener is bound, and the
    # engine port behind it answers). "Something is listening on port+1000"
    # was not enough: a detached shim that outlived its pidfile kept 46987
    # pointed at an engine that no longer existed, and the chat page got a
    # connection with no answer in it. _service_api_port falls back to the
    # engine port, where the failure at least says what is wrong.
    port = _service_api_port(service_key, service)
    name = service.get('name', service_key)
    loader = service.get('loader', '')
    # Tell the page whether the server it is about to talk to actually has a
    # model in it, so a failed load shows up as a message instead of an empty
    # transcript.
    engine_port = int(service.get('default_params', {}).get('port')
                      or service.get('port') or 8000)
    served = _engine_model_count(engine_port, service.get('api_key', ''))
    return render_template('chat.html', port=port, name=name, loader=loader,
                           api_key=service.get('api_key', ''),
                           engine_port=engine_port,
                           models_served=served,
                           log_file=service.get('log_file', ''))

def _system_disks():
    """Every real block drive on the machine, mounted or not, with its mount
    usage. The old monitor read psutil.disk_usage('/') only, so a second data
    drive was invisible even when mounted. Physical drives come from
    /sys/class/block (NVMe/SATA/…; virtual devices like zram/loop/dm/md are
    skipped); mounts from psutil are matched to their parent drive, which also
    dedups the many subvolume mounts a btrfs box shows for one device. Each
    drive: label (model, else device), size_gb, mount (canonical mountpoint,
    None = not mounted), fstype, and used/total/percent for mounted ones."""
    if pc.IS_WINDOWS:
        return pc.windows_disks()
    drives = {}
    try:
        for dev in sorted(glob.glob('/sys/class/block/*')):
            name = os.path.basename(dev)
            if name.startswith(('loop', 'ram', 'zram', 'dm-', 'md')):
                continue
            # Whole drives have partition children; skip partitions and
            # pseudo-children so a drive appears exactly once.
            if glob.glob(os.path.join(dev, 'partition')) or glob.glob(dev + '/p[0-9]*'):
                continue
            try:
                with open(os.path.join(dev, 'size')) as f:
                    sectors = int(f.read().strip())
            except (OSError, ValueError):
                continue
            if sectors <= 0:
                continue
            model = ''
            try:
                # NVMe keeps the product string one level deeper; SATA/ATA
                # carry it on the drive node itself.
                for cand in (os.path.join(dev, 'device', 'model'),
                             os.path.join(dev, 'device', 'wwid'),
                             os.path.join(dev, 'model')):
                    if os.path.exists(cand):
                        with open(cand) as f:
                            model = f.read().strip()
                        if model:
                            break
            except OSError:
                model = ''
            # Strip NVMe's eui/TN8… wwid prefix junk to the readable part.
            if model and 'eui.' in model:
                model = model.split('eui.')[0].strip() or name
            drives[name] = {'device': name,
                            'model': (model or '')[:48],
                            'size_gb': round(sectors * 512 / 1024**3, 1),
                            'mount': None, 'fstype': None,
                            'used_gb': None, 'total_gb': None, 'percent': None}
    except OSError:
        return []

    by_device = {}
    try:
        for part in glob.glob('/sys/class/block/*'):
            if os.path.exists(os.path.join(part, 'partition')):
                base = os.path.basename(part)
                parent = re.sub(r'(p)?\d+$', '', base)
                if parent and parent in drives:
                    by_device[base] = parent
    except OSError:
        pass

    mounts = {}
    try:
        for p in psutil.disk_partitions(all=False):
            dev = p.device.split('[')[0]  # btrfs subvol mounts append [/sub]
            base = os.path.basename(dev)
            if not base or base in ('efivarfs',):
                continue
            drive = drives.get(base) or drives.get(by_device.get(base, ''))
            if drive is None:
                continue
            try:
                u = psutil.disk_usage(p.mountpoint)
            except (OSError, PermissionError):
                continue
            m = mounts.get(id(drive))
            # One mount per drive: '/' beats everything, else the biggest
            # mount wins over /boot-sized utility partitions.
            if m is None or (p.mountpoint == '/' and m['mount'] != '/') or \
               (m['mount'] != '/' and p.mountpoint != '/' and u.total > m['total_gb'] * 1024**3):
                mounts[id(drive)] = {'mount': p.mountpoint, 'fstype': p.fstype,
                                     'total_gb': u.total / 1024**3,
                                     'used_gb': u.used / 1024**3,
                                     'percent': u.percent}
    except Exception:
        pass

    out = []
    for d in drives.values():
        m = mounts.get(id(d))
        if m:
            d['mount'], d['fstype'] = m['mount'], m['fstype']
            d['total_gb'] = round(m['total_gb'], 1)
            d['used_gb'] = round(m['used_gb'], 1)
            d['percent'] = round(m['percent'], 1)
        d['label'] = d['model'] or d['device']
        out.append(d)
    # Mounted drives first (the interesting ones), biggest first inside each group.
    out.sort(key=lambda d: (d['percent'] is None, -(d['size_gb'] or 0)))
    return out


@app.route('/api/system')
def get_system_info():
    """Get system info"""
    try:
        # Non-blocking CPU sample (delta since the previous call). interval=1
        # would block every /api/system poll for a full second, which made the
        # dashboard's 1/2/3s refresh buttons feel like a fixed ~3s.
        cpu_percent = psutil.cpu_percent(interval=None)
        memory = pc.system_memory()
        disk, disks = pc.system_storage(_system_disks)

        # CPU name + live clock from /proc/cpuinfo
        cpu_name = ''
        cpu_mhz = 0.0
        try:
            with open('/proc/cpuinfo') as f:
                for line in f:
                    if line.startswith('model name'):
                        cpu_name = line.split(':', 1)[1].strip()
                    elif line.startswith('cpu MHz'):
                        try:
                            cpu_mhz = float(line.split(':', 1)[1].strip())
                        except ValueError:
                            pass
        except Exception:
            pass
        if pc.IS_WINDOWS:  # no /proc/cpuinfo
            cpu_name = pc.cpu_name()
            cpu_mhz = pc.cpu_mhz()

        # CPU temperature: k10temp hwmon (millidegrees), fallback = first non-wifi thermal zone
        cpu_temp = 0.0
        try:
            import glob, os
            for hw in glob.glob('/sys/class/hwmon/hwmon*'):
                try:
                    with open(os.path.join(hw, 'name')) as f:
                        if f.read().strip() == 'k10temp':
                            with open(os.path.join(hw, 'temp1_input')) as f:
                                cpu_temp = int(f.read().strip()) / 1000.0
                            break
                except Exception:
                    continue
            if cpu_temp == 0.0:
                for tz in glob.glob('/sys/class/thermal/thermal_zone*'):
                    try:
                        with open(os.path.join(tz, 'type')) as f:
                            t = f.read().strip()
                        if 'wifi' not in t.lower():
                            with open(os.path.join(tz, 'temp')) as f:
                                cpu_temp = int(f.read().strip()) / 1000.0
                            break
                    except Exception:
                        continue
        except Exception:
            pass

        # System RAM (DRAM) temperature: only present on some platforms (server BMCs,
        # some laptop ECs). Search thermal zones + hwmon chips for a ram/dram/memory
        # sensor; None (-> null) when not exposed so the UI can show nothing.
        ram_temp = None
        try:
            import glob, os
            def _match(name):
                n = name.lower()
                return ('ram' in n) or ('dram' in n) or ('memory' in n)
            for hw in glob.glob('/sys/class/hwmon/hwmon*'):
                try:
                    with open(os.path.join(hw, 'name')) as f:
                        if _match(f.read().strip()):
                            for t in glob.glob(os.path.join(hw, 'temp*_input')):
                                with open(t) as f:
                                    ram_temp = int(f.read().strip()) / 1000.0
                                    break
                            break
                except Exception:
                    continue
            if ram_temp is None:
                for tz in glob.glob('/sys/class/thermal/thermal_zone*'):
                    try:
                        with open(os.path.join(tz, 'type')) as f:
                            if _match(f.read().strip()):
                                with open(os.path.join(tz, 'temp')) as f:
                                    ram_temp = int(f.read().strip()) / 1000.0
                                break
                    except Exception:
                        continue
        except Exception:
            pass

        return jsonify({
            'boot_time': BOOT_TIME,
            'cpu_percent': cpu_percent,
            'cpu_name': cpu_name,
            'cpu_mhz': cpu_mhz,
            'cpu_temp_c': cpu_temp,
            'ram_temp_c': ram_temp,
            'memory_percent': memory.percent,
            'memory_used_gb': memory.used / 1024 / 1024 / 1024,
            'memory_total_gb': memory.total / 1024 / 1024 / 1024,
            'disk_percent': disk.percent,
            'disk_used_gb': disk.used / 1024 / 1024 / 1024,
            'disk_total_gb': disk.total / 1024 / 1024 / 1024,
            # The fields above summarize the startup disk.
            'disks': disks,
            # What this machine is, not how busy it is: RAM, one entry per card
            # (vendor, product name, its memory), CPU, and the total RAM+VRAM
            # that can hold weights at once. Measured by
            # loaders/hardware.py — the same probe the Strata model labels and
            # the service-card fit block use — and cached there, so polling
            # /api/system does not re-probe. 'checked' is False when a card's
            # memory could not be read; anything that labels against capacity
            # has to require it.
            'hardware': host_profile()
        })
    except Exception as e:
        return jsonify({'error': str(e)})

# --- Loaders (hardware/loader-agnostic core) ---

# Loader detection shells out (docker images, lms, ollama list...). Cache it
# briefly; installer jobs (which change what's installed) key it away.
_LOADERS_TTL = 15.0
_LOADERS_CACHE = {'key': None, 'ts': 0.0, 'data': None}

@app.route('/api/loaders')
def get_loaders():
    """Detection status + capabilities of every registered model loader."""
    with installer.JOBS_LOCK:
        jkey = (len(installer.JOBS),
                max((j.get('finished_at') or '' for j in installer.JOBS.values()), default=''))
    now = time.time()
    c = _LOADERS_CACHE
    if c['key'] == jkey and c['data'] is not None and now - c['ts'] < _LOADERS_TTL:
        return jsonify(c['data'])
    out = {}
    for loader in all_loaders():
        try:
            d = loader.detect()
        except Exception as e:
            d = {'installed': False, 'version': None, 'detail': f'detect failed: {e}'}
        schema = loader.param_schema
        # Some loaders (vllm) report the docker images installed on this
        # machine so the Add Service dialog can offer them in the 'image'
        # select. param_schema is a shared class attribute — copy the field
        # we mutate.
        images = d.get('images')
        if images:
            schema = [
                dict(f, options=images) if (f.get('name') == 'image' and f.get('type') == 'select') else f
                for f in schema
            ]
        out[loader.key] = {
            'name': loader.name,
            'installed': d['installed'],
            'version': d.get('version'),
            'detail': d.get('detail'),
            'param_schema': schema,
            'requires_model': loader.requires_model,
            'fixed_port': loader.fixed_port,
            'default_port': loader.default_port,
            # Only Strata reports a system check today (what RAM + card memory
            # can hold, used to label oversized model packs); other loaders
            # leave it null and their UI ignores it.
            'capacity': d.get('capacity'),
        }
    c['key'], c['ts'], c['data'] = jkey, now, out
    return jsonify(out)

def _collect_all_models():
    """All models across all loaders, tagged with source + format.

    Uses the unified scan_all_model_dirs() (filesystem scan of all known
    locations) + live loader APIs (ollama /api/tags, lms ls) + existing
    services. Each model is tagged with:
      - source: where it was found
      - format: 'safetensors' | 'gguf' | 'weights'
      - loaders: which loaders can load it
    """
    from loaders.base import scan_all_model_dirs
    models = []
    seen = set()

    def _add(m):
        key = (m['name'], m.get('source', ''), m.get('loader', ''))
        if key not in seen:
            seen.add(key)
            models.append(m)

    # 1) Unified filesystem scan (all known locations)
    for m in scan_all_model_dirs():
        # Convert 'loaders' list to a single 'loader' tag for the frontend
        # (the frontend filters by the selected loader).
        for loader_key in m.get('loaders', []):
            _add({
                'name': m['name'],
                'path': m.get('path'),
                'size_gb': m.get('size_gb', 0.0),
                'format': m.get('format', 'weights'),
                'source': m.get('source', 'unknown'),
                'loader': loader_key,
            })

    # 2) Live loader APIs (ollama /api/tags, lms ls) — catches models not on disk
    for loader in all_loaders():
        try:
            if not loader.detect()['installed']:
                continue
            for m in loader.list_models():
                m = dict(m)
                m['loader'] = loader.key
                _add(m)
        except Exception:
            pass

    # 3) Existing services (so you can re-add a removed service or duplicate)
    for key, svc in SERVICES.items():
        loader_key = svc.get('loader')
        if not loader_key:
            continue
        model_path = svc.get('model_path', '')
        model_name = model_path.rstrip('/').split('/')[-1] if model_path else svc.get('name', '')
        if not model_name:
            continue
        _add({
            'name': model_name,
            'path': model_path or None,
            'size_gb': None,
            'format': 'service',
            'source': 'service',
            'loader': loader_key,
            'from_service': key,
        })

    return models


# Model scanning walks several trees + probes runners (seconds of CPU). It
# changes when files change or an installer job ends — the job key handles
# the latter; the TTL bounds staleness of manual file moves.
_MODELS_TTL = 15.0
_MODELS_CACHE = {'key': None, 'ts': 0.0, 'data': None}

def _models_cached():
    """One process-wide model scan: /api/models AND the model map shared the
    full disk+loader sweep per tab per poll without this."""
    with installer.JOBS_LOCK:
        jkey = (len(installer.JOBS),
                max((j.get('finished_at') or '' for j in installer.JOBS.values()), default=''))
    now = time.time()
    c = _MODELS_CACHE
    if c['key'] == jkey and c['data'] is not None and now - c['ts'] < _MODELS_TTL:
        return c['data']
    data = _collect_all_models()
    c['key'], c['ts'], c['data'] = jkey, now, data
    return data

@app.route('/api/models')
def get_models():
    """Flat list of all detected models (see _collect_all_models)."""
    return jsonify(_models_cached())


# Models the user explicitly untracked from the Model Map ("trashcan").
# The file is NOT deleted — it's just hidden from the map and the rogue
# scan until unignored.
MODEL_IGNORE_FILE = CONFIG_DIR / 'model-ignore.json'


def _model_ignore_load():
    try:
        with open(MODEL_IGNORE_FILE) as f:
            return set(json.load(f).get('ignored', []))
    except (OSError, json.JSONDecodeError):
        return set()


def _model_ignore_save(paths):
    tmp = MODEL_IGNORE_FILE.with_name('model-ignore.json.tmp')
    with open(tmp, 'w') as f:
        json.dump({'ignored': sorted(paths)}, f, indent=2)
    os.replace(tmp, MODEL_IGNORE_FILE)


@app.route('/api/models/map/ignore', methods=['POST'])
def model_map_ignore():
    """Add/remove a model path from the untracked list (file is kept on disk)."""
    data = request.get_json(silent=True) or {}
    p = (data.get('path') or '').strip()
    if not p or not p.startswith('/'):
        return jsonify({'success': False, 'error': 'absolute path required'}), 400
    cur = _model_ignore_load()
    if data.get('remove'):
        cur.discard(p)
    else:
        cur.add(p)
    _model_ignore_save(cur)
    return jsonify({'success': True, 'ignored': sorted(cur)})


def _model_in_use_by_service(p):
    """Cheap guard for model_map_delete: is this file a service's model?

    Services store model NAMES, not paths, so: (1) a service whose model
    field is a bare filename matches by basename (LM Studio style); (2) any
    RUNNING container that mounts a directory containing the file counts.
    The UI already disables delete on rows carrying a 'Used by' chip —
    this is the backstop for anything that bypasses the UI.
    """
    try:
        name = os.path.basename(p)
        d = load_services_config()
        svcs = d.values() if isinstance(d, dict) else d
        for svc in svcs:
            if not isinstance(svc, dict):
                continue
            m = svc.get('model') or ''
            if (m.endswith(('.gguf', '.rad', '.safetensors')) and
                    len(name) >= 12 and os.path.basename(m) == name):
                return True
        import subprocess
        try:
            out = subprocess.run(['docker', 'ps', '--format', '{{.ID}}'],
                                 capture_output=True, text=True, timeout=10)
            for cid in out.stdout.split():
                mounts = subprocess.run(
                    ['docker', 'inspect', cid, '--format',
                     '{{range .Mounts}}{{.Source}} {{end}}'],
                    capture_output=True, text=True, timeout=10)
                for src in mounts.stdout.split():
                    if not src:
                        continue
                    rsrc = os.path.realpath(src.rstrip('/')) + '/'
                    rp = os.path.realpath(p)
                    if rp.startswith(rsrc):
                        return True
        except (subprocess.SubprocessError, OSError):
            pass
    except Exception:
        pass
    return False


def _model_group_files(p):
    """All physical files making up one model: the sibling shard set
    (…-00001-of-00002) or per-layer family (w3rot-L00…L63) — deleting a
    grouped model must remove the whole group, not one member."""
    d, name = os.path.split(p)
    stem = os.path.splitext(name)[0]
    files = [p]
    try:
        siblings = os.listdir(d)
    except OSError:
        return files
    sm = re.match(r'^(.*?)-(\d{4,5})-of-(\d{4,5})$', stem)
    if sm:
        prefix, total = sm.group(1), sm.group(3)
        pat = re.compile(r'^' + re.escape(prefix) + r'-\d{4,5}-of-' + re.escape(total) + r'\..+$')
        for s2 in siblings:
            if s2 != name and pat.match(s2):
                files.append(os.path.join(d, s2))
        return files
    lm = re.match(r'^(.*?)[-_]L?(\d{2,5})$', stem)
    if lm:
        prefix = lm.group(1)
        # Siblings must share the L/no-L style: w3rot-L05 and w3rot-05
        # would be different families.
        suffix = r'[-_]L\d{2,5}\..+$' if 'L' in stem[len(prefix):] else r'[-_]\d{2,5}\..+$'
        pat = re.compile(r'^' + re.escape(prefix) + suffix)
        for s2 in siblings:
            if s2 != name and pat.match(s2):
                files.append(os.path.join(d, s2))
    return files


@app.route('/api/models/map/delete', methods=['POST'])
def model_map_delete():
    """Delete a model from the drive. dry_run:true only reports what would go
    (the whole shard/layer group). Files referenced by a service's model_path
    are never deleted."""
    data = request.get_json(silent=True) or {}
    p = (data.get('path') or '').strip()
    if not p or not p.startswith('/'):
        return jsonify({'success': False, 'error': 'absolute path required'}), 400
    # Containment: the Model Map only ever lists files under MODEL_SCAN_ROOTS,
    # so deletion (and the group listing around it) is bounded to the same
    # roots. normpath, not realpath: group *links* may sit inside the roots
    # while their targets are elsewhere, and unlink only ever removes the
    # link itself.
    pnorm = os.path.normpath(p)
    if not any(pnorm == r or pnorm.startswith(r + os.sep) for r in MODEL_SCAN_ROOTS):
        return jsonify({'success': False,
                        'error': 'path is outside the scanned model roots'}), 400
    if not os.path.isfile(p):
        return jsonify({'success': False, 'error': 'file not found'}), 404
    files = sorted(set(_model_group_files(p)))
    if any(_model_in_use_by_service(f) for f in files):
        return jsonify({'success': False, 'error': 'in_use'}), 400
    freed = 0
    for f in files:
        try:
            freed += os.path.getsize(f)
        except OSError:
            pass
    if data.get('dry_run'):
        return jsonify({'success': True, 'files': files,
                        'freed_gb': round(freed / 1024 ** 3, 2)})
    deleted = []
    for f in files:
        try:
            os.unlink(f)  # unlinks the link itself if it is a symlink
            deleted.append(f)
        except OSError as e:
            return jsonify({'success': False,
                            'error': f'{os.path.basename(f)}: {e}',
                            'deleted': deleted}), 500
    # Drop the dead entries from the cached rogue scan so the map updates
    # immediately instead of on the next full scan.
    try:
        with MODEL_SCAN_LOCK:
            if MODEL_SCAN_STATE.get('rogue'):
                gone = set(deleted)
                MODEL_SCAN_STATE['rogue'] = [
                    r for r in MODEL_SCAN_STATE['rogue'] if r['path'] not in gone]
                payload = {
                    'finished_at': MODEL_SCAN_STATE.get('finished_at'),
                    'checked': MODEL_SCAN_STATE.get('checked', 0),
                    'rogue': MODEL_SCAN_STATE['rogue'],
                }
                tmp = MODEL_SCAN_RESULTS_FILE.with_name('model-scan.json.tmp')
                with open(tmp, 'w') as f:
                    json.dump(payload, f, indent=2)
                os.replace(tmp, MODEL_SCAN_RESULTS_FILE)
    except OSError:
        pass
    return jsonify({'success': True, 'deleted': deleted,
                    'freed_gb': round(freed / 1024 ** 3, 2)})


def _human_size_to_gb(txt):
    """'87.3MB' / '1.34GB' / '34B' / '0B' -> GB (float)."""
    m = re.match(r'^([\d.]+)\s*([BKMGT]?)[Bb]?(?:\s|$)', txt or '')
    if not m:
        return 0.0
    mult = {'': 1, 'B': 1, 'K': 1024, 'M': 1024 ** 2,
            'G': 1024 ** 3, 'T': 1024 ** 4}[m.group(2).upper()]
    return float(m.group(1)) * mult / 1024 ** 3


def _du_gb(p, timeout=30):
    try:
        out = subprocess.run(['du', '-sb', str(p)],
                             capture_output=True, text=True, timeout=timeout)
        if out.returncode == 0:
            return round(int(out.stdout.split()[0]) / 1024 ** 3, 3)
    except (subprocess.SubprocessError, OSError, ValueError):
        pass
    # No `du` here (Windows, minimal containers). Walk it instead, with the same
    # budget: a model map that says 0.0 GB for a 40 GB checkpoint sends someone
    # off to download it again, so a real number measured slowly beats a fast
    # zero. If the walk runs out of time the size stays 0.0 as before.
    root = Path(p)
    if not root.exists():
        return 0.0
    deadline = time.monotonic() + timeout
    total = 0
    stack = [root]
    try:
        while stack:
            if time.monotonic() > deadline:
                return 0.0
            with os.scandir(stack.pop()) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        else:
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
    except OSError:
        pass
    return round(total / 1024 ** 3, 3)


MAP_SYSTEM_RESULTS_FILE = CONFIG_DIR / 'model-map-system.json'


def _map_system_load_persisted():
    """Load the last completed system scan from disk so a restart (or the
    first request after boot) serves remembered data instantly instead of
    blocking on a full du/docker scan."""
    try:
        with open(MAP_SYSTEM_RESULTS_FILE) as f:
            data = json.load(f)
        if isinstance(data, dict) and data.get('docker') is not None and data.get('venvs') is not None:
            return data
    except (OSError, ValueError):
        pass
    return None


MAP_SYSTEM_CACHE = {'at': 0.0, 'data': _map_system_load_persisted()}
MAP_SYSTEM_RESCAN = threading.Lock()
MAP_SYSTEM_TTL = 60  # seconds — the card only polls this when the section is open


def _map_system_docker():
    out = {'images': [], 'images_total_gb': 0,
           'containers': [], 'containers_total_gb': 0,
           'volumes': [], 'volumes_total_gb': 0}
    try:
        r = subprocess.run(['docker', 'images', '--format', '{{json .}}'],
                           capture_output=True, text=True, timeout=20)
        imgs = []
        for line in r.stdout.splitlines():
            try:
                d = json.loads(line)
            except (ValueError, json.JSONDecodeError):
                continue
            repo = d.get('Repository') or '<none>'
            tag = d.get('Tag') or ''
            if repo == '<none>':
                name = 'dangling ' + (d.get('ID') or '')[:12]
            elif tag and tag != '<none>':
                name = f"{repo}:{tag}"
            else:
                name = repo
            sb = d.get('SizeBytes')
            if sb is None:
                sb = _human_size_to_gb(d.get('Size', '0B')) * 1024 ** 3
            imgs.append({'name': name, 'size_gb': round(sb / 1024 ** 3, 2)})
        imgs.sort(key=lambda x: -x['size_gb'])
        out['images'] = imgs
        out['images_total_gb'] = round(sum(i['size_gb'] for i in imgs), 1)
    except (subprocess.SubprocessError, OSError):
        pass
    try:
        r = subprocess.run(['docker', 'ps', '-as', '--format',
                            '{{.Names}}|{{.Status}}|{{.Size}}'],
                           capture_output=True, text=True, timeout=20)
        conts = []
        for line in r.stdout.splitlines():
            parts = line.split('|')
            if len(parts) < 3:
                continue
            m = re.match(r'^([\d.]+\s*[BKMGT]?B?)', parts[2])
            conts.append({
                'name': parts[0],
                'status': parts[1],
                'size_gb': round(_human_size_to_gb(m.group(1) if m else '0B'), 2),
            })
        conts.sort(key=lambda x: -x['size_gb'])
        out['containers'] = conts
        out['containers_total_gb'] = round(sum(c['size_gb'] for c in conts), 2)
    except (subprocess.SubprocessError, OSError):
        pass
    # Per-volume sizes need root to du /var/lib/docker — docker's own
    # accounting table (system df -v) is readable without it.
    try:
        r = subprocess.run(['docker', 'volume', 'ls', '--format', '{{.Name}}'],
                           capture_output=True, text=True, timeout=20)
        names = [l for l in r.stdout.splitlines() if l.strip()]
        sizes = {}
        r2 = subprocess.run(['docker', 'system', 'df', '-v'],
                            capture_output=True, text=True, timeout=30)
        in_vol = False
        for line in r2.stdout.splitlines():
            if line.startswith('Local Volumes'):
                in_vol = True
                continue
            if in_vol:
                if not line.strip():
                    continue
                if line.startswith('VOLUME NAME') or line.startswith('-'):
                    continue
                if line.startswith(('CONTAINER ID', 'REPOSITORY', 'Images', 'Container')):
                    break
                parts = line.split()
                # [name..., links(int), size] — name may contain spaces
                if len(parts) >= 3 and parts[-2].isdigit():
                    sizes[' '.join(parts[:-2])] = parts[-1]
                elif len(parts) == 2:
                    sizes[parts[0]] = parts[1]
        vols = []
        for n in names:
            sz = sizes.get(n, '')
            vols.append({'name': n, 'size_gb': round(_human_size_to_gb(sz), 2)})
        vols.sort(key=lambda x: -x['size_gb'])
        out['volumes'] = vols
        out['volumes_total_gb'] = round(sum(v['size_gb'] for v in vols), 1)
    except (subprocess.SubprocessError, OSError):
        pass
    return out


def _map_system_venvs():
    """Python venvs (pyvenv.cfg) under $HOME, pruned walk + known deep spots."""
    home = Path.home()
    found = {}
    PRUNE = {'node_modules', '.git', 'models', '.cache', '.lmstudio',
             'ComfyUI-Shared', 'Documents', 'Desktop',
             '.hermes', 'paiton-vllm-plugin', 'vllm-models'}
    try:
        for dirpath, dirnames, filenames in os.walk(home, topdown=True, onerror=lambda e: None):
            rel = Path(dirpath).relative_to(home)
            depth = 0 if str(rel) == '.' else len(rel.parts)
            if depth >= 4:
                dirnames[:] = []
                continue
            dirnames[:] = [d for d in dirnames if d not in PRUNE]
            if 'pyvenv.cfg' in filenames:
                found[dirpath] = None
    except OSError:
        pass
    # Deep/runtime venvs the pruned walk skips (Hermes installs)
    for cand in (home / '.hermes' / 'installs',):
        if cand.is_dir():
            found[str(cand)] = None
    venvs = []
    for v in sorted(found):
        venvs.append({'path': v, 'size_gb': _du_gb(v, timeout=60)})
    venvs.sort(key=lambda x: -x['size_gb'])
    return venvs


def _map_system_chats():
    """Chat files: Hermes profile sessions (per profile + default) and LM Studio."""
    chats = []
    hermes = installer.hermes_root()
    prof_root = hermes / 'profiles'

    def _count(p):
        n, sz = 0, 0
        if p.is_dir():
            for f in p.rglob('*'):
                if f.is_file():
                    n += 1
                    try:
                        sz += f.stat().st_size
                    except OSError:
                        pass
        return n, round(sz / 1024 ** 3, 3)

    for p in sorted(prof_root.iterdir()) if prof_root.is_dir() else []:
        if not p.is_dir() or p.name.startswith('.'):
            continue
        n, sz = _count(p / 'sessions')
        chats.append({'name': 'Hermes · ' + p.name, 'files': n, 'size_gb': sz})
    n, sz = _count(hermes / 'sessions')  # default profile lives at the root
    if n or sz:
        chats.append({'name': 'Hermes · default', 'files': n, 'size_gb': sz})
    lc = Path.home() / '.lmstudio' / 'conversations'
    if lc.is_dir():
        n, sz = _count(lc)
        if n:
            chats.append({'name': 'LM Studio', 'files': n, 'size_gb': sz})
    chats.sort(key=lambda x: -x['size_gb'])
    return chats


def _map_system_data(force=False):
    """Docker + venvs + agent memory + chat files for the Model Map's
    System data section. du + docker spawns are slow, so the result is
    cached for MAP_SYSTEM_TTL seconds. Stale-while-revalidate: the cache is
    seeded from the persisted scan (config/model-map-system.json) at boot,
    so the endpoint almost never blocks on a rescan — it returns the
    (possibly stale) data immediately and refreshes in a background
    thread. Only a forced refresh with no background scan running, or a
    first scan with nothing persisted yet, blocks."""
    now = time.time()
    fresh = MAP_SYSTEM_CACHE['data'] is not None and now - MAP_SYSTEM_CACHE['at'] < MAP_SYSTEM_TTL
    if not force and fresh:
        return MAP_SYSTEM_CACHE['data']
    if not force and MAP_SYSTEM_CACHE['data'] is not None:
        # Stale data available: serve it now, refresh in the background.
        if MAP_SYSTEM_RESCAN.acquire(blocking=False):
            def _bg_refresh():
                try:
                    _map_system_scan()
                finally:
                    MAP_SYSTEM_RESCAN.release()
            threading.Thread(target=_bg_refresh, daemon=True).start()
        return MAP_SYSTEM_CACHE['data']
    with MAP_SYSTEM_RESCAN:
        _map_system_scan()
    return MAP_SYSTEM_CACHE['data']


def _map_system_scan():
    """Run the du + docker scan and replace the cache. Caller holds
    MAP_SYSTEM_RESCAN (foreground or background).

    Each scan updates the remembered data: new items are added, gone items
    are dropped, and sizes are refreshed. But an item whose du timed out
    (size 0.0) keeps its previously remembered size, so a slow scan never
    empties the section. The result is persisted to disk so it survives
    restarts and the next scan's merge has something to remember."""
    prev = MAP_SYSTEM_CACHE['data'] or {}
    prev_venvs = {v['path']: v.get('size_gb', 0) for v in prev.get('venvs', [])}
    prev_ov = prev.get('memory', {}).get('openviking', {})
    ov_dir = Path.home() / '.openviking'
    data = {
        'docker': _map_system_docker(),
        'venvs': _map_system_venvs(),
        'chats': _map_system_chats(),
        'memory': {
            'openviking': {
                'path': str(ov_dir),
                'size_gb': _du_gb(ov_dir) or prev_ov.get('size_gb', 0),
                'workspace_gb': _du_gb(ov_dir / 'workspace') or prev_ov.get('workspace_gb', 0),
                'models_gb': _du_gb(ov_dir / 'models') or prev_ov.get('models_gb', 0),
            }
        },
        'computed_at': datetime.now().isoformat(timespec='seconds'),
    }
    # A 0.0 size means du timed out / failed — keep the remembered size.
    for v in data['venvs']:
        if not v['size_gb'] and prev_venvs.get(v['path']):
            v['size_gb'] = prev_venvs[v['path']]
    try:
        tmp = MAP_SYSTEM_RESULTS_FILE.with_name('model-map-system.json.tmp')
        with open(tmp, 'w') as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, MAP_SYSTEM_RESULTS_FILE)
    except OSError:
        pass
    MAP_SYSTEM_CACHE['at'] = time.time()
    MAP_SYSTEM_CACHE['data'] = data


@app.route('/api/models/map/system')
def models_map_system():
    force = request.args.get('refresh') == '1'
    return jsonify(_map_system_data(force))


@app.route('/api/models/map/reveal', methods=['POST'])
def models_map_reveal():
    """Open a Model Map path (model dir/file, venv, rogue file) in the
    desktop file manager — any existing path, not just gallery roots."""
    body = request.get_json(silent=True) or {}
    import media_gallery as mg
    ok, msg = mg.reveal_any(body.get('path') or '')
    return jsonify({'success': ok, 'via': msg} if ok else {'success': False, 'error': msg})


# Model Map name matching (store-managed reference -> physical file).
# Quant labels merge into ONE token before splitting: IQ3_S -> iq3s,
# IQ3_XXS -> iq3xxs, Q4_K_M -> q4km. Splitting on '_' left 'IQ3_S' and
# 'IQ3_XXS' sharing the token 'iq3', so an un-downloaded catalog row could
# claim the other variant's file off disk — the map then double-counted the
# same 78 GB (one bogus "managed model" row + one orphan file row).
_MM_QUANT_MERGE = re.compile(
    r'(iq|q|nf|bf|fp|nvfp|mxfp|w)(\d+)[\s_-]*'
    r'(xxs|k_xl|k_m|k_s|k_x|xs|k|xl|l|m|s)\b')


def _mm_toks(name):
    name = _MM_QUANT_MERGE.sub(
        lambda mo: mo.group(1) + mo.group(2) + mo.group(3).replace('_', ''),
        name.lower())
    parts = [x for x in re.split(r'[^a-z0-9]+', name) if x]
    t = set(parts)
    merged = set()
    for i in range(len(parts) - 1):
        # dotted-number merges: qwen3.8 → also qwen38 (paiton dir names)
        if re.match(r'^[a-z]+[0-9]+$', parts[i]) and re.match(r'^[0-9]{1,2}b?$', parts[i + 1]):
            merged.add(parts[i] + parts[i + 1])
    return t | merged


def _mm_quants(t):
    return {x for x in t if re.match(r'^(iq|q|nf|bf|fp|nvfp|mxfp|w)[0-9]', x)}


def _mm_collapsed(name):
    return re.sub(r'[^a-z0-9]+', '', name.lower())


def _mm_match(ref, display_name, disk, is_svc=False):
    """Find the on-disk entry that a store-managed/service model reference
    points at, or None. disk entries may carry '_claimed' once claimed
    (service refs may still re-claim them)."""
    st_name = ref.split('/').pop()
    # drop a trailing loader label ("… (Radiance)", "… (vLLM)")
    sl = re.sub(r'\s*\([^()]*\)$', '', st_name).strip()
    if len([x for x in re.split(r'[^a-z0-9]+', sl.lower()) if x]) >= 4:
        st_name = sl
    st_full = _mm_toks(ref)  # keeps org prefix — better overlap scoring
    cand = None
    # A) exact / ends-with name match (LM Studio service models are
    #    filenames; HF org/repo matches the scan name).
    for d in disk:
        if d.get('_claimed') and not is_svc:
            continue
        if d['name'].lower() == st_name.lower() or \
           st_name.lower().endswith(d['name'].lower()):
            cand = d
            break
    # B) token subset: store tokens ⊆ file tokens (org prefix dropped).
    if cand is None:
        st = _mm_toks(st_name)
        if st:
            for d in disk:
                if (d.get('_claimed') and not is_svc) or re.search(r'mmproj|projector', d['name'], re.I):
                    continue
                dt = _mm_toks(os.path.basename(d['path']) + ' ' +
                              os.path.basename(os.path.dirname(d['path'])))
                if st <= dt:
                    cand = d
                    break
    # C) relaxed: ≥70% of store tokens overlap, and every quant token
    #    of the reference must be in the file (no Q2→IQ3, no IQ3_XXS→IQ3_S
    #    mismatches). Scores on the full ref (org prefix included) so org
    #    repos win over same-size local files.
    if cand is None:
        st = st_full
        if len(st) >= 4:
            best, best_score = None, (0, 0.0)
            for d in disk:
                if (d.get('_claimed') and not is_svc) or re.search(r'mmproj|projector', d['name'], re.I):
                    continue
                dt = _mm_toks(os.path.basename(d['path']) + ' ' +
                              os.path.basename(os.path.dirname(d['path'])))
                overlap = len(st & dt)
                if overlap >= 0.7 * len(st) and overlap >= 3 and _mm_quants(st) <= dt:
                    score = (overlap, d.get('size_gb') or 0.0)
                    if score > best_score:
                        best, best_score = d, score
            cand = best
    # D) subsequence: collapsed file/parent name inside the store name
    #    (paiton model-cache: qwen38-mxfp4 ⊂ "Qwen3.8 27B (MXFP4)").
    if cand is None:
        mc = _mm_collapsed(display_name)
        for d in disk:
            if d.get('_claimed') and not is_svc:
                continue
            fc = _mm_collapsed(os.path.basename(os.path.dirname(d['path'])))
            if len(fc) >= 8:
                it = iter(mc)
                if all(c in it for c in fc):
                    cand = d
                    break
    return cand


@app.route('/api/models/map')
def models_map():
    """Model Map: detected models grouped by top-level drive location.

    Each model's path is collapsed to its nearest model root (HF cache,
    LM Studio models dir, configured GGUF/extra dirs, a service's model
    dir) so per-repo folders roll up into their parent location. Models
    without a path (store-managed, catalog) go to 'store'.
    """
    from loaders.base import load_platform_config, expand, model_scan_drive_roots
    cfg = load_platform_config()
    roots = []

    def _add_root(base):
        try:
            p = os.path.realpath(expand(base))
        except (OSError, RuntimeError, TypeError):
            return
        if os.path.isdir(p) and p not in roots:
            roots.append(p)

    for base in [cfg.get('hf_cache', '~/.cache/huggingface'),
                 '~/.lmstudio/models', '~/.ollama/models'] + \
                list(cfg.get('gguf_dirs', [])) + list(cfg.get('extra_model_dirs', [])) + \
                list(cfg.get('model_map_dirs', [])) + \
                [d['path'] for d in model_scan_drive_roots(cfg)]:
        _add_root(base)
    try:
        for svc in load_services_config():
            p = svc.get('model_path')
            if p:
                _add_root(os.path.dirname(expand(p)))
    except Exception:
        pass
    roots.sort(key=len, reverse=True)  # deepest first

    # Dedupe by (name, path), merging size + from_service across entries.
    dedup = {}
    order = []
    for m in _models_cached():
        key = (m['name'], m.get('path') or '')
        if key not in dedup:
            dedup[key] = dict(m)
            order.append(key)
        else:
            e = dedup[key]
            if m.get('from_service') and not e.get('from_service'):
                e['from_service'] = m['from_service']
            if e.get('size_gb') is None and m.get('size_gb') is not None:
                e['size_gb'] = m['size_gb']

    # Fill missing sizes (service entries carry none) — a single file or a
    # directory of weight files.
    for m in dedup.values():
        if m.get('size_gb'):
            continue
        p = m.get('path')
        if not p:
            continue
        try:
            if os.path.isfile(p):
                m['size_gb'] = round(os.path.getsize(p) / 1024 ** 3, 1)
            elif os.path.isdir(p):
                tot = 0
                for dirpath, _dirnames, filenames in os.walk(p):
                    for f in filenames:
                        if f.endswith(MODEL_SCAN_SUFFIXES):
                            try:
                                tot += os.path.getsize(os.path.join(dirpath, f))
                            except OSError:
                                pass
                m['size_gb'] = round(tot / 1024 ** 3, 1)
        except OSError:
            pass

    # Merge in the model-map dirs (Strata, ComfyUI, Radiance, paiton
    # caches) — models that live on this drive but that the manager
    # doesn't serve itself.
    from loaders.base import scan_model_map_dirs
    have_paths = {m.get('path') for m in dedup.values() if m.get('path')}
    for m in scan_model_map_dirs(cfg):
        if m['path'] in have_paths:
            continue
        dedup[(m['name'], m['path'])] = m
        order.append((m['name'], m['path']))
        have_paths.add(m['path'])

    # Resolve store-managed and service references (no direct path) to the
    # physical files they point at, so every entry shows a real location.
    disk = [m for m in dedup.values()
            if m.get('path') and (m.get('size_gb') or 0) > 0]
    for m in dedup.values():
        if m.get('path'):
            continue
        # service refs can say "LM Studio (<model>) (port N)" — the ref is
        # what's inside the parens
        mm = re.match(r'^LM Studio \((.+?)\)', m['name'])
        ref = mm.group(1) if mm else m['name']
        is_svc = bool(m.get('from_service'))
        cand = _mm_match(ref, m['name'], disk, is_svc)
        if cand is not None:
            cand['_claimed'] = True
            m['path'] = cand['path']
            m['size_gb'] = cand['size_gb']
            m['format'] = cand.get('format') or m.get('format')
            m['name'] = cand['name']
            if not m.get('from_service'):
                m['from_service'] = cand.get('from_service')

    # Only models that are actually installed (local weight size > 0), and
    # one entry per physical file.
    ignored = _model_ignore_load()
    final = []
    seen_k = set()
    for key in order:
        m = dedup[key]
        if (m.get('size_gb') or 0) <= 0:
            continue
        if m.get('downloaded') is False:
            # Catalog entries that carry the engine's size ESTIMATE but are
            # explicitly not on disk (the Strata app's supported-model list
            # is a catalog, not a scan). The map counts installed models —
            # never-downloaded packs must not inflate the totals. Entries
            # with no 'downloaded' flag are real disk scans, untouched.
            continue
        if m.get('path') and m['path'] in ignored:
            continue
        k = m.get('path') or m['name'].lower()
        if k in seen_k:
            for fm in final:
                if (fm.get('path') or fm['name'].lower()) == k:
                    if m.get('from_service') and not fm.get('from_service'):
                        fm['from_service'] = m['from_service']
                    break
            continue
        seen_k.add(k)
        final.append(dict(m))

    loc_map = {}
    store = []
    for m in final:
        p = m.get('path')
        if not p:
            store.append(m)
            continue
        try:
            rp = os.path.realpath(os.path.dirname(p))
        except (OSError, RuntimeError):
            rp = os.path.dirname(p)
        label = next((r for r in roots if rp == r or rp.startswith(r + os.sep)), rp)
        g = loc_map.setdefault(label, {'path': label, 'models': [], 'total_gb': 0.0})
        g['models'].append(m)
        g['total_gb'] += m.get('size_gb') or 0.0

    locations = []
    for g in loc_map.values():
        g['models'].sort(key=lambda m: (m.get('size_gb') or 0), reverse=True)
        g['count'] = len(g['models'])
        g['total_gb'] = round(g['total_gb'], 1)
        locations.append(g)
    locations.sort(key=lambda g: g['total_gb'], reverse=True)
    total_models = len(final)
    total_gb = round(sum((m.get('size_gb') or 0) for m in final), 1)
    return jsonify({
        'locations': locations,
        'store': store,
        'total_models': total_models,
        'total_gb': total_gb,
    })


@app.route('/api/models/browse')
def browse_models():
    """List model files/dirs inside a directory (for the manual model picker).

    ?dir=<abs path> — returns model files (.gguf/.safetensors/.bin) and
    subdirectories so the UI can navigate the filesystem to find a model
    that the automatic scan didn't cover.
    """
    import os
    d = request.args.get('dir') or os.path.expanduser('~')
    d = os.path.expanduser(d.strip())
    # Browsing the tree is the point of this picker (it must reach any drive
    # the auto-scan missed), so no containment — but the string must stay a
    # sane path: no NUL/control characters, bounded length.
    if len(d) > 4096 or any(ord(c) < 32 or ord(c) == 0x7f for c in d):
        return jsonify({'success': False, 'message': 'Invalid directory.'}), 400
    if not os.path.isdir(d):
        return jsonify({'success': False, 'message': f'Not a directory: {d}'}), 400
    files, dirs = [], []
    try:
        for name in sorted(os.listdir(d)):
            p = os.path.join(d, name)
            if os.path.isdir(p):
                dirs.append({'name': name, 'path': p})
            elif name.endswith(('.gguf', '.safetensors', '.bin')):
                try:
                    size = os.path.getsize(p)
                except OSError:
                    size = 0
                files.append({
                    'name': name, 'path': p,
                    'size_gb': round(size / 1024 ** 3, 2),
                })
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 400
    parent = os.path.dirname(d) if d != os.path.expanduser('~') else None
    return jsonify({'success': True, 'dir': d, 'parent': parent, 'files': files, 'dirs': dirs})

# ---------------------------------------------------------------------------
# Model Map — rogue-model system scan.
# Known model locations (already mapped by /api/models): hf_cache,
# gguf_dirs + extra_model_dirs, ~/.lmstudio/models, ~/.ollama/models.
# This walk covers the home dir + common data roots and reports weight
# files found OUTSIDE the known locations — rogue downloads, leftovers,
# models the automatic scan missed. Read-only: it never moves or deletes
# anything, just tells you what's sitting where.
MODEL_SCAN_LOCK = threading.Lock()
MODEL_SCAN_STATE = {
    'running': False,
    'started_at': None,
    'checked': 0,
    'rogue': [],
    'finished_at': None,
    'last_error': None,
}
MODEL_SCAN_RESULTS_FILE = CONFIG_DIR / 'model-scan.json'
MODEL_SCAN_ROOTS = [str(Path.home()), '/data', '/mnt', '/media']
# Junk trees that can never hold user models — pruned in place for speed.
MODEL_SCAN_SKIP_DIRS = {
    'node_modules', '.git', 'venv', '.venv', '__pycache__', 'site-packages',
    '.npm', '.cargo', '.rustup', '.local', '.cache', '.npm-global',
    '.hermes', '.config', '.vscode', '.idea', '.flatpak', '.snap',
    'lost+found', '.docker', 'CMakeFiles', 'testdata', '.godot', '.internal',
    'steamlibrary', 'steamapps', 'steam', '.steam',
}
MODEL_SCAN_SUFFIXES = ('.gguf', '.safetensors', '.bin', '.rad')
# .bin is ambiguous (CMake ABI probes, LibreOffice helpers, test fixtures) —
# only treat a .bin as a rogue model weight when it's actually weight-sized.
MODEL_SCAN_BIN_MIN = 0.5 * 1024 ** 3


def _model_scan_known_dirs():
    """Directories whose contents are already mapped — not rogue.

    Includes the platform-config locations AND every directory the unified
    model scan detects (service model_paths, the paiton plugin's own model
    dir, etc.) — if the manager already maps a model, it isn't rogue.
    """
    from loaders.base import load_platform_config, expand, scan_all_model_dirs, model_scan_drive_roots
    cfg = load_platform_config()
    known = [
        expand(cfg.get('hf_cache', '~/.cache/huggingface')),
        expand('~/.lmstudio/models'),
        expand('~/.ollama/models'),
    ]
    for base in cfg.get('gguf_dirs', []) + cfg.get('extra_model_dirs', []) + \
                cfg.get('model_map_dirs', []):
        known.append(expand(base))
    # Scanned drive mounts are mapped by the Model Map scan — their files
    # aren't rogue.
    known += [d['path'] for d in model_scan_drive_roots(cfg)]
    try:
        for m in scan_all_model_dirs(cfg):
            if m.get('path'):
                known.append(os.path.dirname(m['path']))
    except Exception:
        pass
    try:
        for svc in load_services_config():
            p = svc.get('model_path')
            if p:
                known.append(os.path.dirname(expand(p)))
    except Exception:
        pass
    return [os.path.realpath(k) for k in known if os.path.isdir(k)]


def _model_scan_walk():
    roots = [r for r in MODEL_SCAN_ROOTS if os.path.isdir(r)]
    known = set(_model_scan_known_dirs())
    found = []
    with MODEL_SCAN_LOCK:
        MODEL_SCAN_STATE['running'] = True
        MODEL_SCAN_STATE['started_at'] = datetime.now().isoformat(timespec='seconds')
        MODEL_SCAN_STATE['checked'] = 0
        MODEL_SCAN_STATE['last_error'] = None
    for root in roots:
        for dirpath, dirnames, filenames in os.walk(root, onerror=lambda e: None):
            keep = []
            for d in dirnames:
                p = os.path.join(dirpath, d)
                try:
                    rp = os.path.realpath(p)
                except OSError:
                    continue
                if rp in known or d.lower() in MODEL_SCAN_SKIP_DIRS:
                    continue
                keep.append(d)
            dirnames[:] = keep
            for name in filenames:
                if not name.endswith(MODEL_SCAN_SUFFIXES):
                    continue
                p = os.path.join(dirpath, name)
                try:
                    # Symlinks to a model are duplicates — the target is
                    # scanned (or already mapped) at its real location.
                    if os.path.islink(p):
                        continue
                    size = os.path.getsize(p)
                except OSError:
                    continue
                if size < 1024:
                    continue
                if name.lower().endswith('.bin') and size < MODEL_SCAN_BIN_MIN:
                    continue
                with MODEL_SCAN_LOCK:
                    MODEL_SCAN_STATE['checked'] += 1
                found.append({
                    'path': p,
                    'size_gb': round(size / 1024 ** 3, 2),
                    'format': name.rsplit('.', 1)[-1],
                })
    with MODEL_SCAN_LOCK:
        MODEL_SCAN_STATE['running'] = False
        MODEL_SCAN_STATE['finished_at'] = datetime.now().isoformat(timespec='seconds')
        MODEL_SCAN_STATE['rogue'] = found
    # Persist so a backend restart doesn't lose the last scan.
    try:
        with MODEL_SCAN_LOCK:
            payload = {
                'finished_at': MODEL_SCAN_STATE['finished_at'],
                'checked': MODEL_SCAN_STATE['checked'],
                'rogue': MODEL_SCAN_STATE['rogue'],
            }
        tmp = MODEL_SCAN_RESULTS_FILE.with_name('model-scan.json.tmp')
        with open(tmp, 'w') as f:
            json.dump(payload, f, indent=2)
        os.replace(tmp, MODEL_SCAN_RESULTS_FILE)
    except OSError:
        pass


def _load_model_scan_state():
    try:
        with open(MODEL_SCAN_RESULTS_FILE) as f:
            d = json.load(f)
        with MODEL_SCAN_LOCK:
            MODEL_SCAN_STATE['rogue'] = d.get('rogue', [])
            MODEL_SCAN_STATE['finished_at'] = d.get('finished_at')
            MODEL_SCAN_STATE['checked'] = d.get('checked', 0)
    except (OSError, json.JSONDecodeError):
        pass


_load_model_scan_state()


@app.route('/api/models/scan', methods=['POST'])
def start_model_scan():
    """Kick off the rogue-model walk in a background thread (read-only)."""
    with MODEL_SCAN_LOCK:
        if MODEL_SCAN_STATE['running']:
            return jsonify({'success': True, 'already_running': True})
    threading.Thread(target=_model_scan_walk, daemon=True).start()
    return jsonify({'success': True, 'started': True})


@app.route('/api/models/scan')
def model_scan_status():
    """Scan progress + last results."""
    with MODEL_SCAN_LOCK:
        st = dict(MODEL_SCAN_STATE)
        if st['running'] and st.get('started_at'):
            try:
                st['elapsed_s'] = round(time.time() - datetime.fromisoformat(st['started_at']).timestamp())
            except ValueError:
                st['elapsed_s'] = None
        else:
            st['elapsed_s'] = None
    # Files the user untracked from the map stay out of the rogue list too.
    ignored = _model_ignore_load()
    st['rogue'] = [r for r in st['rogue'] if r.get('path') not in ignored]
    return jsonify(st)


@app.route('/api/models/scan-roots')
def model_scan_roots_api():
    """Model scan roots: mounted physical drives (auto-discovered) + the
    configured scan dirs, for the Model Map card's locations UI."""
    from loaders.base import (load_platform_config, discovered_drive_roots,
                              model_scan_drive_roots, gguf_scan_roots)
    cfg = load_platform_config()
    scanned = {d['path'] for d in model_scan_drive_roots(cfg)}
    drives = [{**d, 'scanned': d['path'] in scanned} for d in discovered_drive_roots()]
    return jsonify({
        'success': True,
        'auto': bool(cfg.get('scan_drive_mounts', True)),
        'drives': drives,
        'gguf_roots': gguf_scan_roots(cfg),
        'gguf_dirs': list(cfg.get('gguf_dirs', [])) + list(cfg.get('extra_model_dirs', [])),
        'model_map_dirs': list(cfg.get('model_map_dirs', [])),
    })


@app.route('/api/models/scan-roots', methods=['POST'])
def model_scan_roots_update():
    """Toggle whether mounted drives join the model scans.
    Body: {auto: bool} for the global switch, or {path, scanned: bool} to
    include/exclude one discovered drive mount."""
    from loaders.base import (load_platform_config, discovered_drive_roots,
                              PLATFORM_CONFIG_FILE)
    body = request.get_json(silent=True) or {}
    cfg = load_platform_config()
    if 'auto' in body:
        cfg['scan_drive_mounts'] = bool(body['auto'])
    path = (body.get('path') or '').strip()
    if path:
        if path not in {d['path'] for d in discovered_drive_roots()}:
            return jsonify({'success': False, 'message': 'not a discovered drive mount'}), 400
        excl = [e for e in cfg.get('drive_scan_exclude', []) if e != path]
        if not body.get('scanned', True):
            excl.append(path)
        cfg['drive_scan_exclude'] = excl
    try:
        tmp = PLATFORM_CONFIG_FILE + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(cfg, f, indent=4)
        os.replace(tmp, PLATFORM_CONFIG_FILE)
    except OSError as e:
        return jsonify({'success': False, 'message': str(e)}), 500
    return jsonify({'success': True})


# ---------------------------------------------------------------------------
# Media Curation — every file the media generators produced
# ---------------------------------------------------------------------------

@app.route('/api/media/gallery')
def media_gallery():
    """Grouped gallery index: loose files (paginated, newest first) +
    frame-dump folders collapsed to one sequence row each. Query:
    refresh=1, type=image|video|audio, app=<label>, q=<name search>,
    sort=newest|oldest|largest, offset, limit."""
    import media_gallery as mg
    data = mg.scan_gallery(refresh=request.args.get('refresh') == '1')
    files = data['files']
    ftype = request.args.get('type')
    app_ = request.args.get('app')
    q = (request.args.get('q') or '').lower()
    if ftype in ('image', 'video', 'audio'):
        files = [f for f in files if f['kind'] == ftype]
    if app_:
        files = [f for f in files if f['app'] == app_]
    if q:
        files = [f for f in files if q in f['name'].lower() or q in f['folder'].lower()]
    sort = request.args.get('sort', 'newest')
    files = sorted(files, key=lambda f: f['size'] if sort == 'largest' else f['mtime'],
                   reverse=sort != 'oldest')
    offset = max(0, int(request.args.get('offset', 0)))
    limit = min(1000, max(1, int(request.args.get('limit', 300))))
    return jsonify({
        'success': True,
        'at': data['at'],
        'roots': data['roots'],
        'ffmpeg': data.get('ffmpeg', True),
        'totals': data['totals'],
        'filtered': len(files),
        'files': files[offset:offset + limit],
        'sequences': data['sequences'],
    })


@app.route('/api/media/gallery/thumb')
def media_gallery_thumb():
    import media_gallery as mg
    p = request.args.get('path') or ''
    tp = mg.thumb_for(p, mtime=request.args.get('t'))
    if tp is None:
        return '', 404
    # Sniffed, not hardcoded: with no ffmpeg the 'thumb' of an image IS the
    # image (png/webp), and claiming image/jpeg for it is a lie the browser has
    # to sniff its way out of.
    return send_file(tp)


@app.route('/api/media/gallery/file')
def media_gallery_file():
    """Stream a gallery file into the lightbox (Range-aware via Flask)."""
    import media_gallery as mg
    rp = mg.under_root(request.args.get('path') or '')
    if rp is None or not os.path.isfile(rp):
        return '', 404
    return send_file(rp, conditional=True)


@app.route('/api/media/gallery/preview')
def media_gallery_preview():
    """WebM copy of a video, for a window that cannot decode H.264.

    The desktop AppImage is a QtWebEngine view, and that build ships without
    proprietary codecs — an MP4 lightbox in it is a black frame plus
    MEDIA_ERR_SRC_NOT_SUPPORTED, while the identical clip plays in any real
    browser. The card only asks for this when its own canPlayType probe says the
    original is undecodable, so nothing is ever transcoded for a browser that
    can play it. 404 = no copy possible (no ffmpeg, source too big, encode
    failed); the card then says so, and Reveal still opens the real file.
    """
    import media_gallery as mg
    pp = mg.preview_for(request.args.get('path') or '')
    if not pp:
        return '', 404
    return send_file(pp, mimetype='video/webm', conditional=True)


@app.route('/api/media/gallery/codec-test.mp4')
def media_gallery_codec_test():
    """Tiny H.264/AAC clip the Media Curation card decodes to find out whether
    this window REALLY plays MP4 — canPlayType's answer is unreliable (it says
    'probably' to builds that then stall silently). 404 when no ffmpeg: the card
    falls back to its heuristic, same as before this route existed."""
    import media_gallery as mg
    p = mg.codec_test_clip()
    if not p:
        return '', 404
    resp = send_file(p, mimetype='video/mp4', conditional=True)
    resp.headers['Cache-Control'] = 'public, max-age=86400'
    return resp


@app.route('/api/media/gallery/trash', methods=['POST'])
def media_gallery_trash():
    import media_gallery as mg
    body = request.get_json(silent=True) or {}
    paths = body.get('paths') or ([body['path']] if body.get('path') else [])
    if not paths:
        return jsonify({'success': False, 'message': 'no paths'}), 400
    results, ok_n = [], 0
    for p in paths:
        ok, msg = mg.to_trash(p)
        results.append({'path': p, 'ok': ok, 'message': msg})
        ok_n += 1 if ok else 0
    mg.scan_gallery(refresh=True)  # the index must forget what we trashed
    return jsonify({'success': ok_n > 0, 'trashed': ok_n, 'results': results})


@app.route('/api/media/gallery/reveal', methods=['POST'])
def media_gallery_reveal():
    import media_gallery as mg
    body = request.get_json(silent=True) or {}
    ok, msg = mg.reveal_folder(body.get('path') or '')
    return jsonify({'success': ok, 'message': msg}), (200 if ok else 500)


@app.route('/api/services/generate', methods=['POST'])
def generate_service():
    """Generate a service entry + start/stop scripts from loader + model + params.

    Body: {loader, model?, gpus?, port?, params?}
    Writes into config/services.json (marked generated:true) and returns the key.
    The backend must be restarted to pick up the new service (config-reload gotcha).
    """
    data = request.get_json(silent=True) or {}
    loader = get_loader(data.get('loader'))
    if not loader:
        return jsonify({'success': False, 'message': f"Unknown loader: {data.get('loader')}"}), 400
    if not loader.detect()['installed']:
        return jsonify({'success': False, 'message': f"{loader.name} is not installed on this machine"}), 400
    model = data.get('model') or None
    if loader.requires_model and not model:
        return jsonify({'success': False, 'message': 'model is required for this loader'}), 400
    gpus = data.get('gpus') or []
    if not gpus:
        # The Add-service dialog no longer asks for cards: vLLM/Radiance default
        # to the whole machine (the card picker on the service card is the
        # primary control); single-card backends (Paiton) and the rest get the
        # first card.
        cards = sorted({g['index'] for g in get_gpu_info()}) or [0]
        gpus = cards if loader.key in ('vllm', 'radiance') else cards[:1]
    port = loader.fixed_port if loader.fixed_port else int(data.get('port') or next_free_port())
    if not loader.fixed_port and data.get('port'):
        if _port_in_use(port):
            return jsonify({'success': False, 'message': f'Port {port} is already in use — pick a free port'}), 400
        # Nothing listening is not proof the port is free to CONFIGURE. A second
        # service on a port another (even stopped) service already owns is
        # indistinguishable from it — the process is identified by model + port, so
        # both cards resolve to one pid, and Stop on one gets answered by the
        # other's watchdog restarting the engine. (Hit on the Windows VM: the
        # dialog submitted twice and produced two llama.cpp services on 8010.)
        clash = next((k for k, v in SERVICES.items() if int(v.get('port') or 0) == port), None)
        if clash:
            return jsonify({'success': False,
                            'message': f'Port {port} is already configured on service "{clash}" — pick a free port'}), 400
    key = make_service_key(loader.key, model or loader.key)
    existing = set(SERVICES.keys())
    if key in existing:
        i = 2
        while f'{key}_{i}' in existing:
            i += 1
        key = f'{key}_{i}'
    try:
        result = loader.build_service(key, model, {
            'gpus': gpus,
            'port': port,
            'native_window': _model_native_window(model, {'loader': loader.key}),
            **(data.get('params') or {}),
        })
    except (FileNotFoundError, ValueError) as e:
        # The loader's message is user-facing ("re-pick the model on this
        # service card", "pick a different model") — surface it as a clean
        # 400 instead of a 500 HTML error page, which the frontend chokes on
        # as an unparsable "json error" toast.
        return jsonify({'success': False, 'message': str(e)}), 400
    # Store the model name in the service config so the card can display it.
    if model:
        result['service']['model'] = model
    SERVICES[key] = result['service']
    save_services_config()
    # Baseline: paiton/vllm/lmstudio services get a bound Hermes chat profile at
    # creation time (lmstudio -> its own :45987 profile; the default
    # profile used by the vLLM :8000 service is untouched). Strata is experimental and uses its
    # own per-family/model profile derivation. Creation failure never blocks
    # service creation — the chat button creates the profile on first use as a
    # fallback.
    try:
        if key.startswith('strata_'):
            _ensure_strata_hermes_profile(key, result['service'])
        else:
            _ensure_hermes_profile(key, result['service'])
    except Exception as e:
        return jsonify({
            'success': True,
            'key': key,
            'service': result['service'],
            'note': 'Restart the manager backend to activate the new service.',
            'warning': f'Service created, but the Hermes chat profile could not be prepared: {e}',
        })
    return jsonify({
        'success': True,
        'key': key,
        'service': result['service'],
        'note': 'Restart the manager backend to activate the new service.',
    })

# --- Autostart: does the Manager answer its OWN ports after a reboot? -------
# One toggle, three hosts:
#   Linux with units    — the systemd user units (setup.sh installs
#                         vllm-manager-*, the AppImage's install-service
#                         installs llm-manager-*)
#   Windows             — the two scheduled tasks windows\setup.ps1 registers
#   AppImage, no units  — the window runs a PRIVATE backend inside its own
#                         process (app-run mode), so there is nothing to
#                         enable. Turning the toggle on there makes the
#                         AppImage install its own units
#                         (`install-service enable-only`): the window becomes
#                         the service, which is what opening the dashboard in
#                         a plain browser after a reboot needs.
# Enable never means start: the stack that owns the ports right now keeps
# them, and the units/tasks take them at the next boot or logon. State is
# always read back from the service manager — never replayed from the last
# value we set (an edited unit file, a manual `systemctl disable` and a
# machine move all have to show up here honestly).

MANAGER_UNITS = ['vllm-manager-backend', 'vllm-manager-frontend']  # Windows task names; Linux uses _unit_names()


def _unit_file_dir():
    """Where the user's systemd units live — one seam so the tests can point it
    at a temp dir instead of the developer's real ~/.config."""
    return Path.home() / '.config' / 'systemd' / 'user'


# Families in the order `enable` arms them when more than one is installed.
# _UNIT_FAMILIES (restart paths) is ordered the other way round on purpose —
# there the RUNNING one wins first. Here nothing is running, so the tie goes to
# the AppImage's family: it is the one AppRun's install-service writes, and
# AppRun's installed_unit_family() iterates in this same order, so the shell and
# this API can never arm different units on the same box.
_INSTALL_ORDER = ('llm-manager', 'vllm-manager')


def _installed_unit_families():
    """Every systemd user unit family with both unit files present.

    _active_unit_family() answers 'is it running', which is the wrong question
    here: an installed-but-stopped family is still what `enable` must aim at.
    Same rule as AppRun's installed_unit_family() — both unit FILES present —
    so the shell and the API cannot disagree about who owns autostart.
    More than one is a real problem, not a detail: two enabled families both
    grab the dashboard port at login and the frontend crash-loops, so it gets
    reported rather than hidden behind whichever name sorts first.
    """
    if pc.IS_WINDOWS:
        return []
    unit_dir = _unit_file_dir()
    return [fam for fam in _INSTALL_ORDER
            if all((unit_dir / f'{fam}-{c}.service').exists() for c in ('backend', 'frontend'))]


def _installed_unit_family():
    return (_installed_unit_families() or [''])[0]


def _family_conflict_note(families, family):
    """One sentence when more than one unit family sits on this box, '' when
    only one does. Two families both armed for login each book the dashboard
    port and the frontend restart-loops — the toggle has to name which one it
    controls and how to remove the other, instead of letting it surface as a
    dashboard that comes up and dies after every reboot."""
    if len(families) < 2:
        return ''
    others = ', '.join(f for f in families if f != family)
    return (f' Note: {others} is installed too. Only one family can hold the dashboard '
            f'port at login — this toggle controls {family}; remove the other install '
            f'(systemctl --user disable --now {others}-backend.service '
            f'{others}-frontend.service, then delete its unit files).')


def _arm_family():
    """Which family a toggle should talk to — the single precedence shared by
    the state read and the POST, so the units named in the message are always
    the units systemctl was asked about.

    The running family wins only if its unit FILES exist: 'active' without
    files means the window launched the stack directly, and there is nothing to
    enable — the caller must go through install-service instead. With two
    families installed, the running one is what a boot start continues; with
    none running, the AppImage's (_INSTALL_ORDER) is what its install-service
    wrote and what AppRun's own shell would pick.
    """
    fams = _installed_unit_families()
    if not fams:
        return ''
    active = _active_unit_family()
    return active if active in fams else fams[0]


def _unit_property(unit, prop):
    """One `systemctl --user is-<prop>` answer, '' when it cannot be read (unit
    missing, systemctl errored, timeout): an unreadable unit is never counted as
    enabled or active, so a broken read degrades to 'off' instead of a false 'on'.

    The Windows / no-systemd arm lives here rather than only in the callers
    because this is a shared primitive: on a box with no systemd the honest
    answer is '' (unknown = off), not a FileNotFoundError out of a settings read.
    """
    if pc.IS_WINDOWS or not shutil.which('systemctl'):
        return ''
    try:
        r = subprocess.run(['systemctl', '--user', f'is-{prop}', f'{unit}.service'],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ''
    return (r.stdout or '').strip()


def _unit_enabled(unit):
    return _unit_property(unit, 'enabled') == 'enabled'


def _unit_active(unit):
    return _unit_property(unit, 'active') == 'active'


# A shell unit is a frontend that serves the dashboard port BY ITSELF: the Rust
# port's `manager shell` (rust-live.sh on Linux, packaging/llm-manager-rust.service)
# replaces `<family>-frontend`, so a box can hold its dashboard port with no Next
# unit anywhere. If the toggle only ever names the Next unit it both misreads the
# boot state (a box that DOES come back reads 'off' because the Next unit is
# deliberately disabled) and arms a frontend that can only crash-loop onto the
# port the shell already holds.
_SHELL_FRONTEND_UNITS = ('llm-manager-rust',)


def _shell_unit_names():
    """Shell units on this box, by unit-FILE presence — the same test
    _installed_unit_families() uses, so the read and the write agree."""
    if pc.IS_WINDOWS:
        return []
    unit_dir = _unit_file_dir()
    return [u for u in _SHELL_FRONTEND_UNITS if (unit_dir / f'{u}.service').exists()]


def _boot_frontend_unit(units):
    """The ONE unit that owns the dashboard port, chosen from the units already
    read (not by probing again, so the read and the write cannot disagree): the
    one running now, then the one already armed, then the family's own
    `<...>-frontend` (the historical answer, so a box with no shell unit behaves
    as it always did), then any frontend-shaped unit."""
    fe = [u for u in units if not u.endswith('-backend')]
    if not fe:
        return ''
    for key in ('active', 'enabled'):
        for u in fe:
            if units[u][key]:
                return u
    for u in fe:
        if u.endswith('-frontend'):
            return u
    return fe[0]


def _armed_frontend_units(units):
    """Every frontend-shaped unit currently armed — the set a 'disable' has to
    clear so 'off' really means nothing takes the dashboard port at login."""
    return [u for u in units if not u.endswith('-backend') and units[u]['enabled']]


def _autostart_unit_targets(family, units, enable=True):
    """Exactly which units a toggle writes.

    Enable: the backend plus the one frontend that owns the port
    (_boot_frontend_unit), so arming a Rust-shell box enables
    llm-manager-rust.service and leaves the deliberately-disabled Next unit
    alone — enabling THAT would book a second frontend onto the port the shell
    already holds (bind failure, restart-loop) while the unit that answers at
    boot stayed unarmed.
    Disable: the backend plus every armed frontend.
    """
    backends = ([f'{family}-backend'] if family
                else [u for u in units if u.endswith('-backend')])
    if not enable:
        armed = _armed_frontend_units(units)
        frontends = armed or [u for u in units if not u.endswith('-backend')] or \
                    ([f'{family}-frontend'] if family else [])
        return backends + frontends
    fe = _boot_frontend_unit(units) or (f'{family}-frontend' if family else '')
    return backends + [u for u in [fe] if u]


def _autostart_units():
    """Per-unit {enabled, active}, read from systemd / the task scheduler.

    The family comes from `_arm_family()` — the family whose unit FILES exist
    (preferring the one whose ports answer when both are installed), which is
    also what the POST writes. The old order asked the port-answering family
    first even when only the other family's unit files existed: `is-enabled` for
    a unit that does not exist is a silent 'disabled', so a box whose dashboard
    port is held by the AppImage or the Rust shell reported a working boot state
    as off, and a click then wrote units that were never installed.
    """
    out = {}
    if pc.IS_WINDOWS:
        states = pc.win_task_states()
        backend_port, frontend_port = pc.windows_manager_ports()
        ports = {'vllm-manager-backend': int(os.environ.get('PORT', backend_port)),
                 'vllm-manager-frontend': frontend_port}
        for u in MANAGER_UNITS:
            out[u] = {'enabled': u in states and states[u] != 'Disabled',
                      'active': _port_in_use(ports[u])}
        return out
    if not shutil.which('systemctl'):
        # No service manager to ask. Answering with nothing lets
        # manager_autostart_state() report platform 'none'; asking anyway raises
        # FileNotFoundError out of a settings read on a container, WSL1 or any
        # non-systemd host (measured on a Windows CI runner, where the systemd
        # branch crashed with WinError 2 instead of saying 'no systemd here').
        return out
    fam = _arm_family() or _UNIT_FAMILIES[0]
    for u in [f'{fam}-{c}' for c in ('backend', 'frontend')] + _shell_unit_names():
        out[u] = {'enabled': _unit_enabled(u), 'active': _unit_active(u)}
    return out


def manager_autostart_state():
    """Everything the Settings toggle needs: what is installed, what is
    enabled, how this Manager is running right now, and what turning the
    toggle would actually do."""
    units = _autostart_units()
    appimage = os.environ.get('APPIMAGE') or ''
    if pc.IS_WINDOWS:
        platform, family, families = 'windows', '', []
        installed = bool(pc.win_task_states())
        running = installed
    elif shutil.which('systemctl'):
        platform = 'systemd'
        # One precedence, shared with the POST (_arm_family), so what the
        # toggle claims to control and what it then controls are the same units.
        families = _installed_unit_families()
        family = _arm_family()
        installed = bool(families)
        running = bool(_active_unit_family())
    else:
        platform, family, families, installed, running = 'none', '', [], False, False
    # 'service' means the units/tasks are what answers the ports today. An
    # AppImage holding the ports inside its own window is 'app-run' — the state
    # the reboot question is asked about most often, and the one that used to be
    # invisible.
    mode = 'service' if running else ('app-run' if appimage else 'adhoc')
    # The boot answer is the backend plus ONE frontend. Where a shell unit (the
    # Rust `manager shell`) owns the dashboard port, the family's frontend unit
    # is disabled ON PURPOSE — averaging it in would call a stack that does come
    # back at boot 'off', and the toggle would arm a crash-loop. Windows answers
    # from its task list, which has no shell unit yet.
    boot_fe = _boot_frontend_unit(units) if platform == 'systemd' else ''
    boot = ({k: v for k, v in units.items() if k == boot_fe or k.endswith('-backend')}
            if platform == 'systemd' else units)
    enabled = bool(boot) and all(v['enabled'] for v in boot.values())
    active = bool(boot) and any(v['active'] for v in boot.values())
    if platform == 'none':
        message = ('No systemd here, so this Manager cannot start itself at boot '
                   '(run it yourself, or install it with setup.sh on a systemd host).')
    elif not installed:
        message = ('Nothing is installed to start at boot yet. '
                   + ('The AppImage installs its services when you turn this on.'
                      if appimage else
                      'Run ./setup.sh (Linux) or install-manager.ps1 (Windows) first.'))
    elif enabled:
        message = ('On — the Manager answers its own ports after the next boot or logon, '
                   'so the dashboard opens in a plain browser with the app closed.')
    else:
        message = 'Off — the Manager answers only while it is running.'
    if platform == 'systemd':
        message += _family_conflict_note(families, family)
        # Two frontends armed for one dashboard port is a real boot failure
        # (the loser restart-loops), and a shell frontend is invisible unless the
        # message names the unit that actually owns the port.
        armed_fe = _armed_frontend_units(units)
        if len(armed_fe) > 1:
            losers = ' '.join(f'{u}.service' for u in armed_fe if u != boot_fe)
            message += (f' Note: {", ".join(armed_fe)} are all armed for the dashboard port. '
                        f'Only one can hold it at login — {boot_fe} wins, the other will '
                        f'restart-loop. Remove the other with: systemctl --user disable --now {losers}')
        elif boot_fe and boot_fe != f'{family}-frontend':
            message += (f' The dashboard port belongs to {boot_fe}.service (shell frontend); '
                        f'{family}-frontend.service stays off so nothing else books the port.')
    return {'success': True, 'platform': platform, 'installed': installed,
            'enabled': enabled, 'active': active, 'family': family, 'mode': mode,
            'families': families, 'frontend_unit': boot_fe,
            'shell_units': _shell_unit_names(),
            'appimage': bool(appimage), 'can_install': bool(appimage) and platform == 'systemd',
            'units': units, 'message': message}


@app.route('/api/autostart')
def get_autostart():
    return jsonify(manager_autostart_state())

@app.route('/api/autostart', methods=['POST'])
def set_autostart():
    data = request.get_json(silent=True) or {}
    enabled = bool(data.get('enabled'))
    # 'service' (the default here) means the boot units/tasks. The login-window
    # entry is written by the AppImage's own shell, which stops its service
    # first; this backend writing it too would double-book the same login with
    # the units, so a window ask gets refused rather than served as a service ask.
    target = str(data.get('target', 'service')).strip().lower()
    if target == 'window':
        return jsonify({'success': False, 'message':
            'the login-window entry belongs to the AppImage '
            '(Settings → open Manager at login); this endpoint serves the '
            'boot service'}), 400
    if target != 'service':
        return jsonify({'success': False,
                        'message': f'unknown autostart target: {target}'}), 400
    if pc.IS_WINDOWS:
        # Missing tasks is a different answer than disabled tasks: saying 'off'
        # for a Manager that was never installed would promise a boot start
        # that nothing performs.
        if not pc.win_task_states():
            return jsonify({'success': False, 'message':
                'No Manager scheduled tasks on this machine, so there is nothing to '
                'start at boot. Install the Manager (windows\\install-manager.ps1) — '
                'it registers the two tasks — then turn this on.'}), 409
        ok, output = pc.set_win_tasks_enabled(enabled)
        msg = ('Start at boot on — the Manager answers its ports after the next boot or logon.'
               if enabled else
               'Start at boot off — the Manager will not come back by itself '
               '(what is running keeps running).')
        return jsonify({'success': ok, 'message': msg if ok else output,
                        'output': output, 'state': manager_autostart_state()})
    # One precedence, shared with the state read (_arm_family): the running
    # family when its unit files exist, otherwise the family the AppImage's
    # install-service wrote. No unit files at all is the 'become the service'
    # case below, so a probe of units that do not exist would only log noise.
    family = _arm_family()
    if not family:
        appimage = os.environ.get('APPIMAGE') or ''
        if not (appimage and os.path.exists(appimage)):
            return jsonify({'success': False, 'message':
                'No Manager systemd units are installed, so there is nothing to enable. '
                'Run ./setup.sh for a repo install, or start the Manager from its '
                'AppImage — it installs the services when you turn this on.'}), 409
        if not enabled:
            return jsonify({'success': True,
                            'message': 'Start at boot off — nothing was installed, '
                                       'so nothing starts itself.',
                            'state': manager_autostart_state()})
        # The AppImage becomes the service. 'enable-only' writes and enables the
        # units WITHOUT stopping the stack that owns the ports: called from
        # inside the Manager, the plain install-service would stop the very
        # process serving this click. The units take the ports at the next
        # login; the in-window service switch does the handover today.
        r = subprocess.run([appimage, 'install-service', 'enable-only'],
                           capture_output=True, text=True, timeout=180)
        ok = r.returncode == 0
        state = manager_autostart_state()
        return jsonify({'success': ok,
                        'message': (('Start at boot on — the AppImage installed the Manager '
                                     'services; they take over at your next login. Nothing '
                                     'restarted now — use the service switch in the window to '
                                     'hand over today.')
                                    + _family_conflict_note(state['families'],
                                                            state['family'])) if ok
                                   else (r.stdout + r.stderr).strip()[:400],
                        'state': state})
    verb = 'enable' if enabled else 'disable'
    # Backend plus the frontend that actually owns the dashboard port — the same
    # precedence the state read used, so the toast names the units systemctl was
    # really asked about (on a Rust-shell box that is llm-manager-rust.service,
    # not a Next unit that would crash-loop onto a busy port).
    targets = _autostart_unit_targets(family, _autostart_units(), enable=enabled)
    r = subprocess.run(['systemctl', '--user', verb] +
                       [f'{u}.service' for u in targets],
                       capture_output=True, text=True, timeout=15)
    ok = r.returncode == 0
    named = ', '.join(f'{u}.service' for u in targets)
    # The click's own answer carries the same two-installs warning the panel
    # shows, so a user who only reads the toast still learns the other family
    # will fight for the port at login.
    done = (f'Start at boot {"on" if enabled else "off"} — {named} '
            f'{"are" if len(targets) > 1 else "is"} now {verb}d.'
            ) + _family_conflict_note(_installed_unit_families(), family)
    return jsonify({'success': ok,
                    'message': done if ok else (r.stdout + r.stderr).strip()[:400],
                    'output': (r.stdout + r.stderr).strip(),
                    'state': manager_autostart_state()})

# --- ComfyUI per-image generation tracking (queue-diff across polls) ---
# The card polls /api/comfyui/status every 2s; each poll diffs the queue so
# completed prompts yield a queue->done time. State resets on backend restart.
COMFYUI_STATE = {
    'gen_times': deque(maxlen=50),  # seconds per completed image (last 50)
    'total_images': 0,
    'seen': {},                     # prompt_id -> first-seen epoch (pending or running)
}

@app.route('/api/comfyui/status')
def get_comfyui_status():
    """Proxy the ComfyUI API (liveness, queue, device) + track per-image gen time.
    Finds ANY running ComfyUI server (headless or GUI) on whatever port it
    listens on — not hardcoded to :8188."""
    import requests
    instances = _find_comfyui_servers()
    result = {
        'running': False, 'queue_running': 0, 'queue_pending': 0, 'devices': [],
        'avg_gen_s': None, 'last_gen_s': None, 'total_images': 0, 'current_gen_s': None,
        'port': instances[0][0] if instances else None,
        'instances': [{'port': p} for p, _ in instances],
    }
    # Persistent media counters (totals ledger) — shown on the card even
    # while stopped; the 5-s background poller is what updates them.
    with TOTALS_LOCK:
        _cu = _load_totals().get('comfyui') or {}
        result['media_images'] = int(_cu.get('images', 0))
        result['media_videos'] = int(_cu.get('videos', 0))
        result['media_audio'] = int(_cu.get('audio', 0))
    if not instances:
        return jsonify(result)
    # Dual-GPU rigs run one ComfyUI per card on its own port: poll every
    # server and aggregate queues/devices, so the card tracks the whole
    # rig, not just the first instance found.
    queues = []
    for _port, _pid in instances:
        try:
            # ComfyUI >= 0.45 removed /api/health — use /api/queue for liveness
            qr = requests.get(f'http://127.0.0.1:{_port}/api/queue', timeout=3)
            if qr.status_code == 200:
                result['running'] = True
                queues.append((_port, qr))
        except Exception:
            continue
    if not queues:
        return jsonify(result)
    running, pending = [], []
    for _port, qr in queues:
        try:
            _q = qr.json()
        except Exception:
            _q = {}
        running += _q.get('queue_running', [])
        pending += _q.get('queue_pending', [])
        try:
            ss = requests.get(f'http://127.0.0.1:{_port}/api/system_stats', timeout=3).json()
            for inst in result['instances']:
                if inst['port'] == _port:
                    inst['devices'] = [d.get('name', '') for d in ss.get('devices', [])]
        except Exception:
            pass
    result['queue_running'] = len(running)
    result['queue_pending'] = len(pending)
    _seen_devs = set()
    for inst in result['instances']:
        for _name in inst.get('devices', []):
            if _name and _name not in _seen_devs:
                _seen_devs.add(_name)
                result['devices'].append({'name': _name})

    # --- queue-diff: prompts that left the queue since we first saw them ---
    now = time.time()
    active_ids = [item[0] for item in running + pending]
    for pid in active_ids:
        COMFYUI_STATE['seen'].setdefault(pid, now)
    for pid in list(COMFYUI_STATE['seen']):
        if pid not in active_ids:
            gen_s = now - COMFYUI_STATE['seen'].pop(pid)
            if gen_s < 600:  # >10min = stale id (ComfyUI/backend restart), don't count
                COMFYUI_STATE['gen_times'].append(gen_s)
                COMFYUI_STATE['total_images'] += 1
    if COMFYUI_STATE['gen_times']:
        result['avg_gen_s'] = round(sum(COMFYUI_STATE['gen_times']) / len(COMFYUI_STATE['gen_times']), 1)
        result['last_gen_s'] = round(COMFYUI_STATE['gen_times'][-1], 1)
    if running:
        pid = running[0][0]
        if pid in COMFYUI_STATE['seen']:
            result['current_gen_s'] = round(now - COMFYUI_STATE['seen'][pid], 1)
    result['total_images'] = COMFYUI_STATE['total_images']

    return jsonify(result)

# --- ComfyUI stop (kill button) ---
# The headless launcher's Python. It used to be a CONSTANT RELATIVE path
# ('.venv/bin/python … main.py', cwd=<checkout>) so that a request-supplied dir
# could never enter argv (CodeQL #157). That shape is wrong on Windows:
# CreateProcess resolves a relative program path against the CALLER's cwd (the
# Manager's own install dir, which has its own .venv), not the child's — so
# ComfyUI was launched with the Manager's interpreter and died on its first
# import ('ModuleNotFoundError: No module named PIL'). POSIX forks and chdirs
# before exec, which is why Linux never showed it. Same protection, absolute
# spelling: the path comes only from the already-validated checkout and is
# re-checked to stay inside it, so a symlinked .venv cannot point argv
# somewhere else. Both the launch and the matcher below read it the same way.
def _comfy_python(comfy_dir):
    """Absolute interpreter of a checkout's venv, or None if it escapes it."""
    prog = Path(pc.venv_bin(comfy_dir / '.venv', 'python'))
    from traincenter import security as tc_security
    if not tc_security.under_root(prog, comfy_dir):
        return None
    return str(prog)


def _is_venv_python(tok):
    """True if argv[0] is a venv interpreter — absolute (today) or the old
    constant relative spelling (a ComfyUI started before this fix)."""
    norm = str(tok).replace('\\', '/')
    base = norm.rsplit('/', 1)[-1].lower()
    if base not in ('python', 'python.exe', 'python3', 'python3.exe'):
        return False
    return '/.venv/' in ('/' + norm)


def _comfyui_cmdline_match(cmd):
    """True if a process cmdline looks like a ComfyUI server — headless
    (python main.py from a ComfyUI checkout) or the GUI desktop app
    (standalone env / desktop launcher)."""
    if not cmd:
        return False
    if 'main.py' in cmd and ('ComfyUI' in cmd or 'comfyui' in cmd):
        return True
    # Headless launches from this manager: a venv interpreter + main.py
    # (start_comfyui; absolute since the Windows fix, relative before it).
    head = cmd.split()[:1]
    if head and 'main.py' in cmd and _is_venv_python(head[0]):
        return True
    if 'comfyui-desktop' in cmd or 'comfyui-standalone' in cmd:
        return True
    if 'ComfyUI-Installs' in cmd:
        return True
    return False

def _find_comfyui_servers():
    """ALL running ComfyUI servers as [(port, pid), ...]. A dual-GPU rig runs
    one instance per card on its own port (comfyui-9700.sh :8188 +
    comfyui-9070.sh :8189); status and media counting must walk every one,
    not just the first match."""
    servers = []
    try:
        for conn in psutil.net_connections(kind='tcp'):
            if conn.laddr and conn.pid and conn.status == 'LISTEN':
                try:
                    p = psutil.Process(conn.pid)
                    cmd = ' '.join(p.cmdline() or [])
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
                if _comfyui_cmdline_match(cmd):
                    pair = (conn.laddr.port, conn.pid)
                    if pair not in servers:
                        servers.append(pair)
    except Exception:
        pass
    if servers:
        return sorted(servers)
    for p in psutil.process_iter(['pid', 'cmdline']):
        try:
            cmd = ' '.join(p.info.get('cmdline') or [])
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        if _comfyui_cmdline_match(cmd):
            return [(8188, p.pid)]
    return []

def _find_comfyui_server():
    """Find a running ComfyUI server (ANY launch mode: headless or GUI):
    (port, pid) or (None, None). Primary: a TCP listener whose process
    cmdline matches; fallback: process scan (port unknown -> default 8188)."""
    servers = _find_comfyui_servers()
    return servers[0] if servers else (None, None)

def _find_comfyui_pids():
    """PIDs of any running ComfyUI (headless or GUI): every listener on a
    matching port + every process whose cmdline matches (covers the GUI
    launcher and its child server)."""
    pids = set()
    try:
        for conn in psutil.net_connections(kind='tcp'):
            if conn.laddr and conn.pid and conn.status == 'LISTEN':
                try:
                    p = psutil.Process(conn.pid)
                    cmd = ' '.join(p.cmdline() or [])
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
                if _comfyui_cmdline_match(cmd):
                    pids.add(conn.pid)
    except Exception:
        pass
    for p in psutil.process_iter(['pid', 'cmdline']):
        try:
            cmd = ' '.join(p.info.get('cmdline') or [])
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        if _comfyui_cmdline_match(cmd):
            pids.add(p.pid)
    return sorted(pids)

@app.route('/api/comfyui/stop', methods=['POST'])
def stop_comfyui():
    r"""Stop the headless ComfyUI server (SIGTERM, then SIGKILL if needed).

    The whole tree goes, children first. A Windows venv launch is a redirector:
    .venv\Scripts\python.exe re-execs the BASE interpreter as a child, and that
    child — not the pid we recorded — owns port 8188 (proved on a Windows
    guest). Its argv carries no ComfyUI path, so the cmdline matcher cannot see
    it and a cmdline-only kill would answer 'killed' while the server keeps
    listening. Killing the tree also takes the worker children a real ComfyUI
    spawns on Linux.
    """
    roots = _find_comfyui_pids()
    if not roots:
        return jsonify({'ok': False, 'error': 'ComfyUI not running', 'pids': []})
    pids = list(roots)
    for pid in roots:
        try:
            pids = [c.pid for c in psutil.Process(pid).children(recursive=True)] + pids
        except psutil.NoSuchProcess:
            pass
    for pid in pids:
        try:
            psutil.Process(pid).terminate()
        except psutil.NoSuchProcess:
            pass
    time.sleep(3)  # grace period
    for pid in pids:
        try:
            p = psutil.Process(pid)
            if p.status() == psutil.STATUS_ZOMBIE:
                continue
            p.kill()
        except psutil.NoSuchProcess:
            pass
    return jsonify({'ok': True, 'killed': sorted(set(pids))})


@app.route('/api/comfyui/start', methods=['POST'])
def start_comfyui():
    """Start the headless ComfyUI server on the chosen GPU(s).

    Body: {gpu: <int index or list of indices>, dir?: <checkout path, default
    ~/ComfyUI-plain>}. Mirrors the ~/Desktop/AI/comfyui-9700.sh / -9070.sh
    launchers (same flags, same log file) but takes the GPU index from the
    request instead of hardcoding it. Works on AMD (HIP_VISIBLE_DEVICES) and
    NVIDIA (CUDA_VISIBLE_DEVICES) — both are set.

    A list of indices makes every picked card visible to one ComfyUI process:
    the first (lowest) index is the primary device, and nodes that accept a
    device input (ComfyUI-GGUF loaders, and the MultiGPU-style packs) can pin
    their model/section to the other card — which is how a workflow spreads
    across both cards to fit when one card's VRAM is not enough. ComfyUI core
    has no --multi-gpu flag, so no flag is added (unknown args crash its
    argparse); visibility alone is what enables the split.
    """
    body = request.get_json(silent=True) or {}
    gpu = body.get('gpu')

    def _valid_idx(g):
        return isinstance(g, int) and not isinstance(g, bool) and g >= 0

    if _valid_idx(gpu):
        gpu_idx = [gpu]
    elif isinstance(gpu, list) and gpu and all(_valid_idx(g) for g in gpu):
        gpu_idx = sorted(set(gpu))
    elif gpu is None or (isinstance(gpu, list) and not gpu):
        # No index at all means the box has no accelerator to pick, and a
        # request cannot name one the picker never rendered. A GPU-less install
        # was therefore unstartable: the UI sent gpu=null, this gate answered
        # 400, and the `--cpu` escape below could never run (proved on a Windows
        # guest whose only video device is the Microsoft Basic Display Adapter).
        # An empty list means the same thing as an omitted key: no card.
        gpu_idx = []
    else:
        return jsonify({'success': False, 'message':
                        'gpu must be a non-negative integer index, or a list of indices for both cards'}), 400

    pids = _find_comfyui_pids()
    if pids:
        return jsonify({'success': False, 'message': f'ComfyUI is already running (pid {pids[0]}) — stop it first'}), 400

    # Default port 8188 must be free (or already a ComfyUI we missed).
    try:
        for conn in psutil.net_connections(kind='tcp'):
            if conn.laddr and conn.laddr.port == 8188 and conn.status == 'LISTEN' and conn.pid:
                try:
                    cmd = ' '.join(psutil.Process(conn.pid).cmdline() or [])
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    cmd = ''
                if not _comfyui_cmdline_match(cmd):
                    return jsonify({'success': False, 'message': 'Port 8188 is in use by another process'}), 400
    except Exception:
        pass

    # CodeQL #157 (py/command-line-injection): the request-supplied dir is
    # validated (strict id class + home/data containment), the checkout and its
    # venv are verified to exist, and the interpreter path is then re-checked to
    # stay inside that checkout (_comfy_python) — so nothing unvalidated and no
    # escaping path ever reaches argv.
    from traincenter import security as tc_security
    try:
        comfy_dir = Path(tc_security.safe_path(body.get('dir') or '~/ComfyUI-plain', 'dir'))
    except tc_security.UnsafeValue as exc:
        return jsonify({'success': False, 'message': str(exc)}), 400
    # Contain to real install territory: home + the same external data roots
    # the Model Map scan accepts (/data, /mnt, /media). System paths (/etc,
    # /usr, …) stay unreachable; the main.py/venv gates below further limit
    # the flow to actual ComfyUI checkouts.
    _comfy_roots = [Path.home()] + [Path(r) for r in ('/data', '/mnt', '/media')]
    if not any(tc_security.under_root(comfy_dir, r) for r in _comfy_roots):
        return jsonify({'success': False,
                        'message': 'dir must live under your home folder or a /data, /mnt, /media mount'}), 400
    if not (comfy_dir / 'main.py').exists():
        return jsonify({'success': False, 'message': f'No ComfyUI checkout at {comfy_dir} — install it first'}), 400
    if not Path(pc.venv_python(comfy_dir / '.venv')).exists():
        return jsonify({'success': False, 'message': f'No venv at {comfy_dir} — install ComfyUI first'})
    comfy_py = _comfy_python(comfy_dir)
    if comfy_py is None:
        return jsonify({'success': False, 'message':
                        'that ComfyUI venv does not live inside the checkout — refusing to launch it'}), 400

    # The program entry is ABSOLUTE, resolved against the validated checkout.
    # A relative one is a Windows trap: CreateProcess has no fork-then-chdir, so
    # '.venv/Scripts/python.exe' resolves against OUR cwd (the Manager install
    # dir, which has its own .venv) instead of cwd=comfy_dir — ComfyUI then ran
    # on the Manager's interpreter and died importing PIL.
    cmd = [
        comfy_py, '-s', '-u', 'main.py',
        '--disable-assets', '--reserve-vram', '3',
    ]
    # ComfyUI's device state defaults to GPU and the only escape is --cpu: with
    # no CUDA/ROCm device behind it, it calls torch.cuda.current_device() at
    # import time and dies ('Torch not compiled with CUDA enabled'). Proved on a
    # Windows guest whose only video device is the Microsoft Basic Display
    # Adapter: that index exists for the GPU picker, torch sees zero devices. So
    # an index with no real accelerator behind it means CPU, same on a GPU-less
    # Linux box where get_gpu_info() returns nothing at all.
    cards = {g.get('index'): g for g in (get_gpu_info() or []) if isinstance(g, dict)}
    cpu_only = not any((cards.get(i) or {}).get('vendor') in ('amd', 'nvidia')
                       for i in gpu_idx)
    if cpu_only:
        cmd += ['--cpu']

    # Comfy Desktop instance model paths (same as the launch scripts)
    desktop_paths = Path.home() / '.local' / 'share' / 'comfyui-desktop-2' / 'instance-model-paths'
    if desktop_paths.is_dir():
        yamls = sorted(desktop_paths.glob('*.yaml'))
        if yamls:
            cmd += ['--extra-model-paths-config', str(yamls[-1])]
    # Shared input/output dirs (same as the launch scripts)
    shared = Path.home() / 'ComfyUI-Shared'
    if shared.is_dir():
        cmd += ['--input-directory', str(shared / 'input'), '--output-directory', str(shared / 'output')]

    env = dict(os.environ)
    dev_list = ','.join(str(g) for g in gpu_idx)
    # An empty dev_list is the point, not an oversight: with no card selected,
    # '' hides every device from torch, which is what --cpu above is for.
    env['HIP_VISIBLE_DEVICES'] = dev_list      # AMD ROCm
    env['CUDA_VISIBLE_DEVICES'] = dev_list     # NVIDIA
    env['GPU_RESOURCE_CACHE_SIZE'] = '0'       # ROCm DynamicVRAM state fix
    # Never leak the manager's Python env into ComfyUI — it is a different
    # venv, and PYTHONPATH/VIRTUAL_ENV from here would break its imports.
    for var in ('PYTHONPATH', 'VIRTUAL_ENV', 'PYTHONUNBUFFERED'):
        env.pop(var, None)

    log_dir = Path.home() / 'logs'
    log_dir.mkdir(exist_ok=True)
    log_file = log_dir / 'comfyui.log'
    try:
        with open(log_file, 'ab') as lf:
            proc = subprocess.Popen(
                cmd, stdout=lf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                env=env, cwd=str(comfy_dir),
                **pc.detached_kwargs(),  # detached — survives backend restarts
            )
    except Exception as e:
        return jsonify({'success': False, 'message': f'Failed to launch ComfyUI: {e}'}), 500

    gpu_out = gpu_idx[0] if len(gpu_idx) == 1 else (gpu_idx or None)
    if cpu_only:
        where = ('CPU (this box reports no accelerator to select)' if not gpu_idx
                 else f'CPU (no accelerator behind device index {gpu_idx[0]})')
    elif len(gpu_idx) == 1:
        where = f'GPU {gpu_idx[0]}'
    else:
        where = f'GPUs {gpu_idx[0]}+{gpu_idx[-1]} (node device inputs pin sections to either card)'
    return jsonify({'success': True, 'pid': proc.pid, 'gpu': gpu_out, 'dir': str(comfy_dir),
                    'message': f'ComfyUI starting on {where} (pid {proc.pid}) — the UI polls the server, give it ~10s'})

@app.route('/api/comfyui/logs')
def get_comfyui_logs():
    """Tail the headless ComfyUI log (launch scripts tee output to this file)."""
    log_file = str(Path.home() / 'logs' / 'comfyui.log')
    lines = request.args.get('lines', 200, type=int)
    try:
        if os.path.exists(log_file):
            return jsonify({'success': True, 'logs': tail_file(log_file, lines)})
        else:
            return jsonify({'success': False, 'message': 'No log file yet — launch ComfyUI via the Start button on the ComfyUI card (or ~/Desktop/AI/comfyui-9070.sh / -9700.sh); output is captured there'})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})

# --- Media engines (Radiance + Paiton media launchers) ---------------------
# The ComfyUI card doubles as the media-engine switch: ComfyUI keeps its own
# endpoints above; Radiance and Paiton media run as plain docker containers
# here (NOT services.json entries — no manager restart needed, one Stop
# button, and the MODEL CHATS sidebar lights them green while they run).
# Container naming mirrors the upstream launchers so containers started BY
# HAND from the repos are seen too: paiton-qwen-image21, paiton-minimax-h3-v12,
# paiton-ltx-2.5 (Paiton) and manager-media-radiance (Radiance).

MEDIA_RADIANCE_CONTAINER = 'manager-media-radiance'
MEDIA_RADIANCE_PORT = 8004  # media engine only; the LLM Radiance service keeps 8080

# Port/container/image digests mirror models/<X>/serve-docker.sh + launch.sh in
# github.com/Eliovp-BV/paiton-vllm-plugin (fetched 2026-12; the runtime lives
# only in the images, so we reproduce the docker run rather than clone the repo).
PAITON_MEDIA = {
    'qwen-image-21': {
        'name': 'Qwen-Image 2.1 (MXFP4)', 'kind': 'image', 'port': 8191,
        'container': 'paiton-qwen-image21',
        'image': 'ghcr.io/eliovp/paiton-vllm-plugin:qwen-image21-mxfp4-rdna4-v1.1.0',
        'cache': 'paiton-qwen-image21-cache', 'cache_host_path': False,
        'args': [], 'user': False, 'note': 'OpenAI-style image API on :8191; weights auto-download on first start',
        'url': 'https://github.com/Eliovp-BV/paiton-vllm-plugin/tree/main/models/Qwen-Image-2.1',
    },
    'minimax-h3': {
        'name': 'MiniMax H3 (video+audio)', 'kind': 'video', 'port': 30000,
        'container': 'paiton-minimax-h3-v12',
        'image': ('ghcr.io/eliovp/paiton-vllm-plugin:minimax-h3-rdna4-v1.2.1'
                  '@sha256:27e4c745bcf826b8d5ecc01eb61f53d325440a3785e7157e231881980cab2c5d'),
        'cache': str(Path.home() / '.cache' / 'paiton' / 'minimax-h3-v12'), 'cache_host_path': True,
        'args': ['http'], 'user': True,
        'note': 'POST /v1/videos/generations -> MP4 on :30000; first start downloads ~60 GB',
        'url': 'https://github.com/Eliovp-BV/paiton-vllm-plugin/tree/main/models/MiniMax-H3',
    },
    'ltx-2-5': {
        'name': 'LTX-2.5 (video+audio)', 'kind': 'video', 'port': 30000,
        'container': 'paiton-ltx-2.5',
        'image': ('ghcr.io/eliovp/paiton-vllm-plugin:ltx-2.5-rdna4-v0.1.0'
                  '@sha256:ec204b710b4536f1cb31785272d4996795522145d8abc7ccbc9442b9769c97a8'),
        'cache': 'paiton-ltx-2.5-cache', 'cache_host_path': False,
        'args': [], 'user': False,
        'note': 'Gated weights — needs an HF token accepted for EliovpAI/LTX-2.5-FP8-Paiton-RDNA4; :30000',
        'url': 'https://github.com/Eliovp-BV/paiton-vllm-plugin/tree/main/models/LTX-2.5',
    },
}


def _docker_container_state(name):
    """(running, present) for a container name.

    No docker on the machine is the ordinary case, not an error: a Windows
    install ships no docker, and this runs on the media card's 3-4s poll, so on a
    clean Windows box every poll raised FileNotFoundError out of Popen
    (WinError 2), /api/media/status answered 500, and the whole dashboard
    unmounted into its error boundary -- which then painted a sign-in card for a
    password that does not exist. Popen failing (CLI absent) and a non-zero exit
    (daemon down, bad filter) both mean the same thing here: no containers.
    """
    def _ps(*flags):
        try:
            r = subprocess.run(['docker', 'ps', *flags, '--filter', f'name=^{name}$'],
                               capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            return None
        return r if r.returncode == 0 else None

    r = _ps('-q')
    if r is None:
        return False, False
    if (r.stdout or '').strip():
        return True, True
    r = _ps('-a', '-q')
    return False, bool((r.stdout or '').strip()) if r is not None else False


def _media_docker_guard():
    """None if the Docker-backed media engines are drivable here, else the
    message to show instead of trying.

    Radiance and Paiton are Docker containers, and Linux/ROCm ones at that
    (--device /dev/kfd, host networking, os.getuid, stat -c). Both start routes
    called subprocess.run(['docker', …]) bare, so on a box without the docker
    CLI — every Windows install, any Linux that never installed Docker — the
    call raised FileNotFoundError and the global handler turned an ordinary
    missing prerequisite into '500 Internal error (FileNotFoundError)', a
    traceback in the manager log and an alert entry (measured on the Windows
    test install). A prerequisite check that answers in words is the whole fix.
    """
    if os.name != 'posix':
        return ('Radiance and Paiton run as Linux Docker containers, which this '
                'Windows install cannot run. Use ComfyUI or a Backend Installers '
                'engine for media generation here.')
    if shutil.which('docker') is None:
        return ('Docker is not installed, and Radiance and Paiton run as Docker '
                'containers. Install Docker, or use ComfyUI / a Backend '
                'Installers engine for media generation here.')
    return None


def _radiance_media_yaml(model_name, gpus, port):
    """Single-model media radiance.yaml: kind-aware — image/video/audio models
    size themselves, so NO max-model-len / kv-cache / rope keys (those are
    LLM-only and rejected or ignored for generator weights)."""
    from installer import RADIANCE_MODELS
    cfg = RADIANCE_MODELS[model_name]
    models_dir = Path.home() / 'radiance' / 'models'
    model_id = re.sub(r'[^a-z0-9]+', '-', model_name.lower()).strip('-')
    tp = len(gpus)
    cards = ', '.join(str(g) for g in gpus)
    yaml_text = f"""# Generated by LLM Manager (media engine, {cfg['kind']})
server:
  host: "::"
  port: {port}
cards: [{cards}]
memory:
  gpu-headroom-mib: 160
scheduler:
  load-timeout: 1800s
models:
  {model_id}:
    model: /models/{cfg['file']}
    tp: {tp}
"""
    out_dir = Path(_scripts_dir()) / 'media'
    out_dir.mkdir(parents=True, exist_ok=True)
    yaml_file = out_dir / 'radiance_media.yaml'
    yaml_file.write_text(yaml_text)
    return yaml_file, models_dir


def _hf_token():
    for p in (Path.home() / '.cache' / 'huggingface' / 'token',
              Path.home() / '.huggingface' / 'token'):
        try:
            tok = p.read_text().strip()
            if tok.startswith('hf_'):
                return tok
        except OSError:
            pass
    return None


_MEDIA_STATUS_TTL = 3.0
_MEDIA_STATUS_CACHE: dict = {'ts': 0.0, 'data': None}

@app.route('/api/media/status')
def media_status():
    # Two pollers (comfyui card 4s, system sidebar 5s) each ran a full
    # detect sweep (4x docker images + docker inspect/ps + comfy scan).
    # One shared 3s snapshot feeds both.
    c = _MEDIA_STATUS_CACHE
    now = time.time()
    if c['data'] is not None and now - c['ts'] < _MEDIA_STATUS_TTL:
        return jsonify(c['data'])
    from installer import RADIANCE_MODELS
    running, present = _docker_container_state(MEDIA_RADIANCE_CONTAINER)
    model = None
    if running:
        try:
            r = subprocess.run(['docker', 'inspect', '-f',
                                '{{ index .Config.Labels "manager.model" }}',
                                MEDIA_RADIANCE_CONTAINER],
                               capture_output=True, text=True, timeout=10)
            model = (r.stdout or '').strip() or None
        except (OSError, subprocess.SubprocessError):
            model = None
    paiton = []
    for slug, spec in PAITON_MEDIA.items():
        prun, _ = _docker_container_state(spec['container'])
        paiton.append({'slug': slug, 'name': spec['name'], 'kind': spec['kind'],
                       'running': prun, 'port': spec['port'], 'note': spec['note'],
                       'url': spec['url'],
                       # Experimental: we launch the container and arbitrate VRAM,
                       # but these images ship no UI we host and return media in
                       # the response, so nothing lands in the gallery. The flag
                       # drives the UI badge; flip it here when that changes.
                       'experimental': True})
    cport, _ = _find_comfyui_server()
    # Hardware chips for the three classic engines (the backend rows already
    # carry gpus/active from media_backends_status): same support matrix +
    # detected stack the installer cards show, so the media card can light
    # up which vendor this install actually runs on.
    def _gpu_info(slug, det):
        info = installer.main_gpu_info(slug, det)
        return {'gpus': info.get('gpus') or {}, 'active': info.get('active')} if info else None
    payload = {
        # The UI gates the Docker engines on this: on a box without the docker
        # CLI (every Windows install) Radiance/Paiton rows are listed by the
        # catalog regardless, and Start on them used to answer 500.
        'docker': {'available': _media_docker_guard() is None,
                   'message': _media_docker_guard()},
        'comfyui': {'running': cport is not None, 'port': cport or 8188,
                    'url': f"http://127.0.0.1:{cport or 8188}/",
                    'gpu': _gpu_info('comfyui', installer.detect_comfyui())},
        'radiance': {
            'running': running, 'model': model, 'port': MEDIA_RADIANCE_PORT,
            'url': f"http://127.0.0.1:{MEDIA_RADIANCE_PORT}/",
            'experimental': True,  # see the paiton note above
            # Sidebar rows and the media-card dropdown gate on this: after an
            # uninstall the catalog entries must vanish, not linger. Container
            # presence counts as installed (a stale-but-up container still needs
            # a visible Stop).
            'installed': bool(installer.detect_radiance().get('installed')) or running,
            'gpu': _gpu_info('radiance', installer.detect_radiance()),
            'models': [
                {'name': n, 'kind': c['kind'], 'size': c['size'], 'tp': c['tp'],
                 'downloaded': (Path.home() / 'radiance' / 'models' / c['file']).exists()}
                for n, c in RADIANCE_MODELS.items() if c.get('kind') != 'llm'
            ],
        },
        'paiton': paiton,
        'paiton_installed': (bool(installer.detect_paiton_docker().get('installed'))
                             or any(p['running'] for p in paiton)),
        'paiton_gpu': _gpu_info('paiton_docker', installer.detect_paiton_docker()),
        'backends': installer.media_backends_status(),
    }
    # Stamped at completion, not at entry. The build can take longer than the
    # TTL (it did: 4 s against a 3 s TTL on Windows), and a timestamp from
    # before it marks every later poll as expired -- the snapshot never served
    # and both pollers (media card 4 s, sidebar 5 s) rebuilt it every cycle.
    c['ts'], c['data'] = time.time(), payload  # type: ignore[reportGeneralTypeIssues]
    return jsonify(payload)


@app.route('/api/media/radiance/start', methods=['POST'])
def radiance_media_start():
    body = request.get_json(silent=True) or {}
    blocked = _media_docker_guard()
    if blocked:
        return jsonify({'success': False, 'message': blocked}), 400
    from installer import RADIANCE_MODELS
    name = body.get('model') or ''
    cfg = RADIANCE_MODELS.get(name)
    if not cfg or cfg.get('kind') == 'llm':
        return jsonify({'success': False, 'message': f'{name} is not a media model in the Radiance catalog'}), 400
    rad_file = Path.home() / 'radiance' / 'models' / cfg['file']
    if not rad_file.exists():
        return jsonify({'success': False, 'message': f'{cfg["file"]} not downloaded yet — use the Radiance card first'}), 400
    gpus = body.get('gpus') or []
    if not isinstance(gpus, list) or not gpus:
        gpus = [0]
    gpus = [int(g) for g in gpus][:2]
    port = int(body.get('port') or MEDIA_RADIANCE_PORT)
    yaml_file, models_dir = _radiance_media_yaml(name, gpus, port)
    subprocess.run(['docker', 'rm', '-f', MEDIA_RADIANCE_CONTAINER],
                   capture_output=True, timeout=30)
    # CodeQL 157-family: every argv element here is a constant. The requested
    # model never enters the command line — it lives only in the generated
    # radiance.yaml (whose path is fixed) and the JSON response.
    cmd = ['docker', 'run', '-d', '--rm', '--name', MEDIA_RADIANCE_CONTAINER,
           '--device', '/dev/kfd', '--device', '/dev/dri',
           '--network', 'host', '--ulimit', 'memlock=-1:-1',
           '-v', f'{models_dir}:/models:ro',
           '-v', f'{yaml_file}:/etc/radiance/radiance.yaml:ro',
           'ghcr.io/stilldeadcode/radiance:latest', '--config', '/etc/radiance/radiance.yaml']
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        return jsonify({'success': False, 'message': (r.stderr or r.stdout or 'docker run failed')[-500:]}), 500
    return jsonify({'success': True, 'model': name, 'port': port,
                    'url': f"http://127.0.0.1:{port}/"})


@app.route('/api/media/paiton/start', methods=['POST'])
def paiton_media_start():
    body = request.get_json(silent=True) or {}
    blocked = _media_docker_guard()
    if blocked:
        return jsonify({'success': False, 'message': blocked}), 400
    slug = body.get('slug') or ''
    spec = PAITON_MEDIA.get(slug)
    if not spec:
        return jsonify({'success': False, 'message': f'Unknown Paiton media model: {slug}'}), 400
    gpu_raw = body.get('gpu')
    gpu = 0 if gpu_raw is None else int(gpu_raw)
    port = int(body.get('port') or spec['port'])
    # MiniMax H3 and LTX-2.5 both default to host :30000 — one at a time.
    for other_slug, other in PAITON_MEDIA.items():
        if other_slug != slug and other['port'] == spec['port'] and port == other['port']:
            if _docker_container_state(other['container'])[0]:
                return jsonify({'success': False,
                                'message': f'Port {port} is held by {other["name"]} — stop it first or pick another port'}), 409
    subprocess.run(['docker', 'rm', '-f', spec['container']], capture_output=True, timeout=30)
    cmd = ['docker', 'run', '-d', '--rm', '--name', spec['container'],
           '--device', '/dev/kfd', '--device', '/dev/dri', '--ipc', 'host',
           '-e', f'HIP_VISIBLE_DEVICES={gpu}']
    if spec['user']:
        gid = subprocess.run(['stat', '-c', '%g', '/dev/kfd'], capture_output=True, text=True, timeout=5)
        cmd += ['--group-add', (gid.stdout or '0').strip(), '--group-add', 'video',
                '--user', f'{os.getuid()}:{os.getgid()}', '-e', 'HOME=/tmp']  # posix: ROCm container arm
    tok = _hf_token()
    if tok:
        cmd += ['-e', f'HF_TOKEN={tok}']
    cmd += ['-p', f'127.0.0.1:{port}:{spec["port"] if slug == "ltx-2-5" or slug == "minimax-h3" else 8191}',
            '-v', f'{spec["cache"]}:/cache', spec['image']] + spec['args']
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    if r.returncode != 0:
        return jsonify({'success': False, 'message': (r.stderr or r.stdout or 'docker run failed')[-500:]}), 500
    return jsonify({'success': True, 'slug': slug, 'port': port,
                    'url': f"http://127.0.0.1:{port}/"})


@app.route('/api/media/stop', methods=['POST'])
def media_stop():
    body = request.get_json(silent=True) or {}
    engine, slug = body.get('engine'), body.get('slug')
    if engine == 'radiance':
        name = MEDIA_RADIANCE_CONTAINER
    elif engine == 'paiton' and slug in PAITON_MEDIA:
        name = PAITON_MEDIA[slug]['container']
    else:
        return jsonify({'success': False, 'message': 'engine=radiance or paiton+slug required'}), 400
    blocked = _media_docker_guard()
    if blocked:
        return jsonify({'success': False, 'message': blocked}), 400
    try:
        r = subprocess.run(['docker', 'stop', '--time', '30', name],
                           capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        return jsonify({'success': False,
                        'message': f'could not reach docker: {e}'}), 500
    return jsonify({'success': r.returncode == 0,
                    'message': None if r.returncode == 0 else (r.stderr or 'stop failed')[:300]})


@app.route('/api/litellm/router', methods=['POST'])
def litellm_router_regenerate():
    """Rebuild ~/litellm/config.yaml from live Manager state (running services
    + saved cloud endpoints) and, when the table actually CHANGED, bounce the
    proxy so it picks the routes up. Body (optional): {restart: bool, default
    true}. This is the same path the service Start/Stop hooks use
    (_litellm_sync_routes), so pressing refresh and the automatic refresh can
    never disagree about what the routes should be — and refresh on an
    unchanged cast no longer restarts a working gateway out from under chats
    that are using it."""
    spec = installer.MEDIA_BACKENDS['litellm']
    if not installer.detect_media_backend('litellm')['installed']:
        return jsonify({'success': False,
                        'message': 'LiteLLM is not installed — use its Backend Installers card first'}), 400
    body = request.get_json(silent=True) or {}
    if not body.get('restart', True):
        summary, err = _litellm_write_router(Path(os.path.expanduser(spec['dir'])))
        if err:
            return jsonify({'success': False, 'message': err}), 400
        running = installer._port_listening(spec['port'], ttl=0)
        return jsonify({'success': True, 'summary': summary, 'restarted': False,
                        'note': ('gateway is running — routes apply on its next start'
                                 if running else 'gateway is not running')})
    action, info = _litellm_sync_routes('manual refresh')
    if action == 'skip':
        message = info if isinstance(info, str) else 'could not refresh the routes'
        return jsonify({'success': False, 'message': message}), (
            400 if ('not installed' in message or 'Nothing to route' in message) else 500)
    return jsonify({'success': True,
                    'summary': info if isinstance(info, dict) else None,
                    'restarted': action == 'restarted',
                    'note': {'unchanged': 'routes already match the cast — no restart needed',
                             'written': 'gateway is not running — routes apply on its next start'}.get(action, '')})


@app.route('/api/media/logs')
def media_logs():
    engine, slug = request.args.get('engine'), request.args.get('slug')
    if engine == 'radiance':
        name = MEDIA_RADIANCE_CONTAINER
    elif engine == 'paiton' and slug in PAITON_MEDIA:
        name = PAITON_MEDIA[slug]['container']
    elif engine in installer.MEDIA_BACKENDS:
        # Media-backend engines log to ~/logs/<slug>.log (same file the
        # Start/Stop path writes to) — no docker involved.
        log_file = Path.home() / 'logs' / f'{engine}.log'
        lines = request.args.get('lines', 300, type=int)
        try:
            return jsonify({'success': True, 'logs': tail_file(str(log_file), lines)})
        except Exception as e:
            return jsonify({'success': False, 'message': str(e), 'logs': ''})
    else:
        return jsonify({'success': False, 'message': 'engine required'}), 400
    lines = request.args.get('lines', 300, type=int)
    # radiance/paiton live in containers. On a machine with no docker at all
    # (every Windows install, any Linux box that never pulled the images) this
    # used to die inside Popen with FileNotFoundError: a 500 plus a traceback for
    # what is really "not installed here" -- the same guard the other docker
    # probes use (app.py:7469, _media_backend_state).
    if shutil.which('docker') is None:
        return jsonify({'success': False,
                        'message': 'docker is not installed on this machine',
                        'logs': ''})
    try:
        r = subprocess.run(['docker', 'logs', '--tail', str(lines), name],
                           capture_output=True, text=True, timeout=15)
    except (FileNotFoundError, PermissionError, subprocess.TimeoutExpired) as e:
        return jsonify({'success': False, 'message': f'docker logs failed: {e}', 'logs': ''})
    if r.returncode != 0:
        # Usually "No such container" right after the manager was installed.
        return jsonify({'success': False,
                        'message': (r.stderr or '').strip()[:300] or f'docker exited {r.returncode}',
                        'logs': (r.stdout or '')})
    return jsonify({'success': True, 'logs': (r.stdout or '') + (r.stderr or '')})


# --- Media backends (InvokeAI, WanGP, Fugue, LocalAI, ACE-Step, DiffRhythm,
# MusicGPT): launch/stop/logs for the media card's Start dropdown. Each has
# its own command + process tell; all launch detached into ~/logs/<slug>.log
# with the chosen GPU pinned (HIP for AMD, CUDA for NVIDIA). ---

_GPU_IS_NVIDIA = None


def _gpu_is_nvidia():
    """Cached vendor probe — MusicGPT's --gpu flag is CUDA-only."""
    global _GPU_IS_NVIDIA
    if _GPU_IS_NVIDIA is None:
        import subprocess
        try:
            _GPU_IS_NVIDIA = subprocess.run(
                ['nvidia-smi', '-L'], capture_output=True, timeout=5).returncode == 0
        except Exception:
            _GPU_IS_NVIDIA = False
    return _GPU_IS_NVIDIA


def _desktop_session_env():
    """DISPLAY/XAUTHORITY/WAYLAND_* for GUI apps started from the manager
    unit (which has no display env of its own) — lifted from the live
    graphical session's processes; compositors preferred."""
    keys = ('DISPLAY', 'WAYLAND_DISPLAY', 'XAUTHORITY', 'XDG_RUNTIME_DIR',
            'XDG_SESSION_TYPE', 'HYPRLAND_INSTANCE_SIGNATURE', 'SWAYSOCK',
            'WAYLAND_SOCKET')
    compositors = ('xwayland', 'wayland', 'sway', 'hyprland', 'xorg',
                   'weston', 'river', 'labwc')
    best, best_score = {}, -1
    for pid in os.listdir('/proc'):
        if not pid.isdigit():
            continue
        try:
            status = open(f'/proc/{pid}/status').read()
            if int(status.split('Uid:', 1)[1].split()[0]) != os.getuid():  # posix: /proc scan
                continue
            comm = status.split('Name:', 1)[1].split('\n', 1)[0].strip().lower()
            raw = open(f'/proc/{pid}/environ', 'rb').read()
        except (OSError, IndexError, ValueError):
            continue
        found = {}
        for kv in raw.split(b'\0'):
            if b'=' in kv:
                k, v = kv.split(b'=', 1)
                ks = k.decode('utf-8', 'ignore')
                if ks in keys and v:
                    found[ks] = v.decode('utf-8', 'ignore')
        if not (found.get('DISPLAY') or found.get('WAYLAND_DISPLAY')):
            continue
        score = 3 if any(c in comm for c in compositors) else 1
        if score > best_score:
            best, best_score = found, score
    return best


def _basalt_catalog_entry(pack_name):
    """(catalog slug, entry) of the Basalt catalog model stored as pack_name."""
    for ms, cfg in installer.MEDIA_MODELS.get('basalt', {}).items():
        if cfg.get('files') and Path(cfg['files'][-1][2]).name == pack_name:
            return ms, cfg
    return None, None


def _basalt_alias(pack_name):
    """Model id the server reports: the catalog family (Qwen4-35B-A3B), else the file stem."""
    _ms, cfg = _basalt_catalog_entry(pack_name)
    return (cfg or {}).get('family') or Path(pack_name).stem


def _media_backend_cmd(slug, d, port, model=None):
    """(argv, cwd, extra-env) for one media backend, or None if not installed.
    model = artifact path for the LLM-serving backends (resolved by the
    start endpoint from the model catalog)."""
    if slug == 'invokeai':
        # Windows venvs put launchers in Scripts, not bin, and pip/uv generate an
        # .exe shim for the same entry point. --root keeps the model store inside
        # the managed dir, which is what uninstall_invokeai.ps1 removes.
        web = Path(pc.venv_bin(d / '.venv', 'invokeai-web'))
        return ([str(web), '--root', str(d),
                 '--host', '127.0.0.1', '--port', str(port)], str(d), {})
    if slug == 'wangp':
        return ([pc.venv_bin(d / '.venv', 'python'), str(d / 'wgp.py'),
                 '--server_port', str(port)], str(d),
                {'GRADIO_SERVER_NAME': '127.0.0.1'})
    if slug == 'acestep':
        return ([pc.venv_bin(d / '.venv', 'acestep'), '--server_port', str(port)],
                str(d), {'GRADIO_SERVER_NAME': '127.0.0.1'})
    if slug == 'localai':
        # Same single binary, one name per platform (mudler/LocalAI ships
        # local-ai-<tag>-windows-amd64.exe; the installer saves it as
        # local-ai.exe). The CLI is identical either way.
        exe = pc.exe_name('local-ai')
        return ([str(d / exe), '--address', f'127.0.0.1:{port}'],
                str(d), {'LOCALAI_MODULES': 'all'})
    if slug == 'litellm':
        # config.yaml (routes) is regenerated right before every start —
        # see _litellm_write_router. HOST keeps the proxy loopback-only: the
        # default 0.0.0.0 bind would expose the master key + every cloud key.
        # Launcher: vendored venv, or a discovered system litellm[proxy]
        # (installer.litellm_binary) — config/keys stay under the Manager's dir.
        binp, _vend = installer.litellm_binary(d)
        if binp is None:
            return None
        env = {'HOST': '127.0.0.1', 'PORT': str(port)}
        # Keys DB registered? Hand the proxy its DATABASE_URL (env, never
        # argv) so virtual keys work. Unregistered: unchanged master-key mode.
        env.update(_ma_db_up_env())
        return ([str(binp), '--config', str(d / 'config.yaml'),
                 '--host', '127.0.0.1', '--port', str(port)],
                str(d), env)
    if slug == 'musicgpt':
        # MusicGPT's inference engine only has a CUDA backend — --gpu is
        # NVIDIA-only; AMD/Intel runs stay on CPU (ORT-cuda would fail).
        # MusicGPT has NO -p: its positional is the PROMPT, so '-p 8642' died
        # with "unexpected argument '-p' found" (burned, user launch test).
        # The web UI flags are --ui-port and --ui-no-open (without the latter
        # it tries to spawn a browser inside the manager's session).
        args = [str(d / 'musicgpt'), '--ui-port', str(port), '--ui-no-open']
        if _gpu_is_nvidia():
            args.append('--gpu')
        return (args, str(d), {})
    if slug == 'fugue':
        appimg = d / 'fugue'
        if not appimg.exists():
            cands = sorted(d.glob('Fugue*.AppImage'))
            if not cands:
                return None
            appimg = cands[-1]
        env = _desktop_session_env()
        # Fugue is a GUI AppImage — it needs the desktop session's
        # DISPLAY/XAUTHORITY (the systemd unit has none) and FUSE, falling
        # back to self-extraction when /dev/fuse is absent.
        args = [str(appimg)]
        if appimg.suffix == '.AppImage' and not Path('/dev/fuse').exists():
            args.append('--appimage-extract-and-run')
        # Fugue's generation helper (CUDA/Vulkan tarball) must be an EXECUTABLE
        # FILE. The old glob('fugue-helper*') matched the extracted tarball
        # DIRECTORY, so Fugue execve()'d a directory — EACCES — and reported
        # "The Fugue helper could not be started: execve: Permission denied.
        # Install fugue (it has fugue-helper-vulkan)" (burned, user launch test).
        # Upstream unpacks it to ~/.local/share/fugue/helper; our installer also
        # leaves an extracted fugue-helper-<backend>-<arch>/ dir beside the
        # AppImage, with the binary inside it. Both are searched; the last
        # match wins, so the XDG location (upstream's own) takes priority.
        helpers = []
        for dd in (d, Path.home() / '.local' / 'share' / 'fugue' / 'helper'):
            if not dd.is_dir():
                continue
            for p in sorted(dd.iterdir()):
                if not p.name.startswith('fugue-helper'):
                    continue
                if p.is_dir():
                    inner = p / p.name  # .../fugue-helper-vulkan-x86_64-linux/fugue-helper-vulkan
                    if inner.is_file() and inner.stat().st_mode & 0o111:
                        helpers.append(inner)
                elif p.is_file() and p.stat().st_mode & 0o111:
                    helpers.append(p)
        if helpers:
            env['FUGUE_HELPER'] = str(helpers[-1])
        return (args, str(d), env)
    if slug == 'diffrhythm':
        return (None, None, None)  # no server — scripts only, nothing to start
    if slug == 'sglang':
        env = {}
        if not _gpu_is_nvidia() and Path('/opt/rocm').exists():
            # AITER attention kernels aren't Radeon-ready yet (AMD docs call
            # out the R9700/9070 explicitly) — fall back to Triton.
            env['SGLANG_USE_AITER'] = '0'
        return ([pc.venv_bin(d / '.venv', 'sglang'), 'serve', '--model-path',
                 model or '', '--host', '127.0.0.1', '--port', str(port)],
                str(d), env)
    if slug == 'tensorrt':
        return ([pc.venv_bin(d / '.venv', 'trtllm-serve'), model or '',
                 '--port', str(port)], str(d), {})
    if slug == 'koboldcpp':
        # Names differ per platform and so do the CUDA/CPU spellings (upstream:
        # koboldcpp / koboldcpp-linux-x64-nocuda on POSIX, koboldcpp.exe /
        # koboldcpp-nocuda.exe on Windows). The CLI is identical either way.
        cuda, cpu = pc.exe_name('koboldcpp'), pc.exe_name('koboldcpp-nocuda')
        args = [str(d / cuda)]
        if not (d / cuda).exists() and (d / cpu).exists():
            # vendor script installs the nocuda build on AMD/Intel boxes
            args = [str(d / cpu), '--usevulkan']
        return (args + ['--model', model or '', '--port', str(port)],
                str(d), {})
    if slug == 'llamafile':
        # llama.cpp spells -p as the PROMPT, not the port: '-p 8090' died with
        # "invalid argument: -p" (burned, user launch test). Port is --port.
        # Same binary on Windows (the APE asset renamed llamafile.exe), same CLI.
        exe = pc.exe_name('llamafile')
        return ([str(d / exe), '-m', model or '', '--port', str(port),
                 '-ngl', '999', '--host', '127.0.0.1'], str(d), {})
    if slug == 'basalt':
        pack = model
        if not pack:
            packs = sorted(Path(installer.media_models_dir(slug)).glob('*.basalt'))
            pack = str(packs[0]) if packs else ''
        base = pc.exe_name('basalt')
        exe = d / 'bin' / base
        if not exe.exists():
            exe = d / base
        cfg = d / 'basalt_config.json'
        # Per-model options from the card (basalt_models.json). None saved:
        # the entry is just the model, as before.
        pack_name = Path(pack).name if pack else ''
        if pc.IS_WINDOWS and pack_name:
            basalt_tools.import_from_config(d, pack_name)  # a copied config's tuning
        entry = {'model': pack, **(basalt_tools.load_options(d, pack_name) if pack_name else {})}
        if pc.IS_WINDOWS:
            # Stable model id for OpenCode (the API also takes the file name).
            entry['alias'] = _basalt_alias(pack_name)
        conf = {'version': 2, 'models': [entry], 'server': {'port': port}}
        cfg.write_text(json.dumps(conf, indent=2))
        cmd = [str(exe), 'serve', '--config', str(cfg)]
        venv_py = d / '.venv' / 'Scripts' / 'python.exe'
        if pc.IS_WINDOWS and venv_py.exists():
            cmd += ['--python', str(venv_py)]  # else the Microsoft Store python3 stub
        return (cmd, str(d), {})
    return None


def _find_media_backend_pids(slug):
    """PIDs of a running media backend — listeners on its port whose cmdline
    matches, plus any process with a matching cmdline (covers no-port apps)."""
    port = installer.MEDIA_BACKENDS.get(slug, {}).get('port')
    tells = installer.MEDIA_PROCESS_TELL.get(slug, ())
    pids = set()
    try:
        for conn in psutil.net_connections(kind='tcp'):
            if conn.laddr and conn.pid and conn.status == 'LISTEN':
                try:
                    cmd = ' '.join(psutil.Process(conn.pid).cmdline() or [])
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
                if any(t in cmd for t in tells):
                    pids.add(conn.pid)
        for p in psutil.process_iter(['pid', 'cmdline']):
            try:
                argv = p.info['cmdline'] or []
            except Exception:
                continue
            # the same matcher the status card uses, so "running" and
            # "stoppable" are the same set of processes - and a Basalt the
            # user started by hand is in neither (its argv lacks the config
            # file only the manager's Start passes)
            if p.pid != os.getpid() and installer.tell_matches(argv, slug):
                pids.add(p.pid)
        launched = installer.LAUNCHED_MEDIA_PIDS.get(slug)
        if launched and psutil.pid_exists(launched):
            pids.add(launched)
    except Exception:
        pass
    if port and not pids and installer._port_listening(port):
        pids |= _port_holder_pids(port)
    return pids


@app.route('/api/media/backend/start', methods=['POST'])
def media_backend_start():
    """Start one installed media backend on the chosen GPU. Body: {slug, gpu?}.
    Web-UI backends get their catalog port; Fugue launches its desktop app;
    DiffRhythm has no server (scripts only)."""
    body = request.get_json(silent=True) or {}
    slug = body.get('slug') or ''
    spec = installer.MEDIA_BACKENDS.get(slug)
    if not spec:
        return jsonify({'success': False, 'message': f'unknown media backend: {slug}'}), 400
    det = installer.detect_media_backend(slug)
    if not det['installed']:
        return jsonify({'success': False,
                        'message': f'{spec["name"]} is not installed — use its Backend Installers card first'}), 400
    if slug == 'diffrhythm':
        return jsonify({'success': False,
                        'message': 'DiffRhythm has no server — run its inference scripts'}), 400
    if slug == 'litellm':
        # Routes come from live Manager state (running services + saved cloud
        # endpoints) — regenerate on every start so the table is never stale.
        _GATEWAY_KEEP['suppressed'] = False   # an explicit Start re-arms the rail
        summary, err = _litellm_write_router(Path(det['dir']))
        if err:
            return jsonify({'success': False, 'message': err}), 400
    gpu = body.get('gpu')
    if not isinstance(gpu, int) or isinstance(gpu, bool) or gpu < 0:
        gpu = 0
    port = spec['port']
    d = Path(det['dir'])
    model = None
    if spec.get('llm'):
        # LLM-serving backends need a concrete model artifact; default to
        # the first downloaded catalog entry (body.model picks another).
        avail = installer.list_media_models(slug)['models']
        dl = [m for m in avail if m['downloaded']]
        if not dl:
            return jsonify({'success': False, 'message':
                            f'{spec["name"]} needs a model — download one '
                            'in its installer card first'}), 400
        want = body.get('model')
        ms = want if any(m['slug'] == want for m in dl) else dl[0]['slug']
        model = installer.media_model_launch_path(slug, ms)
        if not model or not Path(model).exists():
            return jsonify({'success': False,
                            'message': 'Selected model not found on disk'}), 400
    if slug == 'basalt' and pc.IS_WINDOWS and not (d / '.venv' / 'Scripts' / 'python.exe').exists():
        return jsonify({'success': False, 'message':
                        "Basalt's Python server packages are missing — click Update on the "
                        'Basalt installer card (it creates the venv), then Start again'}), 400
    built = _media_backend_cmd(slug, d, port, model)
    if not built or built[0] is None:
        return jsonify({'success': False, 'message': f'{spec["name"]} launch command not found'}), 400
    cmd, cwd, extra_env = built
    if port and installer._port_listening(port):
        return jsonify({'success': False,
                        'message': f'Port {port} is already in use — stop the holder first'}), 400
    env = dict(os.environ)
    env['HIP_VISIBLE_DEVICES'] = str(gpu)
    env['CUDA_VISIBLE_DEVICES'] = str(gpu)
    for var in ('PYTHONPATH', 'VIRTUAL_ENV', 'PYTHONUNBUFFERED'):
        env.pop(var, None)
    env.update(extra_env)
    log_dir = Path.home() / 'logs'
    log_dir.mkdir(exist_ok=True)
    log_file = log_dir / f'{slug}.log'
    try:
        with open(log_file, 'ab') as lf:
            proc = subprocess.Popen(cmd, stdout=lf, stderr=subprocess.STDOUT,
                                    env=env, cwd=cwd, **pc.detached_kwargs())
    except Exception as e:
        return jsonify({'success': False, 'message': f'Failed to launch {spec["name"]}: {e}'}), 500
    installer.LAUNCHED_MEDIA_PIDS[slug] = proc.pid
    installer.MEDIA_RUN_SINCE[slug] = time.time()
    # gpu defaults to 0, so a machine with no GPU at all was told "starting on
    # GPU 0 (pid …)" while its own status row said vendor cpu (proved on a
    # Windows guest whose only display device is the basic adapter). Name the
    # stack the box actually has; the exported index is unchanged.
    where = f'GPU {gpu}'
    try:
        if installer.host_gpu_vendor() not in ('amd', 'nvidia', 'intel'):
            where = 'CPU'
    except Exception:
        pass
    msg = f'{spec["name"]} starting on {where} (pid {proc.pid}) — give it a few seconds'
    return jsonify({'success': True, 'pid': proc.pid, 'gpu': gpu,
                    'url': f"http://127.0.0.1:{port}/" if port else None,
                    'message': msg})


def _basalt_pack(model_slug):
    """(basalt dir, pack file name) for a downloaded catalog model, or an error string."""
    det = installer.detect_media_backend('basalt')
    if not det['installed']:
        return None, None, 'Basalt is not installed'
    pack = installer.media_model_launch_path('basalt', model_slug or '')
    if not pack:
        return None, None, f'unknown Basalt model: {model_slug}'
    return det['dir'], Path(pack).name, None


@app.route('/api/basalt/options')
def basalt_options_get():
    """Saved engine options of one Basalt model + the editable schema."""
    d, pack_name, err = _basalt_pack(request.args.get('model'))
    if err:
        return jsonify({'success': False, 'message': err}), 400
    return jsonify({'success': True, 'model_file': pack_name,
                    'options': basalt_tools.load_options(d, pack_name),
                    'schema': basalt_tools.OPTION_SCHEMA,
                    'opencode_supported': pc.IS_WINDOWS})


@app.route('/api/basalt/options', methods=['POST'])
def basalt_options_set():
    """Body: {model, options}. Used at the next Start and benchmark."""
    body = request.get_json(silent=True) or {}
    d, pack_name, err = _basalt_pack(body.get('model'))
    if err:
        return jsonify({'success': False, 'message': err}), 400
    saved, err = basalt_tools.save_options(d, pack_name, body.get('options') or {})
    if err:
        return jsonify({'success': False, 'message': err}), 400
    return jsonify({'success': True, 'options': saved,
                    'message': 'Saved: used at the next Start and benchmark'})


@app.route('/api/basalt/opencode', methods=['POST'])
def basalt_opencode_register():
    if not pc.IS_WINDOWS:
        return jsonify({'success': False, 'message': 'OpenCode registration is available on Windows'}), 400
    body = request.get_json(silent=True) or {}
    d, pack_name, err = _basalt_pack(body.get('model'))
    if err:
        return jsonify({'success': False, 'message': err}), 400
    if not (Path(installer.media_models_dir('basalt')) / pack_name).is_file():
        return jsonify({'success': False, 'message': 'Download the Basalt model first'}), 400
    _model_slug, catalog = _basalt_catalog_entry(pack_name)
    try:
        message = basalt_tools.register_opencode(
            _basalt_alias(pack_name), (catalog or {}).get('name') or pack_name,
            installer.MEDIA_BACKENDS['basalt']['port'], basalt_tools.load_options(d, pack_name))
    except ValueError as exc:
        return jsonify({'success': False, 'message': str(exc)}), 400
    except OSError as exc:
        return jsonify({'success': False, 'message': f'OpenCode config could not be updated: {exc}'}), 500
    return jsonify({'success': True, 'message': message})


@app.route('/api/basalt/bench', methods=['POST'])
def basalt_bench_start():
    """Body: {model, suite: quick|full, gpu}. Runs basalt-bench as a job."""
    job_id, err = installer.start_basalt_bench_job(request.get_json(silent=True) or {})
    if err:
        return jsonify({'success': False, 'message': err}), 409
    return jsonify({'success': True, 'job': job_id})


@app.route('/api/basalt/bench/results')
def basalt_bench_results():
    """Saved benchmark runs, newest first (summary + the options used)."""
    return jsonify({'success': True, 'results': basalt_tools.list_results()})


@app.route('/api/basalt/bench/apply', methods=['POST'])
def basalt_bench_apply():
    """Body: {id}. Save the options a benchmark run used for its model."""
    body = request.get_json(silent=True) or {}
    rec = basalt_tools.get_result(body.get('id') or '')
    if not rec:
        return jsonify({'success': False, 'message': 'unknown benchmark run'}), 404
    det = installer.detect_media_backend('basalt')
    saved, err = basalt_tools.save_options(det['dir'], rec['model'], rec.get('options') or {})
    if err:
        return jsonify({'success': False, 'message': err}), 400
    return jsonify({'success': True, 'options': saved,
                    'message': f'Options of this run saved for {rec["model"]}'})


@app.route('/api/media/backend/stop', methods=['POST'])
def media_backend_stop():
    body = request.get_json(silent=True) or {}
    slug = body.get('slug') or ''
    spec = installer.MEDIA_BACKENDS.get(slug)
    if not spec:
        return jsonify({'success': False, 'message': f'unknown media backend: {slug}'}), 400
    pids = _find_media_backend_pids(slug)
    if not pids:
        return jsonify({'success': False, 'message': f'{spec["name"]} is not running'}), 400
    installer.LAUNCHED_MEDIA_PIDS.pop(slug, None)
    import signal
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    if spec['port']:
        deadline = time.time() + 8
        while time.time() < deadline and installer._port_listening(spec['port']):
            time.sleep(0.5)
    if slug == 'litellm':
        # Honour the Stop: the rail keepalive would otherwise relaunch the proxy
        # on its next tick. Cleared by an explicit Start, and by the next backend
        # boot (a reboot re-arms it — that was the original complaint).
        _GATEWAY_KEEP['suppressed'] = True
        _GATEWAY_KEEP['last_try'] = 0.0
    return jsonify({'success': True, 'message': f'{spec["name"]} stopped (pids {sorted(pids)})'})


@app.route('/api/media/backend/logs')
def media_backend_logs():
    slug = request.args.get('slug')
    if slug not in installer.MEDIA_BACKENDS:
        return jsonify({'success': False, 'message': 'unknown media backend'}), 400
    log_file = Path.home() / 'logs' / f'{slug}.log'
    lines = request.args.get('lines', 300, type=int)
    try:
        if log_file.exists():
            return jsonify({'success': True, 'logs': tail_file(str(log_file), lines)})
        return jsonify({'success': True, 'logs': ''})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e), 'logs': ''})


# --- Installer (vLLM + Hermes webapp) ---
import installer

# Detection (30+ tools, ~35 subprocesses) changes only when an installer job
# ends — cache the snapshot and pay it once, not once per poll. Key includes
# the job count + newest finished_at so a completed install invalidates
# instantly; a running job bypasses the cache entirely (the card watching the
# job must see status flip the moment it lands). Per-argument-set entries:
# service-detail polls with no args, installer-section polls with its
# venv/profile dropdowns — one shared slot thrashed between the two keys.
_INSTALLER_STATUS_TTL = 30.0
_INSTALLER_STATUS_CACHE = {}   # key -> (ts, data)
_INSTALLER_REFRESHING = set()  # keys with an in-flight background refresh


def _installer_snapshot_file():
    return Path(__file__).resolve().parent / 'config' / 'installer_status_snapshot.json'


def _installer_snapshot_is_default(key):
    """Persist only the default-args snapshot - that is the key the first
    dashboard load asks for. A custom-dropdown snapshot must never become
    the boot seed."""
    return (key[0] == os.path.expanduser('~/vllm-venv')
            and key[1] == os.path.expanduser('~/ComfyUI-plain')
            and key[2] == os.path.expanduser('~/vllm-venv')
            and key[3] == '' and key[4] == '')


def _installer_snapshot_save(key, data):
    try:
        f = _installer_snapshot_file()
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix('.tmp')
        tmp.write_text(json.dumps({'key': list(key[:-2]), 'data': data}),
                       encoding='utf-8')
        os.replace(tmp, f)
    except Exception:
        pass


def _installer_snapshot_load():
    """Seed the cache with the last persisted snapshot so a cold backend
    (the AppImage restarts it on every desktop launch) answers
    /api/installer/status immediately - the installer icons used to wait
    seconds for the probe sweep every launch. The entry seeds expired, so
    the first request serves it and refreshes in the background."""
    try:
        raw = json.loads(_installer_snapshot_file().read_text(encoding='utf-8'))
        if isinstance(raw, dict) and isinstance(raw.get('data'), dict):
            key = tuple(raw.get('key') or ()) + (0, '')
            if len(key) == 9:
                _INSTALLER_STATUS_CACHE[key] = (0.0, raw['data'])
    except Exception:
        pass


def _installer_status_refresh(key, args):
    """Stale-while-revalidate: the route serves the stale snapshot now and
    swaps the fresh one in when this thread is done."""
    if key in _INSTALLER_REFRESHING:
        return
    _INSTALLER_REFRESHING.add(key)

    def _work():
        try:
            data = _installer_detect_snapshot(*args)
            _INSTALLER_STATUS_CACHE[key] = (time.time(), dict(data))
            if _installer_snapshot_is_default(key):
                _installer_snapshot_save(key, data)
        except Exception:
            app.logger.exception('background installer refresh failed')
        finally:
            _INSTALLER_REFRESHING.discard(key)

    threading.Thread(target=_work, daemon=True, name='installer-refresh').start()


_installer_snapshot_load()

def _installer_detect_snapshot(venv, comfy_dir, tools_venv, vcc_profile, ov_profile,
                               guidellm_venv, intel_venv):
    """All tool detections + GPU support matrix (the expensive part of
    /api/installer/status — cached by the route). The probes are
    independent subprocess/`which` calls: run them concurrently. They
    were ~2.7s serial and dominated cold-start (dashboard icons only
    appear after this); concurrently the wall time is the slowest probe."""
    from concurrent.futures import ThreadPoolExecutor

    tasks = {
        'system': (installer.detect_system, ()),
        'docker': (installer.detect_docker, ()),
        'vllm': (installer.detect_vllm, (venv,)),
        'paiton': (installer.detect_paiton, (venv,)),
        'qwen': (installer.detect_qwen, (venv,)),
        'qwen_tools': (installer.detect_qwen, (tools_venv,)),
        'codex': (installer.detect_codex, ()),
        'aider': (installer.detect_aider, ()),
        'opencode': (installer.detect_opencode, ()),
        'openclaw': (installer.detect_openclaw, ()),
        'localai': (installer.detect_media_backend, ('localai',)),
        'litellm': (installer.detect_media_backend, ('litellm',)),
        'openhands': (installer.detect_openhands, ()),
        'paiton_docker': (installer.detect_paiton_docker, ()),
        'strata': (installer.detect_strata, ()),
        'radiance': (installer.detect_radiance, ()),
        'hermes': (installer.detect_hermes, ()),
        'comfyui': (installer.detect_comfyui, (comfy_dir,)),
        'lmstudio': (installer.detect_lmstudio, ()),
        'llamacpp': (installer.detect_llamacpp, ()),
        'unsloth': (installer.detect_unsloth, ()),
        'llamafactory': (installer.detect_llamafactory, ()),
        'ollama': (installer.detect_ollama, ()),
        'guidellm': (installer.detect_guidellm, (guidellm_venv,)),
        'intel': (installer.detect_intel_venv, (intel_venv,)),
        'openviking': (installer.detect_openviking, (ov_profile,)),
        'openviking_profiles': (installer.detect_openviking_profiles, ()),
        'searxng': (installer.detect_searxng, ()),
        'vcc': (installer.detect_vcc, (vcc_profile,)),
        'vcc_profiles': (installer.detect_vcc_profiles, ()),
        'service_profiles': (_service_profile_map, ()),
    }
    with ThreadPoolExecutor(max_workers=12) as ex:
        futs = {k: ex.submit(fn, *a)  # type: ignore[reportGeneralTypeIssues]
                for k, (fn, a) in tasks.items()}
        res = {k: f.result() for k, f in futs.items()}  # first exception propagates, as before
        data = {k: res[k] for k in tasks if not k.endswith('_profiles')
                and k != 'service_profiles'}
        data['openviking'] = {**res['openviking'], 'profiles': res['openviking_profiles']}
        data['vcc'] = {**res['vcc'], 'profiles': res['vcc_profiles'],
                       'service_profiles': res['service_profiles']}
        # Vendor chips for the main installer cards: support matrix + which stack
        # an installed tool actually runs on (installer.main_gpu_info).
        gpu_futs = {s: ex.submit(installer.main_gpu_info, s, data.get(s))
                    for s in ('vllm', 'paiton', 'paiton_docker', 'strata', 'radiance',
                              'lmstudio', 'llamacpp', 'ollama', 'comfyui')}
        for s, f in gpu_futs.items():
            info = f.result()
            if info:
                data[s].update(info)
    return data

@app.route('/api/installer/status')
def get_installer_status():
    """Detection state: system (GPU vendor, python, uv), vLLM, Hermes, ComfyUI, running jobs."""
    venv = request.args.get('venv') or os.path.expanduser('~/vllm-venv')
    comfy_dir = request.args.get('comfy_dir') or os.path.expanduser('~/ComfyUI-plain')
    tools_venv = request.args.get('tools_venv') or os.path.expanduser('~/vllm-venv')
    vcc_profile = request.args.get('vcc_profile') or ''
    ov_profile = request.args.get('ov_profile') or ''
    # Fixed engine venvs (CodeQL 116/117): these used to be request-overridable,
    # which put a caller-supplied path into the detection subprocess PROGRAM
    # slot. The UI never overrode them — the frontends have no such control, so
    # the parameters are gone rather than merely validated.
    guidellm_venv = '~/guidellm-venv'
    intel_venv = '~/.eval-venv'
    with installer.JOBS_LOCK:
        # The job id is the dict key, and the cancel route accepts {job: <id>}.
        # Dropping the key here made that arm unreachable for install jobs: a
        # caller that did not keep the start response had the kind and nothing
        # else, and a script that assumed otherwise matched no job at all.
        jobs = [dict(job, id=jid) for jid, job in installer.JOBS.items()]
    key = (venv, comfy_dir, tools_venv, vcc_profile, ov_profile,
           guidellm_venv, intel_venv,
           len(jobs), max((j.get('finished_at') or '' for j in jobs), default=''))
    now = time.time()
    cache = _INSTALLER_STATUS_CACHE
    hit = cache.get(key)
    no_running = not any(j.get('status') == 'running' for j in jobs)
    snap_args = (venv, comfy_dir, tools_venv, vcc_profile, ov_profile,
                 guidellm_venv, intel_venv)
    if no_running and hit and now - hit[0] < _INSTALLER_STATUS_TTL:
        data = dict(hit[1])
    elif no_running and hit:
        # Stale-while-revalidate: icons render from the last snapshot
        # (persisted across restarts) while the fresh sweep lands in the
        # background; the section's own polling picks the update up.
        data = dict(hit[1])
        _installer_status_refresh(key, snap_args)
    else:
        data = _installer_detect_snapshot(*snap_args)
        if len(cache) > 6:  # long-lived tabs with edited dropdowns can't grow it forever
            for old in sorted(cache, key=lambda k: cache[k][0])[:len(cache) - 6]:
                cache.pop(old, None)
        cache[key] = (now, dict(data))
        if _installer_snapshot_is_default(key):
            _installer_snapshot_save(key, data)
    data['jobs'] = jobs  # type: ignore[reportArgumentType]  # jobs is a list, not a detect dict
    if pc.IS_WINDOWS:  # the dashboard shows only these installer cards
        data['windows_kinds'] = list(installer.WIN_INSTALLER_KINDS)  # type: ignore[reportArgumentType]
    return jsonify(data)

@app.route('/api/installer/jobs')
def get_installer_jobs():
    """The raw installer JOBS list (same shape as the status route embeds).

    The Rust shell answers /api/installer/status itself — the probes run in
    its process — but install jobs are threads of THIS process, so the shell
    fetches the job list from here on every status call. Memory-only read;
    the payload is the identical dict the status route embeds."""
    with installer.JOBS_LOCK:
        return jsonify({'jobs': [dict(job, id=jid) for jid, job in installer.JOBS.items()]})

@app.route('/api/installer/vllm', methods=['POST'])
def install_vllm():
    """Start a vLLM install job. Body: {venv?, channel?: 'nightly'|'stable'}."""
    body = request.get_json(silent=True) or {}
    job_id, err = installer.start_job('vllm', body)
    if err:
        return jsonify({'success': False, 'message': err}), 400
    return jsonify({'success': True, 'job': job_id, 'log_file': installer.JOBS[job_id]['log_file']})

@app.route('/api/installer/hermes', methods=['POST'])
def install_hermes():
    """Start a Hermes + webapp install job."""
    job_id, err = installer.start_job('hermes', {})
    if err:
        return jsonify({'success': False, 'message': err}), 400
    return jsonify({'success': True, 'job': job_id, 'log_file': installer.JOBS[job_id]['log_file']})

# Hermes Desktop (0.5.532): the desktop half of Hermes is per-user — no root
# anywhere — so unlike Tailscale the Manager drives it end to end: detect ->
# build job (`hermes desktop --build-only`) -> launch (detached; the backend
# user unit carries the session env so the window appears on the desktop).
@app.route('/api/hermes/desktop', methods=['GET'])
def hermes_desktop_get():
    return jsonify(dict({'success': True}, **installer.detect_hermes_desktop()))


@app.route('/api/installer/hermes-desktop', methods=['POST'])
def install_hermes_desktop():
    """Start a Hermes Desktop (Electron) build job from the Hermes tree."""
    job_id, err = installer.start_job('hermes-desktop', {})
    if err:
        return jsonify({'success': False, 'message': err}), 400
    return jsonify({'success': True, 'job': job_id, 'log_file': installer.JOBS[job_id]['log_file']})


@app.route('/api/hermes/desktop/launch', methods=['POST'])
def hermes_desktop_launch():
    """Launch the built Hermes Desktop (prefers the desktop-entry command)."""
    pid, err = installer.launch_hermes_desktop()
    if pid is None:
        return jsonify({'success': False, 'message': err}), 409
    return jsonify({'success': True, 'pid': pid})

@app.route('/api/installer/comfyui', methods=['POST'])
def install_comfyui():
    """Start a ComfyUI install job. Body: {dir?}."""
    body = request.get_json(silent=True) or {}
    job_id, err = installer.start_job('comfyui', body)
    if err:
        return jsonify({'success': False, 'message': err}), 400
    return jsonify({'success': True, 'job': job_id, 'log_file': installer.JOBS[job_id]['log_file']})

@app.route('/api/installer/unsloth', methods=['POST'])
def install_unsloth():
    """Start an Unsloth (Training Center backend + Studio) install job. Body: {dir?}.
    Idempotent: re-running pulls the checkout and re-runs ./install.sh --local,
    which is also the update path."""
    body = request.get_json(silent=True) or {}
    job_id, err = installer.start_job('unsloth', body)
    if err:
        return jsonify({'success': False, 'message': err}), 400
    return jsonify({'success': True, 'job': job_id, 'log_file': installer.JOBS[job_id]['log_file']})

@app.route('/api/installer/llamafactory', methods=['POST'])
def install_llamafactory():
    """Start a LLaMA-Factory (Training Center engine) install job. Body: {dir?}.
    Idempotent: re-running git-pulls the checkout and reinstalls, which is also
    the update path."""
    body = request.get_json(silent=True) or {}
    job_id, err = installer.start_job('llamafactory', body)
    if err:
        return jsonify({'success': False, 'message': err}), 400
    return jsonify({'success': True, 'job': job_id, 'log_file': installer.JOBS[job_id]['log_file']})

@app.route('/api/installer/lmstudio', methods=['POST'])
def install_lmstudio():
    """Start an LM Studio install job (any Linux distro; wires the OpenViking MCP bridge + metrics)."""
    job_id, err = installer.start_job('lmstudio', {})
    if err:
        return jsonify({'success': False, 'message': err}), 400
    return jsonify({'success': True, 'job': job_id, 'log_file': installer.JOBS[job_id]['log_file']})

@app.route('/api/installer/guidellm', methods=['POST'])
def install_guidellm():
    """Start a GuideLLM (benchmark engine) install job. Body: {venv?}."""
    body = request.get_json(silent=True) or {}
    job_id, err = installer.start_job('guidellm', body)
    if err:
        return jsonify({'success': False, 'message': err}), 400
    return jsonify({'success': True, 'job': job_id, 'log_file': installer.JOBS[job_id]['log_file']})


@app.route('/api/installer/intel', methods=['POST'])
def install_intel():
    """Start an intelligence-benchmark engine install job (lm-eval-harness +
    CPU torch + dataset prefetch, in ~/.eval-venv). Body: {venv?}."""
    body = request.get_json(silent=True) or {}
    job_id, err = installer.start_job('intel', body)
    if err:
        return jsonify({'success': False, 'message': err}), 400
    return jsonify({'success': True, 'job': job_id, 'log_file': installer.JOBS[job_id]['log_file']})


def _bench_dir():
    return Path.home() / 'logs' / 'benchmarks'


def _find_tokenizer_dir(wanted):
    """Local dir holding a tokenizer that best matches the model name.
    GuideLLM's synthetic data needs a real tokenizer to hit exact token
    counts, and the local model IDs don't exist on HuggingFace — so point
    it at a local model directory (paiton cache / HF hub snapshots)."""
    roots = [
        (Path.home() / 'paiton-vllm-plugin' / 'model-cache', False),
        (Path.home() / '.cache' / 'huggingface' / 'hub', True),
    ]
    cands = []
    for root, is_hub in roots:
        if not root.is_dir():
            continue
        if is_hub:
            for repo in root.glob('models--*'):
                for tok in repo.glob('snapshots/*/tokenizer_config.json'):
                    cands.append((repo.name, tok.parent))
        else:
            for tok in root.glob('*/tokenizer_config.json'):
                cands.append((tok.parent.name, tok.parent))
    if not cands:
        return None
    tokens = [t for t in re.split(r'[-_. /]+', (wanted or '').lower()) if t]

    def score(name):
        n = name.lower()
        return sum(1 for t in tokens if len(t) > 1 and t in n)

    cands.sort(key=lambda c: score(c[0]), reverse=True)
    best = cands[0]
    return str(best[1]) if score(best[0]) > 0 else None


def _resolve_bench_model(base_url, api_key, wanted):
    """Model ID the server expects: ask /v1/models and match by id, then by
    substring. None when the endpoint is unreachable (service not running)."""
    try:
        req = urllib.request.Request(f'{base_url}/models')
        if api_key:
            req.add_header('Authorization', f'Bearer {api_key}')
        with urllib.request.urlopen(req, timeout=5) as r:
            data = json.load(r)
        ids = [m.get('id') for m in data.get('data', []) if m.get('id')]
    except Exception:
        return None
    if not ids:
        return None
    if wanted in ids:
        return wanted
    wl = (wanted or '').lower()
    for i in ids:
        if i.lower() == wl:
            return i
    wq = wl.replace(' ', '').replace('/', '')
    for i in ids:
        if wq and wq in i.lower().replace(' ', '').replace('/', ''):
            return i
    return ids[0]


@app.route('/api/benchmarks/run', methods=['POST'])
def benchmarks_run():
    """Run a GuideLLM benchmark against a RUNNING service.
    Body: {service_key, suite: 'quick'|'full'}. Saves the report to
    ~/logs/benchmarks/<service_key>_<ts>.json."""
    body = request.get_json(silent=True) or {}
    key = (body.get('service_key') or '').strip()
    suite = (body.get('suite') or 'quick').strip()
    intel = suite in ('brains', 'tools', 'livebench')
    if suite not in ('quick', 'full', 'brains', 'tools', 'livebench'):
        return jsonify({'success': False,
                        'message': 'suite must be quick, full, brains, tools or livebench'}), 400
    service = SERVICES.get(key)
    if not service:
        return jsonify({'success': False, 'message': f'unknown service {key!r}'}), 404
    port = (service.get('default_params') or {}).get('port') or service.get('port')
    if not port:
        return jsonify({'success': False, 'message': 'service has no port configured'}), 400
    base_url = f'http://127.0.0.1:{port}/v1'
    api_key = service.get('api_key') or ''
    if intel:
        if not installer.detect_intel_venv()['installed']:
            return jsonify({'success': False,
                            'message': 'the intelligence engine is not installed — install it from the Installers section first'}), 400
    else:
        if not installer.detect_guidellm()['installed']:
            return jsonify({'success': False,
                            'message': 'GuideLLM is not installed — install it from the Installers section first'}), 400
    model_id = _resolve_bench_model(base_url, api_key, service.get('model') or service.get('name'))
    if not model_id:
        return jsonify({'success': False, 'message': 'service is not reachable — start it first'}), 503
    tokenizer_dir = None if intel else _find_tokenizer_dir(service.get('model') or service.get('name'))
    if not intel and not tokenizer_dir:
        return jsonify({'success': False,
                        'message': 'no local tokenizer found for this model — GuideLLM needs one to size the synthetic prompts'}), 400
    ts = datetime.now().strftime('%Y%m%d_%H%M%S')
    out_file = str(_bench_dir() / f'{key}_{ts}.json')
    # Stamp the perf arms INTO the benchmark record: the selected ids in load
    # order AND the flags/env they resolve to on this card's vendor, so every
    # run is attributable to its exact configuration (attached by
    # _bench_summary, shown in the archive). JSON sidecar; empty ids = default.
    try:
        loader = get_loader(service.get('loader') or 'vllm')
        entries, ids = (loader.perf_entries(service.get('default_params') or {},
                                            _service_gpu_vendor(key)) if loader else ([], []))
        args, env, _f = (loader.perf_merge(entries) if loader else ([], {}, []))
        (Path(out_file + '.preset')).write_text(json.dumps(
            {'ids': ids, 'args': args, 'env': env,
             'ctx': _bench_run_ctx(service, tokenizer_dir)}))
    except (OSError, AttributeError):
        pass
    # Service key in a 0600 file: the job log prints the full command line, so
    # the key itself must never sit in argv. Stale keys from killed jobs are
    # cleaned up each run.
    _bench_dir().mkdir(parents=True, exist_ok=True)
    key_file = ''
    if api_key:
        key_file = str(_bench_dir() / f'.key_{ts}')
        with open(key_file, 'w') as kf:
            kf.write(api_key)
        os.chmod(key_file, 0o600)
    for stale in _bench_dir().glob('.key_*'):
        if stale.name != f'.key_{ts}':
            try:
                stale.unlink()
            except OSError:
                pass
    if intel:
        job_id, err = installer.start_job('intel_bench', {
            'base_url': base_url, 'key_file': key_file, 'model': model_id,
            'suite': suite, 'out_file': out_file,
        })
    else:
        job_id, err = installer.start_job('benchmark', {
            'base_url': base_url, 'key_file': key_file, 'model': model_id,
            'suite': suite, 'out_file': out_file, 'tokenizer': tokenizer_dir,
        })
    if err:
        return jsonify({'success': False, 'message': err}), 400
    return jsonify({'success': True, 'job': job_id,
                    'log_file': installer.JOBS[job_id]['log_file'],
                    'model': model_id, 'out_file': out_file})


@app.route('/api/benchmarks/results')
def benchmarks_results():
    """Saved benchmark runs for a service (newest first). Each run carries
    the key numbers parsed from GuideLLM's report, plus the raw path."""
    key = (request.args.get('service') or '').strip()
    if not key:
        return jsonify({'success': False, 'message': 'service required'}), 400
    limit = min(int(request.args.get('limit') or 20), 100)
    runs = []
    d = _bench_dir()
    if d.is_dir():
        for f in sorted(d.glob(f'{key}_*.json'), reverse=True)[:limit]:
            try:
                runs.append(_bench_summary(f))
            except Exception:
                continue
    return jsonify({'success': True, 'runs': runs})


@app.route('/api/benchmarks/scores')
def benchmarks_scores():
    """Per-model intelligence-benchmark summary for the dashboard card.

    For every service: the NEWEST brains report and the NEWEST tools report
    (kind='intel' reports in the benchmark archive), as {label, value} scores
    on a 0-100 scale. Plus the published cloud reference scores from
    config/bench_reference.json (user-editable; served live so edits apply
    without a restart)."""
    import time as _time
    import re as _re
    out = {'success': True, 'models': [], 'reference': None}
    ref = CONFIG_DIR / 'bench_reference.json'
    if ref.is_file():
        try:
            out['reference'] = json.loads(ref.read_text())
        except ValueError:
            pass
    latest = {}  # (service_key, suite) -> (mtime, report)
    latest_perf = {}  # service_key -> (mtime, {ts, output_tps, ttft_ms})
    # Every run per (service, suite), newest first — the dashboard's
    # same-model comparison (run vs run: preset/CUDA/ROCm changes) needs the
    # history, not just the headline. Each run carries its perf-preset label.
    allruns = {}   # (service_key, suite) -> [(mtime, scores, preset_label, ctx)]
    all_perf = {}  # service_key -> [(mtime, entry)]

    def _stamp_of(pside):
        # -> (label, ctx): 'fa-on + mmq-kernels'; '' = run used the default
        # settings; None = no sidecar (older report). ctx = the run context
        # snapshot (GPU names + power caps, CPU, non-default options,
        # tokenizer) stamped at start — None for older reports.
        if not pside.is_file():
            return None, None
        try:
            stamp = json.loads(pside.read_text())
        except ValueError:
            return '', None
        if not isinstance(stamp, dict):
            return '', None
        ids = stamp.get('ids') or []
        ctx = stamp.get('ctx')
        return (' + '.join(ids) if ids else ''), (ctx if isinstance(ctx, dict) else None)

    d = _bench_dir()
    if d.is_dir():
        for f in d.glob('*.json'):
            if f.name.startswith('.'):
                continue
            m = _re.match(r'^(.+)_(\d{8}_\d{6})\.json$', f.name)
            if not m:
                continue
            key = m.group(1)
            try:
                raw = json.loads(f.read_text())
            except ValueError:
                continue
            if raw.get('kind') != 'intel':
                # GuideLLM performance report -> newest per service.
                if 'benchmarks' in raw:
                    summ = _bench_summary(f)
                    hl = summ.get('headlines') or {}
                    if hl.get('output_tps') is not None:
                        mt = f.stat().st_mtime
                        ent_p = {
                            'ts': summ['ts'],
                            'output_tps': hl.get('output_tps'),
                            'ttft_ms': hl.get('ttft_ms'),
                            'preset': summ.get('perf_preset') or '',
                            'ctx': summ.get('run_ctx'),
                            'model': (raw.get('config') or {}).get('spec', {}).get('backend', {}).get('model') or raw.get('model'),
                        }
                        all_perf.setdefault(key, []).append((mt, ent_p))
                        if key not in latest_perf or mt > latest_perf[key][0]:
                            latest_perf[key] = (mt, ent_p)
                continue
            suite = raw.get('suite')
            if suite not in ('brains', 'tools', 'livebench'):
                continue
            mt = f.stat().st_mtime
            if (key, suite) not in latest or mt > latest[(key, suite)][0]:
                latest[(key, suite)] = (mt, raw)
            lbl, ctx = _stamp_of(f.with_name(f.name + '.preset'))
            allruns.setdefault((key, suite), []).append(
                (mt, raw.get('scores') or [], lbl, ctx))
    # Latest finished Benchmark Center run per service key. Its baseline
    # quality score feeds the card's 'Benchmark Center' options: overall /
    # strict pass rates, tool-call validity, unit-test pass rate, and every
    # capability category (pass rate over that category's tasks).
    _bcstore = None
    center_latest = {}  # service_key -> (finished_ts, run_id)
    try:
        from benchcenter import store as _bcstore
        for s in _bcstore.list_runs(include_legacy=False):
            if s.get('kind') != 'benchmark' or s.get('status') != 'done':
                continue
            tid = (s.get('target') or {}).get('id') or ''
            if not tid.startswith('service:'):
                continue
            ck = tid[len('service:'):]
            fin = s.get('finished') or s.get('created') or 0
            cur = center_latest.get(ck)
            if cur is None or fin > cur[0]:
                center_latest[ck] = (fin, s['id'])
    except Exception:
        center_latest = {}
    for key in sorted({k for k, _ in latest} | set(latest_perf) | set(center_latest)):
        ent = {'key': key}
        for suite in ('brains', 'tools', 'livebench'):
            hit = latest.get((key, suite))
            if hit:
                runs = sorted(allruns.get((key, suite), []), key=lambda r: -r[0])
                ent[suite] = {
                    'ts': _time.strftime('%Y-%m-%d %H:%M', _time.localtime(hit[0])),
                    'scores': hit[1].get('scores') or [],
                    'preset': runs[0][2] if runs else None,
                    'ctx': runs[0][3] if runs else None,
                    'runs': [{'ts': _time.strftime('%Y-%m-%d %H:%M', _time.localtime(mt)),
                              'scores': sc, 'preset': p, 'ctx': c}
                             for mt, sc, p, c in runs[:12]],
                }
        if key in latest_perf:
            perf = dict(latest_perf[key][1])
            runs = sorted(all_perf.get(key, []), key=lambda r: -r[0])
            if len(runs) > 1:
                perf['runs'] = [{k: v for k, v in e.items() if k != 'model'}
                                for _mt, e in runs[:12]]
            ent['perf'] = perf
        if _bcstore is not None and key in center_latest:
            fin, rid = center_latest[key]
            try:
                rec = _bcstore.load_run(rid) or {}
                qs = None
                for c in rec.get('configs') or []:
                    q = ((c.get('results') or {}).get('quality') or {}).get('score')
                    if q:
                        qs = q
                        break
                if qs:
                    ent['center'] = {
                        'ts': _time.strftime('%Y-%m-%d %H:%M', _time.localtime(fin)),
                        'run_id': rid,
                        'run_name': rec.get('name') or '',
                        'scores': qs,
                    }
            except Exception:
                pass
        # Serving model name (the report's own field) so the UI can label
        # bars with the full model/file name instead of the service key.
        for suite in ('livebench', 'tools', 'brains'):
            hit = latest.get((key, suite))
            if hit and hit[1].get('model'):
                ent['model'] = hit[1]['model']
                break
        else:
            pm = latest_perf.get(key, (0, {}))[1].get('model')
            if pm:
                ent['model'] = pm
        out['models'].append(ent)
    return jsonify(out)


# ---- LiveBench 2.0 public leaderboard (livebench.ai) ----------------------
# Static data files the site itself serves: per-suite scores + per-suite cost.
# Cached to config/livebench2.json (committed snapshot, refreshed once/day in
# the background of the endpoint) so an offline box still shows the board.
LIVEBENCH_RELEASE = '20261106'
LIVEBENCH_BASE = 'https://livebench.ai/data/'


def _livebench_build():
    import csv as _csv
    import io as _io
    import urllib.request

    def get(name):
        req = urllib.request.Request(
            f'{LIVEBENCH_BASE}{LIVEBENCH_RELEASE}/{name}',
            headers={'User-Agent': 'llm-manager/1.0'})
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.read().decode('utf-8')

    def fnum(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    cats = json.loads(get('categories.json'))
    weights = cats.get('_overall_weights') or {}
    suites = {d: cols[0] for d, cols in cats.items()
              if d != '_overall_weights' and cols}
    table = {r['model']: r for r in _csv.DictReader(_io.StringIO(get('table.csv'))) if r.get('model')}
    cost = {r['model']: r for r in _csv.DictReader(_io.StringIO(get('cost.csv'))) if r.get('model')}
    models = []
    for m, row in table.items():
        scores = {col: fnum(row.get(col)) for col in suites.values()}
        scores = {k: v for k, v in scores.items() if v is not None}
        wsum = sum(weights.get(d, 1.0) for d, col in suites.items() if col in scores)
        overall = round(
            sum(scores[col] * weights.get(d, 1.0)
                for d, col in suites.items() if col in scores) / wsum, 1
        ) if wsum else None
        cost_per = None
        crow = cost.get(m)
        if crow and overall:
            try:
                # Site formula (see livebench.ai table tip): CPST =
                # (sum cost / sum questions / score) * 100 over all suites —
                # failures and partial credit raise it. Reproduces the site's
                # published $/task column to the third decimal.
                total = sum(float(crow[col]) for col in suites.values() if crow.get(col))
                nq = sum(float(crow.get('nq_' + col) or 0) for col in suites.values())
                if nq > 0:
                    cost_per = round(total / nq / overall * 100.0, 3)
            except (TypeError, ValueError):
                pass
        models.append({'model': m, 'overall': overall, 'cost': cost_per, 'cats': scores})
    models.sort(key=lambda x: -(x['overall'] or 0))
    return {'success': True, 'release': LIVEBENCH_RELEASE,
            'license': 'CC BY 4.0', 'source': 'https://livebench.ai/#/',
            'fetched': int(time.time()), 'models': models}


@app.route('/api/benchmarks/livebench')
def benchmarks_livebench():
    """Published LiveBench 2.0 leaderboard for the dashboard card: every
    cloud model's per-suite scores + overall (weighted like the site) + cost
    per successful task (total suite cost / tasks the run actually passed at
    its listed API price). Rows matching a model served on THIS box get
    local:true so the card can highlight them."""
    f = CONFIG_DIR / 'livebench2.json'
    data = None
    if f.is_file():
        try:
            data = json.loads(f.read_text())
        except ValueError:
            data = None
    if data is None or (time.time() - data.get('fetched', 0)) > 86400:
        try:
            fresh = _livebench_build()
            f.write_text(json.dumps(fresh, indent=1))
            data = fresh
        except Exception as e:
            if data is None:
                return jsonify({'success': False, 'error': str(e)}), 502
    # Models this box actually serves (service configs + LM Studio catalog):
    # normalized substring match on the slug, quant suffixes ignored. Keep the
    # matching SERVICE KEYS too — the chart pins only the bar for the service
    # the dashboard currently has selected, not every local model.
    norm = lambda s: re.sub(r'[^a-z0-9]', '', (s or '').lower())
    served = {}
    try:
        for key, svc in load_services_config().items():
            served.setdefault(norm(svc.get('model')), []).append(key)
    except Exception:
        pass
    for m in data.get('models', []):
        mk = norm(m['model'])
        keys = [k for s, ks in served.items() if mk and mk in s for k in ks]
        m['local'] = bool(keys)
        m['services'] = keys
    return jsonify(data)


def _bench_summary(f):
    """Parse one saved GuideLLM report into the numbers the UI shows.
    Report v2 shape: config.spec.backend.model; benchmarks[] per concurrency
    level with metrics.* = {successful: {mean, percentiles.p50/p95, ...}}."""
    import time as _time
    raw = json.loads(f.read_text())
    out = {
        'file': str(f),
        'ts': _time.strftime('%Y-%m-%d %H:%M', _time.localtime(f.stat().st_mtime)),
        'suite': None,
        'model': None,
        'levels': [],   # [{concurrency, reqs, ok, err, output_tps, ttft_ms, itl_ms, ...}]
        'total_seconds': None,
    }
    cfg = (raw.get('config') or {}).get('spec') or {}
    out['model'] = (cfg.get('backend') or {}).get('model')
    # Suite marker: run_benchmark.sh writes it next to the report as
    # <report>.suite (appended), not a suffix replacement.
    side = f.with_name(f.name + '.suite')
    if side.exists():
        out['suite'] = side.read_text().strip() or None
    pside = f.with_name(f.name + '.preset')
    if pside.exists():
        stamp_txt = pside.read_text().strip()
        try:
            stamp = json.loads(stamp_txt)
            ids = [str(x) for x in (stamp.get('ids') or [])]
            out['perf_preset'] = ' + '.join(ids) if ids else None
            out['perf_flags'] = {'args': stamp.get('args') or [], 'env': stamp.get('env') or {}}
            out['run_ctx'] = stamp.get('ctx') if isinstance(stamp.get('ctx'), dict) else None
        except ValueError:
            out['perf_preset'] = stamp_txt or None  # legacy text sidecar

    # Intelligence reports (brains/tools suites) carry scores instead of
    # concurrency levels — same sidecars, different body.
    if raw.get('kind') == 'intel':
        out['model'] = raw.get('model')
        out['suite'] = out['suite'] or raw.get('suite')
        out['scores'] = raw.get('scores') or []
        out['total_seconds'] = raw.get('total_seconds')
        return out

    def _num(x):
        try:
            return float(x)
        except (TypeError, ValueError):
            return None

    def _stat(m):
        """mean/p50/p95/min/max from a metric's per-outcome stats block, or None."""
        if not isinstance(m, dict):
            return None
        s = m.get('successful')
        if not isinstance(s, dict):
            return None
        p = s.get('percentiles') or {}
        return {'mean': _num(s.get('mean')), 'p50': _num(p.get('p50')),
                'p95': _num(p.get('p95')), 'min': _num(s.get('min')),
                'max': _num(s.get('max'))}

    def _total(m):
        """total_sum from a metric's per-outcome stats block, or None."""
        s = (m or {}).get('successful') if isinstance(m, dict) else None
        return _num(s.get('total_sum')) if isinstance(s, dict) else None

    for b in raw.get('benchmarks') or []:
        m = b.get('metrics') or {}
        strat = (b.get('config') or {}).get('strategy') or {}
        streams = strat.get('streams') or strat.get('max_concurrency') or 1
        rt = m.get('request_totals') or {}
        tps = _stat(m.get('output_tokens_per_second'))
        ttft = _stat(m.get('time_to_first_token_ms'))
        itl = _stat(m.get('inter_token_latency_ms'))
        rps = _stat(m.get('requests_per_second'))
        total_tps = _stat(m.get('tokens_per_second'))
        lvl = {
            'concurrency': int(streams or 1),
            'reqs': _num(rt.get('total')),
            'ok': _num(rt.get('successful')),
            'err': _num(rt.get('errored')),
            'incomplete': _num(rt.get('incomplete')),
            'rps': rps['mean'] if rps else None,
            'total_tps': total_tps['mean'] if total_tps else None,
            'prompt_tokens': _total(m.get('prompt_token_count')),
            'output_tokens': _total(m.get('output_token_count')),
            'total_tokens': _total(m.get('total_token_count')),
            'output_tps': tps['mean'] if tps else None,
            'output_tps_p50': tps['p50'] if tps else None,
            'ttft_ms': ttft['mean'] if ttft else None,
            'ttft_ms_p95': ttft['p95'] if ttft else None,
            'ttft_ms_min': ttft['min'] if ttft else None,
            'ttft_ms_max': ttft['max'] if ttft else None,
            'itl_ms': itl['mean'] if itl else None,
            'itl_ms_p50': itl['p50'] if itl else None,
            'itl_ms_p95': itl['p95'] if itl else None,
            'duration_s': _num(b.get('duration')),
        }
        if any(lvl.get(k) is not None for k in ('output_tps', 'ttft_ms')):
            out['levels'].append(lvl)
    out['levels'].sort(key=lambda l: l.get('concurrency') or 0)
    ds = [l.get('duration_s') for l in out['levels'] if l.get('duration_s') is not None]
    if ds:
        out['total_seconds'] = sum(ds)
    # A run where nothing succeeded carries no real numbers — suppress the
    # headline so the UI can show a failure row instead of "0 words/s".
    if not out['levels'] or all((l.get('ok') or 0) == 0 for l in out['levels']):
        out['headlines'] = {'output_tps': None, 'ttft_ms': None}
        return out
    # Best single-user decode speed = the c=1 row (what the card headline shows)
    c1 = next((l for l in out['levels'] if l.get('concurrency') == 1), None)
    if c1 is None and out['levels']:
        c1 = out['levels'][0]
    out['headlines'] = {
        'output_tps': c1['output_tps'] if c1 else None,
        'ttft_ms': c1['ttft_ms'] if c1 else None,
    }
    return out

@app.route('/api/installer/openviking', methods=['POST'])
def install_openviking():
    """Start an OpenViking install job (Hermes long-term memory: server + embeddings +
    the profile's memory wiring). Body: {profile?} — '' = sticky default profile."""
    body = request.get_json(silent=True) or {}
    job_id, err = installer.start_job('openviking', body)
    if err:
        return jsonify({'success': False, 'message': err}), 400
    return jsonify({'success': True, 'job': job_id, 'log_file': installer.JOBS[job_id]['log_file']})

@app.route('/api/installer/searxng', methods=['POST'])
def installer_searxng():
    """Install/update the Manager-managed SearXNG search container (Docker,
    :8899, JSON API). Re-running = pull the latest image and recreate."""
    job_id, err = installer.start_job('searxng', {})
    if err:
        return jsonify({'success': False, 'message': err}), 400
    return jsonify({'success': True, 'job': job_id, 'log_file': installer.JOBS[job_id]['log_file']})

@app.route('/api/installer/docker', methods=['POST'])
def installer_docker():
    """Install Docker, the engine the container-backed cards run on (Paiton,
    SearXNG, radiance). Linux: the distro package manager plus systemctl;
    Windows: winget Docker.DockerDesktop. It is a machine-level install, so a
    job that cannot get root without a prompt (no passwordless sudo) or cannot
    answer a UAC prompt (SSH, desktopless task) exits with the exact commands to
    run in a terminal -- read the job log, that IS the answer."""
    job_id, err = installer.start_job('docker', {})
    if err:
        return jsonify({'success': False, 'message': err}), 400
    return jsonify({'success': True, 'job': job_id, 'log_file': installer.JOBS[job_id]['log_file']})

@app.route('/api/installer/searxng/toggle', methods=['POST'])
def installer_searxng_toggle():
    """Start/stop the SearXNG container (card power toggle). The container is
    Docker-managed with restart=unless-stopped, so it survives the dashboard/
    AppImage closing on purpose — this toggle is the only thing that stops it.
    Body: {action: 'start'|'stop'}."""
    body = request.get_json(silent=True) or {}
    ok, err = installer.searxng_toggle((body.get('action') or '').strip())
    if err:
        return jsonify({'success': False, 'message': err}), 400
    return jsonify({'success': True, **installer.detect_searxng()})

@app.route('/api/installer/searxng/engines', methods=['GET'])
def installer_searxng_engines():
    """SearXNG engine catalog for the card panel: image defaults (cached on the
    host after the first read while the container runs) merged with the
    settings.yml overrides. Each entry: name, disabled, categories."""
    payload, err = installer.searxng_engines()
    if err:
        return jsonify({'success': False, 'message': err}), 400
    return jsonify({'success': True, **payload})

@app.route('/api/installer/searxng/engines', methods=['POST'])
def installer_searxng_engines_apply():
    """Enable/disable engines. Body: {updates: [{name, disabled}, ...]}.
    Writes settings.yml and restarts the container only if it was already
    running — a stopped SearXNG stays stopped, the change applies on its next
    start."""
    body = request.get_json(silent=True) or {}
    payload, err = installer.searxng_set_engines(body.get('updates'))
    if err:
        return jsonify({'success': False, 'message': err}), 400
    return jsonify({'success': True, **payload})

@app.route('/api/installer/openviking/toggle', methods=['POST'])
def installer_openviking_toggle():
    """Start/stop the OpenViking systemd-user services (server + embeddings).
    The services boot with the session and survive the dashboard/AppImage
    closing; this toggle is the on/off switch for people who want memory OFF
    while they aren't doing AI work. Hermes degrades gracefully (no recall/
    capture) while stopped. Body: {action: 'start'|'stop'}."""
    body = request.get_json(silent=True) or {}
    ok, err = installer.openviking_toggle((body.get('action') or '').strip())
    if err:
        return jsonify({'success': False, 'message': err}), 400
    return jsonify({'success': True, **installer.detect_openviking()})

@app.route('/api/installer/openviking/mode', methods=['GET', 'POST'])
def installer_openviking_mode():
    """Who runs Viking: 'manager' (children of this dashboard, supervised by
    the watchdog, gone when the dashboard closes) or 'service' (systemd units that
    answer after a reboot). One owner at a time: setting the mode stops the side
    that loses, and un-enables it so a login cannot start it back underneath."""
    if request.method == 'GET':
        return jsonify({'mode': installer.openviking_mode(),
                        'owner': installer.openviking_owner(),
                        'service_available': installer.openviking_units_installed(),
                        'cmds': bool(installer.openviking_cmds())})
    body = request.get_json(silent=True) or {}
    mode = (body.get('mode') or '').strip()
    ok, err, notes = installer.openviking_set_mode(mode)
    if not ok:
        log_issue('openviking', f'set mode {mode!r} failed: {err}',
                  title='Could not change how OpenViking runs')
        return jsonify({'ok': False, 'error': err, 'notes': notes}), 400
    return jsonify({'ok': True, 'mode': mode, 'notes': notes,
                    'owner': installer.openviking_owner()})


@app.route('/api/installer/openviking/autostart', methods=['POST'])
def installer_openviking_autostart():
    """Should OpenViking come back at next login? Separate from the power
    toggle on purpose: whether the services run now and whether they start
    themselves are two different answers, and the second one is what a person
    finds out the hard way after a reboot. Body: {enabled: true|false}."""
    body = request.get_json(silent=True) or {}
    ok, err = installer.openviking_autostart(bool(body.get('enabled')))
    if err:
        return jsonify({'success': False, 'message': err}), 400
    return jsonify({'success': True, **installer.detect_openviking()})

@app.route('/api/installer/qwen', methods=['POST'])
def install_qwen_tools():
    """Start a Qwen tools install job. Body: {venv?} — works with any venv;
    the tools themselves talk to any OpenAI-compatible backend."""
    body = request.get_json(silent=True) or {}
    job_id, err = installer.start_job('qwen', body)
    if err:
        return jsonify({'success': False, 'message': err}), 400
    return jsonify({'success': True, 'job': job_id, 'log_file': installer.JOBS[job_id]['log_file']})

@app.route('/api/installer/codex', methods=['POST'])
def install_codex_cli():
    """Start a Codex CLI install job (npm, machine-wide)."""
    body = request.get_json(silent=True) or {}
    job_id, err = installer.start_job('codex', body)
    if err:
        return jsonify({'success': False, 'message': err}), 400
    return jsonify({'success': True, 'job': job_id, 'log_file': installer.JOBS[job_id]['log_file']})

@app.route('/api/installer/aider', methods=['POST'])
def install_aider_cli():
    """Start an Aider install job (dedicated venv + PATH symlink)."""
    body = request.get_json(silent=True) or {}
    job_id, err = installer.start_job('aider', body)
    if err:
        return jsonify({'success': False, 'message': err}), 400
    return jsonify({'success': True, 'job': job_id, 'log_file': installer.JOBS[job_id]['log_file']})

@app.route('/api/installer/opencode', methods=['POST'])
def install_opencode():
    """EXPERIMENTAL harness: install OpenCode (npm) — Web UI via 'opencode serve'."""
    job_id, err = installer.start_job('opencode', {})
    if err:
        return jsonify({'success': False, 'message': err}), 400
    return jsonify({'success': True, 'job': job_id, 'log_file': installer.JOBS[job_id]['log_file']})


@app.route('/api/installer/openclaw', methods=['POST'])
def install_openclaw():
    """EXPERIMENTAL harness: install OpenClaw (npm) — Gateway + Control UI."""
    job_id, err = installer.start_job('openclaw', {})
    if err:
        return jsonify({'success': False, 'message': err}), 400
    return jsonify({'success': True, 'job': job_id, 'log_file': installer.JOBS[job_id]['log_file']})


@app.route('/api/installer/openhands', methods=['POST'])
def install_openhands():
    """EXPERIMENTAL harness: install OpenHands Agent Canvas (npm)."""
    job_id, err = installer.start_job('openhands', {})
    if err:
        return jsonify({'success': False, 'message': err}), 400
    return jsonify({'success': True, 'job': job_id, 'log_file': installer.JOBS[job_id]['log_file']})


@app.route('/api/installer/vcc', methods=['POST'])
def install_vcc():
    """Start a Hermes-VCC install job. Body: {profile?} — installs the
    hermes-vcc-engine plugin and sets context.engine=vcc on that profile."""
    body = request.get_json(silent=True) or {}
    job_id, err = installer.start_job('vcc', body)
    if err:
        return jsonify({'success': False, 'message': err}), 400
    return jsonify({'success': True, 'job': job_id, 'log_file': installer.JOBS[job_id]['log_file']})


@app.route('/api/installer/vcc/engine', methods=['POST'])
def set_vcc_engine_endpoint():
    """Switch a profile's compaction engine. Body: {engine: 'vcc'|'compressor', profile?}."""
    body = request.get_json(silent=True) or {}
    engine, err = installer.set_vcc_engine(body.get('engine'), body.get('profile') or '')
    if err:
        return jsonify({'success': False, 'message': err}), 400
    return jsonify({'success': True, 'engine': engine})


_HPROF_TTL = 30.0
_HPROF_CACHE = {'key': None, 'ts': 0.0, 'data': None}

@app.route('/api/hermes/profiles', methods=['GET'])
def hermes_profiles():
    """All Hermes profiles with size, session count, and whether a live
    service card still maps to it. Orphans = profile dirs left behind by
    removed cards / pre-reinstall installs (a fresh install wipes the
    service list but never the profiles)."""
    with installer.JOBS_LOCK:
        jkey = (len(installer.JOBS), len(SERVICES), len(_cloud_load()),
                max((j.get('finished_at') or '' for j in installer.JOBS.values()), default=''))
    now = time.time()
    c = _HPROF_CACHE
    if c['key'] == jkey and c['data'] is not None and now - c['ts'] < _HPROF_TTL:
        return jsonify(c['data'])
    live = _live_profile_names()
    profiles = installer.detect_orphan_profiles(live)
    # Compaction engine per profile (vcc | compressor) for the VCC control.
    vcc_state = {p['id']: (p.get('engine') or 'compressor')
                 for p in installer.detect_vcc_profiles()}
    for p in profiles:
        p['engine'] = vcc_state.get(p['id'], 'compressor')
    from loaders.base import load_platform_config
    data = {
        'profiles': profiles,
        'live_count': sum(1 for p in profiles if p['live']),
        'orphan_count': sum(1 for p in profiles if not p['live']),
        'vcc': {'policy': str(load_platform_config().get('vcc_auto_engine') or ''),
                'on': sum(1 for p in profiles if p['live'] and p['engine'] == 'vcc')},
    }
    c['key'], c['ts'], c['data'] = jkey, now, data
    return jsonify(data)


@app.route('/api/hermes/profiles/vcc', methods=['POST'])
def hermes_profiles_vcc():
    """Force the compaction engine across every Hermes profile that a live
    service or cloud endpoint owns ('default' included), and set the
    auto-apply policy for profiles created later. VCC installs by copying
    the plugin from a profile that already has it — zero network — so
    installing it once anywhere makes it available everywhere. Switching
    back to 'compressor' restores stock compaction without uninstalling."""
    body = request.get_json(silent=True) or {}
    engine = body.get('engine')
    if engine not in ('vcc', 'compressor'):
        return jsonify({'success': False,
                        'message': "engine must be 'vcc' or 'compressor'"}), 400
    results = {}
    for pid in ['default'] + sorted(_live_profile_names()):
        ok, note = True, ''
        if engine == 'vcc':
            ok, note = installer.copy_vcc_plugin(pid)
        if ok:
            e, err = installer.set_vcc_engine(engine, pid)
            ok, note = (e is not None), (err or note)
        results[pid] = {'ok': ok, 'note': note}
    # Persist the policy for profiles created later (vcc -> auto on,
    # compressor -> auto off), same write-back pattern as the config editors.
    from loaders.base import PLATFORM_CONFIG_FILE
    try:
        try:
            with open(PLATFORM_CONFIG_FILE) as f:
                pcfg = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            pcfg = {}
        pcfg['vcc_auto_engine'] = engine if engine == 'vcc' else ''
        tmp = PLATFORM_CONFIG_FILE + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(pcfg, f, indent=4)
        os.replace(tmp, PLATFORM_CONFIG_FILE)
    except OSError:
        pass
    _HPROF_CACHE['key'] = None  # the next card open re-scans
    n_ok = sum(1 for r in results.values() if r['ok'])
    return jsonify({'success': True, 'engine': engine,
                    'updated': n_ok, 'total': len(results), 'results': results})


@app.route('/api/hermes/profiles/remove', methods=['POST'])
def hermes_profiles_remove():
    """Delete one profile via the hermes CLI (also purges its
    session/routing identity — same call the card-removal path makes).
    Guards: never 'default' (that's the root profile, not in profiles/),
    reject path tricks, and the directory must exist under profiles/."""
    body = request.get_json(silent=True) or {}
    name = (body.get('profile') or '').strip()
    if not name or name == 'default' or '/' in name or '\\' in name or name.startswith('.') or '..' in name:
        return jsonify({'success': False, 'message': 'invalid profile name'}), 400
    home = _hermes_profile_dir(name)
    if not home.is_dir():
        _HPROF_CACHE['data'] = None  # list was stale (profile already gone)
        return jsonify({'success': False, 'message': 'profile not found'}), 404
    env = _hermes_env()
    env['HERMES_HOME'] = str(installer.hermes_root())  # pin: profiles live under the root home
    try:
        subprocess.run(['hermes', 'profile', 'delete', name, '-y'],
                       capture_output=True, text=True, timeout=60, env=env)
    except Exception as e:
        _HPROF_CACHE['data'] = None  # state may have changed mid-delete
        return jsonify({'success': False, 'message': f'delete failed: {e}'}), 500
    _HPROF_CACHE['data'] = None  # force the UI's re-scan to see this deletion
    if home.is_dir():
        return jsonify({'success': False, 'message': f'profile {name} still on disk after delete'}), 500
    return jsonify({'success': True, 'message': f'Profile {name} removed'})


@app.route('/api/model-tools/<tool>/connect', methods=['POST'])
def connect_model_tool(tool):
    """Point a model tool's (codex/aider) config at a manager service.
    Body: {service_key}. Rewrites only the managed marker block in the
    tool's config file; the rest of the file is preserved. Open a new
    terminal afterwards (Codex picks up the API key export then)."""
    body = request.get_json(silent=True) or {}
    service_key = body.get('service_key')
    service = SERVICES.get(service_key)
    if not service:
        return jsonify({'success': False, 'message': f'unknown service: {service_key}'}), 400
    res = installer.connect_model_tool(tool, service, service_key)
    if not res.get('success'):
        return jsonify(res), 400
    return jsonify(res)

@app.route('/api/installer/llamacpp', methods=['POST'])
def install_llamacpp():
    """Start a llama.cpp install job (native build, vendor-aware). Body: {dir?}."""
    body = request.get_json(silent=True) or {}
    job_id, err = installer.start_job('llamacpp', body)
    if err:
        return jsonify({'success': False, 'message': err}), 400
    return jsonify({'success': True, 'job': job_id, 'log_file': installer.JOBS[job_id]['log_file']})

@app.route('/api/installer/ollama', methods=['POST'])
def install_ollama():
    """Start an Ollama install job (latest linux-amd64 release). Body: {dir?}."""
    body = request.get_json(silent=True) or {}
    job_id, err = installer.start_job('ollama', body)
    if err:
        return jsonify({'success': False, 'message': err}), 400
    return jsonify({'success': True, 'job': job_id, 'log_file': installer.JOBS[job_id]['log_file']})

@app.route('/api/installer/update', methods=['POST'])
def update_tool():
    """Start an update job — re-runs the idempotent install script in place.
    Body: {kind: 'vllm'|'hermes'|'comfyui'|'lmstudio'|'openviking', venv?, channel?, dir?}.

    vLLM re-resolves the latest vendor-correct PyTorch wheels (ROCm from AMD,
    CUDA from NVIDIA) + the latest vLLM; Hermes runs `hermes update`; ComfyUI
    does `git pull` + refreshes deps; LM Studio re-runs its installer (app,
    OpenViking MCP bridge, developer mode + metrics collector);
    OpenViking re-pips the packages.
    """
    body = request.get_json(silent=True) or {}
    kind = body.get('kind')
    if kind not in ('vllm', 'hermes', 'comfyui', 'lmstudio', 'openviking', 'strata', 'qwen', 'codex', 'aider', 'llamacpp', 'ollama', 'intel', 'opencode', 'openclaw', 'openhands', 'guidellm', 'unsloth', 'llamafactory') and kind not in installer.MEDIA_BACKENDS:
        return jsonify({'success': False, 'message': 'kind must be vllm, hermes, comfyui, lmstudio, openviking, strata, qwen, codex, aider, llamacpp, ollama, intel, opencode, openclaw, openhands, guidellm, unsloth, or llamafactory'}), 400
    job_id, err = installer.start_update_job(kind, body)
    if err:
        return jsonify({'success': False, 'message': err}), 400
    return jsonify({'success': True, 'job': job_id, 'log_file': installer.JOBS[job_id]['log_file']})


@app.route('/api/installer/update-all', methods=['POST'])
def update_all_start():
    """Start the Update All sweep: detect what is installed, then update every
    installed tool at the same time (same path as each card's Update button;
    tools that share a venv, the docker daemon or the dpkg lock keep one lane).
    Progress and the per-tool summary come from GET /api/installer/update-all."""
    ok, err = installer.update_all_installed()
    if err:
        return jsonify({'success': False, 'message': err}), 409
    return jsonify({'success': True})


@app.route('/api/installer/update-all/scan', methods=['POST'])
def update_all_scan_start():
    """Detect what is installed WITHOUT updating anything, and remember it
    (config/update_all.json). Runs in the background; the new catalog appears
    on the next GET /api/installer/update-all. The card calls this when its
    catalog is stale so the list is right without the user starting a sweep."""
    ok, err = installer.update_all_scan(background=True)
    if err:
        return jsonify({'success': False, 'message': err}), 409
    return jsonify({'success': True})


@app.route('/api/installer/update-all', methods=['GET'])
def update_all_state():
    """Live state of the Update All sweep plus the persisted catalog:
    status (idle|running|done|cancelled), current tool, 'running' ([[kind,
    name]] for the tools moving right now), results [{kind, name, status,
    note}] with status in updated|current|done|failed|skipped, and tools —
    every tool the manager knows about, installed or not, each with its version
    and last verdict. A catalog older than an hour re-scans itself in the
    background, so the list is on screen the moment the card opens."""
    return jsonify({'success': True, **installer.update_all_state_snapshot()})


@app.route('/api/installer/update-all/cancel', methods=['POST'])
def update_all_cancel():
    """Stop the Update All sweep after the tool currently updating finishes."""
    ok, err = installer.cancel_update_all()
    if err:
        return jsonify({'success': False, 'message': err}), 409
    return jsonify({'success': True})


@app.route('/api/installer/strata', methods=['POST'])
def install_strata():
    """Install Strata: pull the Docker image built for this computer's card
    family + install the terminal CLI. Body: {tag?: image tag to pull (update
    flow)}; without one the family comes from the card (cuda13/cuda12, a
    rocm-gfx* build, or sycl)."""
    body = request.get_json(silent=True) or {}
    job_id, err = installer.start_strata_job(body)
    if err:
        return jsonify({'success': False, 'message': err}), 409
    return jsonify({'success': True, 'job': job_id, 'log_file': installer.JOBS[job_id]['log_file']})


@app.route('/api/installer/strata/check', methods=['GET'])
def check_strata_update():
    """Check for a newer Strata release: latest GitHub release (with notes) +
    the newest published Docker image tag for this card's family, compared to
    what is installed (a same-version image for another family is not up to
    date). Used by the Strata card's "Check for updates" button."""
    try:
        return jsonify(installer.check_strata_update())
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500


@app.route('/api/installer/strata/models', methods=['GET'])
def strata_models():
    """The Strata model catalog (for the card's model download selector):
    display name, family/model, size + bits, and whether a service for it
    already exists (its volume may already hold the download)."""
    from loaders.strata import STRATA_MODELS
    from loaders.base import make_service_key
    local = installer.detect_strata_local_models()
    models = []
    for name, cfg in STRATA_MODELS.items():
        key = make_service_key('strata', name)
        models.append({
            'name': name,
            'kind': 'llm',
            'family': cfg['family'],
            'model': cfg['model'],
            'size': cfg.get('size', ''),
            'bits': cfg.get('bits', ''),
            'repo': cfg.get('repo', ''),
            'url': (f"https://huggingface.co/{cfg['repo']}" if cfg.get('repo') else ''),
            'nvidia': bool(cfg.get('nvidia', False)),
            'service': key in SERVICES,
            'local': local.get(f"{cfg['family']}/{cfg['model']}", {'on_disk': False}),
        })
    return jsonify({'success': True, 'models': models})


@app.route('/api/installer/strata/download', methods=['POST'])
def download_strata_model():
    """Download a Strata model into the volume the service for it would use,
    WITHOUT leaving a service running (temporary container, stopped as soon as
    the files are downloaded and verified). Body: {model: display name}."""
    body = request.get_json(silent=True) or {}
    job_id, err = installer.start_strata_download_job(body)
    if err:
        return jsonify({'success': False, 'message': err}), 409
    return jsonify({'success': True, 'job': job_id, 'log_file': installer.JOBS[job_id]['log_file']})


@app.route('/api/installer/paiton', methods=['POST'])
def install_paiton():
    """Install/refresh a Paiton release model as a Docker container.
    Body: {model?: slug, port?}. Pulls the pinned Paiton image for the chosen
    model (Qwen3.8 also downloads its pinned weights) and recreates the container.
    AMD ROCm only.
    """
    body = request.get_json(silent=True) or {}
    job_id, err = installer.start_paiton_job(body)
    if err:
        return jsonify({'success': False, 'message': err}), 409
    return jsonify({'success': True, 'job': job_id, 'log_file': installer.JOBS[job_id]['log_file']})


@app.route('/api/installer/radiance', methods=['POST'])
def install_radiance():
    """Install Radiance: pull the Docker image + create the models directory.
    AMD ROCm only.
    """
    body = request.get_json(silent=True) or {}
    job_id, err = installer.start_radiance_job(body)
    if err:
        return jsonify({'success': False, 'message': err}), 409
    return jsonify({'success': True, 'job': job_id, 'log_file': installer.JOBS[job_id]['log_file']})


@app.route('/api/installer/radiance/models', methods=['GET'])
def radiance_models():
    """The Radiance model catalog (for the card's model download selector).
    Includes a 'downloaded' flag if the .rad file already exists in the models dir."""
    from installer import RADIANCE_MODELS
    models_dir = Path.home() / 'radiance' / 'models'
    models = []
    for name, cfg in RADIANCE_MODELS.items():
        file_path = models_dir / cfg['file']
        models.append({
            'name': name,
            'repo': cfg['repo'],
            'url': f"https://huggingface.co/{cfg['repo']}",
            'file': cfg['file'],
            'size': cfg['size'],
            'tp': cfg['tp'],
            'kind': cfg['kind'],
            'family': cfg.get('family', ''),
            'downloaded': file_path.exists(),
        })
    return jsonify({'success': True, 'models': models})


@app.route('/api/installer/radiance/download', methods=['POST'])
def download_radiance_model():
    """Download a Radiance model (.rad file) from Hugging Face. Body: {model: display name}."""
    body = request.get_json(silent=True) or {}
    job_id, err = installer.start_radiance_download_job(body)
    if err:
        return jsonify({'success': False, 'message': err}), 409
    return jsonify({'success': True, 'job': job_id, 'log_file': installer.JOBS[job_id]['log_file']})


@app.route('/api/installer/radiance/uninstall', methods=['POST'])
def uninstall_radiance_endpoint():
    """Uninstall Radiance: remove radiance containers, image and volumes
    (model weights kept, message says where)."""
    success, message = installer.uninstall_radiance()
    installer._write_uninstall_log('radiance', message)
    _INSTALLER_STATUS_CACHE.clear()   # badges must reflect it without a reload
    return jsonify({'success': success, 'message': message})


@app.route('/api/installer/comfyui/models', methods=['GET'])
def comfyui_models():
    """The ComfyUI model catalog (photo/video/audio, quants + turbo variants),
    for the card's Download-model picker. Includes a 'downloaded' flag per
    entry and the resolved models dir. ?dir=<checkout> overrides discovery."""
    return jsonify(installer.list_comfy_models(request.args))


@app.route('/api/installer/comfyui/download', methods=['POST'])
def download_comfyui_model():
    """Download one catalog model into the ComfyUI models dir. Body:
    {model: slug, dir?: checkout path}. Returns a job_id + log file."""
    body = request.get_json(silent=True) or {}
    job_id, err = installer.start_comfy_download_job(body)
    if err:
        return jsonify({'success': False, 'message': err}), 409
    return jsonify({'success': True, 'job': job_id, 'log_file': installer.JOBS[job_id]['log_file']})


@app.route('/api/installer/media/backends', methods=['GET'])
def media_backend_list():
    """The media-backend catalog (InvokeAI, WanGP, Fugue, LocalAI, ACE-Step,
    DiffRhythm, MusicGPT) with installed/version/running state — feeds the
    installer cards, the media card's Start dropdown and the sidebar."""
    rows = []
    for slug, spec in installer.MEDIA_BACKENDS.items():
        det = installer.detect_media_backend(slug)
        # Windows users saw a normal Install button on engines the backend would
        # refuse (the refusal only arrived on click). The slug -- not spec['kind'],
        # which is the media type -- is what WIN_INSTALLER_KINDS gates on.
        win_note = installer.windows_install_note(slug)
        rows.append({'slug': slug, 'name': spec['name'], 'kind': spec['kind'],
                     'url': spec['url'], 'dir': det['dir'], 'port': spec['port'],
                     'ui': spec['ui'], 'note': spec['note'],
                     'gpus': spec.get('gpus', {}),
                     'win_installable': not win_note, 'win_note': win_note,
                     'active': installer.media_backend_active(slug, det['installed']),
                     'llm': bool(spec.get('llm', False)),
                     'installed': det['installed'], 'version': det['version'],
                     'running': installer._port_listening(spec['port'])
                               if spec['port'] else False})
    return jsonify({'success': True, 'backends': rows})


@app.route('/api/installer/media/install', methods=['POST'])
def install_media_backend():
    """Start an install job for one media backend. Body: {slug, dir?}."""
    body = request.get_json(silent=True) or {}
    slug = body.get('slug')
    if slug not in installer.MEDIA_BACKENDS:
        return jsonify({'success': False, 'message': f'unknown media backend: {slug}'}), 400
    job_id, err = installer.start_job(slug, body)
    if err:
        return jsonify({'success': False, 'message': err}), 409
    return jsonify({'success': True, 'job': job_id, 'log_file': installer.JOBS[job_id]['log_file']})


@app.route('/api/installer/media/models', methods=['GET'])
def media_models():
    """The download-model catalog for one media backend (same entry format
    as the ComfyUI picker), with a 'downloaded' flag per entry."""
    slug = request.args.get('slug')
    if slug not in installer.MEDIA_MODELS:
        return jsonify({'success': False, 'message': f'no model catalog for {slug}'}), 400
    return jsonify(installer.list_media_models(slug))


@app.route('/api/installer/media/download', methods=['POST'])
def download_media_model():
    """Download one catalog model for a media backend. Body: {slug, model}."""
    body = request.get_json(silent=True) or {}
    job_id, err = installer.start_media_download_job(body)
    if err:
        return jsonify({'success': False, 'message': err}), 409
    return jsonify({'success': True, 'job': job_id, 'log_file': installer.JOBS[job_id]['log_file']})


@app.route('/api/installer/media/adopt', methods=['POST'])
def adopt_media_model():
    """Link an already-downloaded catalog model from ANOTHER backend's models
    dir (symlink; the real file stays with the backend that downloaded it).
    Body: {slug, model}. Reuses 10-25 GB video weights instead of re-fetching."""
    body = request.get_json(silent=True) or {}
    slug = (body.get('slug') or '').strip()
    model = (body.get('model') or '').strip()
    if slug not in installer.MEDIA_MODELS:
        return jsonify({'success': False, 'message': f'no model catalog for {slug}'}), 400
    result = installer.media_model_adopt(slug, model)
    return jsonify(result), (200 if result.get('success') else 400)


@app.route('/api/installer/paiton-download', methods=['POST'])
def download_paiton():
    """Download the Paiton model weights for the chosen model (pull image + download
    weights, NO container start). Body: {model?: slug}. AMD ROCm only.
    """
    body = request.get_json(silent=True) or {}
    job_id, err = installer.start_paiton_download_job(body)
    if err:
        return jsonify({'success': False, 'message': err}), 409
    return jsonify({'success': True, 'job': job_id, 'log_file': installer.JOBS[job_id]['log_file']})


@app.route('/api/installer/paiton/stop', methods=['POST'])
def stop_paiton_endpoint():
    """Stop all running Paiton containers."""
    success, message = installer.stop_paiton()
    return jsonify({'success': success, 'message': message})


@app.route('/api/installer/paiton/restart', methods=['POST'])
def restart_paiton_endpoint():
    """Restart all running Paiton containers (stop + start)."""
    success, message = installer.restart_paiton()
    return jsonify({'success': success, 'message': message})


@app.route('/api/installer/paiton/uninstall', methods=['POST'])
def uninstall_paiton_endpoint():
    """Remove everything Paiton installed: containers, plugin images, cache
    volumes and the repo clone (opt out of the repo with remove_repo=false)."""
    body = request.get_json(silent=True) or {}
    success, message = installer.uninstall_paiton(remove_repo=bool(body.get('remove_repo', True)))
    installer._write_uninstall_log('paiton', message)
    _INSTALLER_STATUS_CACHE.clear()   # badges must reflect it without a reload
    return jsonify({'success': success, 'message': message})


@app.route('/api/installer/paiton/check', methods=['GET'])
def check_paiton_update_endpoint():
    """Check for newer Paiton upstream (new commits on the paiton-vllm-plugin
    repo, compared to the local checkout the install scripts use)."""
    try:
        return jsonify(installer.check_paiton_update())
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500


@app.route('/api/installer/paiton/update', methods=['POST'])
def update_paiton_endpoint():
    """Apply the Paiton update: git pull --ff-only in the plugin repo
    (refreshes the launchers; new pinned image releases land as repo commits)."""
    success, message = installer.update_paiton_repo()
    return jsonify({'success': success, 'message': message})


@app.route('/api/installer/paiton-models')
def paiton_models():
    """List the Paiton release models with download status.

    'managed' = installable from this card (install_paiton.sh knows the slug).
    The rest are repo launchers from the paiton-vllm-plugin repo — listed and
    labelled (kind + note) but not downloadable from the card.
    """
    PAITON_MODELS = [
        # ── Managed: installed/served by install_paiton.sh ──
        {'slug': 'qwen4-35b', 'name': 'Qwen4 35B-A3B (3-bit W3A8)', 'bits': '3-bit W3A8', 'size': '~41 GB',
         'repo': 'EliovpAI/Qwen4-35B-A3B-W3A8-Paiton-RDNA4', 'kind': 'llm', 'family': 'Qwen4-35B-A3B',
         'managed': True, 'note': 'NEW 2026-12-05 — 285 tok/s decode, 500K ctx, one R9700'},
        {'slug': 'qwen4-35b-4bit', 'name': 'Qwen4 35B-A3B (4-bit W4A8)', 'bits': '4-bit W4A8', 'size': '~45 GB',
         'repo': 'EliovpAI/Qwen4-35B-A3B-W4A8-Paiton-RDNA4', 'kind': 'llm', 'family': 'Qwen4-35B-A3B',
         'managed': True, 'note': 'most accurate Qwen4 — 230 tok/s, 262K ctx'},
        {'slug': 'qwen38', 'name': 'Qwen3.8 27B (3-bit W3A4)', 'bits': '3-bit W3A4 + FP8 draft', 'size': '~45 GB',
         'repo': 'amd/Qwen3.8-27B-Quark-Qronos-INT4-W4A16', 'kind': 'llm', 'family': 'Qwen3.8 27B',
         'managed': True, 'note': 'Qronos release — superseded by MXFP4-DFlash2'},
        {'slug': 'qwen38-mxfp4', 'name': 'Qwen3.8 27B (MXFP4)', 'bits': 'MXFP4 (4-bit)', 'size': '~19 GB',
         'repo': 'amd/Qwen3.8-27B-Quark-AWQ-MXFP4', 'kind': 'llm', 'family': 'Qwen3.8 27B',
         'managed': True, 'note': 'current 27B release (DFlash2)'},
        {'slug': 'qwen38-mxfp4-dflash2', 'name': 'Qwen3.8 27B (MXFP4 + DFlash2)', 'bits': 'MXFP4 + DFlash2 draft (accel.)', 'size': '~25 GB',
         'repo': 'EliovpAI/Qwen3.8-27B-Quark-AWQ-MXFP4-DFlash2-Paiton-RDNA4', 'kind': 'llm', 'family': 'Qwen3.8 27B',
         'managed': False, 'note': 'DFlash2 spec-decode package (run-mxfp4.sh) · ~75 GB disk w/ container'},
        {'slug': 'qwen38-w3rot', 'name': 'Qwen3.8 27B (3-bit W3Rot)', 'bits': '3-bit INT3 (quantized)', 'size': '~33 GB',
         'repo': 'EliovpAI/Qwen3.8-27B-W3Rot-INT3-Paiton-RDNA4', 'kind': 'llm', 'family': 'Qwen3.8 27B',
         'managed': False, 'note': 'fastest DFlash2 path (run-3bit.sh) · up to 262K ctx'},
        {'slug': 'gpt-oss-20b', 'name': 'GPT-OSS 20B', 'bits': 'MXFP4 (4-bit)', 'size': '~44 GB',
         'repo': 'EliovpAI/GPT-OSS-20B-MXFP4-Paiton-RDNA4', 'kind': 'llm', 'family': 'GPT-OSS',
         'managed': True, 'note': 'OpenAI 20B MoE'},
        {'slug': 'minicpm5-2b', 'name': 'MiniCPM5 2B', 'bits': 'W4A16 (4-bit)', 'size': '~12 GB',
         'repo': 'EliovpAI/MiniCPM5-2B-W4A16-Paiton-RDNA4', 'kind': 'llm', 'family': 'MiniCPM5',
         'managed': True, 'note': 'small fast 2B'},
        {'slug': 'ornith-1.5', 'name': 'Ornith 1.5 35B', 'bits': 'MXFP4 (4-bit)', 'size': '~28 GB',
         'repo': 'Capicua25x/Ornith-1.5-35B-A3B-MXFP4-Quark-RDNA4', 'kind': 'llm', 'family': 'Ornith',
         'managed': True, 'note': '35B MoE (3B active)'},
        {'slug': 'qwen3-coder-30b', 'name': 'Qwen3-Coder 30B', 'bits': 'INT4 (4-bit)', 'size': '~30 GB',
         'repo': 'cyankiwi/Qwen3-Coder-30B-A3B-Instruct-AWQ-4bit', 'kind': 'llm', 'family': 'Qwen3-Coder',
         'managed': True, 'note': '30B coder (3B active)'},
        {'slug': 'qwen38-neo-coder', 'name': 'Qwen3.8 NEO CODER MAX', 'bits': 'Q4_K_M (4-bit)', 'size': '~25 GB',
         'repo': 'DavidAU/Qwen3.8-27B-TURBO-Fable-Cold-Fusion-735-882-Heretic-Uncensored-NEO-CODER-MAX-MTP-GGUF', 'kind': 'llm', 'family': 'Qwen3.8 NEO',
         'managed': True, 'note': '27B coder + MTP, uncensored'},
        {'slug': 'inkling-2-mini', 'name': 'Inkling 2 Mini (MXFP4)', 'bits': 'MXFP4 (4-bit)', 'size': '~13 GB',
         'repo': 'thinkingmachines/Inkling-2-Mini', 'kind': 'llm', 'family': 'Inkling 2',
         'managed': True, 'note': 'small MoE · self-contained launcher'},
        {'slug': 'inkling-2-mini-w3', 'name': 'Inkling 2 Mini (3-bit W3)', 'bits': '3-bit W3 (quantized)', 'size': '~10 GB',
         'repo': 'thinkingmachines/Inkling-2-Mini', 'kind': 'llm', 'family': 'Inkling 2',
         'managed': True, 'note': '3-bit experts — smaller/faster variant'},
        # ── Repo launchers: from the paiton-vllm-plugin repo (labelled) ──
        {'slug': 'qwen38-flash-next', 'name': 'Qwen3.8 Flash Next', 'bits': '3-bit W3A8', 'size': '116 GB',
         'repo': 'EliovpAI/Qwen3.8-Flash-Next-W3A8-Paiton-RDNA4', 'kind': 'llm', 'family': 'Qwen3.8 Flash Next',
         'managed': False, 'note': '180B MoE · 2x R9700 (tp2) · 258 tok/s · repo launcher'},
        {'slug': 'qwen38-flash-next-w4a8', 'name': 'Qwen3.8 Flash Next (W4A8)', 'bits': '4-bit W4A8 (quantized)', 'size': '~133 GB',
         'repo': 'EliovpAI/Qwen3.8-Flash-Next-W4A8-Paiton-RDNA4', 'kind': 'llm', 'family': 'Qwen3.8 Flash Next',
         'managed': False, 'note': '180B MoE · 2x R9700 (tp2) · 4-bit path'},
        {'slug': 'kimi-k31', 'name': 'Kimi K3.1 Pro', 'bits': '1.56 TB', 'size': '1.56 TB',
         'repo': 'moonshotai/Kimi-K3.1-Pro', 'kind': 'llm', 'family': 'Kimi',
         'managed': False, 'note': 'needs 4x MI355X (CDNA4) · community build'},
        {'slug': 'qwen-image-21', 'name': 'Qwen-Image 2.1', 'bits': 'MXFP4 (4-bit)', 'size': '9.3 GB',
         'repo': 'EliovpAI/Qwen_Image-2.1-MXFP4-Paiton-RDNA4', 'kind': 'image', 'family': 'Qwen-Image',
         'managed': False, 'note': 'text→image + RGBA · repo launcher'},
        {'slug': 'qwen-image-21-turbo', 'name': 'Qwen-Image 2.1 (8-Step Turbo)', 'bits': 'Turbo FP8', 'size': '18.5 GB',
         'repo': 'EliovpAI/Qwen-Image-2.1-Turbo-FP8-NearBF16', 'kind': 'image', 'family': 'Qwen-Image',
         'managed': False, 'note': '8-step Turbo · 1024px in ~4 s · serve-docker.sh --model turbo'},
        {'slug': 'flux2-klein', 'name': 'FLUX.2-klein 4B', 'bits': 'SDNQ 4-bit', 'size': '5.5 GB',
         'repo': 'black-forest-labs/FLUX.2-klein-4B', 'kind': 'image', 'family': 'FLUX',
         'managed': False, 'note': 'text→image 4B · repo launcher'},
        {'slug': 'minimax-h3-image', 'name': 'MiniMax H3-Image 33B', 'bits': 'FP8', 'size': '48 GB',
         'repo': 'EliovpAI/MiniMax-H3-Image-FP8-Paiton-RDNA4', 'kind': 'image', 'family': 'MiniMax',
         'managed': False, 'note': 'text→image 33B · repo launcher'},
        {'slug': 'minimax-h3', 'name': 'MiniMax H3', 'bits': 'FP8 · Turbo4/8', 'size': '—',
         'repo': 'EliovpAI/MiniMax-H3-FP8-Paiton-RDNA4', 'kind': 'video', 'family': 'MiniMax',
         'managed': False, 'note': 'video + stereo audio · Turbo4/Turbo8 presets (PAITON_H3_PRESET) · ComfyUI · repo launcher'},
        {'slug': 'minimax-h3-w4a8', 'name': 'MiniMax H3 (W4A8 native)', 'bits': 'W4A8 (quantized)', 'size': '~51 GB',
         'repo': 'EliovpAI/MiniMax-H3-W4A8-Paiton-RDNA4', 'kind': 'video', 'family': 'MiniMax',
         'managed': False, 'note': 'native launch.sh presets · Turbo4 51 GB, +20 GB for Turbo8'},
        {'slug': 'ltx25', 'name': 'LTX-2.5 22B', 'bits': 'FP8', 'size': '~22 GB',
         'repo': 'EliovpAI/LTX-2.5-FP8-Paiton-RDNA4', 'kind': 'video', 'family': 'LTX',
         'managed': False, 'note': 'text/image→video 22B · gated (accept + token)'},
        {'slug': 'fastwan', 'name': 'FastWan FullAttn 5B', 'bits': '5B (3-step distill.)', 'size': '~11 GB',
         'repo': 'FastVideo/FastWan2.2-TI2V-5B-FullAttn-Diffusers', 'kind': 'video', 'family': 'Wan2.2',
         'managed': False, 'note': 'text→video 8.8 s / 2 s clip · ComfyUI · repo launcher'},
        {'slug': 'wan22', 'name': 'Wan2.2 TI2V 5B', 'bits': '5B', 'size': '~11 GB',
         'repo': 'Wan-AI/Wan2.2-TI2V-5B', 'kind': 'video', 'family': 'Wan2.2',
         'managed': False, 'note': 'text/image→video · ComfyUI · repo launcher'},
        {'slug': 'idol', 'name': 'Idol (3D Splat)', 'bits': '~9 GB', 'size': '~9 GB',
         'repo': 'speridlabs/idol', 'kind': '3d', 'family': '3D',
         'managed': False, 'note': 'photo→3D Gaussian splat · HF token + DINOv3 license'},
        {'slug': 'meeting', 'name': 'Meeting Notes (preview)', 'bits': 'multi-model', 'size': '~6 GB',
         'repo': '', 'kind': 'audio', 'family': 'Audio',
         'managed': False, 'note': 'recordings→transcript + notes · preview · pyannote approval'},
    ]
    models = installer.check_model_download_status([dict(m) for m in PAITON_MODELS], kind='paiton')
    return jsonify({'success': True, 'models': models})


@app.route('/api/installer/vllm-models')
def vllm_models():
    """List the curated vLLM models (safetensors) the user can download."""
    from model_catalog import VLLM_MODELS
    models = installer.check_model_download_status([{'kind': 'llm', **dict(m)} for m in VLLM_MODELS], kind='vllm')
    return jsonify({'success': True, 'models': models})


@app.route('/api/installer/vllm-model', methods=['POST'])
def vllm_model():
    """Download a vLLM model (safetensors from HF). Body: {model: slug}."""
    body = request.get_json(silent=True) or {}
    job_id, err = installer.start_vllm_model_job(body)
    if err:
        return jsonify({'success': False, 'message': err}), 409
    return jsonify({'success': True, 'job': job_id, 'log_file': installer.JOBS[job_id]['log_file']})


@app.route('/api/installer/lmstudio-models')
def lmstudio_models():
    """List the curated LM Studio models (GGUF) the user can download."""
    from model_catalog import LMSTUDIO_MODELS
    models = installer.check_model_download_status([{'kind': 'llm', **dict(m)} for m in LMSTUDIO_MODELS], kind='lmstudio')
    return jsonify({'success': True, 'models': models})


@app.route('/api/installer/lmstudio-model', methods=['POST'])
def lmstudio_model():
    """Download an LM Studio model (GGUF from HF). Body: {model: slug}."""
    body = request.get_json(silent=True) or {}
    job_id, err = installer.start_lmstudio_model_job(body)
    if err:
        return jsonify({'success': False, 'message': err}), 409
    return jsonify({'success': True, 'job': job_id, 'log_file': installer.JOBS[job_id]['log_file']})


@app.route('/api/installer/llamacpp-models')
def llamacpp_models():
    """List the curated GGUF models the llama.cpp downloader offers (the same
    GGUF catalog the LM Studio card uses — GGUF loaders share these files)."""
    from model_catalog import LMSTUDIO_MODELS
    models = installer.check_model_download_status([{'kind': 'llm', **dict(m)} for m in LMSTUDIO_MODELS], kind='llamacpp')
    return jsonify({'success': True, 'models': models})


@app.route('/api/installer/llamacpp-model', methods=['POST'])
def llamacpp_model():
    """Download a GGUF model for llama.cpp (HF → ~/models/gguf). Body: {model: slug}."""
    body = request.get_json(silent=True) or {}
    job_id, err = installer.start_llamacpp_model_job(body)
    if err:
        return jsonify({'success': False, 'message': err}), 409
    return jsonify({'success': True, 'job': job_id, 'log_file': installer.JOBS[job_id]['log_file']})


@app.route('/api/installer/ollama-models')
def ollama_models():
    """List the curated GGUF models Ollama can pull natively
    (ollama pull hf.co/<repo>:<QUANT>) — 'downloaded' comes from ollama list."""
    from model_catalog import LMSTUDIO_MODELS
    models = installer.check_model_download_status([{'kind': 'llm', **dict(m)} for m in LMSTUDIO_MODELS], kind='ollama')
    return jsonify({'success': True, 'models': models})


@app.route('/api/installer/ollama-model', methods=['POST'])
def ollama_model():
    """Pull a curated GGUF repo into Ollama. Body: {model: slug}."""
    body = request.get_json(silent=True) or {}
    job_id, err = installer.start_ollama_model_job(body)
    if err:
        return jsonify({'success': False, 'message': err}), 409
    return jsonify({'success': True, 'job': job_id, 'log_file': installer.JOBS[job_id]['log_file']})


@app.route('/api/installer/unsloth-models')
def unsloth_models():
    """LIVE Unsloth catalog: the 30 most-downloaded unsloth/* GGUF repos on
    Hugging Face, newest release first, each with its quantizations + real
    file sizes. 'downloaded' comes from the shared ~/models/gguf scan (the
    dir the Unsloth GGUF picker reads), so downloads appear in Add Service.
    ?refresh=1 forces a re-fetch."""
    from model_catalog import get_unsloth_models
    cat = get_unsloth_models(refresh=request.args.get('refresh') == '1')
    entries = [{'kind': 'llm', **m, 'file': m.get('recommended') or ''}
               for m in cat['models']]
    entries = installer.check_model_download_status(entries, kind='unsloth')
    return jsonify({'success': True, 'models': entries,
                    'fetched_at': cat.get('fetched_at', ''),
                    'source': cat.get('source', ''),
                    'error': cat.get('error')})


@app.route('/api/installer/unsloth-model', methods=['POST'])
def unsloth_model():
    """Download an Unsloth GGUF (HF → ~/models/gguf). Body: {repo, file} —
    both validated against the live catalog."""
    body = request.get_json(silent=True) or {}
    job_id, err = installer.start_unsloth_model_job(body)
    if err:
        return jsonify({'success': False, 'message': err}), 409
    return jsonify({'success': True, 'job': job_id, 'log_file': installer.JOBS[job_id]['log_file']})


# Which registry loaders may reference a card's downloaded model files. Scoped
# per kind so a same-named service from another loader can't block a delete
# (and llama.cpp counts for LM Studio GGUFs, which it also runs by filename).
MODEL_DELETE_LOADERS = {
    'vllm': ('vllm',),
    'lmstudio': ('lmstudio', 'llama_cpp'),
    'paiton': ('paiton',),
    'radiance': ('radiance',),
    'strata': ('strata',),
}


def _model_delete_in_use_message(kind, entry):
    """Conservative in-use guard for model deletion: if a registered service
    references the catalog entry — by service key, model or full_name, matched
    on normalized strings — refuse while it is RUNNING. We never kill a service.
    Paiton also checks running paiton_* containers, since install_paiton.sh
    creates them outside the registry. Strata is stricter: any service for the
    model blocks deletion (its volume may hold the download and we never touch
    volumes — the user must remove the service first). Returns a message or None."""
    def norm(s):
        return re.sub(r'[^a-z0-9]+', '', (s or '').lower())

    if kind == 'strata':
        key = make_service_key('strata', entry.get('name') or '')
        if key in SERVICES:
            label = SERVICES[key].get('name') or key
            return f'Remove the "{label}" service before deleting this model — its Strata volume may still hold the download.'
        return None

    cands = set()
    for v in (entry.get('name'), entry.get('slug'), entry.get('repo'), entry.get('file')):
        v = (v or '').strip().rstrip('*')
        if v:
            cands.add(norm(v))
            if '/' in v:
                # Services often store the bare repo name (no org prefix).
                cands.add(norm(v.rsplit('/', 1)[-1]))
    allowed = MODEL_DELETE_LOADERS.get(kind, ())
    for key, svc in SERVICES.items():
        if allowed and (svc.get('loader') or 'vllm') not in allowed:
            continue
        for tok in (key, svc.get('model'), svc.get('full_name')):
            nt = norm(tok)
            if nt and any(c and (c == nt or c in nt or nt in c) for c in cands):
                if check_service_status(key).get('status') == 'running':
                    label = svc.get('name') or key
                    return f'Stop the {label} service before deleting this model.'
                break
    if kind == 'paiton':
        slug_n = norm(entry.get('slug') or '')
        try:
            r = subprocess.run(
                ['docker', 'ps', '--filter', 'name=paiton', '--format', '{{.Names}}'],
                capture_output=True, text=True, timeout=10
            )
            for name in (r.stdout or '').split():
                if slug_n and slug_n in norm(name):
                    return f'Stop the {name} container before deleting this model.'
        except Exception:
            # Can't prove the container is stopped — refuse rather than risk it.
            return 'Could not check running Paiton containers — stop them before deleting this model.'
    return None


@app.route('/api/installer/model-delete', methods=['POST'])
def delete_model_files():
    """Delete a downloaded model's files from disk (the installer cards show a
    Delete button instead of Download when the selected model is downloaded).
    Body: {kind: 'vllm'|'lmstudio'|'paiton'|'radiance'|'strata', model: slug or
    display name — whatever that card's catalog uses}. Paths are resolved ONLY
    from the curated catalog (installer.delete_downloaded_model); the body never
    carries a path."""
    body = request.get_json(silent=True) or {}
    kind = (body.get('kind') or '').strip()
    model = (body.get('model') or '').strip()
    entry = installer.find_model_catalog_entry(kind, model)
    if not entry:
        return jsonify({'success': False, 'message': f'Unknown {kind or "model"} "{model}" — nothing deleted.'}), 400
    busy = _model_delete_in_use_message(kind, entry)
    if busy:
        return jsonify({'success': False, 'message': busy}), 409
    result = installer.delete_downloaded_model(kind, body)
    return jsonify(result), (200 if result.get('success') else 400)


@app.route('/api/installer/uninstall', methods=['POST'])
def uninstall():
    """Start an uninstall job. Body: {kind: 'vllm'|'hermes'|'comfyui'|'lmstudio'|'openviking'|'strata'|'guidellm'|'vcc'|..., venv?, remove_venv?, dir?, remove_checkout?, remove_workspace?, profile?}.

    vLLM: pip-uninstalls vLLM from the given venv (optionally removes the venv).
    Hermes: disables the webapp (safe reverse — does not remove the running agent).
    OpenViking: stops/removes services + Hermes plugin/config (memory data kept unless remove_workspace).
    """
    body = request.get_json(silent=True) or {}
    kind = body.get('kind')
    if kind not in ('vllm', 'hermes', 'comfyui', 'lmstudio', 'openviking', 'strata', 'qwen', 'codex', 'aider', 'llamacpp', 'ollama', 'intel', 'opencode', 'openclaw', 'openhands', 'guidellm', 'vcc', 'unsloth', 'llamafactory') and kind not in installer.MEDIA_BACKENDS:
        return jsonify({'success': False, 'message': 'kind must be vllm, hermes, comfyui, lmstudio, openviking, strata, qwen, codex, aider, llamacpp, ollama, intel, opencode, openclaw, openhands, guidellm, vcc, or unsloth'}), 400
    job_id, err = installer.start_uninstall_job(kind, body)
    if err:
        return jsonify({'success': False, 'message': err}), 400
    return jsonify({'success': True, 'job': job_id, 'log_file': installer.JOBS[job_id]['log_file']})

@app.route('/api/installer/logs')
def get_installer_logs():
    """Tail a job's log (job id from the install POST response)."""
    txt, job = installer.tail_job_log(request.args.get('job') or '', lines=200)
    if not job:
        return jsonify({'success': False, 'message': 'Unknown job id'}), 404
    return jsonify({'success': True, 'logs': txt, 'status': job['status'], 'job': job['kind']})


@app.route('/api/installer/cancel', methods=['POST'])
def installer_cancel():
    """Stop a running install/download/benchmark job.
    Body: {kind} cancels the running job(s) of that kind, or {job} cancels a
    specific job id (the benchmark card passes the id it got from
    /api/benchmarks/run). Kills the job's whole process group (bash script +
    children), then the card shows the log's cancelled tail."""
    body = request.get_json(silent=True) or {}
    job = (body.get('job') or '').strip()
    kind = (body.get('kind') or '').strip()
    if job:
        if not re.fullmatch(r'[A-Za-z0-9_-]+', job):
            return jsonify({'success': False, 'message': 'bad job id'}), 400
        err = installer.cancel_job(job)
        if err:
            return jsonify({'success': False, 'message': err}), 400
        return jsonify({'success': True, 'message': f'job {job} cancelled'})
    if not re.fullmatch(r'[a-z0-9_-]+', kind):
        return jsonify({'success': False, 'message': 'bad kind'}), 400
    err = installer.cancel_running_for_kind(kind)
    if err:
        return jsonify({'success': False, 'message': err}), 400
    return jsonify({'success': True, 'message': f'{kind} job cancelled'})


@app.route('/api/installer/last-logs')
def get_installer_last_logs():
    """Newest install/update/uninstall log time per installer kind.

    One small map {kind: mtime-or-None} so the cards can show a discreet
    "Updated: date" line under their Logs button.
    """
    return jsonify({'success': True, 'last': installer.latest_installer_log_times()})


@app.route('/api/installer/logs/<kind>')
def get_installer_logs_for_kind(kind):
    """Persistent install/update/uninstall logs for one installer card.

    Lists the most recent log files for the kind (newest first, running jobs
    flagged) and — with ?file=<name> — returns that file's tail (last 200 KB)
    for the dialog to display.
    """
    if not re.fullmatch(r'[a-z0-9]+', kind or ''):
        return jsonify({'success': False, 'message': 'bad kind'}), 400
    entries = installer.list_installer_logs(kind)
    out = {'success': True, 'entries': entries}
    fname = request.args.get('file') or ''
    if fname:
        log, ok = installer.read_installer_log(kind, fname)
        if not ok:
            return jsonify({'success': False, 'message': 'log not found'}), 404
        out['log'] = log
    return jsonify(out)

@app.route('/api/installer/gateway/restart', methods=['POST'])
def restart_hermes_gateway():
    """Restart the Hermes gateway (loads the webapp after install).

    The manager backend is a separate process from the gateway, so this is
    allowed (the self-termination guard only blocks restarts from inside a
    gateway session). The desktop app / webapp UI will reconnect in a few
    seconds.
    """
    hermes = _hermes_bin()
    if not hermes:
        return jsonify({'success': False, 'message': 'hermes not found — install Hermes first'}), 400
    try:
        # No shell: the command is one program plus arguments, and a bash
        # wrapper would not exist on a Windows box (where `hermes` itself does).
        subprocess.Popen(
            [hermes, 'gateway', 'restart'],
            **pc.detached_kwargs(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return jsonify({'success': True, 'message': 'Hermes gateway restarting — the UI will reconnect in a few seconds.'})
    except Exception as e:
        return jsonify({'success': False, 'message': f'Failed to restart gateway: {e}'}), 500


# Benchmark & Auto-Tuning Center (/api/benchcenter/*): its own package; it
# reads/writes service settings only through these objects and starts/stops
# engines through the endpoints above.
import benchcenter.api as _benchcenter_api  # noqa: E402
_benchcenter_api.init_app(app, {
    'services': SERVICES,
    'save_services': lambda: save_services_config(),
    'installer': installer,
    'basalt_tools': basalt_tools,
    'service_gpu_vendor': _service_gpu_vendor,
})

# Training Center (LoRA/QLoRA fine-tuning on the Unsloth engine). Same
# self-contained pattern as benchcenter: the package only sees what we hand
# it — installer jobs + the live GPU snapshot for VRAM-fit estimates.
import traincenter.api as _traincenter_api  # noqa: E402
_traincenter_api.init_app(app, {
    'installer': installer,
    'gpu_info': get_gpu_info,
})

if __name__ == '__main__':
    # Start the service
    if pc.IS_WINDOWS and not sys.flags.utf8_mode:
        print('warning: Python UTF-8 mode is off; files are read in the system code page. '
              'Start the backend with windows\\manager.ps1 (or set PYTHONUTF8=1).', flush=True)
    default_port = pc.windows_manager_ports()[0] if pc.IS_WINDOWS else 9000
    port = int(os.environ.get('PORT', default_port))
    # Windows: the service is expected to serve the LAN (token gate). Linux:
    # loopback by default; set HOST to open up (see config/security.env).
    host = os.environ.get('HOST', '0.0.0.0' if pc.IS_WINDOWS else '127.0.0.1')

    print("=" * 60)
    print("🚀 LLM Model Manager")
    print("=" * 60)
    print(f"URL: http://{host}:{port}")
    print(f"Config file: {CONFIG_FILE}")
    print(f"Services managed: {len(SERVICES)}")
    print("=" * 60)

    # Cumulative ledger background poller (tokens + energy while the
    # dashboard is closed). Daemon thread: ends with the process.
    if _ledger_owner_is_shell():
        print("ledger: totals/power ledgers owned by the Rust shell "
              "(MANAGER_LEDGER_OWNER=shell) — poller not started", flush=True)
    else:
        threading.Thread(target=_totals_background_poller, daemon=True,
                         name='totals-poller').start()

    # A profile's .env used to be created at the umask's mode, which on a
    # multi-user box means every account could read the endpoint key. New writes
    # are private from the first byte; this repairs the files already on disk.
    try:
        _tighten_secret_files()
    except Exception as e:
        log_issue('security', f'permission sweep failed: {e}')

    # Peer Managers: when Phone/LAN access is on we're reachable anyway —
    # announce on mDNS, browse for peers and poll paired peers' redacted
    # service views. Loopback-only installs stay silent (configure only).
    if _peers_owner_is_shell():
        print('[boot] peer discovery + pairing owned by the Rust shell '
              '(MANAGER_PEERS_OWNER=shell) — not started', flush=True)
    else:
        try:
            _pkv, _porder, _ptok, _penabled = _phone_state()
            _peers_mod.configure(api_port=port, token=_ptok,
                                 lan_ip=(_lan_ip() or ''),
                                 # line 1 of VERSION only: the file's second line is
                                 # the release date, and a peer that put it on the
                                 # wire announced ver="0.5.581\n2026-12-18", so two
                                 # Managers of the same build never matched.
                                 version=_manager_version(),
                                 machine=socket.gethostname(),
                                 gpu_fn=get_gpu_info)
            if _penabled:
                _peers_mod.start()
        except Exception as e:
            log_issue('peers', f'boot wiring failed: {e}')

    # Refresh the ~/media-models symlink hub on boot (catalog links + the
    # machine-wide model index): GGUFs added while the manager was down
    # appear without waiting for an install/uninstall event. Background
    # thread — never delays the web UI coming up.
    def _hub_boot_refresh():
        try:
            installer.media_hub_rebuild()
        except Exception as e:
            log_issue('mediahub', f'boot refresh failed: {e}')
    threading.Thread(target=_hub_boot_refresh, daemon=True,
                     name='media-hub-boot').start()

    # Drop month-old Media Curation thumbnails so that cache can't creep.
    def _thumbs_gc():
        try:
            import media_gallery
            media_gallery.thumbs_gc()
            # ...and the WebM preview copies, which are far bigger per file.
            media_gallery.previews_gc()
        except Exception:
            pass
    threading.Thread(target=_thumbs_gc, daemon=True, name='thumbs-gc').start()

    # Installer cards: warm the detect snapshot against the boot-seeded
    # (persisted) one, so the first dashboard load answers instantly with
    # fresh-or-nearly-fresh data instead of waiting on the probe sweep.
    def _installer_boot_warm():
        try:
            venv = os.path.expanduser('~/vllm-venv')
            comfy = os.path.expanduser('~/ComfyUI-plain')
            key = (venv, comfy, venv, '', '', '~/guidellm-venv', '~/.eval-venv', 0, '')
            _installer_status_refresh(key, key[:7])
        except Exception:
            pass
    threading.Thread(target=_installer_boot_warm, daemon=True,
                     name='installer-warm').start()

    # Hermes CLI boot warm. While a Hermes source update is owed, the FIRST
    # `hermes` call runs the whole repair before it answers — measured 23 s on a
    # 2026-12-20 boot (Node deps, the desktop packaged-app build, skills sync).
    # The Chat/webapp routes shell out with tens-of-seconds ceilings, so right
    # after a reboot every one of them died inside that repair and the card
    # showed a failure with no reason. Pay the repair here, off the request
    # path. Deliberately read-only: never `hermes update` from here — it
    # restarts gateways, which end live Hermes sessions.
    def _hermes_cli_boot_warm():
        try:
            argv = _webapp_cli_argv('', ['config', 'get', '--raw', 'model.default'])
        except ValueError:
            return          # no Hermes on this box: nothing to warm
        try:
            t0 = time.time()
            subprocess.run(argv, capture_output=True, text=True, timeout=600,
                           env=_webapp_cli_env())
            took = time.time() - t0
            if took > 8:
                print(f'hermes: first CLI call took {took:.0f}s — an owed Hermes '
                      f'update had to finish before it could answer', flush=True)
        except Exception as e:
            log_issue('hermes-cli', f'boot CLI warm-up: {e}')
    threading.Thread(target=_hermes_cli_boot_warm, daemon=True,
                     name='hermes-cli-warm').start()

    # Metrics shim: universal throughput capture for backends with no
    # native telemetry (enrolled cards; see shim.py). Background thread —
    # the web UI must not wait on it.
    threading.Thread(target=_ensure_shim, daemon=True,
                     name='shim-boot').start()

    # Rolling stack snapshot: one per day on rotation (config/backups/).
    # Background thread — boot must not wait on disk I/O.
    threading.Thread(target=_maybe_auto_backup, daemon=True,
                     name='stack-backup').start()

    # Crash supervisor: restarts dead services (capped), pushes alerts,
    # and caps oversized service logs. Background thread; silent by default.
    # (F.2: with MANAGER_WATCHDOG_OWNER=shell the Rust shell supervises the
    # cards; the subsystems that stayed backend-side keep a slim loop here —
    # exactly one process may restart a card.)
    if _watchdog_owner_is_shell():
        threading.Thread(target=_watchdog_lite_loop, daemon=True,
                         name='gateway-keep').start()
    else:
        threading.Thread(target=_watchdog_loop, daemon=True,
                         name='watchdog').start()

    # Gateway routes and card-bound chat profiles go stale in the one window
    # nobody watches: while the Manager itself is down. The proxy reads its
    # route table when IT starts, and a chat profile's endpoint is only
    # re-pointed when someone clicks that card's Chat button — so after a
    # backend restart that re-probed ports, a friend's key or a local chat can
    # still be dialing last week's endpoint. One pass, off the request path,
    # after the cast has had a moment to settle.
    def _routes_and_profiles_boot_check():
        time.sleep(8)
        try:
            action, info = _litellm_sync_routes('boot')
            if action == 'skip' and isinstance(info, str) and info:
                print(f'litellm: boot route check: {info}', flush=True)
        except Exception as e:
            log_issue('litellm-routes', f'boot route check failed: {e}')
        try:
            _hermes_profiles_boot_check()
            _gateway_profile_routes_refresh(reason='boot')
        except Exception as e:
            log_issue('hermes-profiles', f'boot profile sweep failed: {e}')
        # Last, once the routes exist: a reboot used to leave the rail returning
        # 502 to every friend and paired phone until someone opened the LiteLLM
        # card and clicked Start. Nobody was watching, because nothing local
        # cares — see _gateway_keepalive.
        try:
            act, note = _gateway_keepalive('boot')
            if act in ('started', 'failed'):
                print(f'litellm: rail keepalive at boot: {act} ({note})', flush=True)
        except Exception as e:
            log_issue('litellm-routes', f'boot rail keepalive failed: {e}')
    threading.Thread(target=_routes_and_profiles_boot_check, daemon=True,
                     name='routes-boot').start()

    # Production WSGI server. Flask's built-in dev server is single-ish and
    # drops connections under the dashboard's concurrent polling — the known
    # "connection failed" flicker while a model loads. waitress is a plain
    # dependency; dev mode (no waitress installed) still gets app.run.
    #
    # clear_untrusted_proxy_headers=False, and it is load-bearing. waitress
    # (>= 2.1.2) DELETES X-Forwarded-For / -Proto from the WSGI environ for any
    # caller that isn't a configured trusted_proxy, and nothing here is one.
    # The security gate reads XFF for exactly one thing — to mark a caller
    # REMOTE (Tailscale Serve stamps the real tailnet peer there, and the
    # dashboard relay appends the peer it actually accepted) — so silently
    # dropping the header made every LAN and tailnet caller look like this
    # machine's own browser: the 0.5.626 rule was real, exercised in dev on
    # app.run (which keeps headers), and inert in every installed Manager.
    # Keeping the header is safe because XFF is only ever used to REFUSE, never
    # to admit: a forged XFF can mark an honest caller remote, never a remote
    # caller local. Do NOT replace this with trusted_proxy — that rewrites
    # request.remote_addr from the header and puts the writable header back in
    # the position of socket truth.
    try:
        from waitress import serve
        serve(app, **_wsgi_serve_kwargs(host, port))
    except ImportError:
        app.run(host=host, port=port, debug=False)
