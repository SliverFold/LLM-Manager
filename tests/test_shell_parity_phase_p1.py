"""Phase P1 contract: the Rust shell owns peers.json + the probe loop.

Flags MANAGER_PEERS_OWNER=shell (set on both sides by the P0 gate in app.py).
With the flag on, GET /api/peers, POST pair/add/forget/retry answer from the
shell's own store; with the flag off, all five relay byte-identically to the
backend. mDNS is P2: the snapshot must say mdns:false while that's true.
"""
import http.server
import json
import os
import re
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest

requests = pytest.importorskip("requests")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(REPO, "target", "release", "manager")


def flask_body(payload) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n"


HELLO = {"id": "abcd1234ef567890", "name": "FakeBox", "version": "0.5.999",
         "machine": "fakebox"}
SERVICES = {"services": [{"key": "s1", "display": "One", "type": "llm"}]}
RELAY_BODY = flask_body({"success": True, "peers": [], "lan_enabled": False,
                         "machine": "backend-standin", "mdns": True})


class FakeBackend(http.server.BaseHTTPRequestHandler):
    """Serves the peer SERVING pair AND a /api/peers stand-in (relay target)."""

    def do_GET(self):
        path = self.path.split("?")[0]
        tok = self.headers.get("X-Manager-Token", "")
        if path == "/api/peer/hello":
            if tok == "bad":
                return self._send(403, flask_body({"success": False}))
            body = HELLO
            if "selftest" in self.headers.get("Accept", ""):
                body = dict(HELLO, id=self.server.hello_id)
            return self._send(200, flask_body(body))
        if path == "/api/peer/services":
            if tok == "bad":
                return self._send(403, flask_body({"success": False}))
            return self._send(200, flask_body(SERVICES))
        if path == "/api/peers":
            return self._send(200, RELAY_BODY)
        return self._send(404, flask_body({"success": False}))

    def do_POST(self):
        # Relay stand-in: the shell must hand POST bodies through untouched.
        length = int(self.headers.get("Content-Length", "0") or 0)
        self.rfile.read(length)
        return self._send(200, RELAY_BODY)

    def _send(self, code, body):
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *a):
        pass


def start_fake():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), FakeBackend)
    srv.hello_id = HELLO["id"]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, port


class Shell:
    def __init__(self, repo_dir, config_dir, owner):
        if not os.access(BIN, os.X_OK):
            pytest.skip(f"no release binary ({BIN}); run cargo build --release")
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        env = dict(os.environ)
        for k in ("BACKEND_ORIGIN", "LLM_MANAGER_CONFIG_DIR", "SHELL_PORT",
                  "MANAGER_REPO_DIR", "MANAGER_LEDGER_OWNER",
                  "MANAGER_PEERS_OWNER"):
            env.pop(k, None)
        env.update({
            "SHELL_HOST": "127.0.0.1",
            "SHELL_PORT": str(self.port),
            "BACKEND_ORIGIN": self.backend,
            "LLM_MANAGER_CONFIG_DIR": str(config_dir),
            "MANAGER_REPO_DIR": str(repo_dir),
            "HOME": str(Path(config_dir).parent / "home"),
        })
        if owner:
            env["MANAGER_PEERS_OWNER"] = "shell"
        self.log = open(os.devnull, "w")
        self.proc = subprocess.Popen(
            [BIN, "shell"], env=env, cwd=REPO, stdout=self.log, stderr=self.log
        )
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"shell exited early (rc={self.proc.returncode})")
            try:
                if requests.get(f"http://127.0.0.1:{self.port}/.shell/info",
                                timeout=1).ok:
                    return
            except requests.RequestException:
                time.sleep(0.15)
        self.close()
        raise RuntimeError("shell did not come up on its port")

    backend = "http://127.0.0.1:1"  # set by fixture before construction

    def close(self):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()

    def url(self, path):
        return f"http://127.0.0.1:{self.port}{path}"


def seed_repo(tmp: Path) -> Path:
    repo = tmp / "repo"
    cfg = repo / "config"
    cfg.mkdir(parents=True)
    (repo / "VERSION").write_text("0.5.999\n")
    (cfg / "security.env").write_text("HOST=127.0.0.1\nMANAGER_TOKEN=tkn\n")
    return cfg


def read_peers(cfg: Path):
    return json.loads((cfg / "peers.json").read_text())


# ---------------------------------------------------------------- tests

def test_flag_off_relays_bytes_identical(tmp_path):
    """No flag: GET + POST relay to the backend untouched; nothing is written."""
    srv, port = start_fake()
    try:
        cfg = seed_repo(tmp_path)
        (cfg / "peers.json").write_text("[]\n")
        Shell.backend = f"http://127.0.0.1:{port}"
        sh = Shell(tmp_path / "repo", tmp_path / "config", owner=False)
        try:
            r = requests.get(sh.url("/api/peers"), timeout=5)
            assert r.text == RELAY_BODY, "flag-off GET must be byte-identical"
            before = (cfg / "peers.json").read_bytes()
            r = requests.post(sh.url("/api/peers/pair"),
                              json={"url": f"http://127.0.0.1:{port}/?token=x"},
                              timeout=5)
            assert r.text == RELAY_BODY, "flag-off pair must relay"
            assert (cfg / "peers.json").read_bytes() == before, \
                "flag-off must not touch peers.json"
        finally:
            sh.close()
    finally:
        srv.shutdown()


def test_flag_on_store_and_routes(tmp_path):
    """Flag on: seeded peer + pair + retry + forget, all from the shell store."""
    srv, port = start_fake()
    try:
        cfg = seed_repo(tmp_path)
        (cfg / "peers.json").write_text(json.dumps([
            {"id": "seed0001", "name": "Old", "api_base": f"http://127.0.0.1:{port}",
             "token": "tkn", "source": "auto", "added": "2026-12-01T00:00:00",
             "state": "found", "fails": 0, "last_probe": 9e15},
            {"id": "bad00001", "name": "Denied", "api_base": f"http://127.0.0.1:{port}",
             "token": "bad", "source": "auto", "added": "2026-12-01T00:00:00",
             "state": "found", "fails": 0, "last_probe": 9e15},
        ], indent=1))
        Shell.backend = f"http://127.0.0.1:{port}"
        sh = Shell(tmp_path / "repo", tmp_path / "config", owner=True)
        try:
            # GET answers from the store: token/fails are stripped, no relay.
            r = requests.get(sh.url("/api/peers"), timeout=5)
            assert r.status_code == 200
            data = r.json()
            assert data["success"] is True
            assert data["mdns"] is False
            assert data["lan_enabled"] is True
            assert data["machine"] == socket.gethostname()
            assert len(data["peers"]) == 2
            assert all("token" not in p and "fails" not in p
                       for p in data["peers"])
            # flask bytes: sorted keys, compact, trailing newline
            assert r.text == flask_body(json.loads(r.text))

            # pair the fake backend: 200 + record lands in peers.json.
            r = requests.post(sh.url("/api/peers/pair"),
                              json={"url": f"http://127.0.0.1:{port}/?token=tkn"},
                              timeout=5)
            assert r.status_code == 200, r.text
            assert r.json() == {"success": True, "id": HELLO["id"],
                                "name": HELLO["name"]}
            rows = {p["id"]: p for p in read_peers(cfg)}
            assert HELLO["id"] in rows
            assert rows[HELLO["id"]]["state"] == "paired"
            assert rows[HELLO["id"]]["api_base"] == f"http://127.0.0.1:{port}"
            # file bytes: indent=1 like json.dumps(..., indent=1); records are
            # sorted by id, key order is insertion order (Python dict merge).
            assert (cfg / "peers.json").read_text().startswith('[\n {\n  "id": "abcd')
            if os.name != "nt":
                assert (cfg / "peers.json").stat().st_mode & 0o777 == 0o600

            # retry the seeded 'found' peer: probe flips it to paired.
            r = requests.post(sh.url("/api/peers/seed0001/retry"), timeout=5)
            assert r.status_code == 200 and r.json() == {"success": True}
            rows = {p["id"]: p for p in read_peers(cfg)}
            assert rows["seed0001"]["state"] == "paired"
            assert rows["seed0001"]["hello"]["id"] == HELLO["id"]

            # 403 flips a retry to needs_pairing.
            r = requests.post(sh.url("/api/peers/bad00001/retry"), timeout=5)
            assert r.json() == {"success": True}
            rows = {p["id"]: p for p in read_peers(cfg)}
            assert rows["bad00001"]["state"] == "needs_pairing"

            # forget: success True once, False for an unknown id.
            r = requests.post(sh.url(f"/api/peers/{HELLO['id']}/forget"),
                              timeout=5)
            assert r.json() == {"success": True}
            ids = {p["id"] for p in read_peers(cfg)}
            assert HELLO["id"] not in ids
            r = requests.post(sh.url("/api/peers/nope/forget"), timeout=5)
            assert r.json() == {"success": False}
        finally:
            sh.close()
    finally:
        srv.shutdown()


def test_poller_flips_found_peer_and_self_pair_refused(tmp_path):
    """The background tick probes stale peers, and pairing at yourself is refused."""
    srv, port = start_fake()
    try:
        cfg = seed_repo(tmp_path)
        host = socket.gethostname()
        (cfg / "instance.id").write_text(f"{host} {HELLO['id']}\n")
        (cfg / "peers.json").write_text(json.dumps([{
            "id": "seed0002", "name": "Waiter", "api_base": f"http://127.0.0.1:{port}",
            "token": "tkn", "source": "auto", "state": "found",
            "fails": 0, "last_probe": 0.0,
        }], indent=1))
        Shell.backend = f"http://127.0.0.1:{port}"
        sh = Shell(tmp_path / "repo", tmp_path / "config", owner=True)
        try:
            # first poll tick is +5s; the found peer probes immediately.
            deadline = time.monotonic() + 15
            state = None
            while time.monotonic() < deadline:
                rows = {p["id"]: p for p in read_peers(cfg)}
                state = rows.get("seed0002", {}).get("state")
                if state == "paired":
                    break
                time.sleep(0.4)
            assert state == "paired", "poller never probed the found peer"

            # hello reports OUR instance.id -> self-pair must be refused.
            srv.hello_id = HELLO["id"]
            r = requests.post(sh.url("/api/peers/pair"),
                              json={"url": f"http://127.0.0.1:{port}/?token=tkn"},
                              timeout=5)
            assert r.status_code == 400
            assert "itself" in r.json()["message"]
            assert HELLO["id"] not in {p["id"] for p in read_peers(cfg)}
        finally:
            sh.close()
    finally:
        srv.shutdown()
