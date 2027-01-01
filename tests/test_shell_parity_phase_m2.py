"""M.2 parity: the Chat-button harness picker answered by the Rust shell.

  POST /api/services/<key>/chat-harness   app.py l.5599

The write itself is one more services.json edit (`chat_harness` set, or REMOVED
for hermes — app.py's `pop('chat_harness', None)`, which is how the file says
"the default" without writing a field it never writes). So the file's bytes are
under test here, not only the response: `save_services_config` (app.py l.1498)
dumps indent=4, and a shell that sorts keys, writes "hermes" instead of removing
the key, or creates a `default_params` block this route never touches fails.

The part a port usually gets wrong is the ORDER. app.py runs
`_stop_harness(service_key)` BEFORE it saves, and that teardown branches on the
harness the card HAS: 'localai' deletes the card's proxy-model yaml and key file,
'openhands' pattern-kills the shared agent-canvas stack. Those handles live in
the backend's process, so the shell rings the loopback bell the launcher Stop
already uses and only then rewrites the file. The last two tests pin both sides
of that: the oracle proves app.py's teardown really does use the OLD value, and
the shell side proves the bell left the backend reading the OLD value too.

Stores are pinned so nothing here can touch the live Manager: the oracle gets a
temp CONFIG_FILE (services.json), a temp LocalAI backend dir, a no-op
`log_issue` (a test crash must not reach the live alert store), and
`platform_compat.pids_matching` stubbed to nothing (the openhands sweep must not
pattern-kill anything). The shell runs in its own temp config tree with
BACKEND_ORIGIN pointed at a recording stub, so the live :9000/:3000 are not
involved.

Run: .venv/bin/python -m pytest tests/test_shell_parity_phase_m2.py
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

import pytest

requests = pytest.importorskip("requests")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO := os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from test_shell_parity_phase_g3a import BIN, REPO  # noqa: E402

# Same dance as J.1/J.2: the gate's port constants are frozen at import time in
# BOTH engines, so pin them around `import app`, restore right after, and hand
# the shell the same values per subprocess.
for _pin, _val in (("LLM_MANAGER_DASHBOARD_PORT", "3100"), ("PORT", "9100")):
    os.environ.setdefault("_M2_SAVED_" + _pin, os.environ.get(_pin, "__UNSET__"))
    os.environ[_pin] = _val

import app as appmod  # noqa: E402
import installer as instmod  # noqa: E402
import platform_compat as pc  # noqa: E402

for _pin in ("LLM_MANAGER_DASHBOARD_PORT", "PORT"):
    _old = os.environ.pop("_M2_SAVED_" + _pin)
    if _old == "__UNSET__":
        os.environ.pop(_pin, None)
    else:
        os.environ[_pin] = _old

ROUTE = "/api/services/{key}/chat-harness"

SEED = {
    "strata_qwen3_8": {
        "name": "Strata Qwen3.8",
        "loader": "strata",
        "api_key": "sk-keep-me",
        "default_params": {"gpus": [0, 1], "port": 45987},
    },
    # A card that HAS a harness: switching to hermes must delete the key, not
    # write the word.
    "localai_svc": {"name": "LocalAI", "loader": "localai",
                    "chat_harness": "localai"},
    "openhands_svc": {"name": "Canvas", "loader": "vllm",
                      "chat_harness": "openhands"},
    # Two cards services.json can only hold after someone edited it by hand:
    # app.py's `in SERVICES` check passes and the crash lands later.
    "broken_truthy_card": 5,
    "broken_falsy_card": 0,
}

# (card, raw request body). The SAME bytes go to both engines, so a difference
# cannot be a difference in what was asked.
CASES = [
    ("strata_qwen3_8", b'{"harness": "opencode"}'),
    ("strata_qwen3_8", b'{"harness": "litellm"}'),
    ("localai_svc", b'{"harness": "hermes"}'),
    ("localai_svc", b'{"harness": "opencode"}'),
    ("localai_svc", b'{}'),                      # no key at all -> hermes -> pop
    ("strata_qwen3_8", b'{}'),
    ("strata_qwen3_8", b'{"harness": ""}'),
    ("strata_qwen3_8", b'{"harness": 0}'),
    ("strata_qwen3_8", b'{"harness": false}'),
    ("strata_qwen3_8", b'{"harness": []}'),
    ("strata_qwen3_8", b'{"harness": null}'),
    ("strata_qwen3_8", b'{"harness": 5}'),       # 400 keeps Python's str()
    ("strata_qwen3_8", b'{"harness": true}'),
    ("strata_qwen3_8", b'{"harness": [1]}'),
    ("strata_qwen3_8", b'{"harness": "vim"}'),   # 400, no write, no bell
    ("strata_qwen3_8", b'nope'),                 # get_json(silent=True) -> {}
    ("strata_qwen3_8", b'"hi"'),                 # truthy non-dict -> crash
    ("strata_qwen3_8", b'[1]'),
    ("strata_qwen3_8", b'7'),
    ("nope_card", b'{"harness": "opencode"}'),   # 404 before the body is read
    ("nope_card", b'nope'),
    ("broken_truthy_card", b'{"harness": "hermes"}'),
    ("broken_truthy_card", b'{"harness": "opencode"}'),
    ("broken_falsy_card", b'{"harness": "hermes"}'),
    ("broken_falsy_card", b'{"harness": "opencode"}'),
]


def py_file(payload) -> str:
    """What app.py's `_write_json_atomic(..., indent=4, ensure_ascii=False)` writes."""
    return json.dumps(payload, indent=4, ensure_ascii=False)


def seed_file(path: Path) -> None:
    path.write_text(py_file(SEED), encoding="utf-8")
    path.chmod(0o600)


class Oracle:
    """The real app.py route through app.test_client(), on a temp services.json."""

    def __init__(self, tmp: Path, monkeypatch):
        self.tmp = tmp
        tmp.mkdir(parents=True, exist_ok=True)
        self.services = tmp / "services.json"
        seed_file(self.services)
        self.localai = tmp / "localai-backend"
        (self.localai / "models").mkdir(parents=True)
        (self.localai / ".manager-keys").mkdir(parents=True)
        monkeypatch.setattr(appmod, "SERVICES", json.loads(json.dumps(SEED)))
        # CONFIG_DIR too, not just the file: app.py's threads reach for the
        # config dir by name, and a test must not write into the live one.
        monkeypatch.setattr(appmod, "CONFIG_DIR", tmp)
        monkeypatch.setattr(appmod, "CONFIG_FILE", self.services)
        monkeypatch.setattr(appmod, "ALERTS_FILE", tmp / "alerts.json")
        # A 500 here is expected for some cases; app.py's errorhandler feeds the
        # alert bell, and the live alert store must not see a test crash.
        monkeypatch.setattr(appmod, "log_issue", lambda *a, **k: None)
        # The openhands sweep pattern-kills real processes; nothing here should.
        monkeypatch.setattr(pc, "pids_matching", lambda pat: [])
        # _stop_harness' localai arm deletes under this dir.
        backends = json.loads(json.dumps(instmod.MEDIA_BACKENDS))
        backends["localai"]["dir"] = str(self.localai)
        monkeypatch.setattr(instmod, "MEDIA_BACKENDS", backends)
        self.client = appmod.app.test_client()

    def post(self, key: str, raw: bytes):
        r = self.client.post(ROUTE.format(key=key), data=raw,
                             content_type="application/json")
        return {
            "status": r.status_code,
            "body": r.data,
            "ctype": r.headers.get("Content-Type", ""),
            "file": self.services.read_text(encoding="utf-8"),
            "files": sorted(p.name for p in (self.localai / "models").iterdir()),
        }


class BellBackend(ThreadingHTTPServer):
    """Stands in for the Python backend: records every harness bell and, at the
    moment the bell rings, what services.json said about that card. That
    snapshot is the ordering proof -- if the shell rewrote the file first, the
    value recorded here is the NEW harness, which is exactly the bug."""

    def __init__(self, services: Path):
        self.services = services
        self.bells = []
        super().__init__(("127.0.0.1", 0), self._handler())
        self.origin = "http://127.0.0.1:%d" % self.server_address[1]
        self.thread = threading.Thread(target=self.serve_forever,
                                       kwargs={"poll_interval": 0.02},
                                       daemon=True)
        self.thread.start()

    def _handler(self):
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _record(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                # The wall probes GET /api/authorize before the shell answers a
                # write (J.1); answering it 2xx is what lets the write proceed,
                # but it is not a harness bell, so only the bell paths are
                # recorded. Recording the probe is the mistake this test made
                # once already in test_shell_parity_phase_d1.py.
                if self.command == "GET" and self.path == "/api/authorize":
                    ok = b'{"success": true}\n'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(ok)))
                    self.end_headers()
                    self.wfile.write(ok)
                    return
                key = self.path.split("/")[3] if self.path.count("/") >= 4 else ""
                seen = None
                try:
                    card = json.loads(
                        self.server.services.read_text(encoding="utf-8")).get(key)
                    seen = card.get("chat_harness") if isinstance(card, dict) else card
                except Exception as e:            # noqa: BLE001 - the snapshot
                    seen = "unreadable:%s" % type(e).__name__
                self.server.bells.append((self.path, seen))
                raw = b'{"success": true}\n'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = _record

        return H


class Shell:
    def __init__(self, config_dir: Path, backend_origin: str):
        if not os.access(BIN, os.X_OK):
            raise RuntimeError(f"no release binary at {BIN} (cargo build --release -p manager)")
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        env = dict(os.environ)
        for k in ("BACKEND_ORIGIN", "LLM_MANAGER_CONFIG_DIR", "SHELL_PORT",
                  "MANAGER_REPO_DIR", "MANAGER_DRM_DIR", "HERMES_HOME",
                  "MANAGER_MEDIA_OWNER", "MANAGER_LAUNCHER_OWNER",
                  "MANAGER_WATCHDOG_OWNER", "MANAGER_COMFYUI_OWNER"):
            env.pop(k, None)
        env["LLM_MANAGER_CONFIG_DIR"] = str(config_dir)
        env["BACKEND_ORIGIN"] = backend_origin
        env["SHELL_PORT"] = str(self.port)
        env["SHELL_HOST"] = "127.0.0.1"
        env["LLM_MANAGER_NO_SHIM"] = "1"
        env["LLM_MANAGER_DASHBOARD_PORT"] = "3100"
        env["PORT"] = "9100"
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
        raise RuntimeError("shell did not come up")

    def stop(self):
        self.proc.kill()
        self.proc.wait(timeout=5)

    def post(self, key: str, raw: bytes):
        r = requests.post(self.origin + ROUTE.format(key=key), data=raw,
                          headers={"Content-Type": "application/json"},
                          timeout=10)
        return {"status": r.status_code, "body": r.content,
                "ctype": r.headers.get("Content-Type", "")}


@pytest.fixture
def shell_pair(tmp_path):
    """One config tree + one recording backend, shared by a case's request."""
    cfg = tmp_path / "config"
    cfg.mkdir()
    seed_file(cfg / "services.json")
    be = BellBackend(cfg / "services.json")
    sh = Shell(cfg, be.origin)
    try:
        yield sh, be, cfg
    finally:
        sh.stop()
        be.shutdown()
        be.server_close()


def test_path_is_registered_locally(shell_pair):
    """Flag-free route: the shell answers it even with a stub backend, so the
    ledger and /.shell/info must not drift apart from the router."""
    sh, be, cfg = shell_pair
    r = requests.post(sh.origin + ROUTE.format(key="nope_card"),
                      data=b"{}", headers={"Content-Type": "application/json"},
                      timeout=10)
    assert r.status_code == 404
    assert b"fake-backend" not in r.content
    assert be.bells == []      # 404 happens before the teardown


@pytest.mark.parametrize("key,raw", CASES,
                         ids=[f"{k}-{i}" for i, (k, _) in enumerate(CASES)])
def test_pair_against_app_py(tmp_path, monkeypatch, key, raw):
    """Status, response bytes, Content-Type and the resulting services.json
    bytes must match app.py's own handler for the same request body."""
    o = Oracle(tmp_path / "oracle", monkeypatch).post(key, raw)

    cfg = tmp_path / "shell"
    cfg.mkdir()
    seed_file(cfg / "services.json")
    be = BellBackend(cfg / "services.json")
    sh = Shell(cfg, be.origin)
    try:
        s = sh.post(key, raw)
    finally:
        sh.stop()
        be.shutdown()
        be.server_close()

    assert s["status"] == o["status"], (raw, s["body"], o["body"])
    assert s["body"] == o["body"], (raw, s["body"], o["body"])
    assert s["ctype"] == o["ctype"]
    assert (cfg / "services.json").read_text(encoding="utf-8") == o["file"], raw


def test_bell_rings_before_the_write(shell_pair):
    """The switch away from localai must reach the backend while the card still
    says localai, or the old harness's proxy model is left behind. A shell that
    wrote first would record 'hermes' here and pass a response-only test."""
    sh, be, cfg = shell_pair
    r = sh.post("localai_svc", b'{"harness": "hermes"}')
    assert r["status"] == 200
    assert be.bells == [("/api/service/localai_svc/stop-harness", "localai")]
    card = json.loads((cfg / "services.json").read_text(encoding="utf-8"))["localai_svc"]
    assert "chat_harness" not in card


def test_no_bell_for_a_rejected_switch(shell_pair):
    """app.py validates the harness before it tears anything down: an unknown
    kind 400s without touching the card or the harnesses."""
    sh, be, cfg = shell_pair
    r = sh.post("localai_svc", b'{"harness": "vim"}')
    assert r["status"] == 400
    assert be.bells == []
    card = json.loads((cfg / "services.json").read_text(encoding="utf-8"))["localai_svc"]
    assert card["chat_harness"] == "localai"


def test_app_py_teardown_uses_the_old_harness(tmp_path, monkeypatch):
    """The oracle half of the ordering pin: app.py's own route deletes the
    LocalAI proxy model of the harness being LEFT, which only works because
    _stop_harness runs before the save. The shell's bell ordering is held to
    this same behaviour by test_bell_rings_before_the_write."""
    o = Oracle(tmp_path, monkeypatch)
    name = appmod._localai_harness_name("localai_svc")
    (o.localai / "models" / f"{name}.yaml").write_text("proxy model\n")
    (o.localai / ".manager-keys" / f"{name}.key").write_text("sk\n")
    res = o.post("localai_svc", b'{"harness": "hermes"}')
    assert res["status"] == 200
    assert res["files"] == [], res["files"]
    assert json.loads(res["file"])["localai_svc"].get("chat_harness") is None
