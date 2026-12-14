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


# ---------------------------------------------------------------------------
# Engine #2: LLaMA-Factory (CLI + LLaMA Board gradio UI).
# Install layout (scripts/install_llamafactory.sh):
#     ~/llama-factory                repo checkout
#     ~/llama-factory/.venv          venv (bin/llamafactory-cli)
# Board runs on port 7860; headless runs use `llamafactory-cli train <yaml>`
# straight from the Training Center card (runs.py).
# ---------------------------------------------------------------------------
LLAMAFACTORY_DIR = Path(os.environ.get('LLAMAFACTORY_CHECKOUT') or (Path.home() / 'llama-factory')).expanduser()
LF_VENV = LLAMAFACTORY_DIR / '.venv'
LF_BOARD_PORT = int(os.environ.get('LLM_MANAGER_LF_BOARD_PORT') or 7860)
_LF_PIDFILE = HOME / 'llamafactory_board.pid'
_LF_LOGFILE = LOGS / 'llamafactory_board.log'


def detect_llamafactory():
    py = LF_VENV / 'bin' / 'python'
    cli = LF_VENV / 'bin' / 'llamafactory-cli'
    version = None
    try:
        for d in (LF_VENV / 'lib').glob('python*/site-packages/llamafactory-*.dist-info'):
            version = d.name[len('llamafactory-'):-len('.dist-info')]
            break
    except OSError:
        pass
    installed = py.exists() and cli.exists()
    return {'tool': 'llamafactory', 'installed': installed,
            'checkout': str(LLAMAFACTORY_DIR),
            'venv': str(LF_VENV) if py.exists() else None,
            'version': version, 'ui': 'LLaMA Board'}


def detect_all():
    """Every Training Center engine, keyed for the card's engine picker."""
    return {'unsloth': detect(), 'llamafactory': detect_llamafactory()}


def detect_engine(name='unsloth'):
    return detect_llamafactory() if name == 'llamafactory' else detect()


def board_status(port=None):
    port = port or LF_BOARD_PORT
    try:
        pid = int(_LF_PIDFILE.read_text().strip())
    except (OSError, ValueError):
        pid = None
    running = (pid is not None and _pid_alive(pid)) or port_open(port)
    return {'running': bool(running), 'port': port, 'pid': pid,
            'url': f'http://127.0.0.1:{port}'}


def start_board(gpu=None, port=None):
    d = detect_llamafactory()
    if not d['installed']:
        return {'success': False, 'message': 'LLaMA-Factory is not installed yet.'}
    port = port or LF_BOARD_PORT
    st = board_status(port)
    if st['running']:
        return {'success': True, 'already_running': True, 'studio': st}
    ensure_dirs()
    env = dict(os.environ)
    if gpu is not None:
        env['HIP_VISIBLE_DEVICES'] = str(gpu)
        env['CUDA_VISIBLE_DEVICES'] = str(gpu)
    cmd = [str(LF_VENV / 'bin' / 'llamafactory-cli'), 'webui',
           '--host', '127.0.0.1', '--port', str(port)]
    with open(_LF_LOGFILE, 'ab') as logf:
        p = subprocess.Popen(cmd, cwd=str(LLAMAFACTORY_DIR), env=env,
                             stdout=logf, stderr=subprocess.STDOUT,
                             start_new_session=True)
    _LF_PIDFILE.write_text(str(p.pid))
    # gradio cold-start imports torch — allow more time than Studio
    deadline = time.time() + 90
    while time.time() < deadline:
        if port_open(port):
            return {'success': True, 'studio': board_status(port)}
        if not _pid_alive(p.pid):
            return {'success': False,
                    'message': 'LLaMA Board exited at startup — see its log.',
                    'log': tail_text(_LF_LOGFILE, 4000)}
        time.sleep(1.0)
    return {'success': False,
            'message': f'LLaMA Board did not open port {port} within 90s.',
            'log': tail_text(_LF_LOGFILE, 4000)}


def stop_board(port=None):
    port = port or LF_BOARD_PORT
    pid = None
    try:
        pid = int(_LF_PIDFILE.read_text().strip())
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
        _LF_PIDFILE.unlink()
    except OSError:
        pass
    return {'success': True, 'stopped': stopped, 'studio': board_status(port)}


def board_log_tail(lines=120):
    text = tail_text(_LF_LOGFILE, 120_000)
    return '\n'.join(text.splitlines()[-lines:])
