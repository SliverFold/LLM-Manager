import io
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

import app
from loaders import base, lmstudio, lmstudio_windows as windows


def test_detection_and_model_picker_find_lms_without_path(monkeypatch, tmp_path):
    binary = tmp_path / '.lmstudio' / 'bin' / 'lms.exe'
    binary.parent.mkdir(parents=True)
    binary.touch()
    monkeypatch.delenv('LMS_BIN', raising=False)
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    monkeypatch.setattr(windows, 'which', lambda _: None)
    monkeypatch.setattr(lmstudio, 'IS_WINDOWS', True)
    calls = []

    def run(argv, timeout):
        calls.append(argv)
        out = ('CLI commit: abc' if argv[1] == 'version' else
               '[{"type":"llm","modelKey":"example/model","variants":["example/model@q4"]}]')
        return SimpleNamespace(stdout=out, stderr='')

    monkeypatch.setattr(lmstudio, '_run', run)
    loader = lmstudio.LMStudioLoader()
    assert loader.detect()['version'] == 'abc'
    assert loader.list_models()[0]['name'] == 'example/model@q4'
    assert calls == [[str(binary), 'version'], [str(binary), 'ls', '--json']]


def test_windows_card_generates_powershell_launchers(monkeypatch, tmp_path):
    monkeypatch.setattr(lmstudio, 'IS_WINDOWS', True)
    monkeypatch.setattr(base, 'IS_WINDOWS', True)
    monkeypatch.setattr(base, '_scripts_dir', lambda _: str(tmp_path))
    monkeypatch.setattr(lmstudio, 'expand', lambda p: str(tmp_path / Path(p).name))
    monkeypatch.setattr(lmstudio.LMStudioLoader, '_run_lms', lambda *_: None)
    monkeypatch.setattr(lmstudio.LMStudioLoader, '_write_kv_cache_config', lambda *_: None)
    monkeypatch.setattr(lmstudio.LMStudioLoader, '_write_perf_fields', lambda *_: None)
    card = lmstudio.LMStudioLoader().build_service('lmstudio_example', 'example/model@q4',
                                                  {'context_length': 4096})['service']
    assert card['default_params']['port'] == 45987
    for action in ('start', 'stop'):
        script = Path(card[f'{action}_script'])
        assert script.suffix == '.ps1'
        assert script.read_bytes().startswith(b'\xef\xbb\xbf')
        assert f"-m loaders.lmstudio_windows {action} 'llm-manager-lmstudio_example'" in (
            script.read_text(encoding='utf-8-sig'))
    assert card['log_file'] == str(tmp_path / 'lmstudio_example.log')


def test_dashboard_status_uses_only_loaded_instance_for_card(monkeypatch):
    monkeypatch.setattr(app.pc, 'IS_WINDOWS', True)
    monkeypatch.setattr(app, 'SERVICES', {'a': {'loader': 'lmstudio'}, 'b': {'loader': 'lmstudio'}})
    models = {
        'models': [{'key': 'downloaded-only', 'loaded_instances': []},
                   {'key': 'example/model', 'loaded_instances': [{'id': windows.instance_id('a')}]}],
    }
    monkeypatch.setattr(windows.urllib.request, 'urlopen',
                        lambda *_, **__: io.BytesIO(json.dumps(models).encode()))
    monkeypatch.setattr(
        app, '_proc_snapshot',
        lambda: [(123, 'python.exe -m loaders.lmstudio_windows load llm-manager-b payload')])
    assert app._check_service_status_uncached('a')['model_loaded'] is True
    assert app._check_service_status_uncached('b') == {'status': 'stopped', 'model_loading': True}
    assert app._service_model_id('a', app.SERVICES['a']) == windows.instance_id('a')


@pytest.mark.parametrize('running_port', [None, 45987, 1234])
def test_server_launch_preserves_existing_server(monkeypatch, running_port):
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(
            argv, 0, stdout=json.dumps({'running': running_port is not None, 'port': running_port}))

    monkeypatch.setattr(windows.subprocess, 'run', run)
    if running_port == 1234:
        with pytest.raises(RuntimeError, match='1234'):
            windows._ensure_server('lms.exe')
    else:
        windows._ensure_server('lms.exe')
    assert calls == [['lms.exe', 'server', 'status', '--json']] + (
        [['lms.exe', 'server', 'start', '--port', '45987', '--bind', '127.0.0.1', '--cors']]
        if running_port is None else [])


def test_load_and_stop_address_the_exact_card_instance(monkeypatch):
    monkeypatch.setattr(windows, 'windows_lms_binary', lambda: 'lms.exe')
    calls = []
    monkeypatch.setattr(windows.subprocess, 'run', lambda argv, **_: calls.append(argv))
    identifier = windows.instance_id('example')
    model = "example/models/O'Brien Model.gguf"
    payload = windows.launch_payload(model, 4096, 'unused.log')
    windows.main('load', identifier, payload)
    windows.main('stop', identifier, payload)
    assert calls == [
        ['lms.exe', 'load', '--local', '--identifier', identifier, '--context-length', '4096',
         '--parallel', '1', '-y', '--', model],
        ['lms.exe', 'unload', identifier],
    ]
