"""basalt_tools: option validation, benchmark command/summary, OpenCode entry."""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import basalt_tools as bt
import platform_compat as pc


def test_clean_options_validates_and_drops_empty():
    assert bt.clean_options({'kv': 'int8', 'spec': '8', 'drafter': ''}) == ({'kv': 'int8', 'spec': 8}, None)
    assert bt.clean_options({'kv': 'bogus'})[1].startswith('kv: one of')
    assert bt.clean_options({'spec': 99})[1] == 'spec: must be 0..32'
    assert bt.clean_options({'gpu': '1'})[1] == 'unknown option: gpu'


def test_save_and_load_per_model(tmp_path):
    bt.save_options(tmp_path, 'a.basalt', {'kv': 'q4_0'})
    bt.save_options(tmp_path, 'b.basalt', {'spec': 0})
    assert bt.load_options(tmp_path, 'a.basalt') == {'kv': 'q4_0'}
    assert bt.load_options(tmp_path, 'b.basalt') == {'spec': 0}
    assert bt.load_options(tmp_path, 'c.basalt') == {}


def test_bench_exe_finds_the_platform_name(tmp_path):
    """The '.exe' tell, untested on either shard until now: a Windows basalt
    install has basalt-bench.exe, and asking for the extension-less name there
    means the Bench center silently benches nothing. Both spellings are created
    in both places so each shard proves it picks its own AND prefers bin/."""
    (tmp_path / 'bin').mkdir()
    for name in ('basalt-bench', 'basalt-bench.exe'):
        for base in (tmp_path, tmp_path / 'bin'):
            (base / name).write_bytes(b'')
    got = bt.bench_exe(tmp_path)
    assert got is not None
    assert got.name == ('basalt-bench.exe' if pc.IS_WINDOWS else 'basalt-bench')
    assert got.parent == tmp_path / 'bin'
    empty = tmp_path / 'no-basalt-here'
    empty.mkdir()
    assert bt.bench_exe(empty) is None


def test_bench_command_leaves_out_server_options():
    opts = {'vision': 'off', 'max-context': 128000, 'kv': 'q4_0', 'spec': 12}
    cmd = bt.bench_command('C:/b/bin/basalt-bench.exe', 'C:/m/q.basalt', opts, 'quick')
    assert cmd[:5] == ['C:/b/bin/basalt-bench.exe', '--model', 'C:/m/q.basalt', '-o', 'json']
    assert cmd[cmd.index('--') + 1:] == ['--kv', 'q4_0', '--spec', '12']


def test_summarize_reads_basalt_bench_json():
    report = {'summary': [{'test': 'tg conv', 'tok_s_mean': 40.04, 'accept_pct_mean': 61.2},
                          {'test': 'pp16384', 'tok_s_mean': 900.0}],
              'results': [{'test': 'tg conv', 'tokens': 1200, 'decode_ms': 30000},
                          {'test': 'tg prose', 'tokens': 1200, 'decode_ms': 20000},
                          {'test': 'pp16384', 'engine_tok_s': 900.0}]}
    s = bt.summarize(report)
    assert s == {'decode_tps': 48.0, 'tests': {'tg conv': 40.0, 'pp16384': 900.0},
                 'accept_pct': {'tg conv': 61.2}}


def test_running_basalt_pids_finds_engines(monkeypatch):
    import psutil

    class P:
        def __init__(self, pid, name):
            self.info = {'pid': pid, 'name': name}
    monkeypatch.setattr(psutil, 'process_iter', lambda attrs: [
        P(1, 'python.exe'), P(7, 'basalt.exe'), P(3, 'Basalt-Bench.exe'), P(4, 'basalt-vision.exe')])
    assert bt.running_basalt_pids() == [3, 7]


def test_runner_saves_result_with_options(tmp_path):
    import subprocess
    import pytest
    if os.name != 'nt':
        pytest.skip('fake bench is a .cmd')
    (tmp_path / 'bin').mkdir()
    fake = tmp_path / 'bin' / 'basalt-bench.cmd'
    report = json.dumps({'engine_args': '--kv q4_0', 'summary': [{'test': 'tg conv', 'tok_s_mean': 50}],
                         'results': [{'test': 'tg conv', 'tokens': 100, 'decode_ms': 2000}]})
    fake.write_text('@echo off\r\necho progress line 1>&2\r\necho ' + report + '\r\n')
    out = tmp_path / 'r.json'
    req = {'exe': str(fake), 'model': 'C:/m/q.basalt', 'model_name': 'q.basalt',
           'options': {'kv': 'q4_0'}, 'suite': 'quick', 'gpu': 0}
    runner = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                          'scripts', 'basalt_bench_run.py')
    r = subprocess.run([sys.executable, runner, str(out), json.dumps(req)],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    assert 'progress line' in r.stdout and 'RESULT decode 50.0 tok/s' in r.stdout
    rec = json.loads(out.read_text())
    assert rec['status'] == 'done' and rec['options'] == {'kv': 'q4_0'}
    assert rec['summary']['decode_tps'] == 50.0 and rec['model'] == 'q.basalt'


def test_opencode_entry_copies_the_users_provider_shape(tmp_path, monkeypatch):
    cfg = tmp_path / 'opencode.json'
    cfg.write_text(json.dumps({'model': 'x/y', 'providers': {'mine': {
        'package': '@opencode/ai/providers/openai-compatible',
        'settings': {'baseURL': 'http://127.0.0.1:8081/v1'}, 'models': {}}}}))
    monkeypatch.setenv('OPENCODE_CONFIG', str(cfg))
    msg = bt.register_opencode('Qwen4-35B-A3B', 'Qwen4 35B-A3B NVFP4', 8085, {'max-context': 128000})
    assert msg.startswith('OpenCode: added')
    data = json.loads(cfg.read_text())
    assert data['model'] == 'x/y' and 'mine' in data['providers']
    p = data['providers'][bt.OPENCODE_PROVIDER]
    assert p['package'] == '@opencode/ai/providers/openai-compatible'
    assert p['settings'] == {'baseURL': 'http://127.0.0.1:8085/v1'}
    assert p['models']['Qwen4-35B-A3B']['limit'] == {'context': 128000, 'input': 111616, 'output': 16384}
    assert (tmp_path / 'opencode.json.llm-manager.bak').exists()
    assert 'already set' in bt.register_opencode('Qwen4-35B-A3B', 'Qwen4 35B-A3B NVFP4', 8085,
                                                 {'max-context': 128000})


def test_opencode_leaves_commented_config_alone(tmp_path, monkeypatch):
    cfg = tmp_path / 'opencode.json'
    cfg.write_text('{\n  // mine\n  "provider": {}\n}')
    monkeypatch.setenv('OPENCODE_CONFIG', str(cfg))
    with pytest.raises(ValueError, match='not changed'):
        bt.register_opencode('m', 'M', 8085, {})
    assert '// mine' in cfg.read_text()
