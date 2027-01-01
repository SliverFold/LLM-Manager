"""I.2c (launcher regen): the Paiton loader's build_service is shell-local.

Same harness as I.2a/I.2b: oracle = real app.py start_service, shell =
regen.rs build_paiton against the generated PAITON_MODELS table.

Two cards cover the interesting branches:
  * "Qwen3.8 27B (MXFP4)"  -> flags branch: worktree path join, three
    PAITON_* weight exports (dict order), ' --devices 0' prefixing the
    ' ' profile separator (extra_flags None), --kv-cache fp8,
    --gpu-memory-utilization 0.97 ('%g'), --context under context_max.
  * "Ornith 1.5 35B"       -> env branch: PAITON_HOST_PORT /
    PAITON_CONTAINER_NAME prefix, nohup launcher.
paiton_repo() reads platform.json, so the repo stub holds real launcher
files that echo their args (script stdout is part of the compared body).

Run: .venv/bin/python -m pytest tests/test_shell_parity_phase_i2c.py
"""
import json
import os
import socket
from pathlib import Path

import requests

sys_path = Path(__file__).resolve().parent
import sys
sys.path.insert(0, str(sys_path))
sys.path.insert(0, str(sys_path.parent))
from test_shell_parity_phase_g6 import FakeBackend, Shell  # noqa: E402
import platform_compat as pc  # noqa: E402


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def build_tree(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    repo = tmp_path / "repo"
    for d, l in (("Qwen3.8-MXFP4-DFlash2", "run-mxfp4.sh"),
                 ("Ornith-1.5", "serve-docker.sh")):
        ld = repo / "models" / d
        ld.mkdir(parents=True)
        f = ld / l
        f.write_text('#!/bin/bash\necho "stub launcher $*"\nexit 0\n')
        f.chmod(0o755)
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (cfg / "platform.json").write_text(json.dumps({
        "generated_scripts_dir": str(scripts),
        "paiton_repo": str(repo),
    }))
    return home, cfg, scripts, repo


def cards(ports, scripts):
    def seed(key):
        p = scripts / f"seed_{key}.sh"
        p.write_text("#!/bin/bash\necho seed\n")
        p.chmod(0o755)
        return str(p)
    return {
        "i2c_flags": {
            "name": "I2C flags", "loader": "paiton",
            "model": "Qwen3.8 27B (MXFP4)", "port": ports[0],
            "start_script": seed("i2c_flags"),
            "process_pattern": "i2c-gone-proc-zzz",
            "default_params": {
                "max_model_len": 131072,
                "gpu_memory_utilization": 0.97,
                "kv_cache": "fp8",
                "perf_preset": [],
            },
        },
        "i2c_env": {
            "name": "I2C env", "loader": "paiton",
            "model": "Ornith 1.5 35B", "port": ports[1],
            "start_script": seed("i2c_env"),
            "process_pattern": "i2c-gone-proc-zzz",
            "default_params": {
                "max_model_len": 8192,
                "kv_cache": "auto",
                "perf_preset": [],
            },
        },
    }


def snapshot(cfg, scripts, bodies):
    return {
        "bodies": bodies,
        "services": (cfg / "services.json").read_bytes(),
        "scripts": {f.name: f.read_bytes() for f in sorted(scripts.glob("*"))
                    if not f.name.startswith("seed_")},
    }


def reset(cfg, c):
    (cfg / "services.json").write_text(json.dumps(c))
    for f in Path(cfg).glob("*.json.*"):
        f.unlink()


def test_paiton_regen_is_local_and_byte_exact(tmp_path):
    if pc.IS_WINDOWS:
        import pytest
        pytest.skip("launcher start is a cfg(unix) surface")
    import app as appmod
    from _pytest.monkeypatch import MonkeyPatch

    home, cfg, scripts, repo = build_tree(tmp_path)
    ports = [free_port(), free_port()]
    body = {"gpus": [0]}

    # ---- oracle: real start_service on both Paiton cards ----
    c = json.loads(json.dumps(cards(ports, scripts)))
    reset(cfg, c)
    bodies_o = []
    mp = MonkeyPatch()
    try:
        mp.setenv("HOME", str(home))
        import loaders.base as lbase
        mp.setattr(lbase, "PLATFORM_CONFIG_FILE", cfg / "platform.json")
        mp.setattr(appmod, "SERVICES", c)
        mp.setattr(appmod, "CONFIG_DIR", cfg)
        mp.setattr(appmod, "CONFIG_FILE", cfg / "services.json")
        mp.setattr(appmod, "ALERTS_FILE", cfg / "alerts.json")
        mp.setattr(appmod, "_litellm_routes_may_have_changed", lambda reason="": None)
        mp.setattr(appmod, "_gpu_free_gb", lambda: {})
        mp.setattr(appmod, "_get_gpu_vram_gb", lambda card: 0.0)
        tc = appmod.app.test_client()
        for key in ("i2c_flags", "i2c_env"):
            r = tc.post(f"/api/service/{key}/start", json=body)
            bodies_o.append((r.status_code, r.get_data()))
        oracle = snapshot(cfg, scripts, bodies_o)
    finally:
        mp.undo()

    # ---- shell: the same two POSTs, answered locally ----
    be = FakeBackend()
    sh = Shell(be.origin, str(home), launcher_owner=True, config_dir=cfg,
               extra_env={"MANAGER_DRM_DIR": str(tmp_path / "nodrm")})
    try:
        reset(cfg, json.loads(json.dumps(cards(ports, scripts))))
        bodies_s = []
        for key in ("i2c_flags", "i2c_env"):
            r2 = requests.post(sh.origin + f"/api/service/{key}/start",
                               json=body, timeout=15)
            bodies_s.append((r2.status_code, r2.content))
        shell = snapshot(cfg, scripts, bodies_s)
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
    start = next(v for k, v in shell["scripts"].items()
                 if k.endswith("start.sh") and b"--devices" in v)
    for frag in (b'export PAITON_TARGET_DIR="$ROOT/model-cache/qwen38-mxfp4"',
                 b".worktrees/qwen38-r5/models/Qwen3.8-MXFP4-DFlash2/run-mxfp4.sh",
                 b"--devices 0 --kv-cache fp8  --gpu-memory-utilization 0.97",
                 b"--context 131072"):
        assert frag in start, f"missing {frag!r}"
    env_start = next(v for k, v in shell["scripts"].items()
                     if k.endswith("start.sh") and b"PAITON_HOST_PORT" in v)
    assert b"PAITON_HOST_PORT=" in env_start
    assert b"PAITON_CONTAINER_NAME=i2c_env" in env_start


def test_unknown_paiton_model_500s_locally(tmp_path):
    """Catalog miss stays local: build_service raises ValueError and the
    route answers the regen 500 envelope (the shell owns the whole path)."""
    if pc.IS_WINDOWS:
        import pytest
        pytest.skip("launcher start is a cfg(unix) surface")
    be = FakeBackend()
    home, cfg, scripts, repo = build_tree(tmp_path)
    c = json.loads(json.dumps(cards([free_port(), free_port()], scripts)))
    c["i2c_flags"]["model"] = "Not A Model"
    reset(cfg, c)
    sh = Shell(be.origin, str(home), launcher_owner=True, config_dir=cfg,
               extra_env={"MANAGER_DRM_DIR": str(tmp_path / "nodrm")})
    try:
        r = requests.post(sh.origin + "/api/service/i2c_flags/start",
                          json={"gpus": [0]}, timeout=15)
        assert r.status_code == 500
        j = r.json()
        assert j["success"] is False
        assert "Failed to regenerate Paiton start script" in j["message"], j["message"]
        assert "Unknown Paiton model" in j["message"], j["message"]
    finally:
        sh.stop()
