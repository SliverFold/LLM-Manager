"""Windows installer jobs: commands, unsupported kinds, cancel, script syntax,
and dry runs (read-only: GitHub release lookup, winget list). Windows only."""
import os
import subprocess
import sys
import time

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

import platform_compat as pc

pytestmark = pytest.mark.skipif(not pc.IS_WINDOWS, reason='Windows only')

WIN = os.path.join(REPO, 'scripts', 'windows')


def _syntax_errors(path):
    cmd = ('$e = $null; [System.Management.Automation.Language.Parser]::ParseFile('
           f'{pc.ps_quote(path)}, [ref]$null, [ref]$e) | Out-Null; $e.Count')
    r = subprocess.run(['powershell', '-NoProfile', '-Command', cmd], capture_output=True, text=True, timeout=60)
    return int(r.stdout.strip())


def test_comfyui_dry_run(tmp_path):
    r = subprocess.run(pc.script_argv(os.path.join(WIN, 'install_comfyui.ps1'))
                       + ['-Dir', str(tmp_path / 'ComfyUI'), '-DryRun'],
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    assert 'python: ' in r.stdout and 'Python 3.' in r.stdout
    if pc.IS_WINDOWS and subprocess.run(['where', 'nvidia-smi'], capture_output=True).returncode == 0:
        assert 'download.pytorch.org/whl/cu128' in r.stdout
    assert not (tmp_path / 'ComfyUI').exists()


def test_comfyui_commands():
    import installer
    cmd = installer._build_install_cmd('comfyui', dict(dir='C:/x/Comfy'))
    assert cmd[-3].endswith('install_comfyui.ps1') and cmd[-1] == 'C:/x/Comfy'
    un = installer._windows_job_cmd('comfyui', dict(dir='C:/x/Comfy', remove_checkout=True), 'uninstall')
    assert un[-3] == '-Dir' and un[-1] == '-RemoveCheckout'


@pytest.mark.parametrize('name', ['install_llamacpp.ps1', 'uninstall_llamacpp.ps1', 'install_winget.ps1',
                                  'install_comfyui.ps1', 'uninstall_comfyui.ps1'])
def test_scripts_parse(name):
    assert _syntax_errors(os.path.join(WIN, name)) == 0


def test_install_commands():
    import installer
    cmd = installer._build_install_cmd('llamacpp', {})
    assert cmd[0] == 'powershell' and cmd[-3].endswith('install_llamacpp.ps1')
    assert cmd[-1] == os.path.expanduser('~/llama.cpp')
    cmd = installer._build_install_cmd('ollama', {})
    assert 'Ollama.Ollama' in cmd and '-Uninstall' not in cmd
    assert '-Uninstall' in installer._windows_job_cmd('lmstudio', {}, 'uninstall')
    assert installer._build_install_cmd('vllm', {}) is None


@pytest.mark.parametrize('start', ['start_job', 'start_uninstall_job'])
def test_unsupported_kind_says_so_and_leaves_no_job(start):
    import installer
    job, err = getattr(installer, start)('hermes', {})
    assert job is None and 'not available on Windows' in err
    assert 'hermes' not in installer._ACTIVE
    # a second try is not blocked by a leftover 'running' placeholder
    assert getattr(installer, start)('hermes', {})[1] == err


def test_cancel_kills_the_job_tree(tmp_path):
    import installer
    import psutil
    script = tmp_path / 'long.ps1'
    script.write_text("Start-Process ping.exe -ArgumentList '-n','120','127.0.0.43' -NoNewWindow -Wait\n")
    log = tmp_path / 'job.log'
    p = subprocess.Popen(pc.script_argv(str(script)), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(3)
    children = psutil.Process(p.pid).children(recursive=True)
    assert children
    with installer.JOBS_LOCK:
        installer.JOBS['t-cancel'] = dict(kind='t', status='running', proc_pid=p.pid, log_file=str(log))
    assert installer.cancel_job('t-cancel') is None
    time.sleep(1)
    assert p.poll() is not None
    assert not any(c.is_running() for c in children)
    assert 'cancelled by user' in log.read_text()


def test_llamacpp_dry_run_picks_a_build():
    r = subprocess.run(pc.script_argv(os.path.join(WIN, 'install_llamacpp.ps1')) + ['-DryRun'],
                       capture_output=True, text=True, timeout=120)
    if 'api.github.com' in r.stderr or 'rate limit' in r.stderr.lower():
        pytest.skip('GitHub API unreachable or rate-limited')
    assert r.returncode == 0, r.stderr
    assert 'build: llama-' in r.stdout and '-x64.zip' in r.stdout


def test_winget_dry_run():
    r = subprocess.run(pc.script_argv(os.path.join(WIN, 'install_winget.ps1'))
                       + ['-Id', 'Ollama.Ollama', '-Name', 'Ollama', '-DryRun'],
                       capture_output=True, text=True, timeout=180)
    if 'winget is not available' in r.stderr:
        pytest.skip('no winget')
    assert r.returncode == 0, r.stderr
    assert 'Ollama (Ollama.Ollama):' in r.stdout
