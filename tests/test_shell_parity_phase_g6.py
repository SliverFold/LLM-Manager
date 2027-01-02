"""G (launcher stop) parity: the card Stop answered by the Rust shell.

Flag OFF -> POST /api/service/<key>/stop relays the fake backend's bytes
            untouched (byte-compared).
Flag ON  -> the shell answers locally; the oracle is the REAL app.py
            stop_service through app.test_client() with SERVICES injected.
            Bodies compared normalized (the two engines' stop timestamps
            and script pids never match); the flask byte-shape is pinned
            on the not-running / unknown-key cases where it is exact.

The "running" cards are `exec -a <pattern> sleep` stubs: one process whose
/proc cmdline carries the pattern, exactly like a llama-server process.
The docker success path is exercised only against a live container when
the image exists locally (no pulls); the 120 s escalation budget is
unit-level reviewed, not wall-clock tested.

Run: .venv/bin/python -m pytest tests/test_shell_parity_phase_g6.py
"""
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO := os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from test_shell_parity_phase_g3a import BIN, REPO  # noqa: E402
import platform_compat as pc  # noqa: E402


def norm(obj):
    return json.loads(json.dumps(obj))


STOP_OK = "#!/bin/bash\necho stopping\n"
STOP_FAIL = "#!/bin/bash\necho nope >&2\nexit 3\n"


class FakeBackend:
    """Records every hook POST (stop-harness, routes-changed) and serves the
    relay-mode stub bytes for the stop route itself."""

    def __init__(self):
        self.hits = []
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.origin = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        self.httpd.be = self
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       kwargs={"poll_interval": 0.05},
                                       daemon=True)
        self.thread.start()

    def _handler(self):
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _serve(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                # GET /api/authorize is the wall's gate probe (J.1), not a bell:
                # answering 2xx is what lets the write proceed, and recording it
                # makes every hits-count assertion depend on whether the relay
                # cache happened to be warm. See test_shell_parity_phase_m2.py's
                # note on the same mistake in test_shell_parity_phase_d1.py.
                if self.command == "GET" and self.path == "/api/authorize":
                    body = b""
                else:
                    self.server.be.hits.append((self.command, self.path, body))
                if self.path == "/api/service/relayed_card/stop":
                    raw = (json.dumps(
                        {"success": True, "relayed_by": "fake-backend"},
                        sort_keys=True) + "\n").encode()
                else:
                    raw = b'{"success": true}\n'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = _serve

        return H


class Shell:
    def __init__(self, backend_origin, home, launcher_owner, config_dir,
                 watchdog_owner=True, extra_env=None):
        if not os.access(BIN, os.X_OK):
            raise RuntimeError(f"no release binary at {BIN}")
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        env = dict(os.environ)
        for k in ("BACKEND_ORIGIN", "LLM_MANAGER_CONFIG_DIR", "SHELL_PORT",
                  "MANAGER_REPO_DIR", "MANAGER_DRM_DIR", "HERMES_HOME",
                  "OPENCODE_CONFIG", "MANAGER_LAUNCHER_OWNER",
                  "MANAGER_WATCHDOG_OWNER", "MANAGER_COMFYUI_OWNER"):
            env.pop(k, None)
        env["LLM_MANAGER_CONFIG_DIR"] = str(config_dir)
        env["BACKEND_ORIGIN"] = backend_origin
        env["SHELL_PORT"] = str(self.port)
        env["SHELL_HOST"] = "127.0.0.1"
        env["STATIC_DIR"] = os.path.join(REPO, "frontend", "out")
        env["HOME"] = home
        env["LLM_MANAGER_NO_SHIM"] = "1"
        if extra_env:
            env.update(extra_env)
        if launcher_owner:
            env["MANAGER_LAUNCHER_OWNER"] = "shell"
        if watchdog_owner:
            # production combo: F.2 pinned the watchdog to the shell too,
            # and _wd_stop_ts_persist (both engines) gates on exactly that.
            env["MANAGER_WATCHDOG_OWNER"] = "shell"
        self.origin = f"http://127.0.0.1:{self.port}"
        log = open(os.devnull, "w")
        self.proc = subprocess.Popen([BIN, "shell"], env=env, cwd=REPO,
                                     stdout=log, stderr=log)
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                requests.get(self.origin + "/.shell/info", timeout=1)
                return
            except Exception:
                time.sleep(0.1)
        self.proc.kill()
        raise RuntimeError("shell fixture did not come up")

    def stop(self):
        try:
            self.proc.send_signal(pc.SIG_KILL)
            self.proc.wait(timeout=5)
        except Exception:
            self.proc.kill()


def spawn_stub(pattern):
    """One process whose argv0 IS the pattern (like a real server's argv).
    Then settle past the shared 1 s proc-snapshot TTL (_PROC_SNAP_TTL ==
    SNAP_TTL): both engines' status checks read that cached scan, so a probe
    fired <1 s after spawn may say 'not running' in BOTH engines. Tests
    assert the settled verdict, not the race."""
    p = subprocess.Popen(["bash", "-c", f'exec -a {pattern} sleep 3600'])
    deadline = time.time() + 5
    while time.time() < deadline:
        if pc.pids_matching(pattern):
            time.sleep(1.1)
            return p
        time.sleep(0.05)
    p.kill()
    raise RuntimeError("stub never matched its pattern")


def wait_dead(pattern, timeout=25):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not pc.pids_matching(pattern):
            return True
        time.sleep(0.2)
    return False


def card_fixture(tmp_path, tag):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    ok = scripts / "stop_ok.sh"
    ok.write_text(STOP_OK)
    ok.chmod(0o755)
    bad = scripts / "stop_fail.sh"
    bad.write_text(STOP_FAIL)
    bad.chmod(0o755)
    cards = {
        f"{tag}_native": {
            "name": "G6 Native", "kind": "llama_cpp",
            "process_pattern": f"{tag}-native-proc",
            "stop_script": str(ok), "start_script": str(ok),
            "port": 8901, "generated": True,
        },
        f"{tag}_fail": {
            "name": "G6 Fail", "kind": "llama_cpp",
            "process_pattern": f"{tag}-fail-proc",
            "stop_script": str(bad), "start_script": str(ok),
            "port": 8902, "generated": True,
        },
        f"{tag}_absent": {
            "name": "G6 Absent", "kind": "llama_cpp",
            "process_pattern": f"{tag}-absent-proc-zzz",
            "stop_script": str(ok), "start_script": str(ok),
            "port": 8903, "generated": True,
        },
    }
    return cards


def build_config(tmp_path, cards):
    cfg = tmp_path / "config"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "services.json").write_text(json.dumps(cards))
    return cfg


def test_flag_off_relays_bytes_untouched(tmp_path):
    be = FakeBackend()
    home = tmp_path / "home"
    home.mkdir()
    cfg = build_config(tmp_path, {})
    sh = Shell(be.origin, str(home), launcher_owner=False, config_dir=cfg)
    try:
        r = requests.post(sh.origin + "/api/service/relayed_card/stop",
                          timeout=5)
        b = requests.post(be.origin + "/api/service/relayed_card/stop",
                          timeout=5)
        assert r.status_code == b.status_code == 200
        assert r.content == b.content
    finally:
        sh.stop()


def test_shapes_match_flask_exactly(tmp_path):
    """Unknown key + not-running: no processes involved, byte-exact."""
    import app as appmod
    from _pytest.monkeypatch import MonkeyPatch

    if pc.IS_WINDOWS:
        import pytest
        pytest.skip("launcher stop is a cfg(unix) surface")
    tag = "g6shapes"
    cards = card_fixture(tmp_path, tag)
    cfg = build_config(tmp_path, cards)
    home = tmp_path / "home"
    home.mkdir()
    be = FakeBackend()
    sh = Shell(be.origin, str(home), launcher_owner=True, config_dir=cfg)

    mp = MonkeyPatch()
    try:
        mp.setattr(appmod, "SERVICES", cards)
        mp.setattr(appmod, "_stop_harness", lambda k: None)
        mp.setattr(appmod, "_wd_stop_ts_persist", lambda k, ts: None)
        for key, path in (("nope", "/api/service/nope/stop"),
                          (f"{tag}_absent", f"/api/service/{tag}_absent/stop")):
            o = appmod.app.test_client().post(path)
            s = requests.post(sh.origin + path, timeout=5)
            assert o.status_code == s.status_code, key
            assert o.get_data() == s.content, key
        # harness half: unknown key -> NO harness bell (404 first, like
        # app.py); absent-but-known card -> harness bell DID fire.
        harness = [h for h in be.hits if h[1].endswith("/stop-harness")]
        assert [h[1] for h in harness] == [f"/api/service/{tag}_absent/stop-harness"]
        # and no stop-intent file was written for a not-running card
        assert not (cfg / "watchdog_stop_ts.json").exists()
    finally:
        mp.undo()
        sh.stop()


def test_native_stop_flow_parity(tmp_path):
    """Running stub -> stop via oracle AND via shell (separate stubs);
    normalized bodies match, stubs end up dead, stop-intent file written."""
    import app as appmod

    tag = "g6native"
    cards = card_fixture(tmp_path, tag)
    cfg = build_config(tmp_path, cards)
    home = tmp_path / "home"
    home.mkdir()
    be = FakeBackend()
    sh = Shell(be.origin, str(home), launcher_owner=True, config_dir=cfg)

    from _pytest.monkeypatch import MonkeyPatch
    mp = MonkeyPatch()
    stubs = []
    try:
        bells = []
        mp.setattr(appmod, "SERVICES", cards)
        mp.setattr(appmod, "_stop_harness", lambda k: None)
        mp.setattr(appmod, "_totals_flush_now", lambda r: None)
        mp.setattr(appmod, "_wd_stop_ts_persist", lambda k, ts: None)
        mp.setattr(appmod, "_litellm_routes_may_have_changed",
                   lambda reason='': bells.append(reason))

        # oracle: running native card stops cleanly
        stubs.append(spawn_stub(f"{tag}-native-proc"))
        o = appmod.app.test_client().post(f"/api/service/{tag}_native/stop")
        assert o.status_code == 200, o.get_data()
        assert o.get_json()["success"] is True, o.get_data()
        assert wait_dead(f"{tag}-native-proc")
        assert bells == [f"service stop: {tag}_native"]

        # shell: same shape, its own stub
        stubs.append(spawn_stub(f"{tag}-native-proc"))
        s = requests.post(sh.origin + f"/api/service/{tag}_native/stop",
                          timeout=30)
        assert s.status_code == 200, s.content
        assert wait_dead(f"{tag}-native-proc")
        sj = s.json()
        assert sj["success"] is True and sj["message"] == "Service stopped"
        assert sj["output"] == "stopping\n"
        assert norm(o.get_json()) == norm(sj)

        # stop-intent landed for the shell's stop (the watchdog must not
        # treat it as a crash) — the oracle run's persist was muted.
        ts = json.loads((cfg / "watchdog_stop_ts.json").read_text())
        assert f"{tag}_native" in ts and ts[f"{tag}_native"] > 0

        # harness + gateway bells both rang for the shell stop
        paths = [h[1] for h in be.hits]
        assert f"/api/service/{tag}_native/stop-harness" in paths
        assert "/api/gateway/routes-changed" in paths

        # failing stop script -> same failure body both engines
        stubs.append(spawn_stub(f"{tag}-fail-proc"))
        o2 = appmod.app.test_client().post(f"/api/service/{tag}_fail/stop")
        stubs.append(spawn_stub(f"{tag}-fail-proc"))
        s2 = requests.post(sh.origin + f"/api/service/{tag}_fail/stop",
                           timeout=30)
        assert o2.get_data() == s2.content, (o2.get_data(), s2.content)
        assert s2.json()["message"] == "Failed to stop service"
    finally:
        mp.undo()
        for p in stubs:
            try:
                p.kill()
            except Exception:
                pass
        for tag_pat in (f"{tag}-native-proc", f"{tag}-fail-proc"):
            pc.kill_matching(tag_pat)
        sh.stop()


if __name__ == "__main__":
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        from pathlib import Path as P
        test_shapes_match_flask_exactly(P(d))
        test_native_stop_flow_parity(P(d))
    print("OK")
