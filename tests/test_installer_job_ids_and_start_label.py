"""Two findings from the GPU-less Windows guest, pinned where Linux can see them.

(a) ``/api/installer/status`` returned ``list(JOBS.values())``. The job id is the
    dict *key*, and ``/api/installer/cancel`` accepts ``{job: <id>}``, so the id
    never reached any caller that had not kept the start response. A script that
    assumed the payload carried ids matched no job and reported a cancel that had
    never been sent -- which is exactly what happened on the guest before this
    was fixed.

(b) ``/api/media/backend/start`` defaults ``gpu`` to 0 and composed
    "starting on GPU 0 (pid ...)" on a box whose only display device is the
    Microsoft Basic Display Adapter, while the same route's status row reported
    ``vendor: cpu``.
"""
import pytest

import app as appmod
import installer
from app import app as flask_app

_SNAP_KEYS = ('system', 'docker', 'vllm', 'litellm', 'hermes', 'vcc', 'openviking')


@pytest.fixture
def client(monkeypatch):
    flask_app.config['TESTING'] = True
    saved = dict(appmod._INSTALLER_STATUS_CACHE)
    appmod._INSTALLER_STATUS_CACHE.clear()
    appmod._INSTALLER_REFRESHING.clear()
    # Keep the route off the real detection subprocess sweep.
    monkeypatch.setattr(appmod, '_installer_snapshot_file', lambda *a: '/tmp/unused-snap.json')
    monkeypatch.setattr(appmod, '_installer_detect_snapshot',
                        lambda *a: {k: {'installed': False} for k in _SNAP_KEYS})
    yield flask_app.test_client()
    appmod._INSTALLER_STATUS_CACHE.clear()
    appmod._INSTALLER_STATUS_CACHE.update(saved)
    appmod._INSTALLER_REFRESHING.clear()


def test_status_payload_carries_the_job_id_and_that_id_cancels(client, monkeypatch, tmp_path):
    jid = 'install-koboldcpp-1797753320'
    rec: dict = {'kind': 'koboldcpp', 'status': 'running',
           'started_at': '2026-12-20T00:58:44', 'finished_at': None,
           'script': 'install_koboldcpp.ps1', 'args': [],
           'log_file': str(tmp_path / 'job.log'),
           'cancel_requested': False, 'exit_code': None}
    monkeypatch.setattr(installer, 'JOBS', {jid: rec})
    monkeypatch.setattr(installer, 'LAUNCHED_MEDIA_PIDS', {})

    seen = []

    def fake_cancel(job_id):
        seen.append(job_id)
        rec['status'] = 'cancelled'
        rec['cancel_requested'] = True
        rec['exit_code'] = 15
        return None

    monkeypatch.setattr(installer, 'cancel_job', fake_cancel)

    r = client.get('/api/installer/status')
    assert r.status_code == 200
    mine = [j for j in r.get_json()['jobs'] if j.get('kind') == 'koboldcpp']
    assert len(mine) == 1
    assert mine[0].get('id') == jid, 'the status payload must carry the job id'

    r2 = client.post('/api/installer/cancel', json={'job': mine[0]['id']})
    assert r2.status_code == 200 and r2.get_json()['success']
    assert seen == [jid], 'the id from the status payload must be accepted by cancel'
    assert rec['status'] == 'cancelled' and rec['exit_code'] == 15


def _start_backend(client, monkeypatch, tmp_path, vendor, gpu_body):
    monkeypatch.setattr(installer, 'detect_media_backend',
                        lambda slug: {'installed': True, 'dir': str(tmp_path),
                                      'running': False})
    monkeypatch.setattr(installer, 'host_gpu_vendor', lambda: vendor)
    monkeypatch.setattr(installer, '_port_listening', lambda port: False)
    monkeypatch.setattr(installer, 'LAUNCHED_MEDIA_PIDS', {})
    monkeypatch.setattr(installer, 'MEDIA_RUN_SINCE', {})
    monkeypatch.setattr(appmod, '_media_backend_cmd',
                        lambda slug, d, port, model: (['true'], str(tmp_path), {}))

    class FakeProc:
        pid = 4242

    monkeypatch.setattr(appmod.subprocess, 'Popen', lambda cmd, **kw: FakeProc())
    r = client.post('/api/media/backend/start', json=gpu_body)
    assert r.status_code == 200, r.get_json()
    return r.get_json()['message']


def test_start_message_says_cpu_when_the_host_has_no_gpu(client, monkeypatch, tmp_path):
    # invokeai: a media backend that needs no model artifact, so the route
    # reaches the launch and the message.
    msg = _start_backend(client, monkeypatch, tmp_path, 'unknown', {'slug': 'invokeai'})
    assert 'on CPU' in msg, msg
    assert 'GPU 0' not in msg, msg


def test_start_message_keeps_the_index_when_the_host_has_a_gpu(client, monkeypatch, tmp_path):
    msg = _start_backend(client, monkeypatch, tmp_path, 'amd',
                         {'slug': 'invokeai', 'gpu': 1})
    assert 'GPU 1' in msg, msg
