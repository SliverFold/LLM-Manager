"""Phase E.8: the Hermes CLI-subprocess controls, answered by the shell.

  POST /api/theme/hermes              set_theme_hermes (per-profile skin)
  POST /api/hermes/profiles/remove    hermes_profiles_remove (guards + CLI)
  POST /api/hermes/context            set_hermes_context (slider + read-back)
  POST /api/hermes/switch             switch_hermes_port (base_url + restart)
  POST /api/service/<key>/gpus        set_service_gpus (sysfs-ordered picker)

The first four drive the `hermes` CLI as a subprocess, so the fixture is the
same stub-CLI pattern as E.7: every call logs its HERMES_HOME pin plus argv.
The three env families differ and the expected log lines encode that:
skin-set pins HERMES_HOME per profile, delete pins HERMES_HOME=hermes_root,
context/switch run with only the PATH addition (HERMES_HOME unset).

`systemctl` is stubbed on PATH too — the switch route would otherwise restart
the REAL hermes-gateway user service on the test host.

The gpus route needs no CLI: it needs the SAME amdgpu sysfs scan GET /api/gpu
answers from, reached through MANAGER_DRM_DIR (a tiny fake DRM tree, card1 =
32 GiB, card2 = 16 GiB). Strata's biggest-first reorder and the sorted-set
normalisation are pinned from it; an empty DRM dir must RELAY the whole
request (dead backend -> 5xx, services.json untouched).

The shell runs against a temp config tree and a port nothing listens on, and
HOME points at a temp Hermes tree, so nothing touches the live config/ or
the live :3000.
"""

import json
import os
import socket
import subprocess

import pytest

requests = pytest.importorskip("requests")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(REPO, "target", "release", "manager")

FAKE_CLI = """#!/usr/bin/env bash
{ printf 'HOME=%s' "${HERMES_HOME-<<UNSET>>}"
  for a in "$@"; do printf ' | %s' "$a"; done
  printf '\\n'; } >> "$FAKE_LOG"
if [ "$1" = profile ] && [ "$2" = delete ]; then rm -rf "$HERMES_HOME/profiles/$3"; fi
exit 0
"""

FAKE_SYSTEMCTL = """#!/usr/bin/env bash
{ printf 'SYSTEMCTL'
  for a in "$@"; do printf ' | %s' "$a"; done
  printf '\\n'; } >> "$FAKE_LOG"
exit 0
"""


def flask_body(payload) -> str:
    return (
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        + "\n"
    )


class Shell:
    def __init__(self, config_dir, hermes_root, log_path, extra_env=None):
        if not os.access(BIN, os.X_OK):
            pytest.skip(f"no release binary ({BIN}); run cargo build --release")
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        env = dict(os.environ)
        for k in ("BACKEND_ORIGIN", "LLM_MANAGER_CONFIG_DIR", "SHELL_PORT",
                  "MANAGER_DRM_DIR", "HERMES_HOME", "HERMES_BIN"):
            env.pop(k, None)
        dead = socket.socket()
        dead.bind(("127.0.0.1", 0))
        self.backend_port = dead.getsockname()[1]
        dead.close()
        env["BACKEND_ORIGIN"] = f"http://127.0.0.1:{self.backend_port}"
        env["LLM_MANAGER_CONFIG_DIR"] = str(config_dir)
        env["SHELL_PORT"] = str(self.port)
        env["SHELL_HOST"] = "127.0.0.1"
        env["STATIC_DIR"] = os.path.join(REPO, "frontend", "out")
        env["MANAGER_REPO_DIR"] = REPO
        # the whole point of the fixture: a temp ~/.hermes, a stub CLI and a
        # stub systemctl, all first on PATH.
        env["HOME"] = str(hermes_root)
        env["FAKE_LOG"] = str(log_path)
        binp = hermes_root / "bin"
        binp.mkdir(exist_ok=True)
        stub = binp / "hermes"
        stub.write_text(FAKE_CLI)
        stub.chmod(0o755)
        sc = binp / "systemctl"
        sc.write_text(FAKE_SYSTEMCTL)
        sc.chmod(0o755)
        env["PATH"] = f"{binp}{os.pathsep}{env.get('PATH', '')}"
        env["HERMES_BIN"] = str(stub)
        if extra_env:
            env.update(extra_env)
        log = open(os.devnull, "w")
        self.proc = subprocess.Popen([BIN, "shell"], env=env, cwd=REPO,
                                     stdout=log, stderr=log)
        import time
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                requests.get(f"http://127.0.0.1:{self.port}/.shell/info", timeout=1)
                return
            except Exception:
                time.sleep(0.1)
        self.proc.kill()
        raise RuntimeError("shell fixture did not come up")

    def post(self, path, payload):
        return requests.post(
            f"http://127.0.0.1:{self.port}{path}", json=payload, timeout=5
        )

    def kill(self):
        self.proc.kill()
        self.proc.wait(timeout=5)


CARDS = [("card1", "34208743424"), ("card2", "17179869184")]  # 32 GiB, 16 GiB


def build_drm(root):
    for card, total in CARDS:
        d = root / card / "device"
        d.mkdir(parents=True)
        (d / "mem_info_vram_total").write_text(total + "\n")
        (d / "mem_info_vram_used").write_text("0\n")
        (d / "gpu_busy_percent").write_text("0\n")
    (root / "renderD128").mkdir()
    return root


@pytest.fixture()
def env(tmp_path):
    cfg = tmp_path / "config"
    cfg.mkdir()
    hroot = tmp_path / "home"
    hermes = hroot / ".hermes"
    for name in ("", "a", "b", "gone", ".hidden"):
        d = hermes / "profiles" / name if name else hermes
        d.mkdir(parents=True)
    # theme set only touches homes that own a config.yaml — .hidden lacks one
    for d in (hermes, hermes / "profiles" / "a", hermes / "profiles" / "b",
              hermes / "profiles" / "gone"):
        (d / "config.yaml").write_text("display:\n  skin: default\n")
    # a custom skin so 'fixture' is in the valid list (the CLI stub lists none)
    skins = hermes / "skins"
    skins.mkdir()
    (skins / "fixture.yml").write_text("name: fixture\n")
    log = tmp_path / "cli.log"
    log.touch()
    drm = build_drm(tmp_path / "drm")
    sh = Shell(cfg, hroot, log, extra_env={"MANAGER_DRM_DIR": str(drm)})
    try:
        yield sh, cfg, hroot, log
    finally:
        sh.kill()


def calls(log):
    return log.read_text().splitlines()


# ---------------------------------------------------------------------------


def test_theme_unknown_skin_rejects_without_the_cli(env):
    sh, _cfg, _hroot, log = env
    r = sh.post("/api/theme/hermes", {"skin": "nope"})
    assert r.status_code == 400
    assert r.text == flask_body(
        {"success": False, "error": "Unknown skin: 'nope'"}
    )
    # validating the name still runs `hermes skin list` (as Python does);
    # what must NOT appear is the per-profile config-set.
    assert all("display.skin" not in c for c in calls(log))


def test_theme_set_loops_homes_with_pinned_env(env):
    sh, _cfg, hroot, log = env
    r = sh.post("/api/theme/hermes", {"skin": "fixture"})
    assert r.status_code == 200
    assert r.text == flask_body({
        "success": True,
        "results": [
            {"profile": "default", "ok": True, "detail": ""},
            {"profile": "a", "ok": True, "detail": ""},
            {"profile": "b", "ok": True, "detail": ""},
            {"profile": "gone", "ok": True, "detail": ""},
        ],
    })
    hermes = hroot / ".hermes"
    assert calls(log) == [
        f"HOME={hermes} | skin | list",
        f"HOME={hermes} | config | set | display.skin | fixture",
        f"HOME={hermes / 'profiles' / 'a'} | config | set | display.skin | fixture",
        f"HOME={hermes / 'profiles' / 'b'} | config | set | display.skin | fixture",
        f"HOME={hermes / 'profiles' / 'gone'} | config | set | display.skin | fixture",
    ]


def test_context_guard_then_set_plus_readback(env):
    sh, _cfg, _hroot, log = env
    for payload, msg in [
        ({}, "context_length is required"),
        ({"context_length": None}, "context_length is required"),
        ({"context_length": "245k"}, "context_length must be an integer"),
        ({"context_length": 262145}, "context_length must be 0-262144"),
    ]:
        r = sh.post("/api/hermes/context", payload)
        assert r.status_code == 400
        assert r.text == flask_body({"success": False, "message": msg})
    assert calls(log) == []
    r = sh.post("/api/hermes/context", {"context_length": 4096})
    assert r.status_code == 200
    assert r.text == flask_body({
        "success": True,
        "message": "Hermes context_length set to 4096",
        "context_length": 4096,
    })
    # set, then the verify read; PATH-only env, so HERMES_HOME is unset
    assert calls(log) == [
        "HOME=<<UNSET>> | config | set | model.context_length | 4096",
        "HOME=<<UNSET>> | config | get | model.context_length",
    ]


def test_switch_guard_then_switch_restarts_gateway(env):
    sh, _cfg, _hroot, log = env
    for payload in [{}, {"port": 80}, {"port": 0}, {"port": 70000}]:
        r = sh.post("/api/hermes/switch", payload)
        assert r.status_code == 400
        assert r.text == flask_body({"success": False, "message": "Invalid port"})
    assert calls(log) == []
    r = sh.post("/api/hermes/switch", {"port": 8081})
    assert r.status_code == 200
    assert r.text == flask_body({
        "success": True,
        "message": ("Hermes switched to port 8081 "
                    "(http://127.0.0.1:8081/v1). Gateway restarting."),
        "port": 8081,
        "base_url": "http://127.0.0.1:8081/v1",
    })
    assert calls(log) == [
        "HOME=<<UNSET>> | config | set | model.base_url | http://127.0.0.1:8081/v1",
        "SYSTEMCTL | --user | restart | hermes-gateway",
    ]


def test_remove_guards_404_and_real_delete(env):
    sh, _cfg, hroot, log = env
    for payload in [{"profile": ""}, {"profile": "default"}, {"profile": "a/b"},
                    {"profile": ".."}, {"profile": ".hidden"}]:
        r = sh.post("/api/hermes/profiles/remove", payload)
        assert r.status_code == 400
        assert r.text == flask_body({"success": False, "message": "invalid profile name"})
    assert calls(log) == []
    r = sh.post("/api/hermes/profiles/remove", {"profile": "ghost"})
    assert r.status_code == 404
    assert r.text == flask_body({"success": False, "message": "profile not found"})
    assert calls(log) == []
    r = sh.post("/api/hermes/profiles/remove", {"profile": "gone"})
    assert r.status_code == 200
    assert r.text == flask_body({"success": True, "message": "Profile gone removed"})
    assert not (hroot / ".hermes" / "profiles" / "gone").exists()
    # delete pins HERMES_HOME=hermes_root (NOT the profile home)
    assert calls(log) == [
        f"HOME={hroot / '.hermes'} | profile | delete | gone | -y"
    ]


def test_gpus_lmstudio_sorted_set_evenly(env):
    sh, cfg, _hroot, log = env
    (cfg / "services.json").write_text(json.dumps({"lm": {"loader": "lmstudio"}}))
    r = sh.post("/api/service/lm/gpus", {"gpus": [1, 1, 0]})
    assert r.status_code == 200
    assert r.text == flask_body({
        "success": True, "message": "GPU selection saved",
        "gpus": [0, 1], "tp": "2",
    })
    svc = json.loads((cfg / "services.json").read_text())
    assert svc["lm"]["default_params"] == {
        "gpus": [0, 1], "lmstudio_gpu_strategy": "evenly",
    }
    assert calls(log) == []


def test_gpus_strata_biggest_card_first(tmp_path):
    # sizes REVERSED vs the shared fixture (card1 = 8 GiB, card2 = 32 GiB):
    # a plain sorted-set would answer [0, 1]; _strata_gpu_order must flip it
    # to [1, 0] — biggest card first.
    drm = tmp_path / "drm-rev"
    for card, total in (("card1", "8589934592"), ("card2", "34208743424")):
        d = drm / card / "device"
        d.mkdir(parents=True)
        (d / "mem_info_vram_total").write_text(total + "\n")
        (d / "mem_info_vram_used").write_text("0\n")
        (d / "gpu_busy_percent").write_text("0\n")
    (drm / "renderD128").mkdir()
    cfg = tmp_path / "config3"
    cfg.mkdir()
    (cfg / "services.json").write_text(json.dumps({"st": {"loader": "strata"}}))
    hroot = tmp_path / "home3"
    hroot.mkdir()
    log = tmp_path / "cli3.log"
    log.touch()
    sh = Shell(cfg, hroot, log, extra_env={"MANAGER_DRM_DIR": str(drm)})
    try:
        r = sh.post("/api/service/st/gpus", {"gpus": [0, 1]})
        assert r.status_code == 200
        assert r.text == flask_body({
            "success": True, "message": "GPU selection saved",
            "gpus": [1, 0], "tp": "2",
        })
    finally:
        sh.kill()


def test_gpus_without_sysfs_relays_whole(tmp_path):
    empty = tmp_path / "nodrm"
    empty.mkdir()
    cfg = tmp_path / "config2"
    cfg.mkdir()
    (cfg / "services.json").write_text(json.dumps({"lm": {"loader": "lmstudio"}}))
    hroot = tmp_path / "home2"
    hroot.mkdir()
    log = tmp_path / "cli2.log"
    log.touch()
    sh = Shell(cfg, hroot, log, extra_env={"MANAGER_DRM_DIR": str(empty)})
    try:
        r = sh.post("/api/service/lm/gpus", {"gpus": [0]})
        assert r.status_code >= 500  # dead backend: the whole call relayed
        assert calls(log) == []
        # nothing was written locally
        assert json.loads((cfg / "services.json").read_text()) == {
            "lm": {"loader": "lmstudio"}
        }
    finally:
        sh.kill()
