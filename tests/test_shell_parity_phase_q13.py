"""Q.13 parity: the throughput card's shim toggle answered by the Rust shell.

  POST /api/service/<key>/shim      app.py:13089

The write is one more services.json edit — `metrics_shim` set to a JSON
boolean — so the file's bytes are under test here, not only the response:
`save_services_config` (app.py:1498) dumps indent=4, and a shell that sorts
keys, writes the string "true", or drops a card's other fields fails.

The two things a port of this route usually gets wrong are pinned on purpose:

  * The 404 wording. This route answers `unknown service`; the rest of the
    card family answers `Service not found`. Same shape, different sentence.
  * Where the bell rings. app.py calls `_ensure_shim()` AFTER
    `save_services_config()` — the supervisor's whole job is to re-read the
    targets from the file that was just written — so the shell must ring
    /api/shim/ensure-from-shell after ITS save. The chat-harness route (M.2)
    rings BEFORE its write, which is why the ordering is asserted here rather
    than assumed from the neighbouring route.

And the crash arms: `data.get('on')` on a truthy non-dict body is an
AttributeError, and `SERVICES[key]['metrics_shim'] = on` on a card that is not
a dict is a TypeError; app.py's global errorhandler answers both as the 500
envelope with nothing written and no bell.

Stores are pinned so nothing here can touch the live Manager: the oracle gets a
temp CONFIG_DIR/CONFIG_FILE, a no-op `log_issue` (a test crash must not reach
the live alert store) and a stubbed `_ensure_shim` — the real one reaps the
listener on :9010 and would take the live box's metrics shim down. The shell
runs in its own temp config tree with BACKEND_ORIGIN pointed at a recording
stub, so the live :9000/:3000 are not involved.

Run: .venv/bin/python -m pytest tests/test_shell_parity_phase_q13.py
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

import app as appmod  # noqa: E402

ROUTE = "/api/service/{key}/shim"
BELL = "/api/shim/ensure-from-shell"

SEED = {
    "strata_qwen3_8": {
        "name": "Strata Qwen3.8",
        "loader": "strata",
        "api_key": "sk-keep-me",
        "default_params": {"gpus": [0, 1], "port": 45987},
    },
    # A card that already carries the flag: toggling off must overwrite it in
    # place, not remove it (app.py assigns; it never pops this key).
    "shim_on_svc": {"name": "Shim on", "loader": "vllm", "metrics_shim": True},
    "shim_off_svc": {"name": "Shim off", "loader": "vllm",
                     "metrics_shim": False},
    # Two cards services.json can only hold after a hand edit: app.py's
    # `in SERVICES` check passes and the crash lands on the assignment.
    "broken_truthy_card": 5,
    "broken_falsy_card": 0,
}

# (card, raw request body). The SAME bytes go to both engines, so a difference
# cannot be a difference in what was asked.
CASES = [
    ("strata_qwen3_8", b'{"on": true}'),      # key appended at the end
    ("shim_on_svc", b'{"on": false}'),        # overwritten in place
    ("shim_off_svc", b'{"on": true}'),
    ("strata_qwen3_8", b'{}'),                # no 'on' -> False
    ("strata_qwen3_8", b'{"on": null}'),
    ("strata_qwen3_8", b'{"on": 0}'),
    ("strata_qwen3_8", b'{"on": ""}'),
    ("strata_qwen3_8", b'{"on": []}'),
    ("strata_qwen3_8", b'{"on": {}}'),
    ("strata_qwen3_8", b'{"on": 5}'),
    ("strata_qwen3_8", b'{"on": "false"}'),   # a non-empty string is True
    ("strata_qwen3_8", b'{"on": [1]}'),
    ("strata_qwen3_8", b'{"on": {"a": 1}}'),
    ("strata_qwen3_8", b'nope'),              # get_json(silent=True) -> {}
    ("strata_qwen3_8", b'""'),                # falsy non-dict -> {}
    ("strata_qwen3_8", b'[]'),
    ("strata_qwen3_8", b'0'),
    ("strata_qwen3_8", b'"hi"'),              # truthy non-dict -> crash
    ("strata_qwen3_8", b'[1]'),
    ("strata_qwen3_8", b'7'),
    ("nope_card", b'{"on": true}'),           # 404 before the body is read
    ("nope_card", b'nope'),
    ("broken_truthy_card", b'{"on": true}'),  # 404 or crash, never a write
    ("broken_falsy_card", b'{"on": true}'),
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
        monkeypatch.setattr(appmod, "SERVICES", json.loads(json.dumps(SEED)))
        # CONFIG_DIR too, not just the file: save_services_config and the
        # threads around it reach for the config dir by name.
        monkeypatch.setattr(appmod, "CONFIG_DIR", tmp)
        monkeypatch.setattr(appmod, "CONFIG_FILE", self.services)
        monkeypatch.setattr(appmod, "ALERTS_FILE", tmp / "alerts.json")
        # A 500 here is expected for some cases; app.py's errorhandler feeds the
        # alert bell, and the live alert store must not see a test crash.
        monkeypatch.setattr(appmod, "log_issue", lambda *a, **k: None)
        # THE one that matters: _ensure_shim reaps the listener by PORT and
        # rewrites config/shim_config.json, so the live shim on :9010 would be
        # taken down by this test. The recorder is also the ordering proof —
        # what the supervisor saw is what the file said when it ran.
        self.ensures = []

        def snapshot():
            card = appmod.SERVICES.get("strata_qwen3_8")
            self.ensures.append(
                card.get("metrics_shim") if isinstance(card, dict) else card)

        monkeypatch.setattr(appmod, "_ensure_shim", snapshot)
        self.client = appmod.app.test_client()

    def post(self, key: str, raw: bytes):
        r = self.client.post(ROUTE.format(key=key), data=raw,
                             content_type="application/json")
        return {
            "status": r.status_code,
            "body": r.data,
            "ctype": r.headers.get("Content-Type", ""),
            "file": self.services.read_text(encoding="utf-8"),
            "ensures": list(self.ensures),
        }


class BellBackend(ThreadingHTTPServer):
    """Stands in for the Python backend: records every shim bell and, at the
    moment the bell rings, what the card's flag was. That snapshot is the
    ordering proof — a shell that rang BEFORE writing would record None/old here,
    which is exactly the bug (the supervisor would re-point the shim at the
    flag it is about to lose)."""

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

            def _answer(self, code, raw):
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _record(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                if self.command == "GET" and self.path == "/api/authorize":
                    # The wall probes GET /api/authorize before the shell
                    # answers a write (J.1); answering 2xx is what lets the
                    # write proceed, but it is not a bell.
                    return self._answer(200, b'{"success": true}\n')
                if self.path != BELL:
                    return self._answer(404, b'{"success": false}\n')
                seen = None
                try:
                    # The flag of every card, as the file read it at the moment
                    # the bell rang. The bell carries no key, so the whole map
                    # is what proves the ordering: strata must already say True.
                    seen = {k: v["metrics_shim"]
                            for k, v in json.loads(self.server.services.read_text(
                                encoding="utf-8")).items()
                            if isinstance(v, dict) and "metrics_shim" in v}
                except Exception as e:            # noqa: BLE001 - the snapshot
                    seen = "unreadable:%s" % type(e).__name__
                self.server.bells.append((self.path, seen))
                self._answer(200, b'{"success": true}\n')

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


def shell_pair(tmp_path):
    """One config tree + one recording backend, for one request."""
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


@pytest.fixture
def pair(tmp_path):
    yield from shell_pair(tmp_path)


def test_path_is_registered_locally(pair):
    """Flag-free route: the shell answers it even with a stub backend, so the
    ledger and the router must not drift apart."""
    sh, be, cfg = pair
    r = requests.post(sh.origin + ROUTE.format(key="nope_card"),
                      data=b"{}", headers={"Content-Type": "application/json"},
                      timeout=10)
    assert r.status_code == 404
    assert b"fake-backend" not in r.content
    assert json.loads(r.content) == {"success": False, "message": "unknown service"}
    assert be.bells == []      # a missing card never reaches the save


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
    # The bell count is part of the parity: app.py only calls _ensure_shim on
    # the paths that actually saved.
    assert len(be.bells) == len(o["ensures"]), (raw, be.bells, o["ensures"])


def test_bell_rings_after_the_write(pair):
    """The supervisor must see the flag ALREADY written. app.py's order is
    save then _ensure_shim; a shell that rang first would leave the shim
    pointing at the flag the card just lost, and this snapshot would say so."""
    sh, be, cfg = pair
    r = sh.post("strata_qwen3_8", b'{"on": true}')
    assert r["status"] == 200
    assert be.bells == [(BELL, {"strata_qwen3_8": True,
                                "shim_on_svc": True,
                                "shim_off_svc": False})], be.bells
    card = json.loads((cfg / "services.json").read_text(encoding="utf-8"))["strata_qwen3_8"]
    assert card["metrics_shim"] is True


def test_app_py_ensures_after_its_own_save(tmp_path, monkeypatch):
    """The oracle half of the ordering pin: app.py's recorder saw the flag
    already set in SERVICES, which is what the shell's bell has to match."""
    o = Oracle(tmp_path, monkeypatch).post("strata_qwen3_8", b'{"on": true}')
    assert o["status"] == 200
    assert o["ensures"] == [True]


def test_no_bell_when_nothing_was_written(pair):
    """The 404 and both crash arms save nothing, so the shim must not be
    restarted for them — a restart is a SIGTERM of the live listener."""
    sh, be, cfg = pair
    before = (cfg / "services.json").read_text(encoding="utf-8")
    for key, raw in (("nope_card", b'{"on": true}'),
                     ("broken_truthy_card", b'{"on": true}'),
                     ("strata_qwen3_8", b'[1]')):
        r = sh.post(key, raw)
        assert r["status"] in (404, 500), (key, raw, r)
    assert be.bells == []
    assert (cfg / "services.json").read_text(encoding="utf-8") == before


def test_toggling_off_keeps_the_key_in_place(pair, tmp_path, monkeypatch):
    """app.py assigns; it never pops this key. A shell that switched a card off
    by DELETING the entry would leave the card reading as 'unset', which the
    throughput card renders as the loader's default instead of as off — and the
    key would also move to the end of the block when it comes back."""
    sh, be, cfg = pair
    r = sh.post("shim_on_svc", b'{"on": false}')
    assert r["status"] == 200 and json.loads(r["body"]) == {"success": True, "on": False}
    text = (cfg / "services.json").read_text(encoding="utf-8")
    assert '"metrics_shim": false' in text
    card = json.loads(text)["shim_on_svc"]
    assert "metrics_shim" in card and card["metrics_shim"] is False
    # The same bytes app.py's own route produces for that request.
    o = Oracle(tmp_path / "oracle2", monkeypatch).post("shim_on_svc", b'{"on": false}')
    assert o["file"] == text
