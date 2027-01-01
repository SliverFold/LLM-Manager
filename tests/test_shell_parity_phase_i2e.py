"""I.2e (launcher regen): the Unsloth Studio loader's build_service is shell-local.

Same harness as I.2a/b/c/d: oracle = real app.py start_service, shell =
regen.rs build_unsloth. HOME is a tmp home for both phases, so the studio
home probe (~/unsloth/studio/...), the log path (~/logs/unsloth_<key>.log)
and the generated scripts all land inside the snapshot. A stub `unsloth`
on PATH (first for both engines) replaces the real Studio CLI: it exits 0
without printing the UNSLOTH_START_* markers, so the launch succeeds and
neither engine's capture thread ever mutates the card.

Cards:
  * "i2e_basic"  -> plain model name, gpu_offload 'full' (-ngl 999),
    explicit context/parallel, perf_preset [] (no merged args).
  * "i2e_vllm"   -> 'org/repo:latest' model (inline variant suppresses the
    --gguf-variant flag even though gguf_variant is set), engine vllm,
    kv_cache_quant q8_0, gpu_offload 'cpu' (-ngl 0), parallel 9 clamped
    to 8, perf_preset 'fa-off' (string -> [x] bundle).

Safety: the start script begins with `pkill -TERM -f 'unsloth_studio/bin/
unsloth studio'`, which would tear down a LIVE Studio on this machine. The
test skips when such a process is running.

Run: .venv/bin/python -m pytest tests/test_shell_parity_phase_i2e.py
"""
import json
import os
import shutil
import socket
import subprocess
from pathlib import Path

import requests

sys_path = Path(__file__).resolve().parent
import sys
sys.path.insert(0, str(sys_path))
sys.path.insert(0, str(sys_path.parent))
from test_shell_parity_phase_g6 import FakeBackend, Shell  # noqa: E402
import platform_compat as pc  # noqa: E402

PROC_RX = "unsloth_studio/bin/unsloth studio"


def live_studio_running():
    try:
        out = subprocess.run(["pgrep", "-f", PROC_RX],
                             capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return True  # can't tell -> treat as unsafe
    pids = [int(p) for p in out.split() if p.strip().isdigit()]
    me = os.getpid()
    ppids = {me}
    try:
        ppid = os.getppid()
        ppids.add(ppid)
        # the bash wrapper pytest was launched from
        with open(f"/proc/{ppid}/stat") as fh:
            ppids.add(int(fh.read().rsplit(")", 1)[1].split()[1]))
    except Exception:
        pass
    return any(p not in ppids for p in pids)


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def build_tree(tmp_path):
    home = tmp_path / "home"
    (home / "unsloth").mkdir(parents=True)   # the script's `cd ~/unsloth`
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (cfg / "platform.json").write_text(json.dumps(
        {"generated_scripts_dir": str(scripts)}))
    stubbin = tmp_path / "stubbin"
    stubbin.mkdir()
    stub = stubbin / "unsloth"
    stub.write_text("#!/bin/bash\nexit 0\n")
    stub.chmod(0o755)
    return home, cfg, scripts, stubbin


def cards(ports, scripts):
    def seed(key):
        p = scripts / f"seed_{key}.sh"
        p.write_text("#!/bin/bash\necho seed\n")
        p.chmod(0o755)
        return str(p)
    return {
        "i2e_basic": {
            "name": "I2E basic", "loader": "unsloth",
            "model": "Qwen3-Test", "port": ports[0],
            "start_script": seed("i2e_basic"),
            "process_pattern": "i2e-gone-proc-zzz",
            "default_params": {
                "port": ports[0], "gpu_offload": "full",
                "context_length": 32768, "parallel": 2, "perf_preset": [],
            },
        },
        "i2e_vllm": {
            "name": "I2E vllm", "loader": "unsloth",
            "model": "qwen3/qwen3-test:latest", "port": ports[1],
            "start_script": seed("i2e_vllm"),
            "process_pattern": "i2e-gone-proc-zzz",
            "default_params": {
                "port": ports[1], "engine": "vllm", "gguf_variant": "Q4_K_M",
                "kv_cache_quant": "q8_0", "gpu_offload": "cpu",
                "parallel": 9, "perf_preset": "fa-off",
            },
        },
    }


def snapshot(cfg, scripts, bodies, home):
    return {
        "bodies": bodies,
        "services": (cfg / "services.json").read_bytes(),
        "scripts": {f.name: f.read_bytes() for f in sorted(scripts.glob("*"))
                    if not f.name.startswith("seed_")},
        "logs": {f.name: f.read_bytes()
                 for f in sorted((home / "logs").glob("*"))}
        if (home / "logs").exists() else {},
    }


def reset(cfg, home, tmp_path, c):
    (cfg / "services.json").write_text(json.dumps(c))
    for f in Path(cfg).glob("*.json.*"):
        f.unlink()
    for f in (tmp_path / "scripts").glob("*"):
        if not f.name.startswith("seed_"):
            f.unlink()
    shutil.rmtree(home / "logs", ignore_errors=True)


KEYS = ("i2e_basic", "i2e_vllm")


def _env(stubbin):
    return f"{stubbin}{os.pathsep}{os.environ['PATH']}"


def test_unsloth_regen_is_local_and_byte_exact(tmp_path):
    if pc.IS_WINDOWS:
        import pytest
        pytest.skip("launcher start is a cfg(unix) surface")
    import pytest
    if live_studio_running():
        pytest.skip("a live Unsloth Studio is running; the start script's "
                    "pkill would tear it down")
    from _pytest.monkeypatch import MonkeyPatch

    home, cfg, scripts, stubbin = build_tree(tmp_path)
    ports = [free_port(), free_port()]
    bodies_by_key = {k: {"gpus": [0]} for k in KEYS}

    # ---- oracle: real start_service on both Unsloth cards ----
    # NOTE: HOME must be patched BEFORE app/loaders are imported —
    # loaders/unsloth.py freezes STUDIO_HOME/STUDIO_BIN at import time,
    # unlike the call-time expansion the other loaders use.
    c = json.loads(json.dumps(cards(ports, scripts)))
    reset(cfg, home, tmp_path, c)
    bodies_o = []
    mp = MonkeyPatch()
    try:
        mp.setenv("HOME", str(home))
        mp.setenv("PATH", _env(stubbin))
        import app as appmod
        import loaders.base as lbase
        import loaders.unsloth as luns
        # STUDIO_HOME/STUDIO_BIN are module-level expanduser() calls that
        # ran at collection time (real HOME). Pin them to the tmp HOME —
        # exactly what the shell's process-HOME resolves to.
        mp.setattr(luns, "STUDIO_HOME", f"{home}/unsloth/studio")
        mp.setattr(luns, "STUDIO_BIN", f"{home}/unsloth/studio/unsloth_studio/bin/unsloth")
        mp.setattr(lbase, "PLATFORM_CONFIG_FILE", cfg / "platform.json")
        mp.setattr(appmod, "SERVICES", c)
        mp.setattr(appmod, "CONFIG_DIR", cfg)
        mp.setattr(appmod, "CONFIG_FILE", cfg / "services.json")
        mp.setattr(appmod, "ALERTS_FILE", cfg / "alerts.json")
        mp.setattr(appmod, "_litellm_routes_may_have_changed", lambda reason="": None)
        mp.setattr(appmod, "_gpu_free_gb", lambda: {})
        mp.setattr(appmod, "_get_gpu_vram_gb", lambda card: 0.0)
        tc = appmod.app.test_client()
        for key in KEYS:
            r = tc.post(f"/api/service/{key}/start", json=bodies_by_key[key])
            bodies_o.append((r.status_code, r.get_data()))
        oracle = snapshot(cfg, scripts, bodies_o, home)
    finally:
        mp.undo()

    # ---- shell: the same two POSTs, answered locally ----
    be = FakeBackend()
    sh = Shell(be.origin, str(home), launcher_owner=True, config_dir=cfg,
               extra_env={"MANAGER_DRM_DIR": str(tmp_path / "nodrm"),
                          "PATH": _env(stubbin)})
    try:
        reset(cfg, home, tmp_path, json.loads(json.dumps(cards(ports, scripts))))
        bodies_s = []
        for key in KEYS:
            r2 = requests.post(sh.origin + f"/api/service/{key}/start",
                               json=bodies_by_key[key], timeout=60)
            bodies_s.append((r2.status_code, r2.content))
        shell = snapshot(cfg, scripts, bodies_s, home)
    finally:
        sh.stop()

    for (so, bo), (ss, bs) in zip(oracle["bodies"], shell["bodies"]):
        assert so == ss == 200, (so, ss, bo, bs)
        assert bo == bs, b"oracle: " + bo + b"\nshell: " + bs
    assert oracle["services"] == shell["services"], (
        "services.json:\noracle:\n" + oracle["services"].decode()
        + "\nshell:\n" + shell["services"].decode())
    assert oracle["scripts"].keys() == shell["scripts"].keys()
    for name in oracle["scripts"]:
        assert oracle["scripts"][name] == shell["scripts"][name], (
            f"script {name} differs:\noracle:\n"
            + oracle["scripts"][name].decode()
            + "\nshell:\n" + shell["scripts"][name].decode())
    assert len(shell["scripts"]) >= 4  # 2 start + 2 stop

    # Fragment spot-checks (both engines already proven equal; this guards
    # a shared regression that zeroes both out).
    basic_start = next(v for k, v in shell["scripts"].items()
                       if "i2e_basic" in k and "start" in k)
    assert b"pkill -TERM -f 'unsloth_studio/bin/unsloth studio'" in basic_start
    assert b'--model "Qwen3-Test"' in basic_start
    assert b"--api-key-name llm-manager" in basic_start
    assert b"-c 32768" in basic_start
    assert b"--parallel 2" in basic_start
    assert b"-ngl 999" in basic_start
    vllm_start = next(v for k, v in shell["scripts"].items()
                      if "i2e_vllm" in k and "start" in k)
    assert b"--engine vllm" in vllm_start
    assert b"--gguf-variant" not in vllm_start  # inline ':latest' wins
    assert b"--cache-type-k q8_0 --cache-type-v q8_0" in vllm_start
    assert b"-ngl 0" in vllm_start
    assert b"--parallel 8" in vllm_start  # 9 clamped
    basic_stop = next(v for k, v in shell["scripts"].items()
                      if "i2e_basic" in k and "stop" in k)
    assert b"llama-server.*unsloth/studio/cache/llama-slots" in basic_stop
    assert b'echo "unsloth studio stopped"' in basic_stop

    # The card keeps its name; the loader-generated fields flow through.
    # (services.json byte-equality above is the real guarantee — this is
    # just a readable guard rail.)
    doc = json.loads(shell["services"])
    assert doc["i2e_basic"]["name"] == "I2E basic"
    assert doc["i2e_basic"]["default_params"]["perf_preset"] == []
    assert doc["i2e_vllm"]["default_params"]["perf_preset"] == ["fa-off"]


def test_unsloth_card_is_not_relayed(tmp_path):
    """With the launcher flag on, the unsloth start route never touches the
    python backend: regen, script write, launch and the capture thread are
    all shell-side."""
    if pc.IS_WINDOWS:
        import pytest
        pytest.skip("launcher start is a cfg(unix) surface")
    import pytest
    if live_studio_running():
        pytest.skip("a live Unsloth Studio is running; the start script's "
                    "pkill would tear it down")
    home, cfg, scripts, stubbin = build_tree(tmp_path)
    be = FakeBackend()
    c = json.loads(json.dumps(cards([free_port(), free_port()], scripts)))
    reset(cfg, home, tmp_path, c)
    sh = Shell(be.origin, str(home), launcher_owner=True, config_dir=cfg,
               extra_env={"MANAGER_DRM_DIR": str(tmp_path / "nodrm"),
                          "PATH": _env(stubbin)})
    try:
        r = requests.post(sh.origin + "/api/service/i2e_basic/start",
                          json={"gpus": [0]}, timeout=60)
        assert r.status_code == 200, (r.status_code, r.content)
        start_hits = [h for h in be.hits if "/start" in h[1]]
        assert not start_hits, be.hits
    finally:
        sh.stop()
