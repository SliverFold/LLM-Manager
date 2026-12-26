"""Phase C: LLM_MANAGER_RUST_SHIM picks a BINARY, it never picks silence.

_ensure_shim is the shim's supervisor: it spawns the shim detached, reaps
stale holders by PORT, restarts it when cards change, and re-adopts a shim the
pidfile lost. crates/manager-shim is the same process with a different argv,
so the swap must live in the launch decision and change nothing else. Four
rules this file pins:

  * default (flag unset)            -> shim.py, exactly as before
  * flag resolves to a binary       -> `manager shim` with the SAME CLI
  * flag set but binary not present -> fall back to shim.py (cards keep
                                       their numbers, loudly logged)
  * flag = 'external'               -> launcher owns it: we write the targets
                                       file and never touch the ports

plus: the port reaper has to recognise BOTH shims and must never match the
Rust shell — `manager shell` owns the dashboard port, and killing it takes the
UI down.
"""
import json
import os
import socket
import subprocess
import time
import urllib.request

import pytest

import app as appmod

RUST_BIN = appmod.REPO_DIR / 'target' / 'release' / 'manager'


@pytest.fixture
def clean_env(monkeypatch):
    for var in ('LLM_MANAGER_RUST_SHIM', 'MANAGER_BIN', 'LLM_MANAGER_STATE_DIR'):
        monkeypatch.delenv(var, raising=False)


def _fake_bin(tmp_path, name='manager'):
    p = tmp_path / name
    p.write_text('#!/bin/sh\nexit 0\n')
    p.chmod(0o755)
    return str(p)


def _argv(tmp_path):
    return appmod._shim_spawn_argv(tmp_path / 'shim_config.json', tmp_path / 'shim.pid')


def test_default_launches_the_python_shim(clean_env, tmp_path):
    assert appmod._rust_shim_mode() == ('off', None)
    argv = _argv(tmp_path)
    assert argv[0] == appmod.sys.executable
    assert argv[1].endswith('shim.py')


def test_flag_via_manager_bin_env(clean_env, monkeypatch, tmp_path):
    binary = _fake_bin(tmp_path)
    monkeypatch.setenv('LLM_MANAGER_RUST_SHIM', '1')
    monkeypatch.setenv('MANAGER_BIN', binary)
    assert appmod._rust_shim_mode() == ('binary', binary)
    argv = _argv(tmp_path)
    assert argv[0] == binary
    assert argv[1] == 'shim'
    # Same flags shim.py takes, so shim_selftest's parity proof covers both.
    for flag in ('--config', '--admin', '--pidfile'):
        assert flag in argv
    assert str(appmod.SHIM_ADMIN_PORT) in argv


def test_flag_may_name_the_binary_directly(clean_env, monkeypatch, tmp_path):
    binary = _fake_bin(tmp_path)
    monkeypatch.setenv('LLM_MANAGER_RUST_SHIM', binary)
    assert appmod._rust_shim_mode() == ('binary', binary)
    assert _argv(tmp_path)[1] == 'shim'


def test_missing_binary_falls_back_instead_of_going_dark(clean_env, monkeypatch, tmp_path):
    monkeypatch.setenv('LLM_MANAGER_RUST_SHIM', str(tmp_path / 'nope'))
    mode, val = appmod._rust_shim_mode()
    assert mode == 'missing'
    assert val.endswith('nope')
    argv = _argv(tmp_path)
    assert argv[1].endswith('shim.py'), 'metrics must not silently disappear'


def test_flag_one_without_a_binary_anywhere_falls_back(clean_env, monkeypatch, tmp_path):
    """A dev checkout usually DOES have target/release/manager, so the search
    itself is pinned shut and only the miss is exercised."""
    monkeypatch.setenv('LLM_MANAGER_RUST_SHIM', '1')
    monkeypatch.setattr(appmod, '_rust_shim_candidates',
                        lambda: [str(tmp_path / 'nowhere'), None])
    mode, val = appmod._rust_shim_mode()
    assert mode == 'missing' and val is None
    assert _argv(tmp_path)[1].endswith('shim.py'), 'metrics must not silently disappear'


def test_external_mode_leaves_the_ports_alone(clean_env, monkeypatch):
    monkeypatch.setenv('LLM_MANAGER_RUST_SHIM', 'external')
    assert appmod._rust_shim_mode() == ('external', None)


def test_candidates_cover_every_packaging_shape(clean_env, monkeypatch, tmp_path):
    """AppImage payload, installed tree, dev checkout — the flag has to find
    the binary in all three without being told where it is."""
    monkeypatch.setenv('LLM_MANAGER_STATE_DIR', str(tmp_path))
    paths = [str(p) for p in appmod._rust_shim_candidates()]
    # The candidate list is built with the platform's executable name; a
    # test that hardcodes the Unix spelling is only testing Linux.
    exe = 'manager.exe' if os.name == 'nt' else 'manager'
    assert str(tmp_path / 'runtime' / 'manager' / exe) in paths
    assert str(appmod.REPO_DIR / 'target' / 'release' / exe) in paths


# --- the reaper's identity test ----------------------------------------------

@pytest.mark.parametrize('cmd,expected', [
    (['/usr/bin/python3', '/app/shim.py', '--config', 'c'], True),
    (['python', 'shim.py'], True),
    (['/home/j/.local/share/llm-manager/runtime/manager/manager', 'shim', '--admin', '9010'], True),
    (['manager.exe', 'shim', '--config', 'c'], True),
    (['/repo/target/release/manager-shim', '--config', 'c'], True),
    # The shell owns the dashboard port: never a shim.
    (['/home/j/.local/share/llm-manager/runtime/manager/manager', 'shell'], False),
    (['manager.exe', 'shell'], False),
    (['/repo/target/release/manager-window', '--url', 'http://127.0.0.1:3000/'], False),
    # Engines own their own ports.
    (['/usr/bin/python3', '-m', 'vllm', 'serve'], False),
    (['llama-server', '--port', '45987'], False),
    (['node', 'server.js'], False),
])
def test_reaper_identity(cmd, expected):
    assert appmod._is_shim_cmdline(cmd) is expected


# --- the same supervision, on the real binary --------------------------------

def _free_port():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.mark.skipif(not RUST_BIN.exists(), reason='cargo build --release -p manager first')
def test_rust_shim_spawns_survives_and_answers_stats(clean_env, monkeypatch, tmp_path):
    """End to end through the real launch path: same config file, same admin
    port, same /stats keys, same pidfile the supervisor re-adopts from."""
    monkeypatch.setenv('LLM_MANAGER_RUST_SHIM', '1')
    monkeypatch.setenv('MANAGER_BIN', str(RUST_BIN))
    public, admin = _free_port(), _free_port()
    # The admin port comes from the module constant; move it off the real one
    # (9010) so this test can never touch the shim the live Manager owns.
    monkeypatch.setattr(appmod, 'SHIM_ADMIN_PORT', admin)
    cfg = tmp_path / 'shim_config.json'
    cfg.write_text(json.dumps([{'key': 'swap_test', 'public_port': public,
                                'upstream_host': '127.0.0.1',
                                'upstream_port': _free_port()}]))
    pidfile = tmp_path / 'shim.pid'
    argv = appmod._shim_spawn_argv(cfg, pidfile)
    assert argv[0] == str(RUST_BIN)

    env = dict(os.environ, LLM_MANAGER_RUST_SHIM=str(RUST_BIN))
    proc = subprocess.Popen(argv[:1] + argv[1:], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        stats = None
        for _ in range(40):
            try:
                with urllib.request.urlopen(f'http://127.0.0.1:{admin}/stats',
                                            timeout=1.0) as r:
                    stats = json.loads(r.read().decode())
                break
            except Exception:
                time.sleep(0.25)
        assert stats and 'swap_test' in stats, f'no /stats from {argv}'
        # Not just "an argv that names the binary" — the RUNNING process is it.
        assert os.readlink(f'/proc/{proc.pid}/exe') == str(RUST_BIN)
        entry = stats['swap_test']
        assert entry['shim']['public_port'] == public
        assert set(entry['sources']) == {'cache', 'queue', 'throughput'}

        # The supervisor finds the holder by PORT and recognises it.
        holders = appmod._port_holder_pids(admin)
        assert proc.pid in holders
        cmd = appmod.psutil.Process(proc.pid).cmdline()
        assert appmod._is_shim_cmdline(cmd), f'{cmd} would never be reaped'

        # And it maintains the pidfile, which is how Stop/restart find it.
        assert pidfile.exists() and pidfile.read_text().strip() == str(proc.pid)
    finally:
        proc.terminate()
        proc.wait(timeout=10)
    assert not appmod._port_listening(admin), 'ports must not outlive the shim'
