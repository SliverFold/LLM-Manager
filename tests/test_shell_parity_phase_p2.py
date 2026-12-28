"""Phase P2 contract: mDNS announce/browse lives in the Rust shell.

The shell announces _llm-manager._tcp and browses it whenever Phone/LAN
access is on (security.env HOST=0.0.0.0 + MANAGER_TOKEN) — the exact
_phone_state() test peers.py uses. mdns-sd stands in for zeroconf, so the
real proof is on-wire interop: zeroconf 0.15x (the live backend's stack,
from ~/LLM-Manager/.venv) must see the shell's advertisements and the
shell's browser must see zeroconf's.
"""
import json
import os
import shutil
import socket
import subprocess
import threading
import time
import http.server
from pathlib import Path

import pytest

requests = pytest.importorskip("requests")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(REPO, "target", "release", "manager")
PY_BACKEND_PY = os.path.expanduser("~/LLM-Manager/.venv/bin/python")
PEERS_PY = os.path.expanduser("~/LLM-Manager/peers.py")
TOKEN = "tkn-p2"


def lan_ip() -> str:
    out = subprocess.run(["ip", "-4", "route", "get", "8.8.8.8"],
                         capture_output=True, text=True).stdout
    toks = out.split()
    for i, tok in enumerate(toks):
        if tok == "src" and i + 1 < len(toks):
            return toks[i + 1]
    return ""


LAN_IP = lan_ip()


def flask_body(payload) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True) + "\n"


class FakeBackend(http.server.BaseHTTPRequestHandler):
    """Hello/services stand-in so probe traffic has somewhere to land."""

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/api/peer/hello":
            return self._send(200, flask_body({"id": "f" * 16, "name": "fb",
                                               "version": "0.5.999",
                                               "machine": "fb"}))
        if path == "/api/peer/services":
            return self._send(200, flask_body({"services": []}))
        return self._send(404, flask_body({"success": False}))

    def _send(self, code, body):
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *a):
        pass


def start_fake() -> tuple:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), FakeBackend)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, port


HOSTNAME = socket.gethostname()


class Shell:
    def __init__(self, tmp: Path, tag: str, peer_id: str, host: str = "0.0.0.0",
                 seed_peers=None):
        if not os.access(BIN, os.X_OK):
            pytest.skip(f"no release binary ({BIN}); run cargo build --release")
        self.tag = tag
        self.cfg = tmp / tag / "config"
        self.cfg.mkdir(parents=True)
        (tmp / tag / "VERSION").write_text("0.5.999\n")
        (self.cfg / "instance.id").write_text(f"{HOSTNAME} {peer_id}\n")
        self.security(host)
        if seed_peers is not None:
            (self.cfg / "peers.json").write_text(json.dumps(seed_peers, indent=1) + "\n")
        srv, self.backend_port = start_fake()
        self.srv = srv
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
            "BACKEND_ORIGIN": f"http://127.0.0.1:{self.backend_port}",
            "LLM_MANAGER_CONFIG_DIR": str(self.cfg),
            "MANAGER_REPO_DIR": str(tmp / tag),
            "MANAGER_PEERS_OWNER": "shell",
            "HOME": str(tmp / tag / "home"),
        })
        self.log = open(str(tmp / tag / "shell.log"), "w")
        self.proc = subprocess.Popen([BIN, "shell"], env=env, cwd=REPO,
                                     stdout=self.log, stderr=self.log)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"shell exited early (rc={self.proc.returncode})")
            try:
                if requests.get(self.url("/.shell/info"), timeout=1).ok:
                    return
            except requests.RequestException:
                time.sleep(0.15)
        self.close()
        raise RuntimeError("shell did not come up")

    def security(self, host: str):
        (self.cfg / "security.env").write_text(f"HOST={host}\nMANAGER_TOKEN={TOKEN}\n")

    def close(self):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self.srv.shutdown()

    def url(self, path):
        return f"http://127.0.0.1:{self.port}{path}"

    def snapshot(self):
        return requests.get(self.url("/api/peers"), timeout=5).json()

    def peers(self):
        f = self.cfg / "peers.json"
        if not f.exists():
            return []
        return json.loads(f.read_text())

    def wait_for(self, pred, secs=30):
        deadline = time.monotonic() + secs
        while time.monotonic() < deadline:
            try:
                if pred():
                    return True
            except Exception:
                pass
            time.sleep(0.5)
        return False


def entry(peers, pid):
    for p in peers:
        if p.get("id") == pid:
            return p
    return None


pytestmark = pytest.mark.skipif(not LAN_IP, reason="no LAN interface to mDNS over")


def test_shells_discover_each_other(tmp_path):
    """Two flag-on shells on one LAN find each other and never themselves."""
    a = Shell(tmp_path, "a", "aabbccdd00000001")
    b = Shell(tmp_path, "b", "aabbccdd00000002")
    try:
        ok_a = a.wait_for(lambda: entry(a.peers(), "aabbccdd00000002"))
        ok_b = b.wait_for(lambda: entry(b.peers(), "aabbccdd00000001"))
        assert ok_a, f"A never discovered B: {a.peers()}"
        assert ok_b, f"B never discovered A: {b.peers()}"
        rec = entry(a.peers(), "aabbccdd00000002")
        assert rec["source"] == "mdns" and rec["state"] == "found"
        assert rec["api_base"] == f"http://{LAN_IP}:{b.backend_port}", rec
        assert rec["mdns_key"].endswith("_llm-manager._tcp.local."), rec
        assert entry(a.peers(), "aabbccdd00000001") is None, "must not peer with itself"
        assert a.snapshot()["mdns"] is True
    finally:
        a.close()
        b.close()


def test_paired_record_re_points(tmp_path):
    """A paired peer that re-appears keeps its record; only api_base moves."""
    a = Shell(tmp_path, "a", "aabbccdd00000003")
    b = Shell(tmp_path, "b", "aabbccdd00000004", seed_peers=[{
        "id": "aabbccdd00000003", "name": "oldname",
        "api_base": "http://10.9.9.9:1", "state": "paired",
        "token": TOKEN, "source": "manual", "added": "2020-01-01 00:00:00",
        "fails": 0, "last_probe": 111,
    }])
    try:
        assert b.wait_for(lambda: (
            (r := entry(b.peers(), "aabbccdd00000003")) is not None
            and r["state"] == "paired"
            and r["api_base"] == f"http://{LAN_IP}:{a.backend_port}"
        ), 30), f"paired row not re-aimed: {b.peers()}"
        r = entry(b.peers(), "aabbccdd00000003")
        assert r["name"] == "oldname", "paired row must keep its name"
        assert entry(b.peers(), "aabbccdd00000004") is None
    finally:
        a.close()
        b.close()


def test_toggle_off_takes_mdns_down(tmp_path):
    """HOST flips off 0.0.0.0 -> mdns:false and all 'found' rows are dropped."""
    a = Shell(tmp_path, "a", "aabbccdd00000005", seed_peers=[
        {"id": "deadbeef00000001", "name": "stray", "api_base": "http://1.2.3.4:9",
         "state": "found", "source": "mdns", "token": "", "fails": 0,
         "added": "2020-01-01 00:00:00", "mdns_key": "x._llm-manager._tcp.local."},
        {"id": "deadbeef00000002", "name": "keeper", "api_base": "http://1.2.3.4:9",
         "state": "paired", "source": "manual", "token": TOKEN, "fails": 0,
         "added": "2020-01-01 00:00:00"},
    ])
    try:
        assert a.wait_for(lambda: a.snapshot().get("mdns") is True, 20)
        a.security("127.0.0.1")
        assert a.wait_for(lambda: (a.snapshot().get("mdns") is False
                                   and entry(a.peers(), "deadbeef00000001") is None
                                   and entry(a.peers(), "deadbeef00000002")), 25), \
            f"toggle-off state wrong: {a.peers()}"
    finally:
        a.close()


DRIVER = """
import json, sys, time
sys.path.insert(0, {pydir!r})
import peers
peers.configure(api_port={port}, token={token!r}, lan_ip={lan!r},
                version='0.5.p2test', machine='pytest-zeroconf')
peers.start()
time.sleep(14)
out = {{
    'id': peers._instance_id() if hasattr(peers, '_instance_id') else
          open({inst!r}).read().split()[-1],
    'found': [{{k: p.get(k) for k in ('id', 'api_base', 'source', 'state')}}
              for p in peers._peers.values()],
}}
with open({out!r}, 'w') as f:
    json.dump(out, f)
peers.stop()
"""


def test_zeroconf_interop_both_directions(tmp_path):
    """The live backend's zeroconf sees the shell; the shell sees zeroconf."""
    if not os.access(PY_BACKEND_PY, os.X_OK) or not os.path.exists(PEERS_PY):
        pytest.skip("backend venv/peers.py missing — cannot prove interop")
    try:
        subprocess.run([PY_BACKEND_PY, "-c", "import zeroconf"], check=True)
    except Exception:
        pytest.skip("zeroconf not importable in backend venv")
    a = Shell(tmp_path, "a", "aabbccdd00000006")
    pydir = tmp_path / "pydir"
    pydir.mkdir()
    shutil.copy(PEERS_PY, pydir / "peers.py")
    (pydir / "logs").mkdir()
    srv, py_port = start_fake()
    out_file = tmp_path / "py_out.json"
    try:
        drv = DRIVER.format(pydir=str(pydir), port=py_port, token=TOKEN,
                            lan=LAN_IP, out=str(out_file),
                            inst=str(pydir / "config" / "instance.id"))
        proc = subprocess.Popen([PY_BACKEND_PY, "-c", drv])
        ok_shell = a.wait_for(lambda: any(
            p.get("source") == "mdns" and p.get("api_base") == f"http://{LAN_IP}:{py_port}"
            for p in a.peers()), 30)
        proc.wait(timeout=40)
        py_out = json.loads(out_file.read_text())
        py_found = [p for p in py_out["found"] if p.get("id") == "aabbccdd00000006"]
        assert ok_shell, f"shell never saw the zeroconf peer: {a.peers()}"
        assert py_found, f"zeroconf never saw the shell: {py_out['found']}"
        assert py_found[0]["api_base"] == f"http://{LAN_IP}:{a.backend_port}"
        # The probe loop promotes a reachable 'found' row to needs_pairing,
        # exactly like the Python poller does.
        assert entry(a.peers(), py_out["id"])["state"] in ("found", "needs_pairing")
    finally:
        srv.shutdown()
        a.close()
