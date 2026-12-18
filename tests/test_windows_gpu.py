"""The Windows GPU path: the names are trustworthy, the sizes mostly are not.

`get_gpu_info()` had no Windows branch at all: on an AMD desktop it returned [],
which left the GPU widget blank, gave the ComfyUI picker no options, and made the
VRAM budget map empty so the pre-start fit checks were silently skipped. The WMI
fallback fixes the naming half. It does NOT invent the sizing half:
Win32_VideoController.AdapterRAM is a 32-bit field that saturates at 4 GiB, which
is below every card this manager runs a model on, so an over-the-cap reading is
treated as "no reading".
"""
import json

import pytest

import app
import platform_compat as pc


class _Res:
    def __init__(self, rc, out):
        self.returncode, self.stdout = rc, out


def _fake_ps(rows):
    return lambda command, timeout=30: _Res(0, json.dumps(rows))


def test_a_card_bigger_than_4_gb_is_not_reported_as_4_gb(monkeypatch):
    """WMI's AdapterRAM saturates at 0xFFFFFFFF; calling that "4096 MB" would put
    a 24 GB card's models into a 4 GB budget."""
    monkeypatch.setattr(pc, 'powershell', _fake_ps(
        [{'Name': 'AMD Radeon RX 7900 XTX', 'AdapterRAM': 4294967295}]))
    gpus = app._gpu_windows_uncached()
    assert len(gpus) == 1
    assert '7900' in gpus[0]['name'] and gpus[0]['vendor'] == 'amd'
    assert gpus[0]['memory_unknown'] is True
    assert gpus[0]['memory_total'] == 0.0


def test_a_reading_under_the_cap_is_believed(monkeypatch):
    monkeypatch.setattr(pc, 'powershell', _fake_ps(
        [{'Name': 'NVIDIA GeForce GTX 1060', 'AdapterRAM': 6442450944}]))
    gpus = app._gpu_windows_uncached()
    assert gpus[0]['vendor'] == 'nvidia'
    assert gpus[0]['memory_unknown'] is False
    assert gpus[0]['memory_total'] == pytest.approx(6144.0)


def test_one_physical_card_listed_twice_appears_once(monkeypatch):
    """A desktop reports the render driver next to the real card; two picker
    entries for one GPU invite a GPU-pin mistake."""
    monkeypatch.setattr(pc, 'powershell', _fake_ps(
        [{'Name': 'AMD Radeon RX 7600', 'AdapterRAM': 8589934592},
         {'Name': 'AMD Radeon RX 7600', 'AdapterRAM': 8589934592}]))
    assert len(app._gpu_windows_uncached()) == 1


def test_a_single_card_is_not_a_json_object(monkeypatch):
    """ConvertTo-Json emits an object, not a one-element array, when there is one
    adapter — the shape most Windows boxes actually return."""
    monkeypatch.setattr(pc, 'powershell', _fake_ps(
        {'Name': 'AMD Radeon RX 7600', 'AdapterRAM': None}))
    gpus = app._gpu_windows_uncached()
    assert len(gpus) == 1 and gpus[0]['vendor'] == 'amd'


def test_wmi_failure_is_not_a_crash(monkeypatch):
    monkeypatch.setattr(pc, 'powershell', lambda command, timeout=30: _Res(1, ''))
    assert app._gpu_windows_uncached() == []
    monkeypatch.setattr(pc, 'powershell', lambda command, timeout=30: _Res(0, 'not json'))
    assert app._gpu_windows_uncached() == []


def test_windows_falls_back_to_wmi_when_the_vendor_tools_are_absent(monkeypatch):
    """No sysfs, no rocm-smi, no nvidia-smi: the cards still have to show up."""
    monkeypatch.setattr(pc, 'IS_WINDOWS', True)
    monkeypatch.setattr(app, '_gpu_amd_sysfs', lambda: [])
    monkeypatch.setattr(app, '_gpu_metrics_rocm', lambda: {})
    monkeypatch.setattr(app, '_nvidia_csv', lambda fields: None)
    monkeypatch.setattr(app, '_gpu_windows', lambda: [{'index': 0, 'name': 'AMD GPU 0'}])
    assert app.get_gpu_info() == [{'index': 0, 'name': 'AMD GPU 0'}]


def test_an_unmeasurable_card_is_left_out_of_the_vram_budget(monkeypatch):
    """0 bytes free would refuse to start anything; absence means the check
    cannot run here, which is what the callers already handle."""
    monkeypatch.setattr(app, 'get_gpu_info', lambda: [
        {'index': 0, 'memory_total': 0, 'memory_used': 0, 'memory_unknown': True}])
    assert app._gpu_free_gb() == {}


def test_a_measurable_card_still_is_in_the_budget(monkeypatch):
    monkeypatch.setattr(app, 'get_gpu_info', lambda: [
        {'index': 0, 'memory_total': 12288, 'memory_used': 2048}])
    assert app._gpu_free_gb() == {0: pytest.approx(10.0)}
