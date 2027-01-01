"""I.2b (launcher regen): vLLM's build_service is owned by the shell.

Same harness as I.2a: the oracle is the REAL app.py start_service; the
shell answers the same POST locally (regen.rs build_vllm) and every byte
of scripts + services.json must match.

Determinism:
  * PATH is PREPENDED with a stub dir holding `vllm` (so which('vllm')
    wins the binary branch) and a no-output `rocm-smi` (vendor auto ->
    amd on both engines, and live VRAM reads 0 so the docker claim guard
    stays silent).
  * HOME is the scratch tree: the HF cache fixture carries a
    config.json that feeds BOTH the YaRN native window (top-level
    max_position_embeddings 8192 -> factor 4.0 for a 32768 window) and
    _detect_max_num_seqs (text_config.layer_types -> 32).
  * gpus [0,1] exercise the tp clamp (4 -> 2), the AMD multi-GPU exports
    and the devices join; kv_cache fp8 and the qwen tool parser pin the
    serve-line fragments.

Run: .venv/bin/python -m pytest tests/test_shell_parity_phase_i2b.py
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
    stub_bin = home / ".local" / "bin"
    stub_bin.mkdir(parents=True)
    vllm = stub_bin / "vllm"
    vllm.write_text('#!/bin/bash\necho "stub vllm $*"\nexit 0\n')
    vllm.chmod(0o755)
    smi = stub_bin / "rocm-smi"
    smi.write_text("#!/bin/bash\nexit 0\n")
    smi.chmod(0o755)
    # HF cache fixture: native window (top-level) + hybrid config (text_config).
    snap = (home / ".cache" / "huggingface" / "hub"
            / "models--fixture--qwen" / "snapshots" / "h1")
    snap.mkdir(parents=True)
    (snap / "config.json").write_text(json.dumps({
        "model_type": "qwen3",
        "max_position_embeddings": 8192,
        "text_config": {"layer_types": ["full_attention", "full_attention"]},
    }))
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (cfg / "platform.json").write_text(json.dumps({
        "generated_scripts_dir": str(scripts),
    }))
    return home, cfg, scripts


def card_json(port, scripts):
    seed = scripts / "seed_start.sh"
    seed.write_text("#!/bin/bash\necho seed\n")
    seed.chmod(0o755)
    return {
        "i2b": {
            "name": "I2B vLLM",
            "loader": "vllm",
            "model": "fixture/qwen",
            "port": port,
            "start_script": str(seed),
            "process_pattern": "i2b-gone-proc-zzz",
            "default_params": {
                "max_model_len": 32768,
                "gpu_memory_utilization": 0.92,
                "dtype": "auto",
                "kv_cache": "fp8",
                "vendor": "auto",
                "tensor_parallel_size": 4,
                "perf_preset": [],
            },
        }
    }


def snapshot(cfg, scripts, status, body):
    files = {}
    for f in sorted(scripts.glob("*")):
        files[f.name] = f.read_bytes()
    return {
        "status": status,
        "body": body,
        "services": (cfg / "services.json").read_bytes(),
        "scripts": files,
    }


def reset(cfg, cards):
    (cfg / "services.json").write_text(json.dumps(cards))
    for f in Path(cfg).glob("*.json.*"):
        f.unlink()


def test_vllm_regen_is_local_and_byte_exact(tmp_path):
    if pc.IS_WINDOWS:
        import pytest
        pytest.skip("launcher start is a cfg(unix) surface")
    import app as appmod
    from _pytest.monkeypatch import MonkeyPatch

    home, cfg, scripts = build_tree(tmp_path)
    port = free_port()
    body = {"gpus": [0, 1]}
    stub_path = str(home / ".local" / "bin") + os.pathsep + os.environ["PATH"]

    # ---- oracle: real start_service (vllm regen included) ----
    cards_o = json.loads(json.dumps(card_json(port, scripts)))
    reset(cfg, cards_o)
    mp = MonkeyPatch()
    try:
        mp.setenv("HOME", str(home))
        mp.setenv("PATH", stub_path)
        import loaders.base as lbase
        mp.setattr(lbase, "PLATFORM_CONFIG_FILE", cfg / "platform.json")
        mp.setattr(appmod, "SERVICES", cards_o)
        mp.setattr(appmod, "CONFIG_DIR", cfg)
        mp.setattr(appmod, "CONFIG_FILE", cfg / "services.json")
        mp.setattr(appmod, "ALERTS_FILE", cfg / "alerts.json")
        mp.setattr(appmod, "_litellm_routes_may_have_changed", lambda reason="": None)
        mp.setattr(appmod, "_gpu_free_gb", lambda: {})
        mp.setattr(appmod, "_get_gpu_vram_gb", lambda card: 0.0)
        tc = appmod.app.test_client()
        r = tc.post("/api/service/i2b/start", json=body)
        oracle = snapshot(cfg, scripts, r.status_code, r.get_data())
    finally:
        mp.undo()

    # ---- shell: the same POST, answered locally ----
    be = FakeBackend()
    sh = Shell(be.origin, str(home), launcher_owner=True, config_dir=cfg,
               extra_env={"MANAGER_DRM_DIR": str(tmp_path / "nodrm"),
                          "PATH": stub_path})
    try:
        reset(cfg, json.loads(json.dumps(card_json(port, scripts))))
        r2 = requests.post(sh.origin + "/api/service/i2b/start", json=body,
                           timeout=15)
        shell = snapshot(cfg, scripts, r2.status_code, r2.content)
    finally:
        sh.stop()

    assert oracle["status"] == shell["status"] == 200
    assert oracle["body"] == shell["body"], (
        b"oracle: " + oracle["body"] + b"\nshell: " + shell["body"])
    assert oracle["services"] == shell["services"], (
        "services.json:\noracle:\n" + oracle["services"].decode()
        + "\nshell:\n" + shell["services"].decode())
    assert oracle["scripts"].keys() == shell["scripts"].keys()
    for name in oracle["scripts"]:
        assert oracle["scripts"][name] == shell["scripts"][name], (
            f"script {name} differs:\noracle:\n"
            + oracle["scripts"][name].decode()
            + "\nshell:\n" + shell["scripts"][name].decode())
    assert any("i2b" in n for n in shell["scripts"])
    # Spot-check the interesting fragments actually appear (both sides).
    start = next(v for k, v in shell["scripts"].items() if k.endswith("start.sh"))
    for frag in (b"--kv-cache-dtype fp8", b"--max-num-seqs 32",
                 b"--tool-call-parser qwen3_coder", b"rope-scaling",
                 b"--tensor-parallel-size 2", b"HIP_VISIBLE_DEVICES=0,1",
                 b"NCCL_P2P_DISABLE=1 HSA_ENABLE_SDMA=0"):
        assert frag in start, f"missing {frag!r} in generated start script"


def test_unknown_loader_card_still_relays(tmp_path):
    """Gate stays shut for loaders whose build_service still lives in the
    Python loaders package (llama.cpp/vllm/paiton moved in I.2a-c, LM
    Studio in I.2d; ollama/strata/radiance/... still relay)."""
    be = FakeBackend()
    home, cfg, scripts = build_tree(tmp_path)
    cards = json.loads(json.dumps(card_json(free_port(), scripts)))
    cards["i2b"]["loader"] = "ollama"
    reset(cfg, cards)
    sh = Shell(be.origin, str(home), launcher_owner=True, config_dir=cfg,
               extra_env={"MANAGER_DRM_DIR": str(tmp_path / "nodrm")})
    try:
        r = requests.post(sh.origin + "/api/service/i2b/start", json={},
                          timeout=5)
        b = requests.post(be.origin + "/api/service/i2b/start", json={},
                          timeout=5)
        assert r.status_code == b.status_code
        assert r.content == b.content
        assert any(h[1] == "/api/service/i2b/start" for h in be.hits)
    finally:
        sh.stop()
