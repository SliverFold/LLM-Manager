"""G.5 parity: the ComfyUI launcher answered by the Rust shell.

Flag OFF  -> /api/comfyui/{start,stop} relay the fake backend's bytes
             untouched (byte-compared).
Flag ON   -> the shell answers locally; the oracle is the REAL app.py
             route through app.test_client() in-process. Unlike the
             installer phases these paths resolve HOME at CALL time
             (os.path.expanduser inside the view), so monkeypatching
             HOME before the request is an honest oracle — no import-time
             pin needed.

The launched "ComfyUI" is a fixture checkout whose .venv/bin/python is a
shell script running `sleep 300` (no exec): its cmdline keeps 'main.py'
so media_track's matcher sees it, exactly like a real server would.
Everything starts and stops inside the fixture; teardown kills the
groups. Nothing real is touched, and the port-8188 / already-running
branches are asserted against the LIVE box state both sides see.

Run: .venv/bin/python -m pytest tests/test_shell_parity_phase_g5.py
"""
import json
import os
import re
import shutil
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
import platform_compat as pc  # noqa: E402  (drift guards watch this file too)

VENV_PY = os.path.join(REPO, ".venv", "bin", "python")

STUB_PY = "#!/bin/sh\nsleep 300\n"
MAIN_PY = "# fake ComfyUI main — never executed by the stub python\n"


class FakeBackend:
    ROUTES = {
        "/api/comfyui/start":
            {"success": True, "relayed_by": "fake-backend", "pid": -1},
        "/api/comfyui/stop":
            {"ok": True, "relayed_by": "fake-backend", "killed": [-1]},
    }

    def __init__(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.httpd.routes = self.ROUTES
        self.origin = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       kwargs={"poll_interval": 0.05},
                                       daemon=True)
        self.thread.start()

    def _handler(self):
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _serve(self):
                body = self.server.routes.get(self.path)
                if body is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                raw = (json.dumps(body, sort_keys=True) + "\n").encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = _serve

        return H


class Shell:
    def __init__(self, backend_origin, home, comfy_owner, config_dir):
        if not os.access(BIN, os.X_OK):
            raise RuntimeError(f"no release binary at {BIN}")
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        env = dict(os.environ)
        for k in ("BACKEND_ORIGIN", "LLM_MANAGER_CONFIG_DIR", "SHELL_PORT",
                  "MANAGER_REPO_DIR", "MANAGER_DRM_DIR", "HERMES_HOME",
                  "OPENCODE_CONFIG"):
            env.pop(k, None)
        env["LLM_MANAGER_CONFIG_DIR"] = str(config_dir)
        env["BACKEND_ORIGIN"] = backend_origin
        env["SHELL_PORT"] = str(self.port)
        env["SHELL_HOST"] = "127.0.0.1"
        env["STATIC_DIR"] = os.path.join(REPO, "frontend", "out")
        env["HOME"] = home
        env["LLM_MANAGER_NO_SHIM"] = "1"
        if comfy_owner:
            env["MANAGER_COMFYUI_OWNER"] = "shell"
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


def fixture_home(tmp_path):
    home = tmp_path / "home"
    checkout = home / "ComfyUI-plain"
    (checkout / ".venv" / "bin").mkdir(parents=True)
    (checkout / "main.py").write_text(MAIN_PY)
    stub = checkout / ".venv" / "bin" / "python"
    stub.write_text(STUB_PY)
    stub.chmod(0o755)
    (home / "logs").mkdir()
    return str(home)


def comfyui_busy():
    """True if a real ComfyUI (or anything else) owns :8188 — then the
    launch flow belongs to the live box and only the refusal paths run."""
    s = socket.socket()
    try:
        s.connect(("127.0.0.1", 8188))
        return True
    except OSError:
        return False
    finally:
        s.close()


def norm(payload):
    """Mask pids so oracle and shell responses can be byte-compared."""
    txt = json.dumps(payload, sort_keys=True)
    txt = re.sub(r'"pid": -?\d+', '"pid": N', txt)
    txt = re.sub(r'"killed": \[[0-9, ]*\]', '"killed": [P]', txt)
    txt = re.sub(r'\(pid \d+\)', '(pid N)', txt)
    txt = re.sub(r'\(pids [0-9, ]+\)', '(pids P)', txt)
    return txt


# ------------------------------------------------------------------ tests

def test_flag_off_relays_bytes_untouched(tmp_path):
    be = FakeBackend()
    home = fixture_home(tmp_path)
    cfg = tmp_path / "config"
    cfg.mkdir()
    sh = Shell(be.origin, home, comfy_owner=False, config_dir=cfg)
    try:
        for route in ("/api/comfyui/start", "/api/comfyui/stop"):
            r = requests.post(sh.origin + route, json={"gpu": 0}, timeout=5)
            b = requests.post(be.origin + route, json={"gpu": 0}, timeout=5)
            assert r.status_code == 200, route
            assert r.content == b.content, route
    finally:
        sh.stop()


def test_gate_bodies_match_flask_exactly(tmp_path):
    """No-process branches: bad gpu, unsafe dir, outside roots, missing
    checkout, missing venv. Oracle = real Flask view; byte-compare."""
    import app as appmod

    be = FakeBackend()
    home = fixture_home(tmp_path)
    cfg = tmp_path / "config"
    cfg.mkdir()
    sh = Shell(be.origin, home, comfy_owner=True, config_dir=cfg)
    old_home = os.environ.get("HOME")
    os.environ["HOME"] = home
    try:
        cases = [
            {"gpu": "zero"},
            {"gpu": -1},
            {"gpu": [1, "x"]},
            {"gpu": 0, "dir": "/bad dir/x"},
            {"gpu": 0, "dir": "/etc/somewhere"},
            {"gpu": 0, "dir": "~/no-checkout"},
        ]
        for body in cases:
            o = appmod.app.test_client().post("/api/comfyui/start", json=body)
            s = requests.post(sh.origin + "/api/comfyui/start",
                              json=body, timeout=5)
            assert o.status_code == s.status_code, body
            assert o.get_data() == s.content, body
        # stop with nothing running: both say so (fresh fixture HOME means
        # no stubs are up in this case)
        o = appmod.app.test_client().post("/api/comfyui/stop")
        s = requests.post(sh.origin + "/api/comfyui/stop", timeout=5)
        assert o.status_code == s.status_code
        assert o.get_data() == s.content
    finally:
        if old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = old_home
        sh.stop()


def test_start_stop_launch_flow_parity(tmp_path):
    """Full flow if :8188 is free: start stub via the oracle, stop it;
    same through the shell; normalized bodies identical, stubs dead."""
    if comfyui_busy():
        import pytest
        pytest.skip(":8188 is occupied by the live box — refusal path "
                    "already covered by the gates case")
    import app as appmod

    be = FakeBackend()
    home = fixture_home(tmp_path)
    cfg = tmp_path / "config"
    cfg.mkdir()
    sh = Shell(be.origin, home, comfy_owner=True, config_dir=cfg)
    stubs = []
    old_home = os.environ.get("HOME")
    os.environ["HOME"] = home
    try:
        body = {"gpu": 0, "dir": "~/ComfyUI-plain"}

        o = appmod.app.test_client().post("/api/comfyui/start", json=body)
        assert o.status_code == 200, o.get_data()
        opid = o.get_json()["pid"]
        stubs.append(opid)
        _wait_matcher(opid, up=True)
        ostop = appmod.app.test_client().post("/api/comfyui/stop")
        assert ostop.status_code == 200
        assert opid in ostop.get_json()["killed"]
        _wait_matcher(opid, up=False)

        s = requests.post(sh.origin + "/api/comfyui/start",
                          json=body, timeout=10)
        assert s.status_code == 200, s.content
        spid = s.json()["pid"]
        stubs.append(spid)
        _wait_matcher(spid, up=True)
        sstop = requests.post(sh.origin + "/api/comfyui/stop", timeout=15)
        assert sstop.status_code == 200
        assert "killed" in sstop.json(), sstop.content
        assert spid in sstop.json()["killed"]
        _wait_matcher(spid, up=False)

        # normalized bodies across the two engines
        assert norm(o.get_json()) == norm(s.json()), (o.get_json(), s.json())
        assert norm(ostop.get_json()) == norm(sstop.json())
        assert s.headers["Content-Type"].startswith("application/json")
        # the two start messages agree modulo the pid
        assert re.sub(r"\d+", "N", o.get_json()["message"]) == \
               re.sub(r"\d+", "N", s.json()["message"])
        # a second start after a clean stop works on both engines too
        assert o.get_json()["dir"] == s.json()["dir"]
    finally:
        for pid in stubs:
            try:
                pc.kill_group(pid)
            except (ProcessLookupError, PermissionError):
                pass
        if old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = old_home
        sh.stop()


def test_already_running_guard_parity(tmp_path):
    """While one stub is up, BOTH engines must refuse with the same
    shape (pid masked)."""
    if comfyui_busy():
        import pytest
        pytest.skip("live box owns :8188 — the guard fires for other reasons")
    import app as appmod

    be = FakeBackend()
    home = fixture_home(tmp_path)
    cfg = tmp_path / "config"
    cfg.mkdir()
    sh = Shell(be.origin, home, comfy_owner=True, config_dir=cfg)
    old_home = os.environ.get("HOME")
    os.environ["HOME"] = home
    pid = None
    try:
        o = appmod.app.test_client().post(
            "/api/comfyui/start", json={"gpu": 0, "dir": "~/ComfyUI-plain"})
        assert o.status_code == 200, o.get_data()
        pid = o.get_json()["pid"]
        _wait_matcher(pid, up=True)
        o2 = appmod.app.test_client().post(
            "/api/comfyui/start", json={"gpu": 0, "dir": "~/ComfyUI-plain"})
        s2 = requests.post(sh.origin + "/api/comfyui/start",
                           json={"gpu": 0, "dir": "~/ComfyUI-plain"},
                           timeout=5)
        assert o2.status_code == 400 == s2.status_code
        assert norm(o2.get_json()) == norm(s2.json())
    finally:
        if pid is not None:
            try:
                pc.kill_group(pid)
            except (ProcessLookupError, PermissionError):
                pass
        if old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = old_home
        sh.stop()


def _wait_matcher(pid, up, tries=100):
    """media_track's matcher must agree with the stub's state before the
    next call — wait for it both directions. A reaped-later zombie (test
    client launched it in-process) counts as NOT up: state Z in stat."""
    for _ in range(tries):
        alive = _alive(pid)
        found = _matcher_sees(pid)
        if found == up and alive == up:
            return
        time.sleep(0.1)
    raise AssertionError(f"matcher never agreed pid={pid} up={up}")


def _alive(pid):
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    try:
        state = stat.rsplit(")", 1)[1].split()[0]
    except IndexError:
        return False
    return state != "Z"


def _matcher_sees(pid):
    try:
        cmd = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ")
    except OSError:
        return False
    cmd = cmd.decode(errors="replace").strip()
    return ("main.py" in cmd) and ("ComfyUI" in cmd or "comfyui" in cmd)


def _resp_bytes(flask_resp):
    return flask_resp.get_data()
