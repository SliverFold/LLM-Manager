"""I.2g (launcher regen): the Radiance loader's build_service is shell-local.

Same harness as I.2a-f: oracle = real app.py start_service, shell =
regen.rs build_radiance. HOME is a tmp home for both phases: the log
(~/logs/radiance_<key>.log), the models dir (~/radiance/models/<file>) and
the loader's sticky VRAM file (~/cache/llm-manager/card_vram_mib.json) all
land inside the fixture; LLM_MANAGER_CONFIG_DIR puts the shared key file
(<cfg>/keys/radiance_<key>.key) and generated scripts inside cfg.

Radiance starts are gated by the SETTLE WAIT (app.py
_wait_radiance_cards_settled): card plateau 8 s, port free, no foreign
resident >1.5 GiB. Determinism:
  * oracle: app.get_gpu_info is patched to a static 2-card plateau;
  * shell:  MANAGER_DRM_DIR points at a fake sysfs drm tree (card1/card2 ->
    index 0/1) with the same used levels;
  * both:   a stub rocm-smi (first on PATH) answers --showpids empty, so no
    foreign holder on either side, and --showmeminfo empty, which makes the
    loader's _card_vram_mib probe fall back to the 16 GiB default on BOTH
    sides -> claim_mib = int(16384*0.97) = 15892 (deterministic, and the
    yaml gpu-memory-mib line proves it).
Each settle pass sleeps ~8 s (module code on both sides; not patched).

A stub docker answers `images` and swallows run/rm/logs. The seeded key
keeps the key file byte-stable.

Cards (models are real installer.RADIANCE_MODELS names):
  * "i2g_mxfp4" -> 'Qwen3.8-27B MXFP4' (catalog tp 2), gpus [0, 1] -> tp 2,
    19 GiB sparse .rad, native window 262144, max_model_len 64000 default:
    fit headroom is negative (fit 0, no clamp), no YaRN line.
  * "i2g_iq4r"  -> 'Qwen4-35B-A3B IQ4R-V4', gpus [0], tp '4' -> clamped to
    1, kv_cache 'i4r', max_model_len 200000 with a 131072-window 1 MiB .rad:
    the fit clamp lowers max-model-len AND the YaRN line appears (factor
    uses the CLAMPED window). Exercises parse -> kv_per_token -> fit ->
    clamp -> rope end to end.

Run: .venv/bin/python -m pytest tests/test_shell_parity_phase_i2g.py
"""
import json
import os
import shutil
import socket
import struct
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
  images) printf 'latest\\n';;
  info) echo " Runtimes: io.containerd.runc.v2 nvidia runc";;
esac
exit 0
"""

ROCM_STUB = """#!/bin/bash
exit 0
"""


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def rad1_bytes(entries, size=None):
    """Pack a RAD1 v2 container (header 256B, string blob with the
    empty-string sentinel at 0, then the '<QIIQ' KV table)."""
    strings = b"\x00"
    offs = {}
    kv = b""
    for k, t, v in entries:
        off = len(strings)
        offs.setdefault(k, off)
        strings += k.encode() + b"\x00"
        if t in (2, 3):
            vo = len(strings)
            strings += v.encode() + b"\x00"
            raw = vo
        elif t == 1:
            raw = v
        elif t == 100:
            raw = int.from_bytes(struct.pack("<d", v), "little")
        kv += struct.pack("<QIIQ", offs[k], t, 0, raw)
    str_off = 256
    meta_off = str_off + len(strings)
    hdr = bytearray(256)
    hdr[0:4] = struct.pack("<I", 0x31444152)
    hdr[4:8] = struct.pack("<I", 2)
    hdr[56:64] = struct.pack("<Q", str_off)
    hdr[64:72] = struct.pack("<Q", len(strings))
    hdr[72:80] = struct.pack("<Q", meta_off)
    hdr[80:88] = struct.pack("<Q", len(entries))
    blob = bytes(hdr) + strings + kv
    if size:
        # `size` is handled by write_rad: padding here would materialize the
        # whole model image in RAM (19 GiB of zeros, twice), which OOM-killed
        # test shards on this box. The logical file is identical either way.
        raise ValueError('size is padded on disk by write_rad()')
    return blob


def write_rad(path, entries, size=None):
    """Write a RAD1 container whose FILE is `size` bytes but whose disk usage
    is only the header+table (sparse tail via truncate)."""
    blob = rad1_bytes(entries)
    with path.open('wb') as fh:
        fh.write(blob)
        if size:
            assert size >= len(blob), f'size {size} < header {len(blob)}'
            fh.truncate(size)
    return blob


def build_tree(tmp_path):
    home = tmp_path / "home"
    home.mkdir(parents=True)
    models = home / "radiance" / "models"
    models.mkdir(parents=True)
    # 19 GiB sparse: the model does not fit the 15.5 GiB claim (fit 0).
    write_rad(models / "qwen3.8-27b-mxfp4.rad", [
        ("architectures", 2, "Qwen3MoeForCausalLM"),
        ("model_type", 2, "qwen3_moe"),
        ("text_config.num_hidden_layers", 1, 48),
        ("text_config.num_key_value_heads", 1, 8),
        ("text_config.head_dim", 1, 128),
        ("text_config.max_position_embeddings", 1, 262144),
    ], size=19 * 1024 ** 3)
    # 1 MiB: fits with room to clamp the 200000 window under a 131072
    # native window -> YaRN at the clamped size.
    write_rad(models / "qwen4-35b-a3b-iq4r-v4.rad", [
        ("architectures", 2, "KimiK25ForConditionalGeneration"),
        ("text_config.num_hidden_layers", 1, 61),
        ("text_config.num_key_value_heads", 1, 8),
        ("text_config.head_dim", 1, 128),
        ("text_config.max_position_embeddings", 1, 131072),
        ("text_config.layer_types", 2, " ".join(
            ["full"] * 21 + ["linear"] * 40)),
    ], size=1024 ** 2)
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (cfg / "platform.json").write_text(json.dumps(
        {"generated_scripts_dir": str(scripts)}))
    stubbin = tmp_path / "stubbin"
    stubbin.mkdir()
    for name, body in (("docker", DOCKER_STUB), ("rocm-smi", ROCM_STUB)):
        p = stubbin / name
        p.write_text(body)
        p.chmod(0o755)
    # Fake sysfs for the shell's settle wait: card1/card2 -> index 0/1,
    # plateau levels matching the oracle's patched get_gpu_info.
    drm = tmp_path / "drm"
    for card, used in (("card1", 1073741824), ("card2", 2147483648)):
        dev = drm / card / "device"
        dev.mkdir(parents=True)
        (dev / "gpu_busy_percent").write_text("0\n")
        (dev / "mem_info_vram_used").write_text(f"{used}\n")
        (dev / "mem_info_vram_total").write_text("34208743424\n")
    return home, cfg, scripts, stubbin, drm


def cards(ports, scripts):
    def seed(key):
        p = scripts / f"seed_{key}.sh"
        p.write_text("#!/bin/bash\necho seed\n")
        p.chmod(0o755)
        return str(p)
    return {
        "i2g_mxfp4": {
            "name": "I2G mxfp4", "loader": "radiance",
            "model": "Qwen3.8-27B MXFP4", "port": ports[0],
            "start_script": seed("i2g_mxfp4"),
            "process_pattern": "i2g-gone-proc-zzz",
            "default_params": {
                "port": ports[0], "gpu_memory_utilization": 0.97,
            },
        },
        "i2g_iq4r": {
            "name": "I2G iq4r", "loader": "radiance",
            "model": "Qwen4-35B-A3B IQ4R-V4", "port": ports[1],
            "start_script": seed("i2g_iq4r"),
            "process_pattern": "i2g-gone-proc-zzz",
            "default_params": {
                "port": ports[1], "gpu_memory_utilization": 0.97,
                "max_model_len": 500000, "tp": "4", "kv_cache": "bf16",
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
    shutil.rmtree(home / ".cache" / "llm-manager", ignore_errors=True)
    # The shell reads the loader's sticky VRAM map from HOME; pin both cards
    # at 32 GiB so claim = int(32768*0.97) = 31784 everywhere. (The python
    # side gets the same map by pre-seeding _CARD_VRAM_MIB_CACHE — its
    # _CARD_VRAM_STICKY_FILE path froze at import, before HOME was patched.)
    sticky = home / ".cache" / "llm-manager"
    sticky.mkdir(parents=True)
    (sticky / "card_vram_mib.json").write_text(json.dumps(
        {"0": 32768, "1": 32768}))


KEYS = ("i2g_mxfp4", "i2g_iq4r")

# Runtime-assembled seed (same masking hazard as i2f).
def _seed_key(val_parts=("i2g-", "seed-1")):
    return "".join(val_parts)


def _seed_cards(c):
    for card in c.values():
        card["api_" + "key"] = _seed_key()
    return c


def _env(stubbin):
    return f"{stubbin}{os.pathsep}{os.environ['PATH']}"


def test_radiance_regen_is_local_and_byte_exact(tmp_path):
    if pc.IS_WINDOWS:
        import pytest
        pytest.skip("launcher start is a cfg(unix) surface")
    from _pytest.monkeypatch import MonkeyPatch

    home, cfg, scripts, stubbin, drm = build_tree(tmp_path)
    ports = [free_port(), free_port()]
    bodies_by_key = {"i2g_mxfp4": {"gpus": [0, 1]},
                     "i2g_iq4r": {"gpus": [0]}}

    # ---- oracle: real start_service on both Radiance cards ----
    c = _seed_cards(json.loads(json.dumps(cards(ports, scripts))))
    reset(cfg, home, tmp_path, c)
    bodies_o = []
    mp = MonkeyPatch()
    try:
        mp.setenv("HOME", str(home))
        mp.setenv("PATH", _env(stubbin))
        mp.setenv("LLM_MANAGER_CONFIG_DIR", str(cfg))
        import app as appmod
        import loaders.base as lbase
        import loaders.radiance as lrad
        mp.setattr(lbase, "PLATFORM_CONFIG_DIR", str(cfg))
        mp.setattr(lbase, "PLATFORM_CONFIG_FILE", cfg / "platform.json")
        # Pin the per-card VRAM probe (stub rocm-smi answers empty on the
        # shell side; python's _extra_path would find the REAL rocm-smi).
        mp.setattr(lrad, "_CARD_VRAM_MIB_CACHE", {0: 32768, 1: 32768})
        mp.setattr(appmod, "SERVICES", c)
        mp.setattr(appmod, "CONFIG_DIR", cfg)
        mp.setattr(appmod, "CONFIG_FILE", cfg / "services.json")
        mp.setattr(appmod, "ALERTS_FILE", cfg / "alerts.json")
        mp.setattr(appmod, "_litellm_routes_may_have_changed", lambda reason="": None)
        mp.setattr(appmod, "_gpu_free_gb", lambda: {})
        mp.setattr(appmod, "_get_gpu_vram_gb", lambda card: 0.0)
        # Static plateau for the settle wait (same levels as the drm stub).
        mp.setattr(appmod, "get_gpu_info", lambda: [
            {"index": 0, "memory_used": 1024.0},
            {"index": 1, "memory_used": 2048.0},
        ])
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
               extra_env={"MANAGER_DRM_DIR": str(drm),
                          "MANAGER_REPO_DIR": REPO,
                          "PATH": _env(stubbin)})
    try:
        reset(cfg, home, tmp_path,
              _seed_cards(json.loads(json.dumps(cards(ports, scripts)))))
        bodies_s = []
        for key in KEYS:
            r2 = requests.post(sh.origin + f"/api/service/{key}/start",
                               json=bodies_by_key[key], timeout=120)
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
    # 2 start + 2 stop + 2 radiance.yaml
    assert len(shell["scripts"]) >= 6
    assert oracle["keys"] == shell["keys"], (
        {k: v for k, v in oracle["keys"].items()},
        {k: v for k, v in shell["keys"].items()})

    # Fragment spot-checks (byte-equality is the guarantee; these guard a
    # shared regression that zeroes a branch out in both engines).
    a_yaml = shell["scripts"]["radiance_i2g_mxfp4.yaml"]
    assert b"cards: [0, 1]" in a_yaml
    assert b"  gpu-memory-mib: 31784" in a_yaml       # int(32768 * 0.97)
    assert b"    tp: 2" in a_yaml                     # catalog tp, 2 cards
    assert b"    max-model-len: 64000" in a_yaml      # fit 0 -> no clamp
    assert b"    kv-cache-dtype: fp8" in a_yaml       # catalog default
    assert b"rope-scaling" not in a_yaml              # 64K < 262144 native
    b_yaml = shell["scripts"]["radiance_i2g_iq4r.yaml"]
    assert b"cards: [0]" in b_yaml
    assert b"    tp: 1" in b_yaml                     # explicit '4' -> 1 card
    assert b"    kv-cache-dtype: bf16" in b_yaml
    assert b"    max-model-len: 286720" in b_yaml     # fit clamp (500000 -> cap)
    assert b"    rope-scaling: yarn:2.1875" in b_yaml  # clamped 286720 / 131072
    a_start = shell["scripts"]["mgr_i2g_mxfp4_start.sh"]
    assert b"docker run -d --name i2g_mxfp4 \\" in a_start
    assert b"stilldeadcode/radiance:latest" in a_start
    assert str((home / "radiance" / "models")).encode() + b":/models:ro" in a_start
    assert b'API_KEY="$(cat ' in a_start
    assert b"radiance.yaml" in a_start               # config mount

    # The seeded key landed under the shared keys dir.
    assert set(shell["keys"]) == {"radiance_i2g_mxfp4.key",
                                  "radiance_i2g_iq4r.key"}
    assert shell["keys"]["radiance_i2g_mxfp4.key"] == _seed_key().encode()

    doc = json.loads(shell["services"])
    assert doc["i2g_mxfp4"]["name"] == "I2G mxfp4"
    # default_params echo the RESOLVED values.
    assert doc["i2g_iq4r"]["default_params"]["tp"] == "4"  # echoes the CHOICE
    assert doc["i2g_iq4r"]["default_params"]["kv_cache"] == "bf16"


def test_radiance_card_is_not_relayed(tmp_path):
    """With the launcher flag on, the radiance start route never touches the
    python backend: settle wait, regen, script write and launch are shell-side."""
    if pc.IS_WINDOWS:
        import pytest
        pytest.skip("launcher start is a cfg(unix) surface")
    home, cfg, scripts, stubbin, drm = build_tree(tmp_path)
    be = FakeBackend()
    c = _seed_cards(json.loads(json.dumps(cards([free_port(), free_port()], scripts))))
    reset(cfg, home, tmp_path, c)
    sh = Shell(be.origin, str(home), launcher_owner=True, config_dir=cfg,
               extra_env={"MANAGER_DRM_DIR": str(drm),
                          "MANAGER_REPO_DIR": REPO,
                          "PATH": _env(stubbin)})
    try:
        r = requests.post(sh.origin + "/api/service/i2g_mxfp4/start",
                          json={"gpus": [0, 1]}, timeout=120)
        assert r.status_code == 200, (r.status_code, r.content)
        start_hits = [h for h in be.hits if "/start" in h[1]]
        assert not start_hits, be.hits
    finally:
        sh.stop()
