"""I.5a parity: 'Unload all' and the restart primitive answered by the shell.

Two routes that used to be pure relays and are now answered locally once the
shell owns the launcher (or, for the restart, once it is running at all):

  POST /api/stop_all          app.py l.4733 stop_all -> _stop_all_local (30 s
                              per stop script) + _purge_strays (l.4818)
  POST /api/manager/restart   app.py l.6339 — detached `systemctl --user
                              restart <units>`, answer sent before the restart
                              can reach the answering process

Flag OFF           -> /api/stop_all relays the backend's bytes untouched
                      (byte-compared, like every other gated route).
Flag ON            -> the shell answers; the oracle is the REAL app.py through
                      app.test_client() with SERVICES injected.

The purge is destructive by design, so each engine gets its OWN stub pattern:
the oracle never sees the shell's processes and vice versa, and the patterns
are unique to the test so nothing else on the box can match them. pid / rss /
command lines in purge.killed can never match between engines (different
processes), so those fields are compared as shape and count, not value.

The restart test points MANAGER_RESTART_UNITS at a unit that does not exist.
That is deliberate: both engines spawn `systemctl --user restart
parity-noop-unit.service` detached, systemd answers 'Unit not found' in the
child (exit 5), and the live manager units are never touched. The knob exists
for exactly this, and post-flip it is what makes the route restart the shell
that owns :9000 instead of a Flask unit that no longer exists.

Run: .venv/bin/python -m pytest tests/test_shell_parity_phase_i5.py
"""
import json
import os
import stat
import sys

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO := os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from test_shell_parity_phase_g6 import (FakeBackend, Shell,  # noqa: E402
                                        REPO, spawn_stub, wait_dead)

STOP_OK = "#!/bin/bash\necho stopping\n"
STOP_FAIL = "#!/bin/bash\necho nope >&2\nexit 3\n"


def norm(obj):
    return json.loads(json.dumps(obj))


def script(tmp_path, name, body):
    p = tmp_path / "scripts" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body)
    p.chmod(p.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return str(p)


def cards(tmp_path, tag, prefix):
    """Four shapes: stops clean, stops badly, running with no stop_script,
    and not running. Each running card gets its OWN stub pattern, so the
    purge's per-card pass matches exactly one process per card (one shared
    pattern would make the later cards' cards read as already dead). No
    container_name (docker would reach the real daemon) and no
    default_params (the purge's port probe would then be host-wide)."""
    return {
        f"{tag}_ok": {
            "name": "ok card",
            "process_pattern": f"{prefix}-ok",
            "stop_script": script(tmp_path, f"{tag}_ok.sh", STOP_OK),
            "default_params": {},
        },
        f"{tag}_fail": {
            "name": "fail card",
            "process_pattern": f"{prefix}-fail",
            "stop_script": script(tmp_path, f"{tag}_fail.sh", STOP_FAIL),
            "default_params": {},
        },
        f"{tag}_nostop": {
            "name": "no script card",
            "process_pattern": f"{prefix}-nostop",
            "default_params": {},
        },
        f"{tag}_absent": {
            "name": "absent card",
            "process_pattern": f"{prefix}-absent",
            "stop_script": script(tmp_path, f"{tag}_absent.sh", STOP_OK),
            "default_params": {},
        },
    }


def write_cfg(tmp_path, svc_cards):
    cfg = tmp_path / f"cfg-{os.urandom(4).hex()}"
    cfg.mkdir()
    (cfg / "services.json").write_text(json.dumps(svc_cards))
    return cfg


def shape(purge):
    """Engine-independent view of the purge report: what it touched, not
    which pid did it."""
    return {
        "killed_services": sorted(k["service"] for k in purge["killed"]),
        "killed_keys": sorted(set(tuple(sorted(k.keys()))
                                  for k in purge["killed"])),
        "containers": purge["containers"],
        "ports_still_held": purge["ports_still_held"],
        "freed_is_number": isinstance(purge["freed_gb"], (int, float)),
    }


def test_flag_off_relays_bytes_untouched(tmp_path):
    """Launcher not owned -> the whole stop_all still relays, byte for byte."""
    be = FakeBackend()
    home = tmp_path / "home"
    home.mkdir()
    cfg = write_cfg(tmp_path, {})
    sh = Shell(be.origin, str(home), launcher_owner=False, config_dir=cfg)
    try:
        r = requests.post(sh.origin + "/api/stop_all", timeout=15)
        b = requests.post(be.origin + "/api/stop_all", timeout=5)
        assert r.status_code == b.status_code == 200
        assert r.content == b.content
        assert b"/api/stop_all" in [h[1].encode() for h in be.hits]
    finally:
        sh.stop()


def test_stop_all_matches_flask(tmp_path):
    """The Unload all body: per-card results byte-equivalent after json
    normalization, purge identical in shape, stubs dead on both sides."""
    import app as appmod
    from _pytest.monkeypatch import MonkeyPatch
    import platform_compat as pc
    import pytest

    if pc.IS_WINDOWS:
        pytest.skip("stop_all is a cfg(unix) surface")

    tag = "i5a"
    # Each engine acts on its own stubs, so neither purge can steal the
    # other's processes out from under the test.
    oracle_cards = cards(tmp_path, tag, f"{tag}-oracle")
    shell_cards = cards(tmp_path, tag, f"{tag}-shell")
    cfg = write_cfg(tmp_path, shell_cards)
    home = tmp_path / "home"
    home.mkdir()
    be = FakeBackend()
    sh = Shell(be.origin, str(home), launcher_owner=True, config_dir=cfg)

    mp = MonkeyPatch()
    stubs = []
    try:
        def raise_stubs(prefix):
            for role in ("ok", "fail", "nostop"):
                stubs.append(spawn_stub(f"{prefix}-{role}"))

        # --- oracle ----------------------------------------------------
        raise_stubs(f"{tag}-oracle")
        mp.setattr(appmod, "SERVICES", oracle_cards)
        mp.setattr(appmod, "_wd_stop_ts_persist", lambda k, ts: None)
        o = appmod.app.test_client().post("/api/stop_all")
        assert o.status_code == 200, o.get_data()
        oj = o.get_json()
        assert oj["success"] is True
        assert oj["results"] == {
            f"{tag}_ok": {"success": True, "message": "stopped"},
            f"{tag}_fail": {"success": False, "message": "nope\n"},
            f"{tag}_nostop": {"success": False, "message": "'stop_script'"},
            f"{tag}_absent": {"success": True, "message": "not running"},
        }, oj["results"]
        assert sorted(k["service"] for k in oj["purge"]["killed"]) == [
            f"{tag}_fail", f"{tag}_nostop", f"{tag}_ok"], oj["purge"]
        assert not oj["purge"]["containers"]
        assert oj["purge"]["ports_still_held"] == {}
        for role in ("ok", "fail", "nostop"):
            assert wait_dead(f"{tag}-oracle-{role}"), \
                f"oracle left its {role} stub alive"

        # --- shell -----------------------------------------------------
        raise_stubs(f"{tag}-shell")
        s = requests.post(sh.origin + "/api/stop_all", timeout=60)
        assert s.status_code == 200, s.content
        sj = s.json()
        assert sj["results"] == oj["results"], (sj["results"], oj["results"])
        assert shape(sj["purge"]) == shape(oj["purge"]), \
            (sj["purge"], oj["purge"])
        for role in ("ok", "fail", "nostop"):
            assert wait_dead(f"{tag}-shell-{role}"), \
                f"shell left its {role} stub alive"

        # the stop-intent file is how the watchdog learns the death was
        # requested — the shell writes it for every card it stopped.
        ts = json.loads((cfg / "watchdog_stop_ts.json").read_text())
        assert set(ts) >= {f"{tag}_ok", f"{tag}_fail", f"{tag}_nostop"}, ts
    finally:
        for p in stubs:
            try:
                p.kill()
            except Exception:
                pass
        mp.undo()
        sh.stop()


def test_restart_manager_matches_flask(tmp_path):
    """POST /api/manager/restart: the same detached systemctl restart, and the
    MANAGER_RESTART_UNITS knob honoured by both engines (see the module
    docstring for why the knob is what makes this safe to test)."""
    import app as appmod
    from _pytest.monkeypatch import MonkeyPatch
    import platform_compat as pc
    import pytest

    if pc.IS_WINDOWS:
        pytest.skip("the unix restart path is what carries the knob")

    home = tmp_path / "home"
    home.mkdir()
    cfg = write_cfg(tmp_path, {})
    be = FakeBackend()
    sh = Shell(be.origin, str(home), launcher_owner=True, config_dir=cfg,
               extra_env={"MANAGER_RESTART_UNITS": "parity-noop-unit.service"})

    mp = MonkeyPatch()
    try:
        mp.setenv("MANAGER_RESTART_UNITS", "parity-noop-unit.service")
        o = appmod.app.test_client().post("/api/manager/restart")
        s = requests.post(sh.origin + "/api/manager/restart", timeout=15)
        assert o.status_code == s.status_code == 200, (o.get_data(), s.content)
        oj, sj = o.get_json(), s.json()
        assert oj == sj, (oj, sj)
        assert oj == {"success": True,
                      "message": "Manager backend restarting. "
                                 "The UI will reconnect in a few seconds."}, oj
    finally:
        mp.undo()
        sh.stop()
