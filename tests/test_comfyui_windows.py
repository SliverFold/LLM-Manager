"""ComfyUI must start with ITS OWN interpreter on Windows (0.5.603).

Reproduced on a Windows guest: the install job succeeded (torch 2.16.0+cpu),
/api/comfyui/start reported a pid, and the server died at once —
'ModuleNotFoundError: No module named PIL' — although the checkout's venv had
Pillow. Cause: the launch used the CONSTANT RELATIVE program entry
'.venv/Scripts/python.exe' with cwd=<checkout>. POSIX forks and chdirs before
exec, so a relative entry resolves against the child's cwd; Windows has no
fork, so CreateProcess resolved it against the CALLER's cwd — the Manager's
install dir, which has its own .venv. ComfyUI was therefore started by the
Manager's interpreter.

Nothing real is launched: Popen is captured.
"""
import os
import shutil
from pathlib import Path

import app as A


class _FakePopen:
    launched = []

    def __init__(self, cmd, **kw):
        _FakePopen.launched.append((cmd, kw))
        self.pid = 99998


def _checkout(tmp_path, monkeypatch, name='ComfyUI-plain'):
    """A fake checkout inside HOME/USERPROFILE (the start route contains the
    checkout to home + /data,/mnt,/media), with a venv interpreter present.
    get_gpu_info is pinned (index 0 = a real AMD card) so the route neither
    shells out to rocm-smi nor depends on the test machine; the CPU-mode tests
    override it."""
    _FakePopen.launched = []
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('USERPROFILE', str(tmp_path))
    d = tmp_path / name
    d.mkdir()
    (d / 'main.py').write_text('')
    vp = A.pc.venv_python(str(d / '.venv'))
    Path(vp).parent.mkdir(parents=True, exist_ok=True)
    Path(vp).write_text('')
    monkeypatch.setattr(A, '_find_comfyui_pids', lambda: [])
    monkeypatch.setattr(A.psutil, 'net_connections', lambda **kw: [])
    monkeypatch.setattr(A, 'get_gpu_info', lambda: [
        {'index': 0, 'name': 'Radeon RX 9070', 'vendor': 'amd',
         'memory_total': 34359738368, 'memory_unknown': False}])
    monkeypatch.setattr(A.subprocess, 'Popen', _FakePopen)
    return d


def _comfy_launch():
    """The captured ComfyUI launch, ignoring any other Popen chatter."""
    for cmd, kw in _FakePopen.launched:
        if cmd[1:4] == ['-s', '-u', 'main.py']:
            return cmd, kw
    raise AssertionError(f'no ComfyUI launch captured: {_FakePopen.launched!r}')


def test_program_entry_is_absolute(tmp_path, monkeypatch):
    """The launched interpreter is an absolute path inside the checkout, on
    every platform — not the relative entry CreateProcess resolves wrongly."""
    d = _checkout(tmp_path, monkeypatch)
    with A.app.test_client() as c:
        r = c.post('/api/comfyui/start', json={'gpu': 0, 'dir': str(d)})
        assert r.status_code == 200, r.get_json()
    cmd, kw = _comfy_launch()
    prog = cmd[0]
    assert os.path.isabs(prog), prog
    expected = os.path.realpath(A.pc.venv_python(str(d / '.venv')))
    assert os.path.realpath(prog) == expected
    # cwd is still the checkout (main.py + relative flags depend on it)
    assert os.path.realpath(kw['cwd']) == os.path.realpath(str(d))
    assert cmd[1:4] == ['-s', '-u', 'main.py']


def test_venv_outside_checkout_refused(tmp_path, monkeypatch):
    """A .venv that resolves outside the checkout is not launched — the
    containment the old constant-relative argv gave for free is kept."""
    if os.name == 'nt':
        import pytest
        pytest.skip('symlink creation needs privilege on Windows')
    d = _checkout(tmp_path, monkeypatch)
    outside = tmp_path / 'elsewhere' / 'bin'
    outside.mkdir(parents=True)
    (outside / 'python').write_text('')
    link = d / '.venv'
    shutil.rmtree(link)
    link.symlink_to(outside.parent, target_is_directory=True)
    # The route's own venv gate must still see an interpreter through the link.
    assert Path(A.pc.venv_python(str(d / '.venv'))).exists()
    with A.app.test_client() as c:
        r = c.post('/api/comfyui/start', json={'gpu': 0, 'dir': str(d)})
        assert r.status_code == 400, r.get_json()
        assert 'inside the checkout' in r.get_json()['message']
    assert _FakePopen.launched == []


def test_basic_display_adapter_index_gets_cpu_mode(tmp_path, monkeypatch):
    """ComfyUI's device state defaults to GPU and only --cpu leaves it; on a box
    whose only video device is the Microsoft Basic Display Adapter the picked
    index exists for the picker but torch sees zero devices, so the launch dies
    at import with 'Torch not compiled with CUDA enabled'. Such an index must
    launch with --cpu."""
    d = _checkout(tmp_path, monkeypatch)
    monkeypatch.setattr(A, 'get_gpu_info', lambda: [
        {'index': 0, 'name': 'Microsoft Basic Display Adapter', 'vendor': 'other',
         'memory_total': 0, 'memory_unknown': True, 'driver': ''}])
    with A.app.test_client() as c:
        r = c.post('/api/comfyui/start', json={'gpu': 0, 'dir': str(d)})
        assert r.status_code == 200, r.get_json()
    assert '--cpu' in _comfy_launch()[0]
    assert 'CPU' in r.get_json()['message']


def test_no_cards_at_all_gets_cpu_mode(tmp_path, monkeypatch):
    """A machine with no video controller (get_gpu_info -> []) is CPU too — the
    same crash on a GPU-less Linux box."""
    d = _checkout(tmp_path, monkeypatch)
    monkeypatch.setattr(A, 'get_gpu_info', lambda: [])
    with A.app.test_client() as c:
        r = c.post('/api/comfyui/start', json={'gpu': 0, 'dir': str(d)})
        assert r.status_code == 200, r.get_json()
    assert '--cpu' in _comfy_launch()[0]


def test_real_accelerator_index_is_not_cpu(tmp_path, monkeypatch):
    """The CPU path is chosen by what the index actually is, not by the OS: an
    AMD/NVIDIA index keeps the device pinning with no --cpu."""
    d = _checkout(tmp_path, monkeypatch)
    monkeypatch.setattr(A, 'get_gpu_info', lambda: [
        {'index': 0, 'name': 'Radeon RX 9070', 'vendor': 'amd',
         'memory_total': 34359738368, 'memory_unknown': False, 'driver': 'amdgpu'}])
    with A.app.test_client() as c:
        r = c.post('/api/comfyui/start', json={'gpu': 0, 'dir': str(d)})
        assert r.status_code == 200, r.get_json()
    cmd, kw = _comfy_launch()
    assert '--cpu' not in cmd
    assert kw['env']['HIP_VISIBLE_DEVICES'] == '0'
    assert 'GPU 0' in r.get_json()['message']


def test_stop_takes_the_venv_redirector_child(monkeypatch):
    """On Windows the pid we launch (.venv\\Scripts\\python.exe) is a redirector:
    it re-execs the base interpreter as a CHILD, and that child owns port 8188
    with no ComfyUI path in its argv, so the cmdline matcher cannot see it. Stop
    must take the tree — children first — or it answers 'killed' while the
    server keeps listening."""
    terminated, killed = [], []

    class _Proc:
        def __init__(self, pid):
            self.pid = pid

        def children(self, recursive=False):
            return [_Proc(2002)] if self.pid == 2001 else []

        def terminate(self):
            terminated.append(self.pid)

        def status(self):
            return 'running'

        def kill(self):
            killed.append(self.pid)

    monkeypatch.setattr(A, '_find_comfyui_pids', lambda: [2001])
    monkeypatch.setattr(A.psutil, 'Process', _Proc)
    monkeypatch.setattr(A.time, 'sleep', lambda s: None)
    with A.app.test_client() as c:
        body = c.post('/api/comfyui/stop').get_json()
    assert body['ok'] is True
    assert body['killed'] == [2001, 2002]
    assert terminated == [2002, 2001]
    assert killed == [2002, 2001]


def test_matcher_accepts_absolute_and_old_relative_spellings():
    """The stop/status matcher still recognises our launches — the absolute
    spelling (any dir name, either OS) and the pre-fix relative one — and does
    not turn every python+main.py into ComfyUI."""
    yes = [
        '/home/j/ComfyUI-plain/.venv/bin/python -s -u main.py --port 8188',
        # dir name without 'comfy' anywhere: only the venv tell identifies it
        '/home/j/Plain/.venv/bin/python -s -u main.py --port 8188',
        'C:\\Users\\mgr\\Plain\\.venv\\Scripts\\python.exe -s -u main.py --port 8188',
        '.venv/bin/python -s -u main.py --port 8188',
        '.venv\\Scripts\\python.exe -s -u main.py --port 8188',
    ]
    no = [
        '/usr/bin/python3 -m http.server',
        '/home/j/Plain/.venv/bin/python -c evil()',
        'C:\\Manager\\.venv\\Scripts\\python.exe app.py',
        '',
    ]
    for cmd in yes:
        assert A._comfyui_cmdline_match(cmd), cmd
    for cmd in no:
        assert not A._comfyui_cmdline_match(cmd), cmd


def test_is_venv_python_helper():
    assert A._is_venv_python('/x/.venv/bin/python')
    assert A._is_venv_python('C:\\x\\.venv\\Scripts\\python.exe')
    assert A._is_venv_python('.venv/bin/python')
    assert not A._is_venv_python('/usr/bin/python3')
    assert not A._is_venv_python('/x/.venv/bin/anything-else')
    assert not A._is_venv_python('/x/.venvrc/bin/python')
