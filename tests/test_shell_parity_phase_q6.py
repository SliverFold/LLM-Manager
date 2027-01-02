"""Phase Q.6 contract: the three install cards' own jobs run in the Rust shell.

  /api/installer/paiton    installer.start_paiton_job    (image + weights + recreate)
  /api/installer/radiance  installer.start_radiance_job  (pull the image)
  /api/installer/strata    installer.start_strata_job    (pull the family image)

These are NOT the _build_install_cmd family: each one registers its own id and
log prefix ('paiton-<ts>' / paiton_<ts>.log, 'radiance-<ts>' / radiance_<ts>.log,
'strata-<ts>' / strata_<ts>.log), its own _ACTIVE slot and its own clash message
("<kind> install already running (job <id>)"), and the route answers 409 for
every refusal. MANAGER_JOBS_OWNER=shell turns them on; without the flag all
three relay byte-for-byte, because a job family may only have one ledger.

The harness owns MANAGER_REPO_DIR, so the install scripts are its own stubs — and
the stub PATH is one of the assertions: installer.py resolves every install_*.sh
against <repo>/scripts (SCRIPTS_DIR), not the scripts/generated directory that
holds the mgr_*_start/stop.sh service pairs. Resolving them into generated/ sends
the job to a file that does not exist while python runs the real script.

Nothing is installed for real: the stubs echo argv and sleep.

Run: .venv/bin/python -m pytest tests/test_shell_parity_phase_q6.py
"""
import sys
from pathlib import Path

import pytest

from test_shell_parity_phase_q4 import Shell, flask_body

REPO = Path(__file__).resolve().parent.parent

INSTALL_ROUTES = [
    "/api/installer/paiton",
    "/api/installer/radiance",
    "/api/installer/strata",
]

# $0 is the script, the rest is what the shell passed. The sleep keeps the job
# 'running' long enough for the clash guard to be observable.
FAKE_BASH = """#!/bin/bash
echo "ARGS:$0|$*"
sleep 6
"""
SCRIPTS = {
    "install_paiton.sh": FAKE_BASH,
    "install_radiance.sh": FAKE_BASH,
    "install_strata.sh": FAKE_BASH,
}

sys.path.insert(0, str(REPO.parent / "LLM-Manager"))
try:
    import installer as PY
except Exception:  # pragma: no cover - harness-only box
    PY = None


def args_lines(job):
    text = Path(job["log_file"]).read_text()
    return [ln[5:] for ln in text.splitlines() if ln.startswith("ARGS:")]


def command_line(job):
    """The '$ ...' line the job log records — the argv as the shell built it."""
    for ln in Path(job["log_file"]).read_text().splitlines():
        if ln.startswith("$ "):
            return ln[2:]
    raise AssertionError(f"no '$ ' line in {job['log_file']}")


def job_with_args(sh, job_id, timeout=15):
    import time
    deadline = time.monotonic() + timeout
    job = None
    while time.monotonic() < deadline:
        job = sh.find(job_id)
        if job and args_lines(job):
            return job
        time.sleep(0.25)
    raise AssertionError(f"job {job_id} never logged argv; job={job}")


def job_state(sh, job_id, status, timeout=15):
    import time
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = sh.find(job_id)
        if job and job.get("status") == status:
            return job
        time.sleep(0.25)
    raise AssertionError(f"job {job_id} never reached {status}: {sh.find(job_id)}")


@pytest.fixture()
def live(tmp_path):
    sh = Shell(tmp_path, "q6-live", jobs_owner=True, scripts=SCRIPTS)
    yield sh
    sh.close()


@pytest.fixture()
def relay(tmp_path):
    sh = Shell(tmp_path, "q6-relay", jobs_owner=False, scripts=SCRIPTS)
    yield sh
    sh.close()


# -- the flag ---------------------------------------------------------------

def test_flag_off_relays_all_three_install_routes(relay):
    for path in INSTALL_ROUTES:
        r = relay.post(path, {"model": "anything"})
        assert r.status_code == 200, (path, r.text)
        assert r.text == flask_body({
            "success": True, "job": "vllm-model-1767000000",
            "log_file": "/home/j/logs/vllm_model_1767000000.log",
        }), path
    assert [p for p, _ in relay.backend.seen] == INSTALL_ROUTES


def test_flag_off_registers_no_local_job_ledger(relay):
    """One ledger per job family. With the flag off the shell must not answer
    GET /api/installer/jobs from its own (empty) table: the request goes to the
    backend and its 404 comes back unchanged."""
    import requests

    r = requests.get(relay.url("/api/installer/jobs"), timeout=10)
    assert r.status_code == 404, r.text
    assert "jobs" not in r.text, f"the shell answered with its own ledger: {r.text}"
    assert r.text == flask_body({"success": False}), r.text
    assert list((relay.root / "logs").glob("*.log")) == []


def test_flag_off_forwards_the_body_untouched(relay):
    body = {"model": "qwen38", "port": 8080, "kv_cache": "fp8"}
    relay.post("/api/installer/paiton", body)
    sent = relay.backend.seen[-1][1]
    # the bytes the client sent, unchanged — requests' own serialisation, spaces
    # and all. The relay re-writes nothing.
    assert sent == b'{"model": "qwen38", "port": 8080, "kv_cache": "fp8"}', sent


# -- the script directory (the bug this phase caught) ----------------------

def test_scripts_resolve_under_repo_scripts_not_generated(live):
    r = live.post("/api/installer/radiance", {})
    assert r.status_code == 200, r.text
    job = job_with_args(live, r.json()["job"])
    line = command_line(job)
    assert f"{live.root / 'scripts' / 'install_radiance.sh'}" in line, line
    assert "/scripts/generated/" not in line, (
        "generated/ holds the mgr_* service pairs, not the install scripts"
    )
    assert args_lines(job) == [f"{live.root / 'scripts' / 'install_radiance.sh'}|"]


# -- paiton ----------------------------------------------------------------


def test_paiton_install_defaults_to_qwen38_with_an_empty_port(live):
    r = live.post("/api/installer/paiton", {})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["job"].startswith("paiton-")
    assert "paiton_" in data["log_file"] and data["log_file"].endswith(".log")
    job = live.wait_for(data["job"], {"running"})
    assert job["kind"] == "paiton"
    assert job["model"] == "qwen38", "`params.get('model') or 'qwen38'`"
    job = job_with_args(live, data["job"])
    assert args_lines(job) == [f"{live.scripts / 'install_paiton.sh'}|qwen38 "], (
        "the empty port argument stays in argv"
    )


def test_paiton_install_passes_the_card_options(live):
    r = live.post("/api/installer/paiton", {
        "model": "qwen38", "port": 8080, "kv_cache": "fp8", "context": 32768,
    })
    assert r.status_code == 200, r.text
    job = job_with_args(live, r.json()["job"])
    assert args_lines(job) == [
        f"{live.scripts / 'install_paiton.sh'}|qwen38 8080 --kv-cache fp8 "
        f"--context 32768"
    ], args_lines(job)


def test_paiton_stringifies_what_python_would_str(live):
    """port/context go through str(x or ''), so a container is repr(), not JSON."""
    r = live.post("/api/installer/paiton", {
        "port": {"name": "x"}, "context": [1, "y"],
    })
    assert r.status_code == 200, r.text
    job = job_with_args(live, r.json()["job"])
    assert args_lines(job) == [
        f"{live.scripts / 'install_paiton.sh'}|qwen38 {'{'}'name': 'x'{'}'} "
        f"--context [1, 'y']"
    ], args_lines(job)


def test_paiton_an_empty_context_flag_is_absent_not_empty(live):
    r = live.post("/api/installer/paiton", {"context": ""})
    job = job_with_args(live, r.json()["job"])
    assert "--context" not in args_lines(job)[0], args_lines(job)


def test_paiton_body_type_errors_register_then_fail_in_join(live):
    """model / kv_cache are the body value itself: python registers the job, then
    its `' '.join(cmd)` raises. Popen is never reached, so the index is the
    argv position and the log keeps only the header line."""
    for body, detail in (
        ({"model": {"a": 1}}, "sequence item 2: expected str instance, dict found"),
        ({"model": "qwen38", "kv_cache": [1]},
         "sequence item 5: expected str instance, list found"),
    ):
        r = live.post("/api/installer/paiton", body)
        assert r.status_code == 200, r.text
        job = job_state(live, r.json()["job"], "failed")
        assert job["kind"] == "paiton"
        assert job["detail"] == detail, job
        text = Path(job["log_file"]).read_text()
        assert text.startswith("=== install started "), text
        assert "$ " not in text, text
    # the raw value is what python stores in the entry, dict and all
    r = live.post("/api/installer/paiton", {"model": {"a": 1}})
    assert job_state(live, r.json()["job"], "failed")["model"] == {"a": 1}


# -- radiance --------------------------------------------------------------


def test_radiance_install_ignores_the_body(live):
    r = live.post("/api/installer/radiance", {"model": "whatever", "tag": 5})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["job"].startswith("radiance-")
    job = job_with_args(live, data["job"])
    assert job["kind"] == "radiance"
    assert "model" not in job, "python's radiance install entry has no model key"
    assert args_lines(job) == [f"{live.scripts / 'install_radiance.sh'}|"]


# -- strata ----------------------------------------------------------------


def test_strata_install_pins_an_explicit_tag(live):
    r = live.post("/api/installer/strata", {"tag": "0.2.28-rocm-gfx110x"})
    assert r.status_code == 200, r.text
    job = job_with_args(live, r.json()["job"])
    assert job["kind"] == "strata"
    assert args_lines(job) == [
        f"{live.scripts / 'install_strata.sh'}|0.2.28-rocm-gfx110x"
    ], args_lines(job)


@pytest.mark.parametrize("body", [{}, {"tag": ""}, {"tag": None}])
def test_strata_without_a_tag_uses_the_host_family(live, body):
    """image_tag() decides: whatever it answers, argv stays one positional."""
    r = live.post("/api/installer/strata", body)
    assert r.status_code == 200, r.text
    job = job_with_args(live, r.json()["job"])
    line = args_lines(job)[0]
    assert line.startswith(f"{live.scripts / 'install_strata.sh'}|"), line
    tag = line.split("|", 1)[1]
    assert " " not in tag.strip() and "|" not in tag, (
        f"the tag is one argv field: {line!r}"
    )


def test_strata_tag_type_error_fails_the_job(live):
    r = live.post("/api/installer/strata", {"tag": 5})
    assert r.status_code == 200, r.text
    job = job_state(live, r.json()["job"], "failed")
    assert job["kind"] == "strata"
    assert job["detail"] == "sequence item 2: expected str instance, int found", job
    assert "model" not in job, "strata's job entry has no model key"


# -- the _ACTIVE slots -----------------------------------------------------


def test_one_install_per_kind(live):
    for path, kind in (("/api/installer/paiton", "paiton"),
                       ("/api/installer/radiance", "radiance"),
                       ("/api/installer/strata", "strata")):
        r = live.post(path, {})
        assert r.status_code == 200, r.text
        first = r.json()["job"]
        live.wait_for(first, {"running"})
        r2 = live.post(path, {})
        assert r2.status_code == 409, r2.text
        assert r2.json() == {
            "success": False,
            "message": f"{kind} install already running (job {first})",
        }, r2.text


def test_the_install_slot_is_not_the_download_slot(live):
    """_ACTIVE['radiance'] and _ACTIVE['radiance_download'] are separate."""
    name = next(iter(PY.RADIANCE_MODELS)) if PY else "Breeze TTS 2 BF16"
    r = live.post("/api/installer/radiance", {})
    install = r.json()["job"]
    live.wait_for(install, {"running"})
    r2 = live.post("/api/installer/radiance/download", {"model": name})
    assert r2.status_code == 200, r2.text
    kinds = {j["id"]: j["kind"] for j in live.jobs()
             if j["id"] in (install, r2.json()["job"])}
    assert kinds[install] == "radiance"
    assert kinds[r2.json()["job"]] == "radiance_download"
