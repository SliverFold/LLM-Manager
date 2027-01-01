"""I.2d (launcher regen): the LM Studio loader's build_service is shell-local.

Same harness as I.2a/b/c: oracle = real app.py start_service, shell =
regen.rs build_lmstudio. The rig's real `lms` is replaced by a stub in
stubbin/ (first on PATH for both engines; also under home/.lmstudio/bin so
the loaders' _extra_path() finds it): canned `ls --json`, a `ps` that
lists card i2d_kv's modelKey, canned runtime/server replies. HOME is the
tmp home for both phases, so the ~/.lmstudio engine-config writes and the
hardware-config heredoc land inside the snapshot.

Three cards cover the interesting branches:
  * "i2d_kv"    -> bare .gguf filename resolved to a modelKey (lms_load_key
    derivation), kv q8_0 merge (kCache/vCache + auto flashAttention), then
    the perf writer overriding FA with fa-off (ordered arms), ident_flag,
    fast path 1 exits (ps lists the key).
  * "i2d_multi" -> variant-id model, kv 'auto' STRIPS card i2d_kv's fields
    from the existing config file, perf [] strips PERF_MANAGED_KEYS,
    gpus [0,1] + priorityOrder with a valid priority [1, 0] (real split
    value), fast path 3 skipped (GPU_CHANGED=yes) -> daemon restart path,
    stub status says 'running on port 45987'.
  * "i2d_bare"  -> unresolvable multi-segment model: no ident_flag, no
    config file created by 'auto' (never written before), perf [] no-op,
    gpus [] (empty split block, same 'changed' flow).

Run: .venv/bin/python -m pytest tests/test_shell_parity_phase_i2d.py
"""
import json
import os
import shutil
import socket
from pathlib import Path

import requests

sys_path = Path(__file__).resolve().parent
import sys
sys.path.insert(0, str(sys_path))
sys.path.insert(0, str(sys_path.parent))
from test_shell_parity_phase_g6 import FakeBackend, Shell  # noqa: E402
import platform_compat as pc  # noqa: E402

MODEL_KEY = "qwen3-test/qwen3-test-gguf"
BARE_FILE = "Qwen3-Test-Test.gguf"
VARIANT = "variant-2"

LMS_LS_JSON = [
    {"type": "llm", "modelKey": MODEL_KEY, "displayName": "Qwen3 Test",
     "quantization": {"name": "Test"}, "variants": [VARIANT],
     "sizeBytes": 10737418240, "paramsString": ""},
    {"type": "embedding", "modelKey": "emb/emb-x", "displayName": "Emb",
     "quantization": {}, "variants": []},
]

LMS_STUB = """#!/bin/bash
case "$1 $2" in
  "ls --json") cat "%s" ;;
  "ps") echo "%s"; echo "Qwen3 Test GGUF (Test) loaded" ;;
  "server status") echo "server running on port 45987" ;;
  "runtime ls") echo "amd-rocm-1" ;;
  "runtime select") echo "selected $3" ;;
  *) : ;;
esac
exit 0
"""


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def build_tree(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (cfg / "platform.json").write_text(json.dumps(
        {"generated_scripts_dir": str(scripts)}))
    stubbin = tmp_path / "stubbin"
    stubbin.mkdir()
    (tmp_path / "lms_ls.json").write_text(json.dumps(LMS_LS_JSON))
    stub = LMS_STUB % (tmp_path / "lms_ls.json", MODEL_KEY)
    for d in (stubbin, home / ".lmstudio" / "bin"):
        d.mkdir(parents=True, exist_ok=True)
        p = d / "lms"
        p.write_text(stub)
        p.chmod(0o755)
    return home, cfg, scripts, stubbin


def cards(ports, scripts):
    def seed(key):
        p = scripts / f"seed_{key}.sh"
        p.write_text("#!/bin/bash\necho seed\n")
        p.chmod(0o755)
        return str(p)
    return {
        "i2d_kv": {
            "name": "I2D kv", "loader": "lmstudio",
            "model": BARE_FILE, "port": ports[0],
            "start_script": seed("i2d_kv"),
            "process_pattern": "i2d-gone-proc-zzz",
            "default_params": {
                "context_length": 262144,
                "kv_cache_quant": "q8_0",
                "perf_preset": ["fa-off"],
            },
        },
        "i2d_multi": {
            "name": "I2D multi", "loader": "lmstudio",
            "model": VARIANT, "port": ports[1],
            "start_script": seed("i2d_multi"),
            "process_pattern": "i2d-gone-proc-zzz",
            "default_params": {
                "context_length": 131072,
                "kv_cache_quant": "auto",
                "perf_preset": [],
                "lmstudio_gpu_strategy": "priorityOrder",
                "lmstudio_gpu_priority": [1, 0],
            },
        },
        "i2d_bare": {
            "name": "I2D bare", "loader": "lmstudio",
            "model": "ghost/ghost-model.gguf", "port": ports[2],
            "start_script": seed("i2d_bare"),
            "process_pattern": "i2d-gone-proc-zzz",
            "default_params": {
                "kv_cache_quant": "auto", "perf_preset": [],
            },
        },
    }


def home_files(home):
    root = home / ".lmstudio" / ".internal"
    out = {}
    hw = root / "hardware-config.json"
    if hw.exists():
        out["hardware-config.json"] = hw.read_bytes()
    cfgdir = root / "user-concrete-model-default-config"
    if cfgdir.exists():
        for f in sorted(cfgdir.rglob("*")):
            if f.is_file():
                out[str(f.relative_to(cfgdir))] = f.read_bytes()
    return out


def snapshot(cfg, scripts, bodies, home):
    return {
        "bodies": bodies,
        "services": (cfg / "services.json").read_bytes(),
        "scripts": {f.name: f.read_bytes() for f in sorted(scripts.glob("*"))
                    if not f.name.startswith("seed_")},
        "home": home_files(home),
    }


def reset(cfg, home, tmp_path, c):
    (cfg / "services.json").write_text(json.dumps(c))
    for f in Path(cfg).glob("*.json.*"):
        f.unlink()
    for f in (tmp_path / "scripts").glob("*"):
        if not f.name.startswith("seed_"):
            f.unlink()
    shutil.rmtree(home, ignore_errors=True)
    home.mkdir()


KEYS = ("i2d_kv", "i2d_multi", "i2d_bare")


def test_lmstudio_regen_is_local_and_byte_exact(tmp_path):
    if pc.IS_WINDOWS:
        import pytest
        pytest.skip("launcher start is a cfg(unix) surface")
    import app as appmod
    from _pytest.monkeypatch import MonkeyPatch

    home, cfg, scripts, stubbin = build_tree(tmp_path)
    ports = [free_port(), free_port(), free_port()]
    bodies_by_key = {"i2d_kv": {"gpus": [0]},
                     "i2d_multi": {"gpus": [0, 1]},
                     "i2d_bare": {"gpus": [0]}}

    # ---- oracle: real start_service on all three LM Studio cards ----
    c = json.loads(json.dumps(cards(ports, scripts)))
    reset(cfg, home, tmp_path, c)
    bodies_o = []
    mp = MonkeyPatch()
    try:
        mp.setenv("HOME", str(home))
        mp.setenv("PATH", f"{stubbin}{os.pathsep}{os.environ['PATH']}")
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
        for key in KEYS:
            r = tc.post(f"/api/service/{key}/start", json=bodies_by_key[key])
            bodies_o.append((r.status_code, r.get_data()))
        oracle = snapshot(cfg, scripts, bodies_o, home)
    finally:
        mp.undo()

    # ---- shell: the same three POSTs, answered locally ----
    be = FakeBackend()
    sh = Shell(be.origin, str(home), launcher_owner=True, config_dir=cfg,
               extra_env={"MANAGER_DRM_DIR": str(tmp_path / "nodrm"),
                          "PATH": f"{stubbin}{__import__('os').pathsep}{__import__('os').environ['PATH']}"})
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
    assert len(shell["scripts"]) >= 6  # 3 start + 3 stop
    assert oracle["home"].keys() == shell["home"].keys(), (
        "home engine-config files:\noracle: " + str(sorted(oracle["home"]))
        + "\nshell: " + str(sorted(shell["home"])))
    for name in oracle["home"]:
        assert oracle["home"][name] == shell["home"][name], (
            f"home file {name} differs:\noracle:\n"
            + oracle["home"][name].decode()
            + "\nshell:\n" + shell["home"][name].decode())

    # Fragment spot-checks (both engines already proven equal; this guards
    # a shared regression that zeroes both out).
    kv_start = next(v for k, v in shell["scripts"].items()
                    if "i2d_kv" in k and "start" in k)
    assert b'lms load "' + MODEL_KEY.encode() + b'"' in kv_start
    assert b'--identifier "Qwen3 Test (Test)" -y' in kv_start
    assert BARE_FILE.encode() not in kv_start  # model resolved away
    multi_start = next(v for k, v in shell["scripts"].items()
                       if "i2d_multi" in k and "start" in k)
    assert b"Pin the model to GPU(s) [0, 1] with split strategy \"priorityOrder\"" in multi_start
    assert b"wanted = [0, 1]" in multi_start
    assert b"split_value = {'strategy': 'priorityOrder', 'disabledGpus':" in multi_start
    assert b"'priority': [1, 0]," in multi_start
    bare_stop = next(v for k, v in shell["scripts"].items()
                     if "i2d_bare" in k and "stop" in k)
    assert b"llama-server.*\\.lmstudio/models.*ghost/ghost-model\\\\.gguf" in bare_stop

    # The perf writer's ordered arms: KV wrote flashAttention true, the
    # fa-off arm (later) wins — pinned on the config file itself.
    cfgfile = "qwen3-test/qwen3-test-gguf.json"
    assert cfgfile in shell["home"], sorted(shell["home"])
    doc = json.loads(shell["home"][cfgfile])
    assert [f["key"] for f in doc["load"]["fields"]] == [
        "llm.load.llama.kCacheQuantizationType",
        "llm.load.llama.vCacheQuantizationType",
        "llm.load.llama.flashAttention"]
    assert doc["load"]["fields"][2]["value"] is False
    assert doc["load"]["fields"][0]["value"] == {"checked": True, "value": "q8_0"}
    # i2d_bare's model never gets a config file (auto + no perf arms).
    assert "ghost/ghost-model.json" not in shell["home"]


def test_lmstudio_card_is_not_relayed(tmp_path):
    """With the launcher flag on, the lmstudio start route never touches
    the python backend: the whole regen (lms lookups, config writes,
    script write, launch) is shell-side."""
    if pc.IS_WINDOWS:
        import pytest
        pytest.skip("launcher start is a cfg(unix) surface")
    home, cfg, scripts, stubbin = build_tree(tmp_path)
    be = FakeBackend()
    c = json.loads(json.dumps(cards([free_port(), free_port(), free_port()], scripts)))
    reset(cfg, home, tmp_path, c)
    sh = Shell(be.origin, str(home), launcher_owner=True, config_dir=cfg,
               extra_env={"MANAGER_DRM_DIR": str(tmp_path / "nodrm"),
                          "PATH": f"{stubbin}{os.pathsep}{os.environ['PATH']}"})
    try:
        r = requests.post(sh.origin + "/api/service/i2d_kv/start",
                          json={"gpus": [0]}, timeout=60)
        assert r.status_code == 200, (r.status_code, r.content)
        start_hits = [h for h in be.hits if "/start" in h[1]]
        assert not start_hits, be.hits
    finally:
        sh.stop()
