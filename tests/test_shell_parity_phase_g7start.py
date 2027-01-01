"""G.7 (launcher start): POST /api/service/<key>/start answered by the Rust shell.
(Named g7start to avoid the existing g7 file, which covers stop branches.)

Flag OFF        -> the route relays the fake backend's bytes untouched.
Flag ON         -> model cards with loader llama_cpp/vllm/paiton are
                   answered locally (regen.rs, I.2a-c); model cards with
                   the lmstudio loader and cards whose loader is
                   radiance STILL relays (byte-compared); strata moved
                   local in I.2f; everything
                   else the shell answers locally. The oracle is
                   the REAL app.py start_service through app.test_client()
                   with SERVICES injected.

Safety: no real model is ever served — model-bearing and gated cards only
relay; executing cards run stub bash scripts. The docker claim guard is
neutralized on BOTH engines (oracle: _gpu_free_gb -> {}; shell: an empty
MANAGER_DRM_DIR), so nothing depends on live VRAM at test time. The docker
start-clear branches are pinned by the g7d* tests below: a PATH stub answers
app.py's EXACT docker calls (ps -a --filter / inspect {{.State.Status}} /
ps -a {{.Names}}|{{.State}}|{{.Ports}} / rm -f), and the 'container' holding
the port is a real listener process the stub kills on rm, so the port really
frees and the start really proceeds. The docker-proxy branch is NOT wall-
clock tested: both engines scan the real process table for docker-proxy and
the live docker-proxy cmdlines (-use-listen-fd, no -proxy-listen) were
reviewed against both implementations instead.

Run: .venv/bin/python -m pytest tests/test_shell_parity_phase_g7start.py
"""
import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

import requests

sys.path.insert(0, Path(__file__).resolve().parent)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from test_shell_parity_phase_g6 import (  # noqa: E402
    FakeBackend, Shell, norm, spawn_stub)
import platform_compat as pc  # noqa: E402

START_OK = "#!/bin/bash\necho started\n"
START_FAIL = "#!/bin/bash\necho boom >&2\nexit 1\n"


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def card_fixture(tmp_path, tag):
    scripts = tmp_path / "scripts"
    scripts.mkdir(exist_ok=True)
    ok = scripts / "start_ok.sh"
    ok.write_text(START_OK)
    ok.chmod(0o755)
    bad = scripts / "start_fail.sh"
    bad.write_text(START_FAIL)
    bad.chmod(0o755)
    return {
        f"{tag}_script": {
            "name": "G7 Script", "start_script": str(ok),
            "port": free_port(), "process_pattern": f"{tag}-gone-proc-zzz",
        },
        f"{tag}_fail": {
            "name": "G7 Fail", "start_script": str(bad),
            "port": free_port(), "process_pattern": f"{tag}-gone-proc-zzz",
        },
        f"{tag}_missing": {
            "name": "G7 Missing", "port": free_port(),
        },
        f"{tag}_save": {
            "name": "G7 Save", "start_script": str(ok),
            "port": free_port(), "default_params": {"vendor": "x"},
        },
        f"{tag}_running": {
            "name": "G7 Running", "start_script": str(ok),
            "port": free_port(), "process_pattern": f"{tag}-run-proc",
        },
        f"{tag}_model": {
            "name": "G7 Model", "model": "Some/Model", "loader": "ollama",
            "port": free_port(),
        },
        f"{tag}_radiance": {
            "name": "G7 Radiance", "loader": "radiance",
            "start_script": str(ok), "port": free_port(),
        },
        # strata moved local in I.2f (covered by test_shell_parity_phase_i2f's
        # not-relayed test); keeping it here would assert the OLD relay premise.
    }


def make_cfg(tmp_path, name, cards):
    cfg = tmp_path / name
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "services.json").write_text(json.dumps(cards))
    return cfg


def oracle_env(mp, appmod, cards, cfg, bells):
    """Point the oracle app at the scratch tree; silence gateway bells and
    live-VRAM reads (the shell side neutralizes both via empty MANAGER_DRM_DIR)."""
    mp.setattr(appmod, "SERVICES", cards)
    mp.setattr(appmod, "CONFIG_DIR", cfg)
    mp.setattr(appmod, "CONFIG_FILE", cfg / "services.json")
    mp.setattr(appmod, "ALERTS_FILE", cfg / "alerts.json")
    mp.setattr(appmod, "_litellm_routes_may_have_changed",
               lambda reason="": bells.append(reason))
    mp.setattr(appmod, "_gpu_free_gb", lambda: {})


def norm_pid(msg):
    return re.sub(r"pid \d+", "pid N", msg)


def test_flag_off_relays_bytes_untouched(tmp_path):
    be = FakeBackend()
    home = tmp_path / "home"
    home.mkdir()
    cfg = make_cfg(tmp_path, "cfg", {})
    sh = Shell(be.origin, str(home), launcher_owner=False, config_dir=cfg)
    try:
        r = requests.post(sh.origin + "/api/service/relayed_card/start",
                          json={"gpus": [0]}, timeout=5)
        b = requests.post(be.origin + "/api/service/relayed_card/start",
                          json={"gpus": [0]}, timeout=5)
        assert r.status_code == b.status_code
        assert r.content == b.content
    finally:
        sh.stop()


def test_gated_cards_still_relay_when_owned(tmp_path):
    """model-bearing cards whose loader still lives in Python (ollama) and
    radiance (Python-only side effects) still relay with the flag ON —
    llama.cpp/vllm/paiton moved in I.2a-c, lmstudio in I.2d, unsloth in
    I.2e, strata in I.2f. Owned kinds are covered by the script parity
    tests."""
    be = FakeBackend()
    home = tmp_path / "home"
    home.mkdir()
    cards = card_fixture(tmp_path, "g7relay")
    cfg = make_cfg(tmp_path, "cfg", cards)
    sh = Shell(be.origin, str(home), launcher_owner=True, config_dir=cfg)
    try:
        for key in ("g7relay_model", "g7relay_radiance"):
            r = requests.post(sh.origin + f"/api/service/{key}/start",
                              json={}, timeout=5)
            b = requests.post(be.origin + f"/api/service/{key}/start",
                              json={}, timeout=5)
            assert r.status_code == b.status_code, key
            assert r.content == b.content, key
    finally:
        sh.stop()


def test_validation_and_crash_shapes_byte_exact(tmp_path):
    """No process is touched on these: the shell's bytes equal flask's."""
    import app as appmod
    from _pytest.monkeypatch import MonkeyPatch

    if pc.IS_WINDOWS:
        import pytest
        pytest.skip("launcher start is a cfg(unix) surface")

    tag = "g7shapes"
    home = tmp_path / "home"
    home.mkdir()

    cases = [
        {}, {"gpus": [99]}, {"gpus": ["0"]}, {"gpus": 3},
        {"port": 80}, {"port": 70000},
        {"tensor_parallel_size": 0}, {"tensorParallelSize": 20},
        {"gpuUtil": 0.05}, {"gpu_memory_utilization": 0.99},
        {"max_model_len": 10},
        {"dtype": "bad"},
        {"kv_cache": "bad"},
        {"cpu_offload_gb": "x"}, {"cpu_offload_gb": 9999},
        {"parallelMode": "xy"},
        # un-wrapped int()/float() on poisoned values -> global errorhandler
        {"port": {"a": 1}}, {"gpuUtil": "abc"},
        {"tensor_parallel_size": None}, {"maxModelLen": [1]},
    ]

    # --- oracle pass ---
    cards_o = card_fixture(tmp_path, tag)
    cfg_o = make_cfg(tmp_path, "cfg-o", cards_o)
    mp = MonkeyPatch()
    oracle = {}
    try:
        oracle_env(mp, appmod, cards_o, cfg_o, [])
        tc = appmod.app.test_client()
        for body in cases:
            r = tc.post(f"/api/service/{tag}_missing/start", json=body)
            oracle[json.dumps(body, sort_keys=True)] = (r.status_code,
                                                        r.get_data())
    finally:
        mp.undo()

    # --- shell pass (same card names, fresh fixture) ---
    cards_s = card_fixture(tmp_path, tag)
    cfg_s = make_cfg(tmp_path, "shell-cfg", cards_s)
    be = FakeBackend()
    sh = Shell(be.origin, str(home), launcher_owner=True, config_dir=cfg_s,
               extra_env={"MANAGER_DRM_DIR": str(tmp_path / "nodrm")})
    try:
        for body_j, (o_code, o_bytes) in oracle.items():
            body = json.loads(body_j)
            s = requests.post(sh.origin + f"/api/service/{tag}_missing/start",
                              json=body, timeout=5)
            assert s.status_code == o_code, (body_j, o_code, s.status_code)
            if b"must be one of" in o_bytes and b"'" in o_bytes:
                # dtype message renders a python set — repr order is hash
                # randomization; compare prefix + the token set.
                o_msg = json.loads(o_bytes)["message"]
                s_msg = s.json()["message"]
                assert o_msg.split("one of")[0] == s_msg.split("one of")[0]
                assert sorted(re.findall(r"'[a-z0-9_]+'", o_msg)) == \
                    sorted(re.findall(r"'[a-z0-9_]+'", s_msg)), (o_msg, s_msg)
            else:
                assert s.content == o_bytes, (body_j, o_bytes, s.content)
    finally:
        sh.stop()


def test_running_and_missing_shapes(tmp_path):
    """already-running + missing-config cards: byte-exact both engines."""
    import app as appmod
    from _pytest.monkeypatch import MonkeyPatch

    tag = "g7run"
    home = tmp_path / "home"
    home.mkdir()
    stubs = []
    mp = MonkeyPatch()
    be = FakeBackend()
    sh = None
    try:
        cards_o = card_fixture(tmp_path, tag)
        cfg_o = make_cfg(tmp_path, "cfg-o", cards_o)
        oracle_env(mp, appmod, cards_o, cfg_o, [])
        stubs.append(spawn_stub(f"{tag}-run-proc"))
        tc = appmod.app.test_client()
        o_run = tc.post(f"/api/service/{tag}_running/start")
        o_miss = tc.post(f"/api/service/{tag}_missing/start")
        assert o_run.status_code == 200, o_run.get_data()
        assert o_run.get_json()["message"] == "Service already running"
        mp.undo()

        cards_s = card_fixture(tmp_path, tag)  # same pattern -> shared stub
        cfg_s = make_cfg(tmp_path, "shell-cfg", cards_s)
        sh = Shell(be.origin, str(home), launcher_owner=True, config_dir=cfg_s,
                   extra_env={"MANAGER_DRM_DIR": str(tmp_path / "nodrm")})
        s_run = requests.post(sh.origin + f"/api/service/{tag}_running/start",
                              timeout=10)
        assert s_run.status_code == o_run.status_code
        assert s_run.content == o_run.get_data()
        s_miss = requests.post(sh.origin + f"/api/service/{tag}_missing/start",
                               timeout=10)
        assert s_miss.status_code == o_miss.status_code
        assert s_miss.content == o_miss.get_data()
    finally:
        mp.undo()
        for p in stubs:
            try:
                p.kill()
            except Exception:
                pass
        pc.kill_matching(f"{tag}-run-proc")
        if sh:
            sh.stop()


def test_script_success_failure_parity(tmp_path):
    """start_script success and failure: identical JSON both engines; the
    shell rings the gateway routes bell on success."""
    import app as appmod
    from _pytest.monkeypatch import MonkeyPatch

    tag = "g7script"
    home = tmp_path / "home"
    home.mkdir()
    mp = MonkeyPatch()
    be = FakeBackend()
    sh = None
    try:
        cards_o = card_fixture(tmp_path, tag)
        cfg_o = make_cfg(tmp_path, "cfg-o", cards_o)
        bells = []
        oracle_env(mp, appmod, cards_o, cfg_o, bells)
        tc = appmod.app.test_client()
        o_ok = tc.post(f"/api/service/{tag}_script/start", json={})
        o_bad = tc.post(f"/api/service/{tag}_fail/start", json={})
        assert o_ok.status_code == 200 and o_ok.get_json()["success"] is True
        assert o_ok.get_json()["output"] == "started\n"
        assert o_bad.get_json()["message"] == "Failed to start service"
        assert o_bad.get_json()["error"] == "boom\n"
        assert "warnings" not in o_bad.get_json()
        assert bells == [f"service start: {tag}_script"]
        mp.undo()

        cards_s = card_fixture(tmp_path, tag)
        cfg_s = make_cfg(tmp_path, "shell-cfg", cards_s)
        sh = Shell(be.origin, str(home), launcher_owner=True, config_dir=cfg_s,
                   extra_env={"MANAGER_DRM_DIR": str(tmp_path / "nodrm")})
        s_ok = requests.post(sh.origin + f"/api/service/{tag}_script/start",
                             json={}, timeout=20)
        s_bad = requests.post(sh.origin + f"/api/service/{tag}_fail/start",
                              json={}, timeout=20)
        assert norm(o_ok.get_json()) == norm(s_ok.json()), s_ok.content
        assert norm(o_bad.get_json()) == norm(s_bad.json()), s_bad.content
        bells_post = [h for h in be.hits
                      if h[1] == "/api/gateway/routes-changed"]
        assert len(bells_post) == 1
    finally:
        mp.undo()
        if sh:
            sh.stop()


def test_save_as_default_rewrites_services_json(tmp_path):
    """saveAsDefault: the merged default_params the shell writes equal the
    oracle's (parsed compare; un-listed body fields must NOT persist)."""
    import app as appmod
    from _pytest.monkeypatch import MonkeyPatch

    tag = "g7save"
    home = tmp_path / "home"
    home.mkdir()
    mp = MonkeyPatch()
    be = FakeBackend()
    sh = None
    try:
        cards_o = card_fixture(tmp_path, tag)
        cfg_o = make_cfg(tmp_path, "cfg-o", cards_o)
        oracle_env(mp, appmod, cards_o, cfg_o, [])
        tc = appmod.app.test_client()
        o = tc.post(f"/api/service/{tag}_save/start", json={
            "saveAsDefault": True, "gpus": [1],
            "port": cards_o[f"{tag}_save"]["port"],
            "max_model_len": 4096, "dtype": "float16", "extra_unlisted": 7})
        assert o.status_code == 200 and o.get_json()["success"] is True, \
            o.get_data()
        saved_o = json.loads((cfg_o / "services.json").read_text())
        mp.undo()

        cards_s = card_fixture(tmp_path, tag)
        cfg_s = make_cfg(tmp_path, "shell-cfg", cards_s)
        sh = Shell(be.origin, str(home), launcher_owner=True, config_dir=cfg_s,
                   extra_env={"MANAGER_DRM_DIR": str(tmp_path / "nodrm")})
        s = requests.post(sh.origin + f"/api/service/{tag}_save/start",
                          json={"saveAsDefault": True, "gpus": [1],
                                "port": cards_s[f"{tag}_save"]["port"],
                                "max_model_len": 4096, "dtype": "float16",
                                "extra_unlisted": 7},
                          timeout=20)
        assert s.status_code == 200 and s.json()["success"] is True, s.content
        saved_s = json.loads((cfg_s / "services.json").read_text())

        dp_o = saved_o[f"{tag}_save"]["default_params"]
        dp_s = saved_s[f"{tag}_save"]["default_params"]
        p_o, p_s = dp_o.pop("port"), dp_s.pop("port")
        assert dp_o == dp_s, (dp_o, dp_s)
        assert p_o == cards_o[f"{tag}_save"]["port"]
        assert p_s == cards_s[f"{tag}_save"]["port"]
        assert dp_o["gpus"] == [1] and dp_o["vendor"] == "x"
        assert dp_o["tensor_parallel_size"] == 1
        assert dp_o["max_model_len"] == 4096 and dp_o["dtype"] == "float16"
        assert "extra_unlisted" not in dp_o and "saveAsDefault" not in dp_o
    finally:
        mp.undo()
        if sh:
            sh.stop()


def test_port_in_use_409_holder_report(tmp_path):
    """A foreign listener holds the card's port: identical 409 (pids equal)."""
    import app as appmod
    from _pytest.monkeypatch import MonkeyPatch

    tag = "g7port"
    home = tmp_path / "home"
    home.mkdir()
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    mp = MonkeyPatch()
    be = FakeBackend()
    sh = None
    try:
        cards_o = card_fixture(tmp_path, tag)
        cards_o[f"{tag}_script"]["port"] = port
        cfg_o = make_cfg(tmp_path, "cfg-o", cards_o)
        oracle_env(mp, appmod, cards_o, cfg_o, [])
        tc = appmod.app.test_client()
        o = tc.post(f"/api/service/{tag}_script/start", json={"port": port})
        assert o.status_code == 409, o.get_data()
        mp.undo()

        cards_s = card_fixture(tmp_path, tag)
        cards_s[f"{tag}_script"]["port"] = port
        cfg_s = make_cfg(tmp_path, "shell-cfg", cards_s)
        sh = Shell(be.origin, str(home), launcher_owner=True, config_dir=cfg_s,
                   extra_env={"MANAGER_DRM_DIR": str(tmp_path / "nodrm")})
        s = requests.post(sh.origin + f"/api/service/{tag}_script/start",
                          json={"port": port}, timeout=30)
        assert s.status_code == 409, s.content
        o_msg = o.get_json()["message"]
        s_msg = s.json()["message"]
        assert o_msg.startswith(f"Port {port} is already in use — "), o_msg
        assert norm_pid(o_msg) == norm_pid(s_msg), (o_msg, s_msg)
    finally:
        mp.undo()
        listener.close()
        if sh:
            sh.stop()


# ---- docker start-clear branches (g7d*) ---------------------------------
# The stub answers ONLY app.py's exact start-path docker calls; a fake
# 'container' publishing a port is a real listener process, and 'rm -f'
# kills it so the port genuinely frees (no 150 s deadline races).
DOCKER_STUB = r"""#!/bin/bash
fmt=""
filter=""
prev=""
for a in "$@"; do
  case "$prev" in --format) fmt="$a";; --filter) filter="$a";; esac
  prev="$a"
done
D="$G7_DOCKER_DIR"
case "$1" in
  ps)
    if [ -n "$filter" ]; then
      name=$(echo "$filter" | sed 's#^name=\^/\(.*\)\$$#\1#')
      [ -f "$D/up_$name" ] && awk '{print $2}' "$D/up_$name"
      exit 0
    fi
    for f in "$D"/up_*; do
      [ -e "$f" ] || continue
      awk '{print $1"|"$2"|"$3}' "$f"
    done
    exit 0;;
  inspect)
    nm="$2"
    if [ -f "$D/up_$nm" ]; then
      read -r _ st _ < "$D/up_$nm"
      echo "$st"
      exit 0
    fi
    echo "Error: No such object: $nm" >&2
    exit 1;;
  rm)
    nm="$3"
    if [ -f "$D/up_$nm" ] && [ -f "$D/pid_$nm" ]; then
      kill -9 "$(cat "$D/pid_$nm")" 2>/dev/null || true
    fi
    rm -f "$D/up_$nm"
    exit 0;;
  *) exit 0;;
esac
"""


def docker_env(mp, tmp_path):
    """PATH stub + G7_DOCKER_DIR for BOTH engines (flask subprocess and the
    shell process inherit os.environ; Shell copies it at construction)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    stub = bin_dir / "docker"
    stub.write_text(DOCKER_STUB)
    stub.chmod(0o755)
    dd = tmp_path / "docker-state"
    dd.mkdir(exist_ok=True)
    mp.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    mp.setenv("G7_DOCKER_DIR", str(dd))
    return dd


def ctr_up(dd, name, port):
    (dd / f"up_{name}").write_text(f"{name} created 127.0.0.1:{port}->8080/tcp\n")


def ctr_up_running(dd, name, port):
    (dd / f"up_{name}").write_text(f"{name} running 127.0.0.1:{port}->8080/tcp\n")


def start_card(tmp_path, key, port, extra=None):
    """One container card; `extra` adds SIBLING cards (e.g. a foreign owner)."""
    scripts = tmp_path / f"scripts-{key}"
    scripts.mkdir(exist_ok=True)
    ok = scripts / "start_ok.sh"
    ok.write_text(START_OK)
    ok.chmod(0o755)
    card = {"name": key, "kind": "vllm", "container_name": key, "port": port,
            "default_params": {"port": port},
            "start_script": str(ok), "enabled": True}
    cards = {key: card}
    if extra:
        cards.update(extra)
    return cards


def hold_port(port, pidfile):
    """Real LISTEN holder for the fake container; writes its pid."""
    p = subprocess.Popen(
        [sys.executable, "-c",
         f"import socket,time\n"
         f"s=socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR,1)\n"
         f"s.bind(('127.0.0.1',{port})); s.listen(1)\n"
         f"open({str(pidfile)!r},'w').write(str(__import__('os').getpid()))\n"
         f"time.sleep(120)"])
    time.sleep(1.2)  # past the 1 s proc/port scan TTL on both engines
    return p


def test_docker_stale_container_start_parity(tmp_path):
    """Own container 'created', its port still held by it: the start clears
    it (inspect OK -> rm -f -> port frees) and succeeds identically."""
    import app as appmod
    from _pytest.monkeypatch import MonkeyPatch

    tag = "g7d1"
    home = tmp_path / "home"
    home.mkdir()
    mp = MonkeyPatch()
    be = FakeBackend()
    sh = None
    listeners = []
    try:
        dd = docker_env(mp, tmp_path)
        cards_o = start_card(tmp_path, f"{tag}ctr", free_port())
        port = cards_o[f"{tag}ctr"]["port"]
        cfg_o = make_cfg(tmp_path, "cfg-o", cards_o)
        oracle_env(mp, appmod, cards_o, cfg_o, [])
        ctr_up(dd, f"{tag}ctr", port)
        ls = hold_port(port, dd / f"pid_{tag}ctr")
        listeners.append(ls)
        tc = appmod.app.test_client()
        o = tc.post(f"/api/service/{tag}ctr/start", json={})
        assert o.status_code == 200, o.get_data()
        assert not (dd / f"up_{tag}ctr").exists()
        ls.wait(timeout=5)  # the stub really killed the holder

        cards_s = start_card(tmp_path, f"{tag}ctr", port)  # same port
        cfg_s = make_cfg(tmp_path, "shell-cfg", cards_s)
        sh = Shell(be.origin, str(home), launcher_owner=True, config_dir=cfg_s,
                   extra_env={"MANAGER_DRM_DIR": str(tmp_path / "nodrm")})
        ctr_up(dd, f"{tag}ctr", port)
        ls2 = hold_port(port, dd / f"pid_{tag}ctr")
        listeners.append(ls2)
        s = requests.post(sh.origin + f"/api/service/{tag}ctr/start",
                          json={}, timeout=30)
        assert s.status_code == 200, s.content
        assert norm(o.get_json()) == norm(s.json()), (o.get_json(), s.json())
        assert not (dd / f"up_{tag}ctr").exists()
        ls2.wait(timeout=5)
        bells = [h for h in be.hits if h[1] == "/api/gateway/routes-changed"]
        assert len(bells) == 1
    finally:
        mp.undo()
        for p in listeners:
            try:
                p.kill()
            except Exception:
                pass
        if sh:
            sh.stop()


def test_docker_foreign_tracked_container_409(tmp_path):
    """Port held by ANOTHER card's running container: identical 409 naming
    the container, its state, its owning card and the advice."""
    import app as appmod
    from _pytest.monkeypatch import MonkeyPatch

    tag = "g7d2"
    home = tmp_path / "home"
    home.mkdir()
    mp = MonkeyPatch()
    be = FakeBackend()
    sh = None
    listeners = []
    try:
        dd = docker_env(mp, tmp_path)
        foreign = f"{tag}foreign"
        cards_o = start_card(tmp_path, f"{tag}card", free_port(),
                             extra={foreign: {"name": "G7 Foreign Card",
                                              "kind": "vllm",
                                              "container_name": foreign,
                                              "port": 8932, "enabled": False}})
        port = cards_o[f"{tag}card"]["port"]
        cfg_o = make_cfg(tmp_path, "cfg-o", cards_o)
        oracle_env(mp, appmod, cards_o, cfg_o, [])
        ctr_up_running(dd, foreign, port)
        listeners.append(hold_port(port, dd / f"pid_{foreign}"))
        tc = appmod.app.test_client()
        o = tc.post(f"/api/service/{tag}card/start", json={})
        assert o.status_code == 409, o.get_data()
        assert (dd / f"up_{foreign}").exists(), "oracle cleared a tracked container"

        cards_s = start_card(tmp_path, f"{tag}card", port,
                             extra={foreign: {"name": "G7 Foreign Card",
                                              "kind": "vllm",
                                              "container_name": foreign,
                                              "port": 8932, "enabled": False}})
        cfg_s = make_cfg(tmp_path, "shell-cfg", cards_s)
        sh = Shell(be.origin, str(home), launcher_owner=True, config_dir=cfg_s,
                   extra_env={"MANAGER_DRM_DIR": str(tmp_path / "nodrm")})
        s = requests.post(sh.origin + f"/api/service/{tag}card/start",
                          json={}, timeout=30)
        assert s.status_code == 409, s.content
        assert o.get_data() == s.content, (o.get_data(), s.content)
        msg = s.json()["message"]
        assert f"container '{foreign}' [running, card {foreign}]" in msg, msg
        assert f"docker rm -f {foreign}" in msg, msg
        assert (dd / f"up_{foreign}").exists(), "shell cleared a tracked container"
    finally:
        mp.undo()
        for p in listeners:
            try:
                p.kill()
            except Exception:
                pass
        if sh:
            sh.stop()


def test_docker_untracked_leftover_cleared(tmp_path):
    """Port held by a DELETED card's leftover container: inspect of our own
    name fails, the stray is untracked -> rm -f clears it and the start
    proceeds identically."""
    import app as appmod
    from _pytest.monkeypatch import MonkeyPatch

    tag = "g7d3"
    home = tmp_path / "home"
    home.mkdir()
    mp = MonkeyPatch()
    be = FakeBackend()
    sh = None
    listeners = []
    try:
        dd = docker_env(mp, tmp_path)
        stray = f"{tag}leftover"
        cards_o = start_card(tmp_path, f"{tag}card", free_port())
        port = cards_o[f"{tag}card"]["port"]
        cfg_o = make_cfg(tmp_path, "cfg-o", cards_o)
        oracle_env(mp, appmod, cards_o, cfg_o, [])
        ctr_up(dd, stray, port)  # no card owns it
        listeners.append(hold_port(port, dd / f"pid_{stray}"))
        tc = appmod.app.test_client()
        o = tc.post(f"/api/service/{tag}card/start", json={})
        assert o.status_code == 200, o.get_data()
        assert not (dd / f"up_{stray}").exists()

        cards_s = start_card(tmp_path, f"{tag}card", port)
        cfg_s = make_cfg(tmp_path, "shell-cfg", cards_s)
        sh = Shell(be.origin, str(home), launcher_owner=True, config_dir=cfg_s,
                   extra_env={"MANAGER_DRM_DIR": str(tmp_path / "nodrm")})
        ctr_up(dd, stray, port)
        listeners.append(hold_port(port, dd / f"pid_{stray}"))
        s = requests.post(sh.origin + f"/api/service/{tag}card/start",
                          json={}, timeout=30)
        assert s.status_code == 200, s.content
        assert norm(o.get_json()) == norm(s.json()), (o.get_json(), s.json())
        assert not (dd / f"up_{stray}").exists()
    finally:
        mp.undo()
        for p in listeners:
            try:
                p.kill()
            except Exception:
                pass
        if sh:
            sh.stop()


if __name__ == "__main__":
    import tempfile
    for fn in (test_flag_off_relays_bytes_untouched,
               test_gated_cards_still_relay_when_owned,
               test_running_and_missing_shapes,
               test_script_success_failure_parity,
               test_save_as_default_rewrites_services_json,
               test_port_in_use_409_holder_report,
               test_docker_stale_container_start_parity,
               test_docker_foreign_tracked_container_409,
               test_docker_untracked_leftover_cleared):
        with tempfile.TemporaryDirectory() as d:
            fn(Path(d))
        print("OK", fn.__name__)
