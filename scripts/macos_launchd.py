"""Print a per-user Manager LaunchAgent plist. Never install or start a job."""
import argparse
import os
import plistlib
import sys
from pathlib import Path


def render(repo, component, node=None):
    repo = repo.resolve()
    config = repo / 'config'
    try:
        (config / 'security.env').lstat()
    except FileNotFoundError:
        pass
    else:
        raise ValueError('security.env requires explicit configuration outside this generator')
    if component == 'backend':
        cwd = repo
        executable = repo / '.venv' / 'bin' / 'python'
        entry = cwd / 'app.py'
        env = {'HOST': '127.0.0.1', 'PORT': '9000', 'PYTHONUNBUFFERED': '1',
               'LLM_MANAGER_CONFIG_DIR': str(config)}
    elif component == 'frontend':
        if node is None or not node.is_absolute():
            raise ValueError('provide --node with an absolute path to the Node executable')
        cwd = repo / 'frontend' / '.next' / 'standalone'
        executable = node
        entry = cwd / 'server.js'
        env = {'HOSTNAME': '127.0.0.1', 'PORT': '3000', 'NODE_ENV': 'production'}
    else:
        raise ValueError('unknown Manager component')

    if not executable.is_file() or not os.access(executable, os.X_OK):
        raise ValueError(f'missing or non-executable runtime: {executable}')
    if not entry.is_file():
        raise ValueError(f'missing entry point: {entry}')

    # Keep the venv path intact even when python is a symlink. launchd passes
    # each argument literally, so paths containing spaces need no shell quoting.
    return plistlib.dumps({
        'Label': f'com.github.sliverfold.llm-manager.{component}',
        'ProgramArguments': [str(executable), str(entry)],
        'WorkingDirectory': str(cwd),
        'EnvironmentVariables': env,
        'RunAtLoad': True,
    })


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('component', choices=['backend', 'frontend'])
    parser.add_argument('--node', type=Path, help='absolute Node path for the frontend')
    args = parser.parse_args()
    if os.environ.get('MANAGER_TOKEN') or os.environ.get('LLM_MANAGER_CONFIG_DIR'):
        parser.error('custom tokens and config directories are unsupported')
    try:
        data = render(Path(__file__).resolve().parents[1], args.component, args.node)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    sys.stdout.buffer.write(data)


if __name__ == '__main__':
    main()
