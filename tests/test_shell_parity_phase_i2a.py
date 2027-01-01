"""I.2a (launcher regen): llama.cpp's build_service is owned by the shell.

A loader=llama_cpp card with a `model` field used to relay (the regen path
was Python-only). The shell now regenerates the start/stop scripts
(regen.rs), merges default_params back, saves services.json and runs the
script itself. The oracle is the REAL app.py start_service through
app.test_client().

Determinism:
  * HOME is redirected to a scratch tree (log file, ~/.local/bin); both
    engines get PATH PREPENDED with a scratch dir holding a llama-server
    stub (the --help metrics probe and the launch exec both hit it, and it
    is the first llama-server either engine can find).
  * A tiny real GGUF is written with struct (the shell needs no gguf
    package): arch, context_length, layers, heads, head_dim and a
    full_attention_interval exercise the synthetic-config mapping on both
    sides.
  * Live VRAM is zeroed on BOTH engines (oracle: _gpu_free_gb -> {} and
    _get_gpu_vram_gb -> 0.0; shell: an empty MANAGER_DRM_DIR plus a
    no-output rocm-smi stub, which _vram_totals_gb shells directly), so
    the llama.cpp context guard answers the same 'model file alone'
    advisory regardless of what the rig is running.
  * The scripts dir and config dir are SHARED between the two runs
    (services.json and scripts reset in between), so every path baked into
    a generated script or saved config is byte-comparable.

Run: .venv/bin/python -m pytest tests/test_shell_parity_phase_i2a.py
"""
import json
import os
import socket
import struct
import sys
from pathlib import Path

import requests

sys.path.insert(0, Path(__file__).resolve().parent)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from test_shell_parity_phase_g6 import FakeBackend, Shell  # noqa: E402
import platform_compat as pc  # noqa: E402

STUB = """#!/bin/bash
if [ "$1" = "--help" ]; then
    echo "usage: llama-server [options]"
    echo "  --metrics  Serve Prometheus metrics"
    exit 0
fi
echo "stub llama-server"
exit 0
"""


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def gguf_write(path):
    """Minimal GGUF v3: header + KV section, no tensors."""
    def s(v):
        b = v.encode()
        return struct.pack("<Q", len(b)) + b

    def kv(key, ty, payload):
        return s(key) + struct.pack("<I", ty) + payload

    pairs = [
        kv("general.architecture", 8, s("qwen25")),
        kv("qwen25.context_length", 4, struct.pack("<I", 262144)),
        kv("qwen25.block_count", 4, struct.pack("<I", 64)),
        kv("qwen25.embedding_length", 4, struct.pack("<I", 5120)),
        kv("qwen25.attention.head_count", 4, struct.pack("<I", 28)),
        kv("qwen25.attention.head_count_kv", 4, struct.pack("<I", 4)),
        kv("qwen25.attention.key_length", 4, struct.pack("<I", 256)),
        kv("qwen25.full_attention_interval", 4, struct.pack("<I", 4)),
        kv("qwen25.rope.freq_base", 6, struct.pack("<f", 1000000.0)),  # skipped
    ]
    path.write_bytes(b"GGUF" + struct.pack("<I", 3) + struct.pack("<Q", 0)
                     + struct.pack("<Q", len(pairs)) + b"".join(pairs))


def build_tree(tmp_path):
    home = tmp_path / "home"
    stub_bin = home / ".local" / "bin"
    stub_bin.mkdir(parents=True)
    stub = stub_bin / "llama-server"
    stub.write_text(STUB)
    stub.chmod(0o755)
    # _vram_totals_gb (both engines) shells rocm-smi directly; an empty
    # answer means "no cards" => total 0.0, matching the patched oracle.
    smi = stub_bin / "rocm-smi"
    smi.write_text("#!/bin/bash\nexit 0\n")
    smi.chmod(0o755)
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    gguf = tmp_path / "models" / "fixture-model.Q4_K_M.gguf"
    gguf.parent.mkdir()
    gguf_write(gguf)
    (cfg / "platform.json").write_text(json.dumps({
        "generated_scripts_dir": str(scripts),
        "gguf_dirs": [str(gguf.parent)],
    }))
    return home, cfg, scripts, gguf


def card_json(gguf, port, scripts):
    # Real model cards carry a start_script from creation (app.py's
    # start_script presence check runs before the regen).
    seed = scripts / "seed_start.sh"
    seed.write_text("#!/bin/bash\necho seed\n")
    seed.chmod(0o755)
    return {
        "i2a": {
            "name": "I2A Llama",
            "loader": "llama_cpp",
            "model": str(gguf),
            "port": port,
            "start_script": str(seed),
            "process_pattern": "i2a-gone-proc-zzz",
            "default_params": {
                "context_length": 4096,
                "gpu_layers": -1,
                "kv_cache_type": "q8_0",
                "perf_preset": [],
            },
            "api_key": "***",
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


def test_llama_cpp_regen_is_local_and_byte_exact(tmp_path):
    if pc.IS_WINDOWS:
        import pytest
        pytest.skip("launcher start is a cfg(unix) surface")
    import app as appmod
    from _pytest.monkeypatch import MonkeyPatch

    home, cfg, scripts, gguf = build_tree(tmp_path)
    port = free_port()
    body = {"context": 8192, "gpus": [0]}
    stub_path = str(home / ".local" / "bin") + os.pathsep + os.environ["PATH"]

    # ---- oracle: real start_service (regen included) ----
    cards_o = json.loads(json.dumps(card_json(gguf, port, scripts)))
    reset(cfg, cards_o)
    mp = MonkeyPatch()
    try:
        mp.setenv("HOME", str(home))
        mp.setenv("PATH", stub_path)
        # loaders.base resolves the platform file at import time; point it
        # at the fixture (the shell reads the same file via its config dir).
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
        r = tc.post("/api/service/i2a/start", json=body)
        oracle = snapshot(cfg, scripts, r.status_code, r.get_data())
    finally:
        mp.undo()

    # ---- shell: the same POST, answered locally ----
    be = FakeBackend()
    sh = Shell(be.origin, str(home), launcher_owner=True, config_dir=cfg,
               extra_env={"MANAGER_DRM_DIR": str(tmp_path / "nodrm"),
                          "PATH": stub_path})
    try:
        reset(cfg, json.loads(json.dumps(card_json(gguf, port, scripts))))
        r2 = requests.post(sh.origin + "/api/service/i2a/start", json=body,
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
    # The regen really ran on both sides (the fixture's old card had no
    # scripts of this name pattern).
    assert any("i2a" in n for n in shell["scripts"])


def test_non_llama_model_card_still_relays(tmp_path):
    """Gate stays shut for the other loaders: their regen machinery still
    lives in the Python loaders package. (vllm/paiton moved in I.2b/c,
    lmstudio in I.2d — an unknown loader like ollama still relays.)"""
    be = FakeBackend()
    home, cfg, scripts, gguf = build_tree(tmp_path)
    cards = json.loads(json.dumps(card_json(gguf, free_port(), scripts)))
    cards["i2a"]["loader"] = "ollama"
    reset(cfg, cards)
    sh = Shell(be.origin, str(home), launcher_owner=True, config_dir=cfg,
               extra_env={"MANAGER_DRM_DIR": str(tmp_path / "nodrm")})
    try:
        r = requests.post(sh.origin + "/api/service/i2a/start", json={},
                          timeout=5)
        b = requests.post(be.origin + "/api/service/i2a/start", json={},
                          timeout=5)
        assert r.status_code == b.status_code
        assert r.content == b.content
    finally:
        sh.stop()
