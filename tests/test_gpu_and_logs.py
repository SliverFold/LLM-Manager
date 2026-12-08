#!/usr/bin/env python3
"""GPU parsing + log-tail helpers (stdlib only — no pytest needed).

Covers the three things the fork anddom03/LLM-Manager surfaced while porting
the manager to Windows, all of which were real bugs on Linux/NVIDIA too:

  1. nvidia-smi refuses the WHOLE --query-gpu string when one field is
     unsupported (their driver rejected 'clocks.graphics'), which used to leave
     /api/gpu empty. Must retry with the optional columns dropped.
  2. Every NVIDIA card silently used the hardcoded 16 GB VRAM default, so a
     12 GB RTX 4080 got 4 GB of phantom headroom in every fit estimate.
  3. Log tails were produced by shelling out to `tail` — absent on Windows, and
     a spawned process per log poll. tail_file() must match real tail exactly.

Run: python3 tests/test_gpu_and_logs.py
"""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import app  # noqa: E402  (module-level only: Flask app + routes, no threads)
from loaders.base import tail_file, TAIL_MAX_BYTES  # noqa: E402

FAILS = []


def check(name, ok, detail=''):
    print(f"  {'ok  ' if ok else 'FAIL'} {name}{'' if ok else ' — ' + detail}")
    if not ok:
        FAILS.append(name)


# --------------------------------------------------------------------------
# 1. tail_file vs real tail
# --------------------------------------------------------------------------
def test_tail_file(tmp):
    print('tail_file:')
    path = os.path.join(tmp, 'service.log')

    # normal multi-line log: must equal `tail -n 40` byte for byte
    lines = [f'line {i} of the log\n' for i in range(1, 5001)]
    with open(path, 'w') as f:
        f.writelines(lines)
    got = tail_file(path, 40)
    check('last 40 lines exact', got == ''.join(lines[-40:]), repr(got[:80]))
    if os.path.exists('/usr/bin/tail'):
        real = subprocess.run(['tail', '-n', '40', path], capture_output=True, text=True).stdout
        check('matches /usr/bin/tail byte for byte', got == real)

    # fewer lines in the file than requested
    check('file shorter than requested', tail_file(path, 100000) == ''.join(lines) or
          len(tail_file(path, 100000).splitlines()) == 5000)

    # no trailing newline
    with open(path, 'w') as f:
        f.write('a\nb\nc')
    check('no trailing newline', tail_file(path, 2) == 'b\nc')

    # progress-bar log: 4 MB with no newlines at all must stay bounded
    with open(path, 'w') as f:
        for i in range(200000):
            f.write(f'\rprogress {i}% ' + 'x' * 10)
    got = tail_file(path, 200)
    check('no-newline log stays bounded', len(got.encode()) <= TAIL_MAX_BYTES + 64,
          f'{len(got)} chars')

    # unreadable / missing
    check('missing file returns empty', tail_file(os.path.join(tmp, 'nope.log'), 50) == '')

    # a 500 MB-scale file must not be read: the seek-back path is O(lines)
    big = os.path.join(tmp, 'big.log')
    with open(big, 'wb') as f:
        f.write(b'x' * (64 * 1024 * 1024) + b'\n')
        for i in range(2000):
            f.write(f'tail line {i}\n'.encode())
    got = tail_file(big, 5)
    check('huge file: correct tail', got == ''.join(f'tail line {i}\n' for i in range(1995, 2000)),
          repr(got[:60]))


# --------------------------------------------------------------------------
# 2. nvidia-smi field-set retry
# --------------------------------------------------------------------------
NVIDIA_STUB = """#!/bin/sh
# Simulates the Windows driver anddom03 hit: refuses any query containing the
# optional columns, answers the reduced query with 6 columns. Pure shell —
# the test strips PATH, so no sed/awk here.
q=${1#--query-gpu=}
case "$q" in
  *clocks*|*power.limit*)
    echo "unrecognized to field 'clocks.graphics'" >&2
    exit 1
    ;;
esac
echo "0, NVIDIA GeForce RTX 4080, 37, 8192, 12288, 54"
"""


def test_nvidia_retry(tmp):
    print('nvidia-smi retry:')
    bindir = os.path.join(tmp, 'bin')
    os.makedirs(bindir, exist_ok=True)
    stub = os.path.join(bindir, 'nvidia-smi')
    with open(stub, 'w') as f:
        f.write(NVIDIA_STUB)
    os.chmod(stub, 0o755)
    old_path = os.environ.get('PATH', '')
    os.environ['PATH'] = bindir  # nothing else on PATH: no rocm-smi here either

    try:
        check('full field set refused', app._nvidia_csv(app._NV_FIELDS) is None)
        rows = app._nvidia_csv(app._NV_FIELDS_MIN)
        check('reduced field set answers', bool(rows) and len(rows[0].split(',')) == 6, str(rows))

        # Force the NVIDIA branch of get_gpu_info on an AMD box.
        sysfs, rocm = app._gpu_amd_sysfs, app._gpu_metrics_rocm
        app._gpu_amd_sysfs = lambda: []
        app._gpu_metrics_rocm = lambda: {}
        try:
            gpus = app.get_gpu_info()
        finally:
            app._gpu_amd_sysfs, app._gpu_metrics_rocm = sysfs, rocm
        g = gpus[0] if gpus else {}
        check('card still reported with partial metrics', g.get('vendor') == 'nvidia'
              and g.get('memory_total') == 12288 and g.get('temperature') == 54, repr(g))
        check('missing columns are 0, not a crash',
              g.get('power_limit') == 0 and g.get('clock_mhz') == 0, repr(g))
    finally:
        os.environ['PATH'] = old_path


def test_nv_num():
    print('_nv_num:')
    row = ['0', 'RTX 4080', '37', '8192', '12288']
    check('out-of-range column -> 0', app._nv_num(row, 9) == 0.0)
    check('bracketed value -> 0', app._nv_num(['1', '[N/A]'], 1) == 0.0)
    check('[Not Supported] -> 0', app._nv_num(['1', '[Not Supported]'], 1) == 0.0)
    check('number parses', app._nv_num(['1', '42.5'], 1) == 42.5)


# --------------------------------------------------------------------------
# 3. NVIDIA VRAM total (no hardcoded 16 GB)
# --------------------------------------------------------------------------
def test_vram_total():
    print('VRAM total:')
    saved_gb, saved_ts = dict(app._VRAM_TOTALS_GB), dict(app._VRAM_TOTALS_TS)
    info, old_path = app.get_gpu_info, os.environ.get('PATH', '')
    app._VRAM_TOTALS_GB.clear()
    app._VRAM_TOTALS_TS.clear()
    app.get_gpu_info = lambda: [{'index': 0, 'vendor': 'nvidia',
                                 'memory_total': 12288}]  # MiB => 12 GiB
    empty_bin = os.path.join(os.path.dirname(os.path.abspath(__file__)), '.empty-bin')
    os.makedirs(empty_bin, exist_ok=True)
    os.environ['PATH'] = empty_bin  # no rocm-smi: an NVIDIA box
    try:
        got = app._get_gpu_vram_gb(0)
        check('RTX 4080 reports 12 GB, not the 16 GB default', got == 12.0, str(got))
        check('cached', app._VRAM_TOTALS_GB.get(0) == 12.0)
    finally:
        os.environ['PATH'] = old_path
        app.get_gpu_info = info
        app._VRAM_TOTALS_GB.clear()
        app._VRAM_TOTALS_GB.update(saved_gb)
        app._VRAM_TOTALS_TS.clear()
        app._VRAM_TOTALS_TS.update(saved_ts)
        os.rmdir(empty_bin)


# --------------------------------------------------------------------------
# 4. log paths follow HOME, not os.getlogin()
# --------------------------------------------------------------------------
def test_log_paths():
    print('log paths:')
    saved_home = os.environ.get('HOME') or os.path.expanduser('~')
    old_getlogin = os.getlogin
    # A second instance / service without a controlling terminal cannot call
    # getlogin() at all; the loaders must not depend on it.
    def boom():
        raise OSError(25, 'Inappropriate ioctl for device')
    os.getlogin = boom
    os.environ['HOME'] = '/tmp/llm_mgr_fakehome'
    try:
        from loaders.ollama import OllamaLoader
        svc = OllamaLoader().build_service('probe_key', 'qwen3:8b', {})
        check('ollama log follows HOME, no getlogin() needed',
              svc['service'].get('log_file') == '/tmp/llm_mgr_fakehome/logs/ollama.log',
              str(svc['service'].get('log_file')))
    except OSError as e:
        check('ollama log follows HOME, no getlogin() needed', False, f'{e}')
    finally:
        os.getlogin = old_getlogin
        os.environ['HOME'] = saved_home


def main():
    import tempfile
    tmp = tempfile.mkdtemp(prefix='llm_mgr_tests_')
    test_tail_file(tmp)
    test_nv_num()
    test_nvidia_retry(tmp)
    test_vram_total()
    test_log_paths()
    print('FAIL' if FAILS else 'ALL PASS', f'({len(FAILS)} failed)')
    return 1 if FAILS else 0


if __name__ == '__main__':
    sys.exit(main())
