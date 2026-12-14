"""Backend detection + Unsloth Studio lifecycle.

Install layout (created by scripts/install_unsloth.sh):
    ~/unsloth                       unsloth repo checkout (--local install)
    ~/unsloth/studio                UNSLOTH_STUDIO_HOME
    ~/unsloth/studio/unsloth_studio the venv (bin/python, bin/unsloth)

Detection never imports torch — it only stats files, so /status stays cheap
for the dashboard poll. The manager owns start/stop (autostart is disabled at
install time), so Studio is a managed child process, not a systemd unit.
"""
import os
import signal
import socket
import subprocess
import time
from pathlib import Path

from .paths import HOME, LOGS, ensure_dirs, tail_text

UNSLOTH_DIR = Path(os.environ.get('UNSLOTH_CHECKOUT') or (Path.home() / 'unsloth')).expanduser()
STUDIO_HOME = Path(os.environ.get('UNSLOTH_STUDIO_HOME') or (UNSLOTH_DIR / 'studio')).expanduser()
VENV = STUDIO_HOME / 'unsloth_studio'
STUDIO_PORT = int(os.environ.get('LLM_MANAGER_STUDIO_PORT') or 8888)
_PIDFILE = HOME / 'studio.pid'
_LOGFILE = LOGS / 'studio.log'


def detect():
    """Cheap on-disk detection for the card badge + gating."""
    py = VENV / 'bin' / 'python'
    cli = None
    for name in ('unsloth', 'unsloth-studio'):
        c = VENV / 'bin' / name
        if c.exists():
            cli = c
            break
    version = None
    try:  # dist-info dir name carries the version; no import needed
        for d in (VENV / 'lib').glob('python*/site-packages/unsloth-*.dist-info'):
            version = d.name[len('unsloth-'):-len('.dist-info')]
            break
    except OSError:
        pass
    installed = py.exists() and cli is not None
    return {'tool': 'unsloth', 'installed': installed, 'checkout': str(UNSLOTH_DIR),
            'venv': str(VENV) if py.exists() else None, 'version': version,
            'studio_home': str(STUDIO_HOME)}


def _launch_cmd():
    # Documented entrypoint is the venv CLI: `unsloth studio -p PORT`.
    # Falls back to the module form if a future build drops the subcommand.
    cli = VENV / 'bin' / 'unsloth'
    if cli.exists():
        return [str(cli), 'studio']
    return [str(VENV / 'bin' / 'python'), '-m', 'unsloth_studio']


def _pid_alive(pid):
    try:
        os.killpg(pid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        try:
            os.kill(pid, 0)
            return True
        except (ProcessLookupError, PermissionError):
            return False


def port_open(port, timeout=0.35):
    try:
        with socket.create_connection(('127.0.0.1', int(port)), timeout=timeout):
            return True
    except (OSError, ValueError, TypeError):
        return False


def studio_status(port=None):
    port = port or STUDIO_PORT
    pid = None
    try:
        pid = int(_PIDFILE.read_text().strip())
    except (OSError, ValueError):
        pid = None
    running = (pid is not None and _pid_alive(pid)) or port_open(port)
    return {'running': bool(running), 'port': port, 'pid': pid,
            'url': f'http://127.0.0.1:{port}'}


def start_studio(port=None):
    d = detect()
    if not d['installed']:
        return {'success': False, 'message': 'Unsloth is not installed yet.'}
    port = port or STUDIO_PORT
    st = studio_status(port)
    if st['running']:
        return {'success': True, 'already_running': True, 'studio': st}
    ensure_dirs()
    env = dict(os.environ)
    env['UNSLOTH_STUDIO_HOME'] = str(STUDIO_HOME)
    cmd = _launch_cmd() + ['-p', str(port), '-H', '127.0.0.1']
    with open(_LOGFILE, 'ab') as logf:
        p = subprocess.Popen(cmd, cwd=str(UNSLOTH_DIR), env=env,
                             stdout=logf, stderr=subprocess.STDOUT,
                             start_new_session=True)
    _PIDFILE.write_text(str(p.pid))
    # wait for the HTTP port to accept (Studio cold-start can take ~10s)
    deadline = time.time() + 45
    while time.time() < deadline:
        if port_open(port):
            return {'success': True, 'studio': studio_status(port)}
        if not _pid_alive(p.pid):
            return {'success': False,
                    'message': 'Studio process exited at startup — see its log.',
                    'log': tail_text(_LOGFILE, 4000)}
        time.sleep(1.0)
    return {'success': False, 'message': f'Studio did not open port {port} within 45s.',
            'log': tail_text(_LOGFILE, 4000)}


def _port_owner_pid(port):
    """PID holding the LISTEN socket on port (the `unsloth studio` CLI
    re-forks the real server into its own session, so the pidfile's process
    group is only the wrapper)."""
    try:
        import psutil
    except ImportError:
        return None
    try:
        for c in psutil.net_connections(kind='inet'):
            try:
                if (c.laddr and c.laddr.port == port
                        and c.status == psutil.CONN_LISTEN and c.pid):
                    return c.pid
            except (AttributeError, IndexError):
                continue
    except Exception:
        pass
    return None


def stop_studio(port=None):
    port = port or STUDIO_PORT
    pid = None
    try:
        pid = int(_PIDFILE.read_text().strip())
    except (OSError, ValueError):
        pass
    stopped = False
    targets = [pid]
    owner = _port_owner_pid(port)
    if owner and owner != pid:
        targets.append(owner)
    for p in targets:
        if p is None or not _pid_alive(p):
            continue
        try:
            os.killpg(p, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            try:
                os.kill(p, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
        for _ in range(10):
            if not _pid_alive(p):
                break
            time.sleep(0.5)
        else:
            try:
                os.killpg(p, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        stopped = True
    try:
        _PIDFILE.unlink()
    except OSError:
        pass
    return {'success': True, 'stopped': stopped, 'studio': studio_status(port)}


def studio_log_tail(lines=120):
    text = tail_text(_LOGFILE, 120_000)
    return '\n'.join(text.splitlines()[-lines:])
