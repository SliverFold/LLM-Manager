"""Windows launcher for LM Studio cards sharing the desktop app's server."""
import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import urllib.request

import psutil

from platform_compat import detached_kwargs
from .base import which


PORT = 45987


def windows_lms_binary():
    override = os.environ.get('LMS_BIN')
    if override and Path(override).is_file():
        return override
    local = Path.home() / '.lmstudio' / 'bin' / 'lms.exe'
    return which('lms.exe') or (str(local) if local.is_file() else None)


def instance_id(key):
    return f'llm-manager-{key}'


def launch_payload(model, context, log_path):
    return base64.urlsafe_b64encode(json.dumps([model, context, log_path]).encode()).decode()


def loaded_instances(port, api_key=''):
    # /v1/models can list downloaded models when JIT is enabled.
    request = urllib.request.Request(f'http://127.0.0.1:{port}/api/v1/models')
    if api_key:
        request.add_header('Authorization', f'Bearer {api_key}')
    try:
        with urllib.request.urlopen(request, timeout=1) as response:
            models = json.load(response)['models']
        return {instance['id'] for model in models for instance in model['loaded_instances']}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _ensure_server(lms):
    result = subprocess.run([lms, 'server', 'status', '--json'], stdout=subprocess.PIPE,
                            encoding='utf-8', timeout=30, check=True)
    status = json.loads(result.stdout)
    if status['running']:
        if status['port'] != PORT:
            raise RuntimeError(f"LM Studio is listening on port {status['port']}. "
                               f'Stop that server or configure it to use port {PORT}.')
    else:
        subprocess.run([lms, 'server', 'start', '--port', str(PORT), '--bind', '127.0.0.1', '--cors'],
                       timeout=60, check=True)


def _load_pending(identifier):
    worker = ['-m', 'loaders.lmstudio_windows', 'load', identifier]
    return any((proc.info['cmdline'] or [])[1:5] == worker
               for proc in psutil.process_iter(['cmdline']))


def _start(lms, identifier, payload, log_path):
    import msvcrt

    log_path.parent.mkdir(parents=True, exist_ok=True)
    # Serialize server startup and the duplicate-load check across cards/processes.
    with (log_path.parent / 'lmstudio-start.lock').open('a+b') as lock:
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        _ensure_server(lms)
        instances = loaded_instances(PORT)
        if instances is None:
            raise RuntimeError('Cannot read loaded models from LM Studio. Check the local server '
                               'settings and use a version that supports /api/v1/models.')
        if identifier in instances or _load_pending(identifier):
            return
        with log_path.open('ab') as log:
            subprocess.Popen(
                [sys.executable, '-m', 'loaders.lmstudio_windows', 'load', identifier, payload],
                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, **detached_kwargs())
    print(f'LM Studio model load started. Log: {log_path}')


def main(action, identifier, payload):
    model, context, log_path = json.loads(base64.urlsafe_b64decode(payload))
    lms = windows_lms_binary()
    if not lms:
        raise RuntimeError('Open LM Studio once to install its lms command-line tool.')
    if action == 'start':
        _start(lms, identifier, payload, Path(log_path))
    elif action == 'load':
        command = [lms, 'load', '--local', '--identifier', identifier, '--context-length', str(context),
                   '--parallel', '1', '-y', '--', model]
        subprocess.run(command, stdin=subprocess.DEVNULL, check=True)
    elif action == 'stop':
        subprocess.run([lms, 'unload', identifier], stdin=subprocess.DEVNULL, timeout=75, check=True)
    else:
        raise ValueError(f'Unknown LM Studio action: {action}')


if __name__ == '__main__':
    try:
        main(*sys.argv[1:])
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(error, file=sys.stderr)
        sys.exit(1)
