"""Diagnostics bundle Windows parity (found by fetching the bundle on the VM guest).

0.5.626 on the Windows guest returned a bundle that was silently hollow:
  * config/generated-scripts.txt was "(none)" even though the card's start/stop
    scripts are there — loaders/base.py names them .ps1 on Windows and the
    bundle globbed only *.sh;
  * no system/meminfo.txt at all (/proc only, and the miss was swallowed);
  * meta.json's per-service summary was three nulls, because a generated card
    carries 'loader'/'default_params', not 'kind'/'state'/'port'.
A report built from that bundle tells the maintainer nothing useful.
"""
import io
import json
import zipfile

from app import app as flask_app

import app as appmod


def _bundle(client):
    r = client.get('/api/diagnostics/bundle')
    assert r.status_code == 200, r.status_code
    zf = zipfile.ZipFile(io.BytesIO(r.data))
    return {n: zf.read(n).decode('utf-8', 'replace') for n in zf.namelist()}


def _quiet_env(monkeypatch, tmp_path=None):
    """No real cards probed, and optionally a fake repo dir for the script glob."""
    monkeypatch.setattr(appmod, 'SERVICES', {})
    if tmp_path is not None:
        monkeypatch.setattr(appmod, 'REPO_DIR', tmp_path)


def test_generated_ps1_scripts_reach_the_bundle(monkeypatch, tmp_path):
    gen = tmp_path / 'scripts' / 'generated'
    gen.mkdir(parents=True)
    (gen / 'mgr_llama_start.ps1').write_text('start-process llama-server\n')
    (gen / 'mgr_llama_stop.ps1').write_text('stop the card\n')
    # Key material and pid files must stay out of anything a user attaches.
    (gen / 'mgr_llama.key').write_text('PRIVATE-KEY-MATERIAL\n')
    (gen / 'mgr_llama.pid').write_text('4242\n')
    _quiet_env(monkeypatch, tmp_path)

    scripts = _bundle(flask_app.test_client())['config/generated-scripts.txt']
    assert 'mgr_llama_start.ps1' in scripts
    assert 'start-process llama-server' in scripts
    assert 'PRIVATE-KEY-MATERIAL' not in scripts
    assert 'generated scripts unreadable' not in scripts
    assert scripts.strip() != '(none)'


def test_meminfo_falls_back_to_psutil_without_proc(tmp_path):
    # Windows has no /proc; the psutil fallback is what keeps RAM numbers in the
    # report. Point the proc path at a missing file to take that branch anywhere.
    text = appmod._diag_memory_text(proc_path=str(tmp_path / 'no-proc'))
    assert text and 'total=' in text and 'available=' in text and 'GiB' in text
    assert 'used_percent=' in text


def test_meminfo_prefers_proc_when_it_exists(tmp_path):
    fake = tmp_path / 'meminfo'
    fake.write_text('MemTotal: 32000 kB\nMemFree: 1000 kB\n'
                    'MemAvailable: 20000 kB\nBuffers: 1 kB\nCached: 2 kB\nEXTRA: 3\n')
    text = appmod._diag_memory_text(proc_path=str(fake))
    assert text.startswith('MemTotal:')
    assert 'EXTRA' not in text           # still the 5-line head, as before
    assert 'total=' not in text          # did not fall through to psutil


def test_bundle_carries_a_meminfo_member(monkeypatch):
    _quiet_env(monkeypatch)
    body = _bundle(flask_app.test_client())
    assert body['system/meminfo.txt'].strip()


def test_meta_service_summary_reports_the_real_card_shape(monkeypatch):
    monkeypatch.setattr(appmod, 'SERVICES', {
        'card_x': {'name': 'X (llama.cpp)', 'loader': 'llama_cpp',
                   'default_params': {'port': 8010}, 'model': 'm.gguf'}})
    monkeypatch.setattr(appmod, 'check_service_status',
                        lambda key: {'status': 'running', 'pid': 4321})

    meta = json.loads(_bundle(flask_app.test_client())['meta.json'])
    card = meta['services']['card_x']
    assert card['loader'] == 'llama_cpp'
    assert card['port'] == 8010
    assert card['status'] == 'running'
    assert card['pid'] == 4321
    # Which interpreter actually owns the port (uv venvs trampoline to base Python)
    assert meta['executable'] and meta['prefix']
