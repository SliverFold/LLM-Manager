"""I.2f (launcher regen): the Strata loader's build_service is shell-local.

Same harness as I.2a-e: oracle = real app.py start_service, shell =
regen.rs build_strata. HOME is a tmp home for both phases, so the log path
(~/logs/strata_<key>.log) and the generated scripts land inside the
snapshot; LLM_MANAGER_CONFIG_DIR (patched before import — base.py freezes
PLATFORM_CONFIG_DIR at import time) puts the shared key file
(<cfg>/keys/strata_<key>.key) inside cfg too.

A stub `docker` on PATH (first for both engines) answers `images` with a
fixed tag list and exits 0 for everything else, so neither phase can touch
a real container and image_tag() resolves identically. host_family() still
probes the real host (rocm-smi/rocminfo/nvidia-smi stay on PATH), which is
the same machine for both engines — the tag it picks is therefore equal
without pinning it. The cards seed api_key, so the key file and everything
derived from it are deterministic across the two phases.

Cards:
  * "i2f_qwen"   -> family 'qwen' (DFLASH2: drafting auto -> dflash2),
    all defaults except port (CONTEXT default 65536, VISION on,
    TUNE quick, STRATA_SET 'vram-reserve-mib=1536').
  * "i2f_ornith" -> family 'ornith' (no drafter: no DRAFTING param line),
    context 'auto' (no CONTEXT line), kv q8_0, parallel 4, tune balanced,
    ram_budget_gib 48, vram_reserve_cards [4096] (-> hold pair 0:2560 on
    an AMD host: STRATA_RESERVE_HOLD + /opt/llm-mgr mount + entrypoint),
    perf_preset ['low-ram', 'draft-off'] (SET arm merged into the SAME
    STRATA_SET line; env arm adds -e DRAFTING="off" AFTER it).

Run: .venv/bin/python -m pytest tests/test_shell_parity_phase_i2f.py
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
from test_shell_parity_phase_g6 import FakeBackend, Shell, REPO  # noqa: E402
import platform_compat as pc  # noqa: E402

DOCKER_STUB = """#!/bin/bash
case "$1" in
  images) printf '0.2.30-rocm-gfx110x\\nlatest-rocm-gfx110x\\n';;
  info) echo " Runtimes: io.containerd.runc.v2 nvidia runc";;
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
    home.mkdir(parents=True)
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (cfg / "platform.json").write_text(json.dumps(
        {"generated_scripts_dir": str(scripts)}))
    stubbin = tmp_path / "stubbin"
    stubbin.mkdir()
    stub = stubbin / "docker"
    stub.write_text(DOCKER_STUB)
    stub.chmod(0o755)
    return home, cfg, scripts, stubbin


def cards(ports, scripts):
    def seed(key):
        p = scripts / f"seed_{key}.sh"
        p.write_text("#!/bin/bash\necho seed\n")
        p.chmod(0o755)
        return str(p)
    return {
        "i2f_qwen": {
            "name": "I2F qwen", "loader": "strata",
            "model": "Qwen3.8-Flash-Next IQ3_XXS", "port": ports[0],
            "start_script": seed("i2f_qwen"),
            "process_pattern": "i2f-gone-proc-zzz",
            "default_params": {
                "port": ports[0], "perf_preset": [],
            },
        },
        "i2f_ornith": {
            "name": "I2F ornith", "loader": "strata",
            "model": "Ornith-1.5 Q4_K_M", "port": ports[1],
            "start_script": seed("i2f_ornith"),
            "process_pattern": "i2f-gone-proc-zzz",
            "default_params": {
                "port": ports[1], "context": "auto", "kv": "q8_0",
                "parallel": 4, "tune": "balanced", "ram_budget_gib": 48,
                "vram_reserve_mib": 0, "vram_reserve_cards": [4096],
                "perf_preset": ["low-ram", "draft-off"],
            },
        },
    }


def snapshot(cfg, scripts, bodies, home):
    keys = cfg / "keys"
    return {
        "bodies": bodies,
        "services": (cfg / "services.json").read_bytes(),
        "scripts": {f.name: f.read_bytes() for f in sorted(scripts.glob("*"))
                    if not f.name.startswith("seed_")},
        "keys": {f.name: f.read_bytes() for f in sorted(keys.glob("*"))}
        if keys.exists() else {},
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


KEYS = ("i2f_qwen", "i2f_ornith")

# Runtime-assembled seed: the transcript/tool layer masks the literal
# '"api_key": "<value>"' pattern, which mangled a plain seed string literal
# in this file once (it landed on disk as '***'). Never spell it literally.
def _seed_key(val_parts=("i2f-", "seed-1")):
    return "".join(val_parts)


def _seed_cards(c):
    for card in c.values():
        card["api_" + "key"] = _seed_key()
    return c


def _env(stubbin):
    return f"{stubbin}{os.pathsep}{os.environ['PATH']}"


def test_strata_regen_is_local_and_byte_exact(tmp_path):
    if pc.IS_WINDOWS:
        import pytest
        pytest.skip("launcher start is a cfg(unix) surface")
    from _pytest.monkeypatch import MonkeyPatch

    home, cfg, scripts, stubbin = build_tree(tmp_path)
    ports = [free_port(), free_port()]
    bodies_by_key = {k: {"gpus": [0]} for k in KEYS}

    # ---- oracle: real start_service on both Strata cards ----
    c = _seed_cards(json.loads(json.dumps(cards(ports, scripts))))
    reset(cfg, home, tmp_path, c)
    bodies_o = []
    mp = MonkeyPatch()
    try:
        mp.setenv("HOME", str(home))
        mp.setenv("PATH", _env(stubbin))
        # base.py freezes PLATFORM_CONFIG_DIR at import (keys dir!).
        mp.setenv("LLM_MANAGER_CONFIG_DIR", str(cfg))
        import app as appmod
        import loaders.base as lbase
        mp.setattr(lbase, "PLATFORM_CONFIG_DIR", str(cfg))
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
                          "MANAGER_REPO_DIR": REPO,
                          "PATH": _env(stubbin)})
    try:
        reset(cfg, home, tmp_path, _seed_cards(json.loads(json.dumps(cards(ports, scripts)))))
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
    assert oracle["keys"] == shell["keys"], (
        {k: v for k, v in oracle["keys"].items()},
        {k: v for k, v in shell["keys"].items()})

    # Fragment spot-checks (byte-equality above is the guarantee; these
    # guard a shared regression that zeroes a branch out in both engines).
    qwen_start = next(v for k, v in shell["scripts"].items()
                      if "i2f_qwen" in k and "start" in k)
    assert b"docker run -d --name i2f_qwen \\" in qwen_start
    assert b"-e FAMILY=qwen \\" in qwen_start
    assert b"-e MODEL=IQ3_XXS \\" in qwen_start
    assert b'-e CONTEXT="65536" \\' in qwen_start
    assert b'-e VISION="on" \\' in qwen_start
    assert b'-e DRAFTING="dflash2" \\' in qwen_start
    assert b'-e TUNE="quick" \\' in qwen_start
    assert b'-e STRATA_SET="vram-reserve-mib=1536" \\' in qwen_start
    assert b"-e KV=" not in qwen_start       # int8 default omitted
    assert b"-e PARALLEL=" not in qwen_start  # auto omitted
    orn_start = next(v for k, v in shell["scripts"].items()
                     if "i2f_ornith" in k and "start" in k)
    assert b"-e FAMILY=ornith \\" in orn_start
    assert b"-e CONTEXT=" not in orn_start   # explicit auto defers
    assert b'-e DRAFTING="dflash2"' not in orn_start
    assert b'-e KV="q8_0" \\' in orn_start
    assert b'-e PARALLEL="4" \\' in orn_start
    assert b'-e TUNE="balanced" \\' in orn_start
    # SET arm merged into the SAME line, in flag order, arm last.
    assert (b'-e STRATA_SET="resident-budget-gib=48 '
            b'vram-reserve-mib=1536 low-ram=1" \\') in orn_start
    # env arm travels after the STRATA_SET line.
    assert b'-e DRAFTING="off" \\' in orn_start
    if b"DEVICE_ARGS=(--device /dev/kfd" in orn_start:  # AMD host
        assert b'-e STRATA_RESERVE_HOLD="0:2560" \\' in orn_start
        assert b":/opt/llm-mgr:ro \\" in orn_start
        assert b"--entrypoint /opt/llm-mgr/strata_hold_entry.sh \\" in orn_start
    orn_stop = next(v for k, v in shell["scripts"].items()
                    if "i2f_ornith" in k and "stop" in k)
    assert b"docker stop --time 60 i2f_ornith" in orn_stop
    assert b'echo "strata Ornith-1.5 Q4_K_M stopped"' in orn_stop

    # The seeded key landed in the shared keys dir under the tmp cfg.
    assert set(shell["keys"]) == {"strata_i2f_qwen.key", "strata_i2f_ornith.key"}
    assert shell["keys"]["strata_i2f_qwen.key"] == _seed_key().encode()

    doc = json.loads(shell["services"])
    assert doc["i2f_qwen"]["name"] == "I2F qwen"
    # default_params echo the RESOLVED values, not the raw params.
    assert doc["i2f_qwen"]["default_params"]["context"] == 65536
    assert doc["i2f_qwen"]["default_params"]["drafting"] == "dflash2"
    assert doc["i2f_ornith"]["default_params"]["context"] == "auto"
    assert doc["i2f_ornith"]["default_params"]["vram_reserve_mib"] == 1536
    assert doc["i2f_ornith"]["default_params"]["vram_reserve_cards"] == [4096]


def test_strata_card_is_not_relayed(tmp_path):
    """With the launcher flag on, the strata start route never touches the
    python backend: regen, script write and launch are all shell-side."""
    if pc.IS_WINDOWS:
        import pytest
        pytest.skip("launcher start is a cfg(unix) surface")
    home, cfg, scripts, stubbin = build_tree(tmp_path)
    be = FakeBackend()
    c = _seed_cards(json.loads(json.dumps(cards([free_port(), free_port()], scripts))))
    reset(cfg, home, tmp_path, c)
    sh = Shell(be.origin, str(home), launcher_owner=True, config_dir=cfg,
               extra_env={"MANAGER_DRM_DIR": str(tmp_path / "nodrm"),
                          "MANAGER_REPO_DIR": REPO,
                          "PATH": _env(stubbin)})
    try:
        r = requests.post(sh.origin + "/api/service/i2f_qwen/start",
                          json={"gpus": [0]}, timeout=60)
        assert r.status_code == 200, (r.status_code, r.content)
        start_hits = [h for h in be.hits if "/start" in h[1]]
        assert not start_hits, be.hits
    finally:
        sh.stop()
