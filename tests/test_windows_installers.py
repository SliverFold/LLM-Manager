"""Windows installer jobs: commands, unsupported kinds, cancel, script syntax,
and dry runs (read-only: GitHub release lookup, winget list). Windows only."""
import os
import re
import shutil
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


def _github_refused(r):
    """True when a live dry run failed because GitHub's API refused to answer,
    not because the installer is broken.

    api.github.com serves 60 requests/hour per IP and runners share IPs, so a
    quota blip lands on whichever test happens to ask first -- and the earlier
    form of these tests only matched the literal 'api.github.com' in stderr,
    which PowerShell's Invoke-RestMethod failure text does NOT contain (it says
    WebCmdletWebResponseException). That gap is what failed the v0.5.563 Windows
    shard. The scripts also honour GITHUB_TOKEN (tests.yml supplies the
    workflow-scoped read-only token) so this skip should be rare, not routine.
    """
    out = (r.stdout or '') + (r.stderr or '')
    return ('WebCmdletWebResponseException' in out or 'api.github.com' in out
            or 'rate limit' in out.lower() or 'WinError 10053' in out
            or 'No such host is known' in out)


def _dry_run(script, tmp_path, sub, *extra):
    """Run a Windows installer's -DryRun (resolves the real upstream release,
    writes nothing) and skip honestly if the network is the thing that failed."""
    r = subprocess.run(pc.script_argv(os.path.join(WIN, script))
                       + ['-Dir', str(tmp_path / sub), '-DryRun', *extra],
                       capture_output=True, text=True, timeout=180)
    if r.returncode != 0 and _github_refused(r):
        pytest.skip('GitHub API refused the live dry run (quota or aborted connection)')
    return r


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
                                  'install_comfyui.ps1', 'uninstall_comfyui.ps1',
                                  'install_basalt.ps1', 'uninstall_basalt.ps1',
                                  'install_litellm.ps1', 'uninstall_litellm.ps1',
                                  'install_koboldcpp.ps1', 'uninstall_koboldcpp.ps1',
                                  'install_localai.ps1', 'uninstall_localai.ps1',
                                  'install_llamafile.ps1', 'uninstall_llamafile.ps1',
                                  'install_invokeai.ps1', 'uninstall_invokeai.ps1'])
def test_scripts_parse(name):
    assert _syntax_errors(os.path.join(WIN, name)) == 0


def test_litellm_dry_run(tmp_path):
    r = subprocess.run(pc.script_argv(os.path.join(WIN, 'install_litellm.ps1'))
                       + ['-Dir', str(tmp_path / 'litellm'), '-DryRun'],
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    # discovery only: the venv path it announces is the one the installer's tell
    # looks for (venv\Scripts, not bin), and nothing was written yet.
    assert os.path.join(str(tmp_path / 'litellm'), 'venv') in r.stdout
    assert not (tmp_path / 'litellm').exists()


def test_litellm_commands_and_card():
    import installer
    cmd = installer._build_install_cmd('litellm', dict(dir='C:/x/litellm'))
    assert cmd[-3].endswith('install_litellm.ps1') and cmd[-1] == 'C:/x/litellm'
    # default dir comes from MEDIA_BACKENDS when the card sends none
    dflt = installer._build_install_cmd('litellm', {})
    assert dflt[-1] == os.path.expanduser('~/litellm')
    un = installer._windows_job_cmd('litellm', dict(dir='C:/x/litellm'), 'uninstall')
    assert un[-3].endswith('uninstall_litellm.ps1') and un[-1] == 'C:/x/litellm'
    assert 'litellm' in installer.WIN_INSTALLER_KINDS
    assert installer.MEDIA_PROCESS_TELL['litellm'] == ('litellm',)


def test_koboldcpp_dry_run(tmp_path):
    """Read-only against GitHub: resolves the release and picks the build for
    this box's GPU without downloading or writing anything."""
    r = _dry_run('install_koboldcpp.ps1', tmp_path, 'koboldcpp')
    assert r.returncode == 0, r.stdout + r.stderr
    assert 'latest release: v' in r.stdout, r.stdout
    assert 'build: koboldcpp' in r.stdout, r.stdout
    assert not (tmp_path / 'koboldcpp').exists()


def test_localai_dry_run(tmp_path):
    """The asset name is derived from the tag, so a live resolve is the only way
    to prove the derivation still matches upstream."""
    r = _dry_run('install_localai.ps1', tmp_path, 'localai')
    assert r.returncode == 0, r.stdout + r.stderr
    assert 'latest release: v' in r.stdout, r.stdout
    assert re.search(r'asset: local-ai-v.+-windows-amd64\.exe', r.stdout), r.stdout
    assert 'dry run: nothing downloaded' in r.stdout
    assert not (tmp_path / 'localai').exists()


def test_invokeai_dry_run(tmp_path):
    """InvokeAI was the one ported media installer with no dry-run test on either
    shard. It matters in a different way from the others: it does not resolve a
    GitHub release asset, it picks a python (uv, then py -3.12/-3.11/-3.10, then
    plain python), decides the torch backend from nvidia-smi and then clones and
    builds a venv. The dry run is the cheap proof that all of that resolving
    still works on this box, with none of the multi-gigabyte side effects."""
    r = _dry_run('install_invokeai.ps1', tmp_path, 'invokeai')
    assert r.returncode == 0, r.stdout + r.stderr
    assert str(tmp_path / 'invokeai') in r.stdout, r.stdout
    assert 'venv: ' in r.stdout and 'python: ' in r.stdout, r.stdout
    assert re.search(r'(No )?NVIDIA GPU detected', r.stdout), r.stdout
    assert 'dry run: nothing cloned, no venv, no install' in r.stdout, r.stdout
    assert not (tmp_path / 'invokeai').exists()


def test_llamafile_dry_run(tmp_path):
    r = _dry_run('install_llamafile.ps1', tmp_path, 'llamafile')
    assert r.returncode == 0, r.stdout + r.stderr
    assert re.search(r'asset: llamafile-\S+ -> llamafile\.exe', r.stdout), r.stdout
    assert 'dry run: nothing downloaded' in r.stdout
    assert not (tmp_path / 'llamafile').exists()


def test_koboldcpp_commands_and_default_dir():
    import installer
    cmd = installer._build_install_cmd('koboldcpp', dict(dir='C:/x/koboldcpp'))
    assert cmd[-3].endswith('install_koboldcpp.ps1') and cmd[-1] == 'C:/x/koboldcpp'
    # the card sends no dir: MEDIA_BACKENDS decides, same as POSIX
    assert installer._build_install_cmd('koboldcpp', {})[-1] == os.path.expanduser('~/koboldcpp')
    un = installer._windows_job_cmd('koboldcpp', dict(dir='C:/x/koboldcpp'), 'uninstall')
    assert un[-3].endswith('uninstall_koboldcpp.ps1') and un[-1] == 'C:/x/koboldcpp'


def test_litellm_detected_from_venv_scripts(tmp_path, monkeypatch):
    """The Windows gateway tell is venv\\Scripts\\litellm.exe (Windows venvs
    have no bin/), and it is what litellm_binary() must return as vendored."""
    import installer
    monkeypatch.setitem(installer.MEDIA_BACKENDS['litellm'], 'dir', str(tmp_path))
    assert not installer.detect_media_backend('litellm')['installed']
    scripts = tmp_path / 'venv' / 'Scripts'
    scripts.mkdir(parents=True)
    (scripts / 'litellm.exe').write_bytes(b'')
    det = installer.detect_media_backend('litellm')
    assert det['installed'] and det['detail'].endswith(r'Scripts\litellm.exe')
    got, vendored = installer.litellm_binary(tmp_path)
    assert vendored and got == scripts / 'litellm.exe'


def test_litellm_proxy_probe_uses_sibling_python(tmp_path, monkeypatch):
    """Windows launchers are PE stubs with no shebang to read, so the [proxy]
    check asks the Scripts-dir sibling python.exe. Built on a real venv so the
    import outcome is deterministic instead of depending on what the runner has
    installed."""
    import installer
    monkeypatch.setattr(installer, '_ver_memo_file', lambda: tmp_path / 'memo.json')
    scripts = tmp_path / 'venv' / 'Scripts'
    scripts.mkdir(parents=True)
    exe = scripts / 'litellm.exe'
    exe.write_bytes(b'')
    assert installer._litellm_has_proxy(exe) is False       # no sibling interpreter
    installer._LITELLM_PROXY_MEMO.pop(str(exe), None)

    r = subprocess.run([sys.executable, '-m', 'venv', str(tmp_path / 'venv')],
                       capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stdout + r.stderr
    pkg = tmp_path / 'venv' / 'Lib' / 'site-packages' / 'litellm'
    pkg.mkdir(parents=True)
    (pkg / '__init__.py').write_text('')
    (pkg / 'proxy.py').write_text('')
    assert installer._litellm_has_proxy(exe) is True        # sibling python.exe answers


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
    if _github_refused(r):
        pytest.skip('GitHub API refused the live dry run (quota or aborted connection)')
    assert r.returncode == 0, r.stderr
    assert 'build: llama-' in r.stdout and '-x64.zip' in r.stdout


def test_basalt_commands_and_card():
    import installer
    cmd = installer._build_install_cmd('basalt', dict(dir='C:/x/basalt'))
    assert cmd[-3].endswith('install_basalt.ps1') and cmd[-1] == 'C:/x/basalt'
    un = installer._windows_job_cmd('basalt', dict(dir='C:/x/basalt', remove_models=True), 'uninstall')
    assert un[-4].endswith('uninstall_basalt.ps1') and un[-1] == '-RemoveModels'
    assert 'basalt' in installer.WIN_INSTALLER_KINDS
    # The tell is an executable+argument PAIR (installer.tell_matches splits it
    # and requires the first word to be argv[0]'s name); the config file the
    # manager writes is the extra requirement that keeps a hand-run Basalt from
    # being taken for ours. A bare 'basalt_config.json' as a tell used to be
    # unmatchable: it is an argument, never an executable.
    assert installer.MEDIA_PROCESS_TELL['basalt'] == ('basalt.exe serve',)
    assert installer.MEDIA_PROCESS_ARG_TELL['basalt'] == ('basalt_config.json',)


def test_basalt_detected_from_exe(tmp_path, monkeypatch):
    import installer
    monkeypatch.setitem(installer.MEDIA_BACKENDS['basalt'], 'dir', str(tmp_path))
    assert not installer.detect_media_backend('basalt')['installed']
    (tmp_path / 'bin').mkdir()
    (tmp_path / 'bin' / 'basalt.exe').write_bytes(b'')
    assert installer.detect_media_backend('basalt')['installed']


def test_basalt_start_uses_saved_options(tmp_path):
    import json
    import app
    import basalt_tools
    import installer
    pack = 'C:/m/Qwen4-35B-A3B-NVFP4.basalt'
    basalt_tools.save_options(tmp_path, 'Qwen4-35B-A3B-NVFP4.basalt', {'kv': 'q4_0', 'spec': '12'})
    cmd, cwd, _env = app._media_backend_cmd('basalt', tmp_path, 8085, pack)
    assert cmd[0].endswith('basalt.exe') and cmd[1:3] == ['serve', '--config']
    # ...and that start line is the one the manager's own rules recognize as
    # "ours" — the tell and the arg tell have to agree with what we actually
    # exec, or the running badge and Stop drift apart again.
    assert installer.tell_matches(cmd, 'basalt')
    assert '--python' not in cmd  # no venv in tmp_path
    conf = json.loads((tmp_path / 'basalt_config.json').read_text())
    assert conf['server'] == dict(port=8085)
    assert conf['models'] == [dict(model=pack, kv='q4_0', spec=12, alias='Qwen4-35B-A3B')]


def test_basalt_first_start_imports_copied_config(tmp_path):
    import json
    import app
    import basalt_tools
    (tmp_path / 'basalt_config.json').write_text(json.dumps(dict(
        server=dict(host='127.0.0.1', port=8081),
        models=[dict(alias='Old', model='D:/x/Qwen4-35B-A3B-NVFP4.basalt', gpu='0',
                     kv='q4_0', spec=12, **{'pool-workers': 10})])))
    (tmp_path / '.venv' / 'Scripts').mkdir(parents=True)
    (tmp_path / '.venv' / 'Scripts' / 'python.exe').write_bytes(b'')
    cmd, _cwd, _env = app._media_backend_cmd('basalt', tmp_path, 8085, 'C:/m/Qwen4-35B-A3B-NVFP4.basalt')
    assert cmd[-2] == '--python' and cmd[-1].endswith('python.exe')
    # gpu is the manager's (the card's GPU pick), so it is not imported
    assert basalt_tools.load_options(tmp_path, 'Qwen4-35B-A3B-NVFP4.basalt') == {
        'kv': 'q4_0', 'spec': 12, 'pool-workers': 10}


def test_job_log_is_read_without_tail(tmp_path):
    import installer
    log = tmp_path / 'job.log'
    log.write_text(''.join(f'line {i}\n' for i in range(300)))
    with installer.JOBS_LOCK:
        installer.JOBS['t-log'] = dict(kind='t', status='done', log_file=str(log))
    txt, job = installer.tail_job_log('t-log', lines=5)
    assert job and txt == ''.join(f'line {i}\n' for i in range(295, 300))


def test_basalt_dry_run():
    r = subprocess.run(pc.script_argv(os.path.join(WIN, 'install_basalt.ps1')) + ['-DryRun'],
                       capture_output=True, text=True, timeout=120)
    if 'nvidia-smi was not found' in r.stderr or 'compute capability 12' in r.stderr:
        pytest.skip('no Blackwell GPU here')
    if _github_refused(r):
        pytest.skip('GitHub API refused the live dry run (quota or aborted connection)')
    assert r.returncode == 0, r.stderr
    assert 'asset: basalt-' in r.stdout and '-windows-x64.zip' in r.stdout


def test_winget_dry_run():
    r = subprocess.run(pc.script_argv(os.path.join(WIN, 'install_winget.ps1'))
                       + ['-Id', 'Ollama.Ollama', '-Name', 'Ollama', '-DryRun'],
                       capture_output=True, text=True, timeout=180)
    if 'winget is not available' in r.stderr:
        pytest.skip('no winget')
    assert r.returncode == 0, r.stderr
    assert 'Ollama (Ollama.Ollama):' in r.stdout


def test_model_downloads_do_not_use_bash(tmp_path):
    # `bash` on a Windows PATH is WSL's launcher; model downloads must not need it
    import installer
    home = os.path.expanduser('~')
    cmd = installer._windows_model_download_cmd('llamacpp', 'Hansda/IVE-4B-GGUF', 'IVE-4B-Q4_K_M.gguf', 'ive-4b')
    assert cmd[:4] == [sys.executable, '-m', 'huggingface_hub.cli.hf', 'download']
    assert cmd[4:] == ['Hansda/IVE-4B-GGUF', '--include', 'IVE-4B-Q4_K_M.gguf',
                       '--local-dir', os.path.join(home, 'models', 'gguf', 'ive-4b')]
    cmd = installer._windows_model_download_cmd('llamacpp', 'r/x', 'x.gguf', 's', str(tmp_path))
    assert cmd[-1] == str(tmp_path / 's')
    cmd = installer._windows_model_download_cmd('vllm', 'org/m', '', 'm')
    assert '--include' not in cmd and cmd[-1] == os.path.join(home, 'vllm-models', 'm')
    cmd = installer._windows_model_download_cmd('lmstudio', 'r/x', 'x.gguf', 's')
    assert cmd[-1] == os.path.join(home, '.lmstudio', 'models', 's')
    cmd = installer._windows_model_download_cmd('ollama', 'r/x', 'Q4_K_M', 's')
    assert cmd[-4:] == ['-Repo', 'r/x', '-Quant', 'Q4_K_M']
    assert cmd[-5].endswith('download_ollama_model.ps1') and os.path.isfile(cmd[-5])
    assert _syntax_errors(cmd[-5]) == 0


def test_bash_job_on_windows_fails_with_a_clear_message(tmp_path):
    import installer
    log = tmp_path / 'job.log'
    installer.JOBS['t-bash'] = {'kind': 't', 'status': 'running', 'log_file': str(log)}
    installer._job_worker('t-bash', log, ['bash', str(tmp_path / 'install_strata.sh')])
    assert installer.JOBS['t-bash']['status'] == 'failed'
    assert 'install_strata: not available on Windows yet' in log.read_text()
    installer.JOBS.pop('t-bash')
    # the huggingface_hub CLI the command relies on is importable by this Python
    r = subprocess.run([sys.executable, '-m', 'huggingface_hub.cli.hf', 'download', '--help'],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr


def test_process_pattern_ignores_case():
    # llama-server found on PATH can run as llama-server.EXE
    pattern = r'llama-server(?:\.exe)? -m ' + __import__('re').escape(r'C:\m\x.gguf')
    rx = pc.process_regex(pattern)
    assert rx.search(r'C:\rt\llama-server.EXE -m C:\m\x.gguf --port 8010')
    assert rx.search(r'C:\rt\llama-server.exe -m C:\m\x.gguf --port 8010')
    assert not rx.search(r'C:\rt\llama-server.exe -m C:\m\other.gguf')


def test_llamacpp_cuda_build_without_runtime_is_flagged(tmp_path, monkeypatch):
    import installer
    d = tmp_path / 'llama-b12633-bin-win-cuda-12.4-x64'
    d.mkdir()
    (d / 'llama-server.exe').write_bytes(b'')
    (d / 'ggml-cuda.dll').write_bytes(b'')
    # a CUDA 13 toolkit on PATH does not satisfy a cuda-12.4 build
    toolkit = tmp_path / 'cuda13'
    toolkit.mkdir()
    (toolkit / 'cudart64_13.dll').write_bytes(b'')
    (toolkit / 'cublas64_13.dll').write_bytes(b'')
    monkeypatch.setenv('PATH', os.pathsep.join([str(d), str(toolkit)]))
    warning = installer._llamacpp_cuda_runtime_missing(str(d / 'llama-server.exe'))
    assert 'cudart64_12.dll' in warning and 'cublas64_12.dll' in warning and 'CPU' in warning
    (d / 'cudart64_12.dll').write_bytes(b'')
    assert 'cudart' not in installer._llamacpp_cuda_runtime_missing(str(d / 'llama-server.exe'))
    (d / 'cublas64_12.dll').write_bytes(b'')
    assert installer._llamacpp_cuda_runtime_missing(str(d / 'llama-server.exe')) == ''
    # a Vulkan or CPU build has no ggml-cuda.dll and needs no runtime
    v = tmp_path / 'vulkan'
    v.mkdir()
    (v / 'llama-server.exe').write_bytes(b'')
    assert installer._llamacpp_cuda_runtime_missing(str(v / 'llama-server.exe')) == ''


def test_llamacpp_version_from_release_folder(tmp_path, monkeypatch):
    import installer
    d = tmp_path / 'llama-b12633-bin-win-cuda-12.4-x64'
    d.mkdir()
    (d / 'llama-server.EXE').write_bytes(b'')
    (d / 'ggml-cuda.dll').write_bytes(b'')
    monkeypatch.setattr(installer.Path, 'home', classmethod(lambda cls: tmp_path / 'home'))
    monkeypatch.setenv('PATH', str(d))
    out = installer.detect_llamacpp()
    assert out['installed'] and out['version'] == 'b12633'
    assert 'CUDA runtime' in out['detail']
