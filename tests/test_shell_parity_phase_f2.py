"""F.2 shell-side pins — MANAGER_WATCHDOG_OWNER=shell on the Rust shell.

Flag OFF:  GET /api/watchdog and GET /api/services relay byte-untouched
           (the route is not registered; the catch-all answers, exactly as
           before the phase — the flag-off state must be a no-op).
Flag ON:   the shell answers /api/watchdog itself (views null before the
           first tick — the 25 s settle; never a relay), and /api/services
           flips LOCAL-first: the payload is built from the config tree's
           services.json with per-card 'watchdog' entries, NOT the fake
           backend's sentinel card. (The 15 s tick loop itself, the crash
           restart and the janitor are pinned by the live drill and by the
           watchdog.rs unit tests; the split-vs-backend ownership by
           test_watchdog_owner_flag.py.)
"""
import json
import os
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

from test_shell_parity_phase_g3a import BIN, REPO  # noqa: E402
import platform_compat as pc  # noqa: E402  (drift guards watch this file too)


class FakeBackend:
    ROUTES = {
        "/api/watchdog": {"success": True, "relayed_by": "fake-backend"},
        "/api/services": {"sentinelcard": {"status": "sentinel"}},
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
    def __init__(self, backend_origin, wd_owner, config_dir):
        if not os.access(BIN, os.X_OK):
            raise RuntimeError(f"no release binary at {BIN}")
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        env = dict(os.environ)
        for k in ("BACKEND_ORIGIN", "LLM_MANAGER_CONFIG_DIR", "SHELL_PORT",
                  "MANAGER_REPO_DIR", "MANAGER_DRM_DIR", "HERMES_HOME",
                  "OPENCODE_CONFIG", "MANAGER_WATCHDOG_OWNER"):
            env.pop(k, None)
        env["LLM_MANAGER_CONFIG_DIR"] = str(config_dir)
        env["BACKEND_ORIGIN"] = backend_origin
        env["SHELL_PORT"] = str(self.port)
        env["SHELL_HOST"] = "127.0.0.1"
        env["STATIC_DIR"] = os.path.join(REPO, "frontend", "out")
        env["LLM_MANAGER_NO_SHIM"] = "1"
        if wd_owner:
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


def fixture_config(tmp_path):
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "services.json").write_text(json.dumps(
        {"cardx": {"name": "Card X", "loader": "manual"}}))
    return cfg


def test_flag_off_watchdog_and_services_relay_untouched(tmp_path):
    be = FakeBackend()
    cfg = fixture_config(tmp_path)
    sh = Shell(be.origin, wd_owner=False, config_dir=cfg)
    try:
        for path in ("/api/watchdog", "/api/services"):
            direct = requests.get(be.origin + path, timeout=5)
            via = requests.get(sh.origin + path, timeout=5)
            assert via.status_code == direct.status_code
            assert via.content == direct.content, path
    finally:
        sh.stop()


def test_flag_on_watchdog_answered_by_shell(tmp_path):
    be = FakeBackend()
    cfg = fixture_config(tmp_path)
    sh = Shell(be.origin, wd_owner=True, config_dir=cfg)
    try:
        r = requests.get(sh.origin + "/api/watchdog", timeout=5)
        assert r.status_code == 200
        body = r.json()
        # Our shape, not the fake backend's; views are null before the
        # first tick (25 s settle) and the config tree names the card.
        assert body["success"] is True
        assert "relayed_by" not in body
        assert body["log_max_mb"] == 12
        assert body["services"] == {"cardx": None}
    finally:
        sh.stop()


def test_flag_on_services_local_first(tmp_path):
    be = FakeBackend()
    cfg = fixture_config(tmp_path)
    sh = Shell(be.origin, wd_owner=True, config_dir=cfg)
    try:
        r = requests.get(sh.origin + "/api/services", timeout=10)
        assert r.status_code == 200
        body = r.json()
        # Built from OUR services.json — the fake backend's sentinel is
        # absent, and every card carries the supervisor view slot.
        assert "sentinelcard" not in body
        assert "cardx" in body
        assert "watchdog" in body["cardx"]
    finally:
        sh.stop()
