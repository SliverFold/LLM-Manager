"""Phase Q.8 contract: POST /api/installer/uninstall runs in the Rust shell.

The uninstall family shares the install engine — the same JOBS/_ACTIVE registry,
the same one-job-per-kind guard, the same 'uninstall_<kind>_<ts>.log' naming — and
differs in three places, all of which this file pins:

  * the id/log prefix is 'uninstall' (installer.py 4866-4867), so the job reads
    'uninstall-<kind>-<ts>' and a clash between an install and an uninstall is
    visible in ONE ledger;
  * the clash message drops the operation word — '{kind} job already running
    (job …)' (4861) where install says '{kind} install already running' (3503);
  * the command table is its own (4893-4953): media slugs share a single
    `uninstall_media.sh <kind> <dir>`, intel runs `uninstall_intel.sh` while its
    install runs `install_intel_venv.sh`, and vllm/comfyui/openviking append a
    'true'/'false' removal flag.

MANAGER_JOBS_OWNER=shell turns it on; with the flag off the route relays
byte-for-byte, because a job family may only have one ledger. Nothing is removed
for real: the harness owns MANAGER_REPO_DIR, so the uninstall scripts are its own
stubs that echo argv and sleep.

Run: .venv/bin/python -m pytest tests/test_shell_parity_phase_q8.py
"""
import sys
from pathlib import Path

import pytest

from test_shell_parity_phase_q4 import Shell, flask_body

REPO = Path(__file__).resolve().parent.parent

FAKE_BASH = """#!/bin/bash
echo "ARGS:$0|$*"
sleep 6
"""
SCRIPTS = {
    "uninstall_vllm.sh": FAKE_BASH,
    "uninstall_hermes.sh": FAKE_BASH,
    "uninstall_comfyui.sh": FAKE_BASH,
    "uninstall_openviking.sh": FAKE_BASH,
    "uninstall_media.sh": FAKE_BASH,
    "uninstall_intel.sh": FAKE_BASH,
    "install_vllm.sh": FAKE_BASH,
    "install_media.sh": FAKE_BASH,
}

# app.py 19594 verbatim. The list and the message are deliberately different:
# llamafactory and vcc are accepted while the message stops at 'unsloth'.
BAD_KIND = ("kind must be vllm, hermes, comfyui, lmstudio, openviking, strata, "
            "qwen, codex, aider, llamacpp, ollama, intel, opencode, openclaw, "
            "openhands, guidellm, vcc, or unsloth")


def args_lines(job):
    text = Path(job["log_file"]).read_text()
    return [ln[5:] for ln in text.splitlines() if ln.startswith("ARGS:")]


def command_line(job):
    """The '$ ...' line the job log records — the argv as the shell built it."""
    for ln in Path(job["log_file"]).read_text().splitlines():
        if ln.startswith("$ "):
            return ln[2:]
    raise AssertionError(f"no '$ ' line in {job['log_file']}")


def job_with_args(sh, job_id, timeout=20):
    import time
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = sh.find(job_id)
        if job and args_lines(job):
            return job
        time.sleep(0.25)
    raise AssertionError(f"job {job_id} never logged argv; job={sh.find(job_id)}")


@pytest.fixture()
def live(tmp_path):
    sh = Shell(tmp_path, "q8-live", jobs_owner=True, scripts=SCRIPTS)
    yield sh
    sh.close()


@pytest.fixture()
def relay(tmp_path):
    sh = Shell(tmp_path, "q8-relay", jobs_owner=False, scripts=SCRIPTS)
    yield sh
    sh.close()


# -- the flag ---------------------------------------------------------------

def test_flag_off_relays_the_uninstall_route(relay):
    r = relay.post("/api/installer/uninstall", {"kind": "hermes"})
    assert r.status_code == 200, r.text
    assert r.text == flask_body({
        "success": True, "job": "vllm-model-1767000000",
        "log_file": "/home/j/logs/vllm_model_1767000000.log",
    })
    assert relay.backend.seen == [("/api/installer/uninstall",
                                  b'{"kind": "hermes"}')], relay.backend.seen


def test_flag_off_starts_nothing_locally(relay):
    relay.post("/api/installer/uninstall", {"kind": "vllm"})
    assert list((relay.root / "home" / "logs").glob("*.log")) == [], (
        "the shell built a job for a family it does not own")


# -- the allow-list ---------------------------------------------------------

def test_unknown_kind_is_the_routes_own_400(live):
    r = live.post("/api/installer/uninstall", {"kind": "nope"})
    assert r.status_code == 400, r.text
    assert r.text == flask_body({"success": False, "message": BAD_KIND})
    assert live.jobs() == []


def test_missing_kind_is_the_same_400(live):
    r = live.post("/api/installer/uninstall", {})
    assert r.status_code == 400, r.text
    assert r.text == flask_body({"success": False, "message": BAD_KIND}), r.text


@pytest.mark.parametrize("kind", ["vllm", "hermes", "comfyui", "lmstudio",
                                  "openviking", "strata", "qwen", "codex",
                                  "aider", "llamacpp", "ollama", "intel",
                                  "opencode", "openclaw", "openhands",
                                  "guidellm", "vcc", "unsloth", "llamafactory",
                                  "invokeai"])
def test_every_allow_listed_kind_is_accepted(live, kind):
    """The 400 above must not be stricter than python's allow-list: llamafactory,
    vcc and the media slugs pass even though the message never names them. The
    job only needs the argv to build — a kind whose script the fixture does not
    provide still starts (and fails in the worker), exactly like python."""
    r = live.post("/api/installer/uninstall", {"kind": kind})
    assert r.status_code == 200, (kind, r.text)
    data = r.json()
    ts = data["job"].rsplit("-", 1)[1]
    assert data["job"] == f"uninstall-{kind}-{ts}", data
    assert data["log_file"].endswith(f"/uninstall_{kind}_{ts}.log"), data


# -- the command table ------------------------------------------------------

def test_vllm_uninstall_passes_venv_and_the_remove_venv_flag(live):
    r = live.post("/api/installer/uninstall", {"kind": "vllm", "remove_venv": True})
    assert r.status_code == 200, r.text
    job = job_with_args(live, r.json()["job"])
    # the stub prints '$0|$*': one pipe, then the args space-joined
    assert args_lines(job) == [
        f"{live.scripts / 'uninstall_vllm.sh'}|{live.home / 'vllm-venv'} true"
    ], args_lines(job)


def test_media_slugs_share_one_uninstall_script(live):
    r = live.post("/api/installer/uninstall", {"kind": "invokeai"})
    assert r.status_code == 200, r.text
    job = job_with_args(live, r.json()["job"])
    # installer.py 4951: uninstall_media.sh takes the slug as $1 — a per-slug
    # uninstall_invokeai.sh does not exist and would exec a missing file.
    assert args_lines(job) == [
        f"{live.scripts / 'uninstall_media.sh'}|invokeai {live.home / 'invokeai'}"
    ], args_lines(job)


def test_scripts_resolve_under_repo_scripts_not_generated(live):
    r = live.post("/api/installer/uninstall", {"kind": "hermes"})
    job = job_with_args(live, r.json()["job"])
    line = command_line(job)
    assert f"{live.scripts / 'uninstall_hermes.sh'}" in line, line
    assert "/scripts/generated/" not in line, line


@pytest.mark.parametrize("kind,script", [
    ("vllm", "uninstall_vllm.sh"),
    ("hermes", "uninstall_hermes.sh"),
    ("comfyui", "uninstall_comfyui.sh"),
    ("openviking", "uninstall_openviking.sh"),
    ("intel", "uninstall_intel.sh"),
    ("invokeai", "uninstall_media.sh"),
])
def test_every_uninstall_script_the_table_names_exists(kind, script):
    """Static guard for the family's classic mistake: the uninstall table names
    a script the repo does not ship (install runs install_intel_venv.sh,
    uninstall runs uninstall_intel.sh)."""
    assert (REPO / "scripts" / script).is_file(), f"scripts/{script} missing"


# -- one ledger, two wordings ----------------------------------------------

def test_uninstall_blocks_the_matching_install(live):
    r = live.post("/api/installer/uninstall", {"kind": "vllm"})
    assert r.status_code == 200, r.text
    uid = r.json()["job"]
    live.wait_for(uid, {"running"})
    again = live.post("/api/installer/vllm", {"venv": "~/x"})
    assert again.status_code == 400, again.text
    msg = again.json()["message"]
    assert msg.startswith("vllm install already running (job uninstall-vllm-"), msg


def test_install_blocks_the_uninstall_with_the_job_wording(live):
    r = live.post("/api/installer/vllm", {"venv": "~/x"})
    assert r.status_code == 200, r.text
    iid = r.json()["job"]
    live.wait_for(iid, {"running"})
    again = live.post("/api/installer/uninstall", {"kind": "vllm"})
    assert again.status_code == 400, again.text
    msg = again.json()["message"]
    # python's start_uninstall_job (4861) drops the operation word that
    # _start_install_like_job (3503) keeps.
    assert msg.startswith("vllm job already running (job install-vllm-"), msg


def test_cancel_reaches_an_uninstall_job(live):
    r = live.post("/api/installer/uninstall", {"kind": "comfyui"})
    uid = r.json()["job"]
    live.wait_for(uid, {"running"})
    c = live.post("/api/installer/cancel", {"kind": "comfyui"})
    assert c.status_code == 200, c.text
    live.wait_for(uid, {"cancelled"}, timeout=20)
    tail = Path(live.find(uid)["log_file"]).read_text()
    assert "=== cancelled by user" in tail, tail
