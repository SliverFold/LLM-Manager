"""Windows start/stop scripts: generation, PowerShell syntax, and a real start/stop
cycle on a harmless process (ping). Skipped on Linux."""
import os
import subprocess
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import platform_compat as pc

pytestmark = pytest.mark.skipif(not pc.IS_WINDOWS, reason='Windows only')


def _ps_syntax_errors(path):
    cmd = ('$e = $null; [System.Management.Automation.Language.Parser]::ParseFile('
           f'{pc.ps_quote(path)}, [ref]$null, [ref]$e) | Out-Null; $e.Count')
    r = subprocess.run(['powershell', '-NoProfile', '-Command', cmd],
                       capture_output=True, text=True, timeout=60)
    return int(r.stdout.strip())


REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _shipped_manager_ps1():
    """Discovered, not listed: 5.1 grammar coverage has to follow the directory,
    or the newest script is the one nobody parses on the Windows shard."""
    paths = [os.path.join('windows', n)
             for n in sorted(os.listdir(os.path.join(REPO, 'windows'))) if n.endswith('.ps1')]
    paths.append(os.path.join('frontend', 'build.ps1'))
    assert len(paths) >= 7, paths
    return paths


@pytest.mark.parametrize('script', _shipped_manager_ps1())
def test_install_scripts_parse(script):
    assert _ps_syntax_errors(os.path.join(REPO, script)) == 0


def test_manager_status_runs():
    r = subprocess.run(pc.script_argv(os.path.join(REPO, 'windows', 'manager.ps1')) + ['status'],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert 'backend' in r.stdout and 'frontend' in r.stdout


@pytest.fixture()
def foreign_backend_task(tmp_path):
    """Register 'LLM-Manager Backend' so that it runs a launcher in ANOTHER
    directory, which is exactly what a second install sees. Skips if the runner
    already has that task (never clobber a real install) or refuses to register."""
    ps = 'powershell'
    probe = [ps, '-NoProfile', '-Command',
             "(Get-ScheduledTask -TaskName 'LLM-Manager Backend' -ErrorAction SilentlyContinue) "
             '-ne $null']
    if subprocess.run(probe, capture_output=True, text=True, timeout=60).stdout.strip() == 'True':
        pytest.skip('runner already has a real LLM-Manager Backend task; not touching it')
    other = tmp_path / 'other-install' / 'windows'
    other.mkdir(parents=True)
    (other / 'launcher.ps1').write_text('# probe only, never started\n', encoding='utf-8')
    register = (
        "$a = New-ScheduledTaskAction -Execute 'powershell.exe' "
        f"-Argument '-File \"{other / 'launcher.ps1'}\"' -WorkingDirectory '{other}'; "
        "$p = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive; "
        "Register-ScheduledTask -TaskName 'LLM-Manager Backend' -Action $a -Principal $p "
        "-Trigger (New-ScheduledTaskTrigger -AtLogOn) -Force | Out-Null; $LASTEXITCODE")
    reg = subprocess.run([ps, '-NoProfile', '-Command', register],
                         capture_output=True, text=True, timeout=120)
    if 'Registered' not in reg.stdout + reg.stderr and reg.returncode != 0:
        pytest.skip(f'runner refuses Register-ScheduledTask: {reg.stderr.strip()[:200]}')
    try:
        yield other
    finally:
        subprocess.run([ps, '-NoProfile', '-Command',
                        "Unregister-ScheduledTask -TaskName 'LLM-Manager Backend' "
                        "-Confirm:$false -ErrorAction SilentlyContinue"],
                       capture_output=True, text=True, timeout=60)


def test_a_task_from_another_install_is_not_ours(foreign_backend_task):
    """The two installs share both task names. manager.ps1 used to resolve a task
    by NAME, so run from the second install the FIRST install's task printed as
    'task: Ready' under this install's 'pid: -' -- and start/stop acted on it.
    Witnessed on the test guest (stop there would have stopped the running
    primary); pinned here with a task whose action points at a different dir."""
    r = subprocess.run(pc.script_argv(os.path.join(REPO, 'windows', 'manager.ps1')) + ['status'],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert 'not ours: runs' in r.stdout, r.stdout
    assert str(foreign_backend_task.parent) in r.stdout, r.stdout
    lines = [ln for ln in r.stdout.splitlines() if ln.startswith('backend')]
    assert not any('task: Ready' in ln for ln in lines), lines


def test_detached_powershell_runs_its_script(tmp_path):
    # DETACHED_PROCESS made PowerShell exit without running the script.
    marker = tmp_path / 'ran.txt'
    script = tmp_path / 's.ps1'
    script.write_text(f'Set-Content -Path {pc.ps_quote(marker)} -Value ok\n')
    p = subprocess.Popen(pc.script_argv(str(script)), stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **pc.detached_kwargs())
    p.wait(timeout=60)
    assert marker.exists()


def test_start_stop_cycle(tmp_path):
    ping = os.path.join(os.environ['SystemRoot'], 'System32', 'PING.EXE')
    pidf = str(tmp_path / 'svc.pid')
    log = str(tmp_path / 'logs dir' / 'svc.log')
    start = tmp_path / 'start.ps1'
    stop = tmp_path / 'stop.ps1'
    start.write_text(pc.ps1_start(ping, '-n 120 127.0.0.42', dict(MGR_TEST='1'), log, pidf, 'started'))
    stop.write_text(pc.ps1_stop(pidf, 'PING.EXE', '127.0.0.42', 'stopped'))

    t = time.time()
    r = pc.run_script(str(start), timeout=60)
    assert r.returncode == 0, r.stderr
    assert time.time() - t < 20          # does not wait for the server
    assert 'started' in r.stdout
    assert pc.pids_matching(r'PING(?:\.EXE)? -n 120 127\.0\.0\.42')
    assert os.path.exists(log)

    r = pc.run_script(str(stop), timeout=60)
    assert r.returncode == 0, r.stderr
    time.sleep(1)
    assert not pc.pids_matching(r'PING(?:\.EXE)? -n 120 127\.0\.0\.42')
    assert not os.path.exists(pidf)


def test_stop_matches_the_command_line_whatever_case_it_arrives_in(tmp_path):
    """Same trap as test_ps1_stop_matches_the_command_line_case_insensitively in
    tests/test_platform_compat.py, run against real processes: the manager holds
    the needle in one case and Windows reports the command line in whatever case
    the volume stored. The pid file is deleted before the stop so the pid path
    through the script is a no-op and ONLY the command-line filter can find the
    process - if the compare is case-sensitive, stop reports success and the
    process is still there."""
    cmd = os.path.join(os.environ['SystemRoot'], 'System32', 'cmd.exe')
    pidf = str(tmp_path / 'case.pid')
    log = str(tmp_path / 'case.log')
    start, stop = tmp_path / 'start.ps1', tmp_path / 'stop.ps1'
    # cmd.exe hosts the long-running ping so the command line carries letters;
    # the needle is what a lowercase-normalizing caller would hand us.
    start.write_text(pc.ps1_start(cmd, '/c ping -n 120 127.0.0.42', {}, log, pidf, 'started'))
    stop.write_text(pc.ps1_stop(pidf, 'CMD.EXE', '/c ping -n 120', 'stopped'))
    r = pc.run_script(str(start), timeout=60)
    assert r.returncode == 0, r.stderr
    pid = int(open(pidf).read().strip())
    assert pc.pid_alive(pid)
    os.remove(pidf)
    r = pc.run_script(str(stop), timeout=60)
    assert r.returncode == 0, r.stderr
    time.sleep(1)
    assert not pc.pid_alive(pid), 'stop found nothing: the command-line compare is case-sensitive'


def test_ollama_scripts(tmp_path, monkeypatch):
    from loaders import base, ollama
    monkeypatch.setattr(base, '_scripts_dir', lambda cfg=None: str(tmp_path))
    monkeypatch.setattr(ollama, 'which', lambda name: r'C:\Ollama\ollama.exe' if name == 'ollama' else None)
    out = ollama.OllamaLoader().build_service('ollama', 'qwen3:4b', {})
    svc = out['service']
    start = open(svc['start_script']).read()
    assert "pull 'qwen3:4b'" in start and "-ArgumentList 'serve'" in start
    assert _ps_syntax_errors(svc['start_script']) == 0
    assert _ps_syntax_errors(svc['stop_script']) == 0
    import re
    assert re.search(svc['process_pattern'], r'C:\Ollama\ollama.exe serve')


def _vllm_service(tmp_path, monkeypatch, model, params=None):
    from loaders import base, vllm
    monkeypatch.setattr(base, '_scripts_dir', lambda cfg=None: str(tmp_path))
    monkeypatch.setattr(vllm.VllmLoader, '_docker_images', lambda self: [])
    return vllm.VllmLoader().build_service('vtest', model, dict(port=8123, **(params or {})))['service']


def test_vllm_docker_scripts(tmp_path, monkeypatch):
    svc = _vllm_service(tmp_path, monkeypatch, 'Qwen/Qwen3-0.6B',
                        dict(perf_preset=['graphs-full'], max_model_len=8192))
    start = open(svc['start_script']).read()
    assert svc['container_name'] == 'mgr_vtest'
    assert "'127.0.0.1:8123:8123'" in start and "'--pull', 'never'" in start
    assert "'vllm/vllm-openai:latest', '--model', 'Qwen/Qwen3-0.6B'" in start
    # the JSON flag keeps its quotes through PowerShell 5.1 (as \")
    assert '\'{\\"cudagraph_mode\\": \\"FULL\\"}\'' in start
    assert '--network=host' not in start
    assert _ps_syntax_errors(svc['start_script']) == 0
    assert _ps_syntax_errors(svc['stop_script']) == 0


def test_vllm_local_model_dir_is_mounted(tmp_path, monkeypatch):
    mdir = tmp_path / 'My Model'
    mdir.mkdir()
    start = open(_vllm_service(tmp_path, monkeypatch, str(mdir))['start_script']).read()
    assert f"'{mdir}:/models/My_Model:ro'" in start
    assert "'--model', '/models/My_Model'" in start


def test_vllm_json_arg_reaches_native_exe(tmp_path):
    # What PowerShell 5.1 hands a native exe for a ps_native_arg literal.
    script = tmp_path / 'a.ps1'
    arg = '{"cudagraph_mode": "FULL"}'
    script.write_text(f'& python -c "import sys; print(sys.argv[1])" {pc.ps_native_arg(arg)}\n')
    r = pc.run_script(str(script), timeout=60)
    assert r.stdout.strip() == arg, r.stdout + r.stderr


def test_llama_cpp_scripts(tmp_path, monkeypatch):
    from loaders import base
    from loaders.llama_cpp import LlamaCppLoader
    if not base.which('llama-server'):
        pytest.skip('llama-server not installed')
    monkeypatch.setattr(base, '_scripts_dir', lambda cfg=None: str(tmp_path))
    model = tmp_path / "my models (it's)" / 'Tiny-Q4.gguf'
    model.parent.mkdir()
    model.write_bytes(b'GGUF')
    out = LlamaCppLoader().build_service('tiny', str(model), {'port': 8099})
    svc = out['service']
    assert svc['start_script'].endswith('.ps1') and svc['stop_script'].endswith('.ps1')
    start = open(svc['start_script']).read()
    assert '-m "' + str(model).replace("'", "''") + '"' in start
    assert "$env:CUDA_VISIBLE_DEVICES = '0'" in start
    assert _ps_syntax_errors(svc['start_script']) == 0
    assert _ps_syntax_errors(svc['stop_script']) == 0
    # the status regex matches what psutil reports for the launched server
    import re
    cmd = r'C:\llama\llama-server.exe -m ' + str(model) + ' --port 8099'
    assert re.search(svc['process_pattern'], cmd)


def test_basalt_scripts(tmp_path, monkeypatch):
    import json
    import re
    from loaders import base, basalt, get_loader
    d = tmp_path / "basalt (it's)"
    (d / 'bin').mkdir(parents=True)
    (d / 'bin' / 'basalt.exe').write_bytes(b'')
    (d / '.venv' / 'Scripts').mkdir(parents=True)
    (d / '.venv' / 'Scripts' / 'python.exe').write_bytes(b'')
    (d / 'models').mkdir()
    pack = d / 'models' / 'Tiny-NVFP4.basalt'
    pack.write_bytes(b'x' * 1024)
    (d / 'basalt_models.json').write_text(json.dumps({'Tiny-NVFP4.basalt': {'kv': 'q4_0'}}))
    monkeypatch.setattr(basalt, 'basalt_dir', lambda: str(d))
    monkeypatch.setattr(base, '_scripts_dir', lambda cfg=None: str(tmp_path / 'scripts'))
    loader = get_loader('basalt')
    assert loader.detect()['installed']
    assert [m['name'] for m in loader.list_models()] == ['Tiny-NVFP4.basalt']
    svc = loader.build_service('btest', 'Tiny-NVFP4.basalt',
                               {'port': 8097, 'gpus': [1], 'max_model_len': 32768})['service']
    assert 'model_path' not in svc  # would send start_service down the vLLM path
    cfg = d / 'basalt_config_btest.json'
    conf = json.loads(cfg.read_text())
    assert conf['server']['port'] == 8097
    saved = {'kv': 'q4_0'} if basalt.basalt_tools else {}
    assert conf['models'] == [{'model': str(pack), **saved, 'max-context': 32768}]
    start = open(svc['start_script']).read()
    assert "$env:CUDA_VISIBLE_DEVICES = '1'" in start and 'serve --config' in start
    assert _ps_syntax_errors(svc['start_script']) == 0
    assert _ps_syntax_errors(svc['stop_script']) == 0
    cmd = f'{d}\\bin\\basalt.exe serve --config {cfg} --python {d}\\.venv\\Scripts\\python.exe'
    assert re.search(svc['process_pattern'], cmd)
    # another service's config does not match
    assert not re.search(svc['process_pattern'], cmd.replace('btest', 'other'))
