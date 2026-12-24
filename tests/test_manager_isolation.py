import socket
import sys
from unittest.mock import Mock

import pytest

import app
import platform_compat as pc
from scripts import smoke_test


def test_smoke_backend_disables_shim(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, 'argv', ['smoke_test.py', '--port', '9123'])
    monkeypatch.setattr(smoke_test.socket, 'create_connection', Mock(side_effect=ConnectionRefusedError))
    monkeypatch.setattr(smoke_test.tempfile, 'tempdir', str(tmp_path))
    monkeypatch.setattr(smoke_test, 'get', lambda *_, **_kw: (200, {'windows_kinds': []} if pc.IS_WINDOWS else {}))
    popen = Mock()
    popen.return_value.poll.return_value = None
    monkeypatch.setattr(smoke_test.subprocess, 'Popen', popen)
    assert smoke_test.main() == 0
    assert popen.call_args.kwargs['env']['LLM_MANAGER_NO_SHIM'] == '1'
    popen.return_value.terminate.assert_called_once()


def test_smoke_refuses_an_occupied_port(monkeypatch):
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        monkeypatch.setattr(sys, 'argv', ['smoke_test.py', '--port', str(listener.getsockname()[1])])
        popen = Mock()
        monkeypatch.setattr(smoke_test.subprocess, 'Popen', popen)
        with pytest.raises(SystemExit) as exc:
            smoke_test.main()
        assert exc.value.code == 2
        popen.assert_not_called()


def test_windows_autostart_checks_configured_ports(monkeypatch, tmp_path):
    monkeypatch.setattr(pc, 'IS_WINDOWS', True)
    monkeypatch.setattr(pc, 'REPO_DIR', str(tmp_path))
    monkeypatch.delenv('PORT', raising=False)
    assert pc.windows_manager_ports() == (9000, 3000)
    config = tmp_path / 'config'
    config.mkdir()
    (config / 'windows-ports.json').write_text('{"backend": 9100, "frontend": 3100}', encoding='utf-8')
    monkeypatch.setenv('PORT', '9200')
    monkeypatch.setattr(pc, 'win_task_states', lambda: {'vllm-manager-backend': 'Running'})
    checked = []
    monkeypatch.setattr(app, '_port_in_use', lambda port: checked.append(port) or port == 9200)
    # The endpoint answers with the whole toggle state, but the point of this
    # test stays: the task states come from the CONFIGURED ports (env PORT and
    # config/windows-ports.json), not the defaults.
    body = app.app.test_client().get('/api/autostart').get_json()
    assert body['platform'] == 'windows'
    assert body['units'] == {
        'vllm-manager-backend': {'enabled': True, 'active': True},
        'vllm-manager-frontend': {'enabled': False, 'active': False},
    }
    assert checked == [9200, 3100]
