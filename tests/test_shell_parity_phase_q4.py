"""Phase Q.4 contract: the model pull jobs run in the Rust shell.

installer.py's _start_model_job is the download half of the model cards:
{model: slug} is resolved against the curated catalog tables, the slug decides
which repo/file reaches scripts/download_<kind>_model.sh, and the run lands in
the same JOBS ledger the install jobs use (kind '<kind>-model'). The tables are
generated Rust (tools/gen_model_catalog.py), so the first test pins that they
still match model_catalog.py.

MANAGER_JOBS_OWNER=shell turns the engine on; without the flag the routes relay
byte-for-byte, because a job family may only have one ledger.

Nothing here touches a real download: the harness owns MANAGER_REPO_DIR, so the
"download script" is the harness's own — it echoes its argv and sleeps. That is
enough to pin the argv order (repo, file/slug, dest), the job id and log-file
shapes, the log header, the 'model' key in GET /api/installer/jobs, the clash
guard, and the 409 messages the cards show.

Run: .venv/bin/python -m pytest tests/test_shell_parity_phase_q4.py
"""
import json
import os
import re
import socket
import subprocess
import threading
import time
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

requests = pytest.importorskip("requests")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(REPO, "target", "release", "manager")

# Pinned to the first row of each generated table (model_catalog_gen.rs);
# test_generated_catalog_matches_python fails if the two sides drift apart.
VLLM_SLUG = "ergo-1t-mxfp4"
VLLM_REPO = "Amazon-FMR/Ergo"
VLLM_NAME = "Amazon Ergo (1.1T MoE, MXFP4)"
GGUF_SLUG = "ergo-mxfp4"

PULL_ROUTES = [
    "/api/installer/vllm-model",
    "/api/installer/lmstudio-model",
    "/api/installer/llamacpp-model",
    "/api/installer/ollama-model",
]

FAKE_DOWNLOAD = """#!/bin/bash
echo "ARGS:$1|$2|$3|$4"
sleep 6
"""


def flask_body(payload) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True) + "\n"


class FakeBackend(BaseHTTPRequestHandler):
    """Relay target for the flag-off half: answers every pull route alike."""

    def do_GET(self):
        if self.path.startswith("/api/authorize"):
            return self._send(200, b'{"success": true, "scope": "control"}')
        return self._send(404, flask_body({"success": False}))

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n)
        path = self.path.split("?")[0]
        self.server.seen.append((path, body))
        return self._send(200, flask_body({
            "success": True, "job": "vllm-model-1767000000",
            "log_file": "/home/j/logs/vllm_model_1767000000.log",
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

    def __init__(self, tmp, tag, jobs_owner, scripts=None):
        if not os.access(BIN, os.X_OK):
            pytest.skip(f"no release binary at {BIN}; run cargo build --release")
        self.tag = tag
        self.root = tmp / tag
        self.cfg = self.root / "config"
        self.home = self.root / "home"
        self.scripts = self.root / "scripts" / "generated"
        for d in (self.cfg, self.home, self.scripts):
            d.mkdir(parents=True)
        (self.root / "VERSION").write_text("0.5.999\n")
        for name, body in (scripts or {}).items():
            p = self.scripts / name
            p.write_text(body)
            p.chmod(0o755)

        self.backend = ThreadingHTTPServer(("127.0.0.1", 0), FakeBackend)
        self.backend.seen = []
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
    def post(self, path, payload):
        return requests.post(self.url(path), json=payload, timeout=15)

    def jobs(self):
        r = requests.get(self.url("/api/installer/jobs"), timeout=10)
        assert r.status_code == 200, r.text
        return r.json().get("jobs", [])

    def find(self, job_id):
        return next((j for j in self.jobs() if j.get("id") == job_id), None)

    def wait_for(self, job_id, statuses, timeout=25):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            j = self.find(job_id)
            if j and j.get("status") in statuses:
                return j
            last = j
            time.sleep(0.25)
        raise AssertionError(
            f"job {job_id} never reached {statuses}; last={last} "
            f"log={Path(last['log_file']).read_text() if last and last.get('log_file') else None!r}"
        )


@pytest.fixture()
def shell_factory(tmp_path):
    made = []

    def build(tag, jobs_owner=True, scripts=None):
        sh = Shell(tmp_path, tag, jobs_owner, scripts)
        made.append(sh)
        return sh

    yield build
    for sh in made:
        sh.close()


def test_generated_catalog_matches_python():
    """The Rust tables are a copy of model_catalog.py; prove it on every run."""
    out = subprocess.run(
        [sys_python(), os.path.join(REPO, "tools", "gen_model_catalog.py"), "--check"],
        capture_output=True, text=True,
    )
    assert out.returncode == 0, out.stdout + out.stderr


def sys_python():
    """The venv next to this repo can't import the Flask app's catalog; the
    python that owns model_catalog.py is the one repo above us."""
    cand = os.path.join(os.path.dirname(REPO), "LLM-Manager", ".venv", "bin", "python")
    return cand if os.path.exists(cand) else "python3"


def test_pull_routes_relay_without_the_owner_flag(shell_factory):
    sh = shell_factory("q4-relay", jobs_owner=False)
    for route in PULL_ROUTES:
        r = sh.post(route, {"model": VLLM_SLUG})
        assert r.status_code == 200, r.text
        assert r.json()["job"] == "vllm-model-1767000000"
    seen = [p for p, _ in sh.backend.seen]
    assert seen == PULL_ROUTES, seen


def test_shell_refuses_unknown_slug_without_calling_flask(shell_factory):
    sh = shell_factory("q4-slug")
    cases = {
        "model absent": ({}, "unknown model slug None"),
        "unknown slug": ({"model": "not-in-any-catalog"},
                         "unknown model slug 'not-in-any-catalog'"),
        # The message quotes the RAW body value (python's {model!r}); the
        # trimmed slug is only what gets looked up.
        "blank slug": ({"model": "   "}, "unknown model slug '   '"),
    }
    for route in PULL_ROUTES:
        for label, (payload, message) in cases.items():
            r = sh.post(route, payload)
            assert r.status_code == 409, f"{route} {label}: {r.status_code} {r.text}"
            assert r.json() == {"success": False, "message": message}, r.text
    # None of it reached Flask: the shell owns the catalog and the ledger.
    assert sh.backend.seen == [], sh.backend.seen


def test_shell_bounds_llamacpp_dest(shell_factory):
    sh = shell_factory("q4-dest")
    r = sh.post("/api/installer/llamacpp-model",
                {"model": GGUF_SLUG, "dest": "~/models gguf"})
    assert r.status_code == 409, r.text
    assert r.json()["message"] == (
        "invalid download destination (no spaces or shell metacharacters)")
    r = sh.post("/api/installer/llamacpp-model",
                {"model": GGUF_SLUG, "dest": "/tmp/q4-not-a-scanned-root"})
    assert r.status_code == 409, r.text
    assert r.json()["message"].startswith(
        "download destination must be a scanned model location ("), r.text
    # The dest block is llamacpp-only in python, so the same dest on another
    # kind is never validated. That pull starts, and the missing script shows up
    # the way it does in python: bash exits 127 in the job's log (installer.py
    # has no script-exists pre-check either, so neither side has one).
    r = sh.post("/api/installer/lmstudio-model",
                {"model": GGUF_SLUG, "dest": "/tmp/q4-not-a-scanned-root"})
    assert r.status_code == 200, r.text
    j = sh.wait_for(r.json()["job"], {"done", "failed"})
    assert j["status"] == "failed" and j["exit_code"] == 127, j
    assert "No such file or directory" in Path(j["log_file"]).read_text()


def test_pull_runs_the_download_script_with_pinned_argv(shell_factory):
    sh = shell_factory("q4-run", scripts={"download_vllm_model.sh": FAKE_DOWNLOAD})
    r = sh.post("/api/installer/vllm-model", {"model": VLLM_SLUG})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["success"] is True
    job_id = body["job"]
    assert re.fullmatch(rf"vllm-model-{job_id.split('-')[-1]}", job_id), job_id
    log_file = Path(body["log_file"])
    assert log_file.name.startswith("vllm_model_") and log_file.name.endswith(".log"), body

    j = sh.find(job_id)
    assert j is not None, sh.jobs()
    assert j["kind"] == "vllm-model", j
    assert j["model"] == VLLM_NAME, j
    assert j["status"] == "running", j

    j = sh.wait_for(job_id, {"done"})
    assert j["exit_code"] == 0, j

    text = log_file.read_text()
    assert text.startswith("=== install started "), text
    # argv: bash <script> <repo> <file> <slug> — vLLM rows carry no file.
    assert f"{VLLM_REPO}||{VLLM_SLUG}" in text, text
    assert "ARGS:" in text, text
    assert sh.backend.seen == [], sh.backend.seen


def test_second_pull_of_the_same_kind_is_refused(shell_factory):
    sh = shell_factory("q4-clash", scripts={"download_vllm_model.sh": FAKE_DOWNLOAD})
    r = sh.post("/api/installer/vllm-model", {"model": VLLM_SLUG})
    assert r.status_code == 200, r.text
    first = r.json()["job"]
    r = sh.post("/api/installer/vllm-model", {"model": VLLM_SLUG})
    assert r.status_code == 409, r.text
    assert r.json() == {
        "success": False,
        "message": f"vllm model download already running (job {first})",
    }, r.text
    # A different kind has its own slot: the GGUF pull starts anyway.
    sh2_scripts = {"download_ollama_model.sh": FAKE_DOWNLOAD}
    sh_other = shell_factory("q4-clash-b", scripts=sh2_scripts)
    r = sh_other.post("/api/installer/ollama-model", {"model": GGUF_SLUG})
    assert r.status_code == 200, r.text
    assert r.json()["job"].startswith("ollama-model-")
