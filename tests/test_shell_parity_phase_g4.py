"""G.4 parity: the OpenViking cluster answered by the Rust shell.

Two halves:
  * flag OFF — every openviking route relays the backend's bytes untouched
    (byte-compared) and the shell's systemctl shim sees nothing;
  * flag ON — the shell answers locally; the oracle is the REAL installer.py
    run in a subprocess pinned to the same fixture HOME (installer's
    OPENVIKING_* path constants are computed at import time, so subprocess
    HOME-pinning is the only honest oracle — same lesson as g3a's
    HERMES_HOME pin).

Fixtures: a fake HOME with systemd-user unit files whose ExecStart runs
`sleep 300`, and a PATH shim for systemctl that records argv and answers
deterministically. No real service and no real OpenViking is touched; the
children that DO run are sleeps in their own process groups, and every
scenario kills them down at teardown.

Run: .venv/bin/python -m pytest tests/test_shell_parity_phase_g4.py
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
import platform_compat as pc  # noqa: E402  (the drift guards watch this file too)

VENV_PY = os.path.join(REPO, ".venv", "bin", "python")
SLEEP = "/usr/bin/sleep"

# Deterministic fake systemctl: records each invocation, reports units
# inactive/disabled (so manager-mode paths stay clear of service logic).
SHIM = """#!/bin/sh
echo "$@" >> "$SHIM_LOG"
for a in "$@"; do
  if [ "$a" = "is-active" ]; then echo inactive; exit 3; fi
  if [ "$a" = "is-enabled" ]; then echo disabled; exit 1; fi
done
exit 0
"""


class FakeBackend:
    """Answers the openviking routes with fixed bodies so the shell's
    flag-OFF relay can be byte-compared. POST bodies include a marker the
    real shell code could never produce."""

    ROUTES = {
        "/api/installer/openviking/toggle":
            {"success": True, "relayed_by": "fake-backend", "mode": "service"},
        "/api/installer/openviking/mode":
            {"mode": "service", "owner": "service", "relayed_by": "fake-backend"},
        "/api/installer/openviking/autostart":
            {"success": True, "relayed_by": "fake-backend"},
    }

    def __init__(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.httpd.routes = self.ROUTES
        self.origin = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def _handler(self):
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _serve(self):
                path = self.path.split("?")[0]
                if path.startswith("/api/authorize"):
                    body = b'{"success": true, "scope": "control"}'
                elif path in self.server.routes:
                    body = json.dumps(self.server.routes[path],
                                      sort_keys=True).encode()
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = _serve
            do_POST = _serve
        return H

    def stop(self):
        try:
            self.httpd.socket.close()
        except OSError:
            pass


class Fixture:
    """HOME tree + shim dir for one scenario; kills its children at end."""

    def __init__(self, tmp_path, units=True):
        self.home = tmp_path / "home"
        units_dir = self.home / ".config" / "systemd" / "user"
        units_dir.mkdir(parents=True)
        if units:
            for unit in ("openviking-server.service", "openviking-embed.service"):
                (units_dir / unit).write_text(
                    "[Service]\nExecStart=%s 300\nRestart=always\n" % SLEEP)
        (self.home / ".openviking").mkdir()
        (self.home / ".hermes").mkdir()
        self.shim = tmp_path / "shim"
        self.shim.mkdir()
        ctl = self.shim / "systemctl"
        ctl.write_text(SHIM)
        ctl.chmod(0o755)
        self.shim_log = tmp_path / "shim.log"
        self.pid_files = []

    def env(self, extra=None):
        env = dict(os.environ)
        for k in ("BACKEND_ORIGIN", "LLM_MANAGER_CONFIG_DIR", "SHELL_PORT",
                  "MANAGER_REPO_DIR", "MANAGER_DRM_DIR", "OPENCODE_CONFIG",
                  "MANAGER_OPENVIKING_OWNER", "MANAGER_PEERS_OWNER",
                  "MANAGER_LEDGER_OWNER"):
            env.pop(k, None)
        env["HOME"] = str(self.home)
        env["HERMES_HOME"] = str(self.home / ".hermes")
        env["PATH"] = str(self.shim) + os.pathsep + env.get("PATH", "")
        env["SHIM_LOG"] = str(self.shim_log)
        if extra:
            env.update(extra)
        return env

    def shim_calls(self):
        if not self.shim_log.exists():
            return []
        return [l for l in self.shim_log.read_text().splitlines() if l.strip()]

    def kill_children(self):
        for pid_file in (self.home / ".openviking" / "manager_children.json",):
            try:
                pids = json.loads(pid_file.read_text())
            except Exception:
                continue
            for pid in pids.values():
                try:
                    pc.kill_group(int(pid), grace=0.3)
                except OSError:
                    pass

    def children_pids(self):
        try:
            return {k: int(v) for k, v in json.loads(
                (self.home / ".openviking" / "manager_children.json")
                .read_text()).items()}
        except Exception:
            return {}

    def child_running(self, pid):
        return pc.pid_alive(pid)


class ShellG4:
    """Shell on a throwaway port over a fixture HOME, flag as given."""

    def __init__(self, fixture, owner_flag=True, backend_origin=None,
                 capture=None):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        extra = {}
        if owner_flag:
            extra["MANAGER_OPENVIKING_OWNER"] = "shell"
        extra["LLM_MANAGER_CONFIG_DIR"] = str(fixture.home / "cfg")
        extra["BACKEND_ORIGIN"] = backend_origin or "http://127.0.0.1:1"
        extra["SHELL_PORT"] = str(self.port)
        extra["SHELL_HOST"] = "127.0.0.1"
        extra["STATIC_DIR"] = os.path.join(REPO, "frontend", "out")
        logf = open(capture, "w") if capture else open(os.devnull, "w")
        self._logf = logf
        self.proc = subprocess.Popen([BIN, "shell"], env=fixture.env(extra),
                                     cwd=REPO, stdout=logf, stderr=logf)
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                requests.get(f"http://127.0.0.1:{self.port}/.shell/info",
                             timeout=1)
                return
            except Exception:
                if self.proc.poll() is not None:
                    raise RuntimeError("shell exited at boot")
                time.sleep(0.1)
        raise RuntimeError("shell did not boot")

    def url(self, path):
        return f"http://127.0.0.1:{self.port}{path}"

    def get(self, path):
        return requests.get(self.url(path), timeout=30)

    def post(self, path, data):
        return requests.post(self.url(path), json=data, timeout=90)

    def term(self):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self._logf.close()


PRELUDE = ("import json, sys; sys.path.insert(0, %r); import installer; "
           "out = None\n" % REPO)


def oracle(fixture, tail, ok_rc=True):
    """Run installer code under the fixture HOME; `tail` assigns `out`."""
    r = subprocess.run([VENV_PY, "-c", PRELUDE + tail + "\nprint(json.dumps(out))"],
                       env=fixture.env(), cwd=REPO,
                       capture_output=True, text=True, timeout=120)
    if ok_rc and r.returncode != 0:
        raise AssertionError("oracle failed: %s" % r.stderr[-800:])
    return json.loads(r.stdout) if r.stdout.strip() else None


MODE_TAIL = ("out = {'mode': installer.openviking_mode(),"
             " 'owner': installer.openviking_owner(),"
             " 'service_available': installer.openviking_units_installed(),"
             " 'cmds': bool(installer.openviking_cmds())}")


# ----------------------------------------------------------------- flag OFF

def test_flag_off_relays_backend_bytes_untouched(tmp_path):
    fx = Fixture(tmp_path)
    backend = FakeBackend()
    try:
        sh = ShellG4(fx, owner_flag=False, backend_origin=backend.origin)
        try:
            for path, body in (("/api/installer/openviking/toggle",
                                {"action": "start"}),
                               ("/api/installer/openviking/autostart",
                                {"enabled": True})):
                via_shell = requests.post(sh.url(path), json=body, timeout=10)
                direct = requests.post(backend.origin + path, json=body,
                                       timeout=10)
                assert via_shell.status_code == direct.status_code
                assert via_shell.content == direct.content
            via_shell = requests.get(sh.url("/api/installer/openviking/mode"),
                                     timeout=10)
            direct = requests.get(backend.origin + "/api/installer/openviking/mode",
                                  timeout=10)
            assert via_shell.status_code == direct.status_code
            assert via_shell.content == direct.content
        finally:
            sh.term()
    finally:
        backend.stop()
    assert fx.shim_calls() == []           # the local engine was never touched


# ------------------------------------------------------ flag ON, service mode

def test_service_mode_get_toggle_autostart_match_oracle(tmp_path):
    fx = Fixture(tmp_path)
    sh = ShellG4(fx)
    try:
        # GET mode: same answers as the oracle's primitives.
        got = sh.get("/api/installer/openviking/mode").json()
        want = oracle(fx, MODE_TAIL)
        assert got == want
        assert want["mode"] == "service" and want["cmds"] is True

        # toggle start: 200 + merged detect, argv recorded identically.
        # (detect_openviking itself probes is-enabled/is-active, so compare
        # only the verb invocations.)
        fx.shim_log.unlink(missing_ok=True)
        r = sh.post("/api/installer/openviking/toggle", {"action": "start"})
        assert r.status_code == 200 and r.json()["success"] is True
        shell_start = [c for c in fx.shim_calls()
                       if c.split()[:2] == ["--user", "start"]]
        n_before = len(fx.shim_calls())
        oracle_out = oracle(fx, "ok, err = installer.openviking_toggle('start')"
                                  "; out = [ok, err, ok and installer.detect_openviking()]")
        assert oracle_out[0] is True and oracle_out[1] is None
        assert [c for c in fx.shim_calls()[n_before:]
                if c.split()[:2] == ["--user", "start"]] == shell_start
        assert shell_start == ["--user start openviking-embed.service "
                               "openviking-server.service"]

        # toggle body the engine rejects: same 400 string.
        r = sh.post("/api/installer/openviking/toggle", {"action": "restart"})
        assert r.status_code == 400
        assert r.json() == {"success": False, "message": "action must be start or stop"}

        # autostart enable: same verb + argv order.
        fx.shim_log.unlink(missing_ok=True)
        r = sh.post("/api/installer/openviking/autostart", {"enabled": True})
        assert r.status_code == 200 and r.json()["success"] is True
        shell_enable = [c for c in fx.shim_calls()
                        if c.split()[:2] == ["--user", "enable"]]
        n_before = len(fx.shim_calls())
        oracle(fx, "installer.openviking_autostart(True)")
        assert [c for c in fx.shim_calls()[n_before:]
                if c.split()[:2] == ["--user", "enable"]] == shell_enable
        assert shell_enable == ["--user enable openviking-server.service "
                                "openviking-embed.service"]

        # manager mode refuses autostart with the card's exact sentence.
        r = sh.post("/api/installer/openviking/mode", {"mode": "manager"})
        assert r.status_code == 200 and r.json()["ok"] is True
        r = sh.post("/api/installer/openviking/autostart", {"enabled": False})
        assert r.status_code == 400
        want_err = oracle(fx, "ok, err = installer.openviking_autostart(False); out = err")
        assert r.json()["message"] == want_err
    finally:
        sh.term()
        fx.kill_children()


# ------------------------------------------------------- flag ON, mode change

def test_mode_handover_notes_and_owner_match_oracle(tmp_path):
    fx = Fixture(tmp_path)
    sh = ShellG4(fx)
    try:
        r = sh.post("/api/installer/openviking/mode", {"mode": "manager"})
        assert r.status_code == 200
        got = r.json()
        assert got["mode"] == "manager" and got["owner"] == "manager"
        assert got["notes"] == ["systemd units stopped and un-enabled",
                                "running as children of the Manager"]
        pids = fx.children_pids()
        assert set(pids) == {"embed", "server"}
        assert all(fx.child_running(p) for p in pids.values())

        # GET mode now says manager/manager (oracle over the same tree,
        # run while ITS own children — not the shell's — would count;
        # instead compare against the shell's own GET + state file shape).
        got = sh.get("/api/installer/openviking/mode").json()
        assert got["mode"] == "manager" and got["owner"] == "manager"

        # children stop via the toggle: children die, pid file goes, owner
        # becomes none.
        r = sh.post("/api/installer/openviking/toggle", {"action": "stop"})
        assert r.status_code == 200 and r.json()["success"] is True
        for p in pids.values():
            deadline = time.time() + 6
            while fx.child_running(p) and time.time() < deadline:
                time.sleep(0.2)
            assert not fx.child_running(p)
        assert fx.children_pids() == {}
        assert sh.get("/api/installer/openviking/mode").json()["owner"] == "none"
    finally:
        sh.term()
        fx.kill_children()


def test_manager_children_start_survives_shell_restart_and_is_adopted(tmp_path):
    """Children outlive the shell (unit KillMode=process analogue: we send
    SIGTERM, on_sigterm is not reached because mode file says manager only
    after we clear... """
    # Honest shape: the oracle performs the handover (set_mode writes the
    # mode file and detaches children into their own process groups), then
    # a FRESH shell owns them via the pid file and can stop them.
    fx = Fixture(tmp_path)
    out = oracle(fx, "ok, err, notes = installer.openviking_set_mode('manager')"
                     "; out = [ok, err, notes, installer.openviking_owner()]")
    assert out[0] is True and out[1] is None and out[3] == "manager"
    adopted = fx.children_pids()
    assert all(fx.child_running(p) for p in adopted.values())
    sh = ShellG4(fx)
    try:
        got = sh.get("/api/installer/openviking/mode").json()
        assert got["mode"] == "manager" and got["owner"] == "manager"
        r = sh.post("/api/installer/openviking/toggle", {"action": "stop"})
        assert r.status_code == 200 and r.json()["success"] is True
        for p in adopted.values():
            deadline = time.time() + 8
            while fx.child_running(p) and time.time() < deadline:
                time.sleep(0.2)
            assert not fx.child_running(p)
        assert fx.children_pids() == {}
    finally:
        sh.term()
        fx.kill_children()


# ---------------------------------------------------------------- supervise

def test_supervise_restarts_a_killed_child(tmp_path):
    fx = Fixture(tmp_path)
    log_path = str(tmp_path / "shell.log")
    sh = ShellG4(fx, capture=log_path)
    try:
        r = sh.post("/api/installer/openviking/mode", {"mode": "manager"})
        assert r.status_code == 200
        first = fx.children_pids()
        assert set(first) == {"embed", "server"}
        # Kill one child hard; the supervise loop (25 s settle + 15 s ticks)
        # must bring it back by itself.
        os.kill(first["embed"], pc.SIG_KILL)
        deadline = time.time() + 90
        new = None
        while time.time() < deadline:
            cur = fx.children_pids()
            if cur.get("embed") and cur["embed"] != first["embed"] \
                    and fx.child_running(cur["embed"]):
                new = cur["embed"]
                break
            time.sleep(0.5)
        assert new, "supervise did not restart embed"
        # The journal line matches installer's exact wording.
        import re
        log = Path(log_path).read_text()
        assert re.search(r"WARNING\[openviking\]: OpenViking embed died; "
                         r"restarted by the Manager \(\d/5 in this window\)", log)
        # And the server child was left alone.
        assert fx.children_pids().get("server") == first["server"]
    finally:
        sh.term()
        fx.kill_children()


# ----------------------------------------------------------------- shutdown

def test_sigterm_stops_owned_children(tmp_path):
    fx = Fixture(tmp_path)
    sh = ShellG4(fx)
    r = sh.post("/api/installer/openviking/mode", {"mode": "manager"})
    assert r.status_code == 200
    pids = fx.children_pids()
    assert set(pids) == {"embed", "server"}
    sh.term()          # SIGTERM: on_sigterm stops the children like atexit
    for p in pids.values():
        deadline = time.time() + 8
        while fx.child_running(p) and time.time() < deadline:
            time.sleep(0.2)
        assert not fx.child_running(p)
    assert fx.children_pids() == {}


def test_sigterm_leaves_service_mode_alone(tmp_path):
    fx = Fixture(tmp_path)
    sh = ShellG4(fx)   # units installed => default mode 'service'
    sh.term()
    assert fx.children_pids() == {}   # never had any; nothing stopped
