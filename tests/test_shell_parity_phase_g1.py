"""Phase G.1: the SearXNG card cluster, answered by the shell.

  POST /api/installer/searxng/toggle       power button
  GET  /api/installer/searxng/engines     merged engine catalog
  POST /api/installer/searxng/engines     apply [{name, disabled}, ...]

The oracle is installer.py ITSELF: the test imports the clone's installer
module, points its SEARXNG_DIR at the same temp HOME the shell sees, and
prepends a fake `docker` shim to PATH for BOTH processes. Every expectation
is what Python computes on this box, then compared to the shell as RAW BYTES
(jsonify = sort_keys, separators (",", ":"), ensure_ascii, trailing newline).

settings.yml writes are compared SEMANTICALLY (yaml.safe_load of the
Python-written file vs the Rust-written file): the two serializers can
quote differently, and no reader on either side compares the file's bytes —
every reader re-parses it. The HTTP responses are compared byte-exact.
"""

import json
import os
import socket
import subprocess
import sys

import pytest

requests = pytest.importorskip("requests")
yaml = pytest.importorskip("yaml")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(REPO, "target", "release", "manager")

IMAGE_SETTINGS = """\
engines:
  - name: google
    engine: google
    categories: [general, images, news, videos, maps, music]
  - name: duckduckgo
    engine: duckduckgo
    categories: [general]
    disabled: false
  - name: wikipedia
    engine: wikipedia
    categories: [general, references]
  - name: google
    engine: duplicate_should_be_skipped
"""

HOST_SETTINGS = """\
use_default_settings: true
general:
  debug: false
engines:
  - name: duckduckgo
    disabled: true
"""


def flask_body(payload) -> str:
    return (
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        + "\n"
    )


FAKE_DOCKER = """#!/bin/sh
# fixture docker: fixed answers, plus a call log for the restart assertions
echo "$*" >> "$FAKE_DOCKER_LOG"
for a in "$@"; do
    if [ "$a" = "-a" ]; then IS_ALL=1; fi
done
case "$1" in
    ps)
        if [ -n "$IS_ALL" ]; then cat "$FAKE_DOCKER_STATUS"; else
            head -1 "$FAKE_DOCKER_STATUS" | grep -q '^Up' && head -1 "$FAKE_DOCKER_STATUS" || true
        fi
        ;;
    exec) cat "$FAKE_DOCKER_IMAGE"; exit 0 ;;
    start|stop|restart) exit 0 ;;
    *) exit 0 ;;
esac
"""


class Shell:
    """Release `manager shell` on a spare port, HOME = the temp SearXNG tree."""

    def __init__(self, home, path_prepend):
        if not os.access(BIN, os.X_OK):
            pytest.skip(f"no release binary ({BIN}); run cargo build --release")
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        env = dict(os.environ)
        for k in ("BACKEND_ORIGIN", "LLM_MANAGER_CONFIG_DIR", "SHELL_PORT",
                  "MANAGER_DRM_DIR", "HERMES_HOME", "OPENCODE_CONFIG"):
            env.pop(k, None)
        dead = socket.socket()
        dead.bind(("127.0.0.1", 0))
        dead_port = dead.getsockname()[1]
        dead.close()
        env["BACKEND_ORIGIN"] = f"http://127.0.0.1:{dead_port}"
        env["SHELL_PORT"] = str(self.port)
        env["SHELL_HOST"] = "127.0.0.1"
        env["STATIC_DIR"] = os.path.join(REPO, "frontend", "out")
        env["MANAGER_REPO_DIR"] = REPO
        env["HOME"] = str(home)
        env["PATH"] = path_prepend + os.pathsep + env["PATH"]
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

    def get(self, path):
        return requests.get(f"http://127.0.0.1:{self.port}{path}", timeout=10)

    def post(self, path, payload):
        return requests.post(
            f"http://127.0.0.1:{self.port}{path}", json=payload, timeout=30
        )

    def kill(self):
        self.proc.kill()


@pytest.fixture()
def sx(tmp_path, monkeypatch):
    """Temp HOME wired into BOTH the oracle installer.py and the shell PATH."""
    sys.path.insert(0, REPO)
    installer = pytest.importorskip("installer")

    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    docker = fakebin / "docker"
    docker.write_text(FAKE_DOCKER)
    docker.chmod(0o755)
    monkeypatch.setenv("FAKE_DOCKER_LOG", str(tmp_path / "docker.log"))
    monkeypatch.setenv("FAKE_DOCKER_IMAGE", str(tmp_path / "image.yml"))
    (tmp_path / "image.yml").write_text(IMAGE_SETTINGS)
    (tmp_path / "docker.log").write_text("")
    status = tmp_path / "status.txt"
    status.write_text("Up 3 hours\n")
    monkeypatch.setenv("FAKE_DOCKER_STATUS", str(status))

    sxdir = tmp_path / ".llm-manager" / "searxng"
    sxdir.mkdir(parents=True)
    (sxdir / "settings.yml").write_text(HOST_SETTINGS)

    monkeypatch.setattr(installer, "SEARXNG_DIR", sxdir)
    # the oracle's _run/which see the fake through the test process env
    old_path = os.environ["PATH"]
    os.environ["PATH"] = str(fakebin) + os.pathsep + old_path
    try:
        yield {"home": tmp_path, "dir": sxdir, "installer": installer,
               "fakebin": fakebin, "status": status}
    finally:
        os.environ["PATH"] = old_path


def shell_body(resp):
    return resp.content.decode("utf-8")


def test_engines_get_parity(sx):
    sh = Shell(sx["home"], str(sx["fakebin"]))
    try:
        inst = sx["installer"]
        payload, err = inst.searxng_engines()
        assert err is None, err
        expected = flask_body({"success": True, **payload})
        r = sh.get("/api/installer/searxng/engines")
        assert r.status_code == 200
        assert shell_body(r) == expected
        # semantics that the fixture is designed to prove: defaults order,
        # first-name-wins dedupe, override beats default, categories cap 5
        engines = json.loads(expected)["engines"]
        names = [e["name"] for e in engines]
        assert names == ["google", "duckduckgo", "wikipedia"]
        by = {e["name"]: e for e in engines}
        assert by["duckduckgo"] == {"name": "duckduckgo", "disabled": True,
                                    "categories": ["general"], "overridden": True}
        assert by["google"]["categories"] == ["general", "images", "news", "videos", "maps"]
        assert by["wikipedia"]["overridden"] is False
    finally:
        sh.kill()


def test_toggle_parity(sx):
    sh = Shell(sx["home"], str(sx["fakebin"]))
    try:
        inst = sx["installer"]
        ok, err = inst.searxng_toggle("start")
        assert ok is True and err is None
        expected = flask_body({"success": True, **inst.detect_searxng()})
        r = sh.post("/api/installer/searxng/toggle", {"action": " start "})
        assert r.status_code == 200
        assert shell_body(r) == expected
        # drift guard: the shell's constants are installer.py's constants
        body = json.loads(shell_body(r))
        assert body["container"] == inst.SEARXNG_CONTAINER
        assert body["port"] == inst.SEARXNG_PORT
        assert body["dir"] == str(sx["dir"])
        assert body["running"] is True  # 'Up 3 hours' first word

        bad_ok, bad_err = inst.searxng_toggle("reboot")
        assert bad_ok is None and bad_err == "action must be start or stop"
        r = sh.post("/api/installer/searxng/toggle", {"action": "reboot"})
        assert r.status_code == 400
        assert shell_body(r) == flask_body({"success": False, "message": bad_err})
    finally:
        sh.kill()


def test_engines_apply_parity(sx):
    sh = Shell(sx["home"], str(sx["fakebin"]))
    try:
        inst = sx["installer"]
        sp = sx["dir"] / "settings.yml"
        snapshot = sp.read_text()

        updates = [{"name": "wikipedia", "disabled": True},
                   {"name": "nope", "disabled": True},
                   {"name": "", "disabled": True}]
        payload, err = inst.searxng_set_engines(updates)
        assert err is None and payload == {"updated": 2, "restarted": True}
        py_file = yaml.safe_load(sp.read_text())
        sp.write_text(snapshot)  # hand the same input to the shell

        r = sh.post("/api/installer/searxng/engines", {"updates": updates})
        assert r.status_code == 200
        assert shell_body(r) == flask_body({"success": True, **payload})
        rs_file = yaml.safe_load(sp.read_text())

        # semantic file parity: same doc, same key order, same engine rows
        assert list(rs_file.keys()) == list(py_file.keys()) == ["use_default_settings", "general", "engines"]
        py_rows = [(e.get("name"), e.get("disabled")) for e in py_file["engines"]]
        rs_rows = [(e.get("name"), e.get("disabled")) for e in rs_file["engines"]]
        assert py_rows == rs_rows == [("duckduckgo", True), ("wikipedia", True), ("nope", True)]
        assert rs_file["general"] == py_file["general"]

        # the round trip the UI does next: overrides now include wikipedia
        r = sh.get("/api/installer/searxng/engines")
        engines = json.loads(shell_body(r))["engines"]
        by = {e["name"]: e for e in engines}
        assert by["wikipedia"]["disabled"] is True and by["wikipedia"]["overridden"] is True
    finally:
        sh.kill()


def test_engines_apply_guards_parity(sx):
    sh = Shell(sx["home"], str(sx["fakebin"]))
    try:
        inst = sx["installer"]
        payload, err = inst.searxng_set_engines([])
        assert err == "updates must be a non-empty list"
        r = sh.post("/api/installer/searxng/engines", {"updates": []})
        assert r.status_code == 400
        assert shell_body(r) == flask_body({"success": False, "message": err})

        r = sh.post("/api/installer/searxng/engines", {"nope": 1})
        assert r.status_code == 400
        assert shell_body(r) == flask_body({"success": False,
                                            "message": "updates must be a non-empty list"})
        # a malformed body is get_json(silent=True) -> None -> the same 400
        r = requests.post(f"http://127.0.0.1:{sh.port}/api/installer/searxng/engines",
                          data="not json", headers={"Content-Type": "application/json"},
                          timeout=5)
        assert r.status_code == 400
        assert shell_body(r) == flask_body({"success": False,
                                            "message": "updates must be a non-empty list"})

        (sx["dir"] / "settings.yml").unlink()
        _, err = inst.searxng_set_engines([{"name": "x", "disabled": False}])
        assert err == "SearXNG settings not found — install SearXNG first"
        r = sh.post("/api/installer/searxng/engines", {"updates": [{"name": "x", "disabled": False}]})
        assert r.status_code == 400
        assert shell_body(r) == flask_body({"success": False, "message": err})
    finally:
        sh.kill()


def test_engines_cache_only_while_stopped(sx):
    """Stopped container (no Status rows): the engine list comes from the
    cache the FIRST read wrote; the toggle response must agree."""
    sh = Shell(sx["home"], str(sx["fakebin"]))
    try:
        inst = sx["installer"]
        payload, err = inst.searxng_engines()  # seeds the cache while "Up"
        assert err is None
        sx["status"].write_text("")  # container gone
        payload2, err2 = inst.searxng_engines()
        assert err2 is None and payload2 == payload
        expected = flask_body({"success": True, **payload2})
        r = sh.get("/api/installer/searxng/engines")
        assert r.status_code == 200
        assert shell_body(r) == expected
        body = json.loads(shell_body(sh.post("/api/installer/searxng/toggle", {"action": "stop"})))
        assert body["installed"] is False and body["running"] is False
    finally:
        sh.kill()
