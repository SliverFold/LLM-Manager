"""Phase P.3 contract: the install/update job engine runs in the Rust shell.

The engine is installer.py's JOBS ledger + worker thread + _build_install_cmd,
reached through the 22 card start routes, /api/installer/update,
/api/installer/cancel, /api/installer/media/install and GET
/api/installer/jobs. MANAGER_JOBS_OWNER=shell turns it on; without the flag the
whole cluster relays (proved below, byte-identical, because a job must have
exactly ONE ledger — the status route's 'jobs' key follows the same flag).

The install scripts live in <repo>/scripts/ (installer.py's SCRIPTS_DIR — the
generated service pairs go in scripts/generated/, a different directory), and
this harness owns the temp repo dir, so the "scripts" here are the harness's own
— a sleep, a success, a missing file. Nothing real is installed, and the engine
is still exercised end to end: argv, log header, pid, cancel signal, exit-code
shapes (0 / 127 / -15), the clash guard, and the messages the UI reads.

Run: .venv/bin/python -m pytest tests/test_shell_parity_phase_p3.py
"""
import json
import os
import re
import socket
import subprocess
import sys
import threading
from pathlib import Path
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

requests = pytest.importorskip("requests")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(REPO, "target", "release", "manager")

# app.py 18937's allow-list message, verbatim — the UI shows this text.
UPDATE_KIND_MSG = (
    "kind must be vllm, hermes, comfyui, lmstudio, openviking, strata, qwen, "
    "codex, aider, llamacpp, ollama, intel, opencode, openclaw, openhands, "
    "guidellm, unsloth, or llamafactory"
)

FIXTURE_JOBS = [
    {
        "id": "install-vllm-1767000000",
        "kind": "vllm",
        "status": "done",
        "log_file": "/home/j/logs/install_vllm_1767000000.log",
        "started_at": "2027-01-01T09:00:00",
        "exit_code": 0,
        "finished_at": "2027-01-01T09:05:00",
    }
]


def flask_body(payload) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True) + "\n"


class FakeBackend(BaseHTTPRequestHandler):
    """Relay target for the flag-off half: canned /api/installer/* bodies."""

    def do_GET(self):
        if self.path.startswith("/api/authorize"):
            # The gate probe: everyone local is in (same body G.3b uses).
            return self._send(200, b'{"success": true, "scope": "control"}')
        if self.path.split("?")[0] == "/api/installer/jobs":
            return self._send(200, flask_body({"jobs": self.server.relay_jobs}))
        return self._send(404, flask_body({"success": False}))

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n)
        path = self.path.split("?")[0]
        self.server.seen.append((path, body))
        if path == "/api/installer/cancel":
            # installer.py's answers for the job families it keeps: a job it
            # owns cancels, anything else gets Python's own rejection.
            data = json.loads(body or b"{}")
            jid = (data.get("job") or "").strip()
            kind = (data.get("kind") or "").strip()
            if jid == "install-download-7":
                return self._send(200, flask_body(
                    {"success": True, "message": "job install-download-7 cancelled"}))
            if jid:
                return self._send(400, flask_body(
                    {"success": False, "message": f"unknown job: {jid}"}))
            if kind == "download":
                return self._send(200, flask_body(
                    {"success": True, "message": "download job cancelled"}))
            return self._send(400, flask_body(
                {"success": False, "message": f"no running {kind} job to cancel"}))
        return self._send(200, flask_body({
            "success": True, "job": "install-vllm-1767000000",
            "log_file": "/home/j/logs/install_vllm_1767000000.log",
        }))

    def _send(self, code, body):
        body = body.decode() if isinstance(body, bytes) else body
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *a):
        pass


class Shell:
    """One shell over its own temp repo/config/home, jobs owner on or off."""

    def __init__(self, tmp, tag, jobs_owner, scripts=None, relay_jobs=None):
        if not os.access(BIN, os.X_OK):
            pytest.skip(f"no release binary at {BIN}; run cargo build --release")
        self.tag = tag
        self.root = tmp / tag
        self.cfg = self.root / "config"
        self.home = self.root / "home"
        self.scripts = self.root / "scripts"
        for d in (self.cfg, self.home, self.scripts):
            d.mkdir(parents=True)
        (self.root / "VERSION").write_text("0.5.999\n")
        for name, body in (scripts or {}).items():
            p = self.scripts / name
            p.write_text(body)
            p.chmod(0o755)

        self.backend = ThreadingHTTPServer(("127.0.0.1", 0), FakeBackend)
        self.backend.seen = []
        self.backend.relay_jobs = list(relay_jobs or [])
        threading.Thread(target=self.backend.serve_forever, daemon=True).start()

        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()

        env = dict(os.environ)
        for k in ("BACKEND_ORIGIN", "LLM_MANAGER_CONFIG_DIR", "SHELL_PORT",
                  "MANAGER_REPO_DIR", "MANAGER_JOBS_OWNER", "MANAGER_ALERTS_OWNER"):
            env.pop(k, None)
        env.update({
            "SHELL_HOST": "127.0.0.1",
            "SHELL_PORT": str(self.port),
            "BACKEND_ORIGIN": f"http://127.0.0.1:{self.backend.server_address[1]}",
            "LLM_MANAGER_CONFIG_DIR": str(self.cfg),
            "MANAGER_REPO_DIR": str(self.root),
            "HOME": str(self.home),
        })
        if jobs_owner:
            env["MANAGER_JOBS_OWNER"] = "shell"
        self.logf = open(str(self.root / "shell.log"), "w")
        self.proc = subprocess.Popen([BIN, "shell"], env=env, cwd=REPO,
                                     stdout=self.logf, stderr=self.logf)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"shell exited early (rc={self.proc.returncode})")
            try:
                if requests.get(self.url("/.shell/info"), timeout=1).ok:
                    return
            except requests.RequestException:
                time.sleep(0.15)
        raise RuntimeError("shell never answered /.shell/info")

    def url(self, path):
        return f"http://127.0.0.1:{self.port}{path}"

    def close(self):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self.backend.shutdown()
        self.logf.close()

    # -- helpers ----------------------------------------------------------
    def jobs(self):
        r = requests.get(self.url("/api/installer/jobs"), timeout=10)
        assert r.status_code == 200, r.text
        return r.json().get("jobs", [])

    def find(self, job_id):
        return next((j for j in self.jobs() if j.get("id") == job_id), None)

    def wait_for(self, job_id, statuses, timeout=25):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            j = self.find(job_id)
            if j and j.get("status") in statuses:
                return j
            time.sleep(0.2)
        raise AssertionError(f"job {job_id} never reached {statuses}: {self.find(job_id)}")


SLEEP_SCRIPT = "#!/bin/bash\necho starting\nsleep 30\necho finished\n"
OK_SCRIPT = "#!/bin/bash\necho ok\n"


@pytest.fixture()
def tmp_root(tmp_path):
    return tmp_path


def test_flag_off_relays_the_whole_cluster(tmp_root):
    """No MANAGER_JOBS_OWNER: the list AND a start POST are the backend's."""
    sh = Shell(tmp_root, "off", jobs_owner=False, relay_jobs=FIXTURE_JOBS)
    try:
        got = requests.get(sh.url("/api/installer/jobs"), timeout=10)
        assert got.text == flask_body({"jobs": FIXTURE_JOBS}), got.text
        before = list(sh.backend.seen)
        r = requests.post(sh.url("/api/installer/vllm"),
                          json={"venv": "~/vx"}, timeout=10)
        assert r.status_code == 200, r.text
        assert r.text == flask_body({
            "success": True, "job": "install-vllm-1767000000",
            "log_file": "/home/j/logs/install_vllm_1767000000.log"}), r.text
        assert ("/api/installer/vllm", b'{"venv": "~/vx"}') in tuple(
            (p, b) for p, b in sh.backend.seen[len(before):])
        # The engine stayed closed: nothing of ours in the shell's own ledger.
        assert sh.jobs() == FIXTURE_JOBS  # relayed, not local
        assert not list((sh.home / "logs").glob("install_vllm_*"))
    finally:
        sh.close()


def test_missing_script_fails_the_job_with_bash_127(tmp_root):
    """vllm with no install_vllm.sh in this repo: the ledger records the run."""
    sh = Shell(tmp_root, "missing", jobs_owner=True, scripts={})
    try:
        r = requests.post(sh.url("/api/installer/vllm"),
                          json={"venv": "~/vx", "channel": "stable"}, timeout=10)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["success"] is True
        assert re.fullmatch(r"install-vllm-\d{9,11}", body["job"]), body["job"]
        ts = body["job"].rsplit("-", 1)[1]
        assert body["log_file"] == str(sh.home / "logs" / f"install_vllm_{ts}.log")

        j = sh.wait_for(body["job"], {"failed", "done"})
        assert j["kind"] == "vllm"
        assert j["exit_code"] == 127, j          # bash: no such file
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?", j["started_at"])
        assert "finished_at" in j and "proc_pid" not in j
        text = (sh.home / "logs" / f"install_vllm_{ts}.log").read_text()
        assert text.startswith("=== install started ")
        assert f"$ bash {sh.scripts / 'install_vllm.sh'} {sh.home / 'vx'} stable false false\n\n" in text
    finally:
        sh.close()


def test_clash_guard_then_cancel_kills_the_group(tmp_root):
    """A running kind refuses a second job; cancel SIGTERMs it and says so."""
    sh = Shell(tmp_root, "cancel", jobs_owner=True,
               scripts={"install_comfyui.sh": SLEEP_SCRIPT})
    try:
        r = requests.post(sh.url("/api/installer/comfyui"),
                          json={"dir": "~/cmf"}, timeout=10)
        assert r.status_code == 200, r.text
        job = r.json()["job"]
        running = sh.wait_for(job, {"running"})
        assert running["status"] == "running"

        again = requests.post(sh.url("/api/installer/comfyui"),
                              json={"dir": "~/cmf"}, timeout=10)
        assert again.status_code == 400, again.text
        msg = again.json()["message"]
        assert msg == f"comfyui install already running (job {job})", msg

        c = requests.post(sh.url("/api/installer/cancel"),
                          json={"kind": "comfyui"}, timeout=10)
        assert c.status_code == 200, c.text
        assert c.json() == {"success": True, "message": "comfyui job cancelled"}

        j = sh.wait_for(job, {"cancelled"})
        assert j["exit_code"] == -15, j          # SIGTERM, like Python's -N
        assert j["cancel_requested"] is True
        assert "proc_pid" not in j
        text = log_path(sh, job, "install").read_text()
        assert "=== cancelled by user " in text
        assert "finished\n" not in text          # the sleep never completed
        # The process group is really gone.
        out = subprocess.run(["pgrep", "-f", str(sh.scripts / "install_comfyui.sh")],
                             capture_output=True, text=True)
        assert out.stdout.strip() == "", out.stdout
        # ...and the same cancel now reports the job as finished, not running.
        again2 = requests.post(sh.url("/api/installer/cancel"),
                               json={"job": job}, timeout=10)
        assert again2.status_code == 400
        assert again2.json() == {"success": False, "message": "job is not running"}
    finally:
        sh.close()


def log_path(sh, job_id, operation):
    """The log the worker opened: ~/logs/<operation>_<kind>_<ts>.log."""
    ts = job_id.rsplit("-", 1)[1]
    kind = job_id[len(operation) + 1:].rsplit("-", 1)[0]
    return sh.home / "logs" / f"{operation}_{kind}_{ts}.log"


def test_update_uses_the_same_engine_with_its_own_label(tmp_root):
    sh = Shell(tmp_root, "update", jobs_owner=True,
               scripts={"install_vllm.sh": OK_SCRIPT})
    try:
        bogus = requests.post(sh.url("/api/installer/update"),
                              json={"kind": "bogus"}, timeout=10)
        assert bogus.status_code == 400, bogus.text
        assert bogus.json() == {"success": False, "message": UPDATE_KIND_MSG}
        assert sh.jobs() == []      # the allow-list gate ran before the engine

        r = requests.post(sh.url("/api/installer/update"),
                          json={"kind": "vllm", "venv": "~/vx"}, timeout=10)
        assert r.status_code == 200, r.text
        body = r.json()
        assert re.fullmatch(r"update-vllm-\d{9,11}", body["job"]), body["job"]
        ts = body["job"].rsplit("-", 1)[1]
        assert body["log_file"] == str(sh.home / "logs" / f"update_vllm_{ts}.log")
        j = sh.wait_for(body["job"], {"done"})
        assert j["exit_code"] == 0
        text = log_path(sh, body["job"], "update").read_text()
        assert text.startswith("=== install started ")
        assert "$ bash " in text and text.endswith("ok\n")
    finally:
        sh.close()


def test_media_install_slug_gate_and_media_kind_run(tmp_root):
    sh = Shell(tmp_root, "media", jobs_owner=True,
               scripts={"install_invokeai.sh": OK_SCRIPT})
    try:
        bad = requests.post(sh.url("/api/installer/media/install"),
                            json={"slug": "nope"}, timeout=10)
        assert bad.status_code == 400, bad.text
        assert bad.json() == {"success": False, "message": "unknown media backend: nope"}

        r = requests.post(sh.url("/api/installer/media/install"),
                          json={"slug": "invokeai"}, timeout=10)
        assert r.status_code == 200, r.text
        job = r.json()["job"]
        assert job.startswith("install-invokeai-")
        j = sh.wait_for(job, {"done"})
        assert j["kind"] == "invokeai" and j["exit_code"] == 0
        text = log_path(sh, job, "install").read_text()
        # The media default dir comes from installer.MEDIA_BACKENDS['invokeai']
        # = ~/invokeai, expanded against THIS process's HOME.
        assert (f"$ bash {sh.scripts / 'install_invokeai.sh'} "
                f"{sh.home / 'invokeai'}\n\n") in text
    finally:
        sh.close()


def test_flag_on_merges_the_python_ledger_and_relays_its_cancels(tmp_root):
    """Python keeps its download/benchmark families; the shell's list shows
    both, and a cancel for a job it never started goes back to Python."""
    py_job = {"id": "install-download-7", "kind": "download", "status": "running",
              "log_file": "/home/j/logs/download_7.log",
              "started_at": "2027-01-01T08:00:00"}
    sh = Shell(tmp_root, "merge", jobs_owner=True,
               scripts={"install_comfyui.sh": SLEEP_SCRIPT}, relay_jobs=[py_job])
    try:
        assert sh.jobs() == [py_job]          # nothing local yet, backend shows
        r = requests.post(sh.url("/api/installer/comfyui"),
                          json={"dir": "~/cmf"}, timeout=10)
        job = r.json()["job"]
        sh.wait_for(job, {"running"})

        merged = sh.jobs()
        assert [j["id"] for j in merged] == [py_job["id"], job], merged
        assert merged[0] == py_job            # Python's entry passes through
        assert merged[1]["status"] == "running"

        c = requests.post(sh.url("/api/installer/cancel"),
                          json={"job": "install-download-7"}, timeout=10)
        assert c.status_code == 200, c.text
        assert c.text == flask_body(
            {"success": True, "message": "job install-download-7 cancelled"}), c.text
        assert ("/api/installer/cancel", b'{"job": "install-download-7"}') in sh.backend.seen

        # A kind with nothing running here is Python's question to answer too.
        k = requests.post(sh.url("/api/installer/cancel"),
                          json={"kind": "download"}, timeout=10)
        assert k.status_code == 200, k.text
        assert k.text == flask_body(
            {"success": True, "message": "download job cancelled"}), k.text

        # ...and the shell's own job is still cancelled locally, not relayed.
        seen_before = len(sh.backend.seen)
        loc = requests.post(sh.url("/api/installer/cancel"),
                            json={"kind": "comfyui"}, timeout=10)
        assert loc.json() == {"success": True, "message": "comfyui job cancelled"}
        assert len(sh.backend.seen) == seen_before
        sh.wait_for(job, {"cancelled"})
    finally:
        sh.close()


def test_cancel_rejections_match_installer_py(tmp_root):
    sh = Shell(tmp_root, "reject", jobs_owner=True, scripts={})
    try:
        cases = [
            ({"job": "nope"}, 400, "unknown job: nope"),
            ({"job": "bad id!"}, 400, "bad job id"),
            ({"job": ".."}, 400, "bad job id"),
            ({"kind": "bad kind!"}, 400, "bad kind"),
            ({"kind": "nothingrunning"}, 400, "no running nothingrunning job to cancel"),
            ({}, 400, "bad kind"),
        ]
        for body, code, message in cases:
            r = requests.post(sh.url("/api/installer/cancel"), json=body, timeout=10)
            assert r.status_code == code, (body, r.text)
            assert r.json() == {"success": False, "message": message}, (body, r.text)
        assert sh.jobs() == []
    finally:
        sh.close()


def test_status_embeds_the_same_local_ledger(tmp_root):
    """The status route's 'jobs' key cannot disagree with the job list."""
    sh = Shell(tmp_root, "status", jobs_owner=True, scripts={"install_vllm.sh": OK_SCRIPT})
    try:
        r = requests.post(sh.url("/api/installer/vllm"), json={}, timeout=10)
        job = r.json()["job"]
        sh.wait_for(job, {"done", "failed"})
        st = requests.get(sh.url("/api/installer/status"), timeout=60)
        assert st.status_code == 200, st.text[:400]
        embedded = st.json().get("jobs")
        assert embedded == sh.jobs(), (embedded, sh.jobs())
        assert any(j.get("id") == job for j in embedded)
    finally:
        sh.close()
