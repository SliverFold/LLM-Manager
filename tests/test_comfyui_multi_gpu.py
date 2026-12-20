"""POST /api/comfyui/start accepts one GPU or several (0.5.405).

Several indices = every picked card visible to one ComfyUI process (HIP/
CUDA_VISIBLE_DEVICES list); node-level device inputs (ComfyUI-GGUF,
MultiGPU-style packs) then pin a workflow's sections to either card.
ComfyUI core has no --multi-gpu flag — the launch must not add one, unknown
args crash its argparse. Nothing real is launched: Popen is captured.
"""
import app as A
from pathlib import Path


class _FakePopen:
    launched = []

    def __init__(self, cmd, **kw):
        _FakePopen.launched.append((cmd, kw))
        self.pid = 999999


def _prep(tmp_path, monkeypatch):
    _FakePopen.launched = []
    # The start route contains the checkout to home or /data,/mnt,/media
    # roots. Point HOME (POSIX) / USERPROFILE (Windows) at the tmp sandbox so
    # the test checkout lives inside an allowed root.
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('USERPROFILE', str(tmp_path))
    d = tmp_path / 'comfy'
    d.mkdir()
    (d / 'main.py').write_text('')
    # The route checks platform_compat.venv_python(venv) exists — bin/python
    # on Linux, Scripts/python.exe on Windows. Use the same resolver here.
    vp = A.pc.venv_python(str(d / '.venv'))
    Path(vp).parent.mkdir(parents=True, exist_ok=True)
    Path(vp).write_text('')
    monkeypatch.setattr(A, '_find_comfyui_pids', lambda: [])
    monkeypatch.setattr(A.psutil, 'net_connections', lambda **kw: [])
    # Pin the card table. The start route asks what the picked index actually
    # is (an index with no accelerator behind it means CPU mode), and an
    # unpinned get_gpu_info shells out to rocm-smi/nvidia-smi — which this
    # file's fake Popen would capture as if it were the ComfyUI launch, and the
    # result would depend on the machine running the tests.
    monkeypatch.setattr(A, 'get_gpu_info', lambda: [
        {'index': 0, 'name': 'Radeon RX 9070', 'vendor': 'amd',
         'memory_total': 34359738368, 'memory_unknown': False},
        {'index': 1, 'name': 'Radeon RX 7900', 'vendor': 'amd',
         'memory_total': 25769803776, 'memory_unknown': False}])
    monkeypatch.setattr(A.subprocess, 'Popen', _FakePopen)
    return d


def _post(client, d, gpu):
    return client.post('/api/comfyui/start', json={'gpu': gpu, 'dir': str(d)})


def test_single_index_unchanged(tmp_path, monkeypatch):
    d = _prep(tmp_path, monkeypatch)
    with A.app.test_client() as c:
        r = _post(c, d, 1)
        assert r.status_code == 200 and r.get_json()['gpu'] == 1
    cmd, kw = _FakePopen.launched[0]
    assert kw['env']['HIP_VISIBLE_DEVICES'] == '1'
    assert kw['env']['CUDA_VISIBLE_DEVICES'] == '1'


def test_both_cards_visible(tmp_path, monkeypatch):
    d = _prep(tmp_path, monkeypatch)
    with A.app.test_client() as c:
        r = _post(c, d, [1, 0])          # unsorted on purpose
        j = r.get_json()
        assert r.status_code == 200 and j['gpu'] == [0, 1] and j['success']
        assert '0+1' in j['message']
    cmd, kw = _FakePopen.launched[0]
    assert kw['env']['HIP_VISIBLE_DEVICES'] == '0,1'
    assert kw['env']['CUDA_VISIBLE_DEVICES'] == '0,1'
    # ComfyUI core has no --multi-gpu: passing one would crash argparse.
    assert not any('multi-gpu' in str(a) for a in cmd)


def test_bad_values_rejected(tmp_path, monkeypatch):
    d = _prep(tmp_path, monkeypatch)
    with A.app.test_client() as c:
        for bad in ('0', -1, True, [0, 'x'], [0, -2]):
            r = _post(c, d, bad)
            assert r.status_code == 400, bad
    assert _FakePopen.launched == []


def _prep_no_cards(tmp_path, monkeypatch):
    """The same install on a box that reports no cards at all — a Windows
    guest whose only video device is the Microsoft Basic Display Adapter. The
    picker has no index to offer, so no request can name one."""
    d = _prep(tmp_path, monkeypatch)
    monkeypatch.setattr(A, 'get_gpu_info', lambda: [])
    return d


def test_no_cards_still_starts_on_cpu(tmp_path, monkeypatch):
    """Omitted key, null and [] are one request — 'no card' — and all three
    must launch on CPU. They used to be a 400, which left a GPU-less install
    with no way to start at all: the escape hatch below the gate could never
    run because the gate rejected the request first."""
    d = _prep_no_cards(tmp_path, monkeypatch)
    with A.app.test_client() as c:
        for body in ({'dir': str(d)}, {'gpu': None, 'dir': str(d)},
                     {'gpu': [], 'dir': str(d)}):
            r = c.post('/api/comfyui/start', json=body)
            j = r.get_json()
            assert r.status_code == 200, (body, j)
            assert j['gpu'] is None and 'CPU' in j['message'], (body, j)
    assert len(_FakePopen.launched) == 3
    for cmd, kw in _FakePopen.launched:
        assert '--cpu' in cmd, cmd
        assert kw['env']['HIP_VISIBLE_DEVICES'] == ''
        assert kw['env']['CUDA_VISIBLE_DEVICES'] == ''
