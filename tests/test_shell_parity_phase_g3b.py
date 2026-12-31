"""G.3b parity: GET /api/installer/status answered by the Rust shell.

The route = the G.3a 31-probe sweep + the 'jobs' key, which stays the
backend's (the job engine is relayed by design): the shell fetches the
backend's GET /api/installer/jobs per call. A fake backend serves
/api/authorize (so the gate probe says Allowed) and /api/installer/jobs
(a deterministic fixture) — jobs are therefore asserted exactly, not
exempted.

Asserted:
  1. every non-volatile dotted path of the shell's JSON equals the
     oracle ROUTE's, with volatiles discovered by running the oracle
     route twice (its two real sweeps bracket the drift);
  2. the shell's second call inside the TTL is byte-identical (cache hit);
  3. the snapshot file lands next to the shell's repo config dir, holds
     the flat py-dump (json.dumps-identical bytes), only for the default
     key, and never carries 'jobs';
  4. a fresh shell over the same repo answers its FIRST call from that
     snapshot (byte-identical to the first shell's cached answer);
  5. with the backend down the route still answers locally and jobs=[].

Run: .venv/bin/python -m pytest tests/test_shell_parity_phase_g3b.py
"""
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_shell_parity_phase_g3a import BIN, REPO, diff_paths  # noqa: E402

FIXTURE_JOBS = {
    "aaaaaaaa-0000-4000-8000-000000000001": {
        "kind": "vllm",
        "status": "done",
        "log_file": "/tmp/manager-installs/aaaaaaaa/job.log",
        "started_at": "2026-12-30T09:00:00",
        "finished_at": "2026-12-30T09:05:00",
    },
}
JOBS_LIST = [dict(job, id=jid) for jid, job in sorted(FIXTURE_JOBS.items())]


class FakeBackend:
    """GET /api/authorize lets everyone in; /api/installer/jobs = fixture.

    stop() closes the listen socket so later connects are refused (the
    shell's gate probe then sees Probe::Down and answers locally)."""

    def __init__(self, jobs_payload):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.httpd.jobs_payload = jobs_payload
        self.origin = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def _handler(self):
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if self.path.startswith("/api/authorize"):
                    body = b'{"success": true, "scope": "control"}'
                elif self.path.split("?")[0] == "/api/installer/jobs":
                    body = json.dumps({"success": True,
                                       "jobs": self.server.jobs_payload},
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
        return H

    def stop(self):
        try:
            self.httpd.socket.close()
        except OSError:
            pass


class ShellG3B:
    """Like g3a's Shell but with a chosen backend origin (g3a pins a dead one)."""

    def __init__(self, config_dir, backend_origin):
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
        log = open(os.devnull, "w")
        self.proc = subprocess.Popen([BIN, "shell"], env=env, cwd=REPO,
                                     stdout=log, stderr=log)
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
        return requests.get(f"http://127.0.0.1:{self.port}{path}", timeout=90)

    def kill(self):
        self.proc.kill()


def _exempt(path, drift):
    return any(path == d or path.startswith(d + ".") or path.startswith(d + "[")
               for d in drift)


def test_installer_status_route_parity(tmp_path, monkeypatch):
    # The shells start with a clean env (no HERMES_HOME/OPENCODE_CONFIG);
    # match the oracle to it, or the two sides resolve hermes_root() to
    # different trees (agent-profile vs real home) and compare apples to
    # oranges.
    for k in ("HERMES_HOME", "OPENCODE_CONFIG"):
        monkeypatch.delenv(k, raising=False)
    import app as appmod  # the clone's app.py, wired by tests/conftest.py
    fake = FakeBackend(JOBS_LIST)

    # Oracle side: swap the job engine's memory for the fixture, clear the
    # status cache + in-flight flags, and keep the oracle's own snapshot out
    # of the shell's file (a tmp one beside it).
    appmod.installer.JOBS = dict(FIXTURE_JOBS)
    appmod._INSTALLER_STATUS_CACHE.clear()
    appmod._INSTALLER_REFRESHING.clear()
    oracle_snapshot = tmp_path / "oracle_snapshot.json"
    appmod._installer_snapshot_file = lambda: oracle_snapshot  # a Path already

    def route():
        with appmod.app.test_client() as client:
            res = client.get("/api/installer/status")
        assert res.status_code == 200
        return json.loads(res.get_data())

    o1 = route()
    time.sleep(2)
    appmod._INSTALLER_STATUS_CACHE.clear()
    o2 = route()
    drift = {p for p, _a, _b in diff_paths(o1, o2)}

    snapshot = os.path.join(REPO, "config", "installer_status_snapshot.json")
    was = open(snapshot, "rb").read() if os.path.isfile(snapshot) else None
    try:
        shell_a = ShellG3B(str(appmod.CONFIG_DIR), fake.origin)
        a1 = shell_a.get("/api/installer/status")
        assert a1.status_code == 200, a1.text[:400]
        a2 = shell_a.get("/api/installer/status")
        assert a2.content == a1.content, \
            "second call inside the TTL must be byte-identical (cache hit)"

        shell_body = json.loads(a1.content)
        assert set(shell_body) == set(o2), "probe key set differs from the route"
        mismatches = [
            (p, x, y) for p, x, y in diff_paths(o2, shell_body)
            if not _exempt(p, drift)
        ]
        assert not mismatches, "\n".join(
            f"{p}: oracle={x} shell={y}" for p, x, y in mismatches[:40])
        assert shell_body["jobs"] == JOBS_LIST, "deterministic jobs must match exactly"

        # 3. the snapshot: default key only, no 'jobs', Python-exact bytes.
        assert os.path.isfile(snapshot), "first (default-key) sweep must write the snapshot"
        with open(snapshot, "rb") as fh:
            raw = fh.read()
        parsed = json.loads(raw)
        assert parsed["key"] == [
            os.path.expanduser("~/vllm-venv"),
            os.path.expanduser("~/ComfyUI-plain"),
            os.path.expanduser("~/vllm-venv"),
            "", "", "~/guidellm-venv", "~/.eval-venv",
        ], "snapshot key must be Python's key[:-2] (7 resolved/raw values)"
        assert "jobs" not in parsed["data"]
        assert json.dumps(parsed).encode() == raw, "not the flat py-dump layout"

        # 4. fresh shell over the same repo: first call = the previous sweep
        # verbatim (expired seed), jobs re-fetched from the fake backend.
        shell_b = ShellG3B(str(appmod.CONFIG_DIR), fake.origin)
        b1 = shell_b.get("/api/installer/status")
        assert b1.status_code == 200
        assert b1.content == a1.content, "expired seed must replay the last sweep verbatim"

        # 5. backend down: gate probe = Down, route answers locally, jobs=[].
        fake.stop()
        shell_c = ShellG3B(str(appmod.CONFIG_DIR), "http://127.0.0.1:1")
        c1 = shell_c.get("/api/installer/status")
        assert c1.status_code == 200, c1.text[:400]
        assert json.loads(c1.content)["jobs"] == []

        shell_a.kill()
        shell_b.kill()
        shell_c.kill()
    finally:
        if was is None:
            if os.path.isfile(snapshot):
                os.remove(snapshot)
        else:
            with open(snapshot, "wb") as fh:
                fh.write(was)
