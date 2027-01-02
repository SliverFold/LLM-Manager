"""Phase Q.5 contract: the five download jobs run in the Rust shell.

The download half of the media/model cards:
  media/download            installer.start_media_download_job
  comfyui/download          installer.start_comfy_download_job
  paiton-download           installer.start_paiton_download_job
  radiance/download         installer.start_radiance_download_job
  strata/download           installer.start_strata_download_job

Each resolves the body against installer.py's own catalog, picks a script and an
argv out of it, and registers the run in the JOBS ledger under kind
'media_dl_<slug>' / 'comfyui_download' / 'paiton_download' / 'radiance_download'
/ 'strata_download'. MANAGER_JOBS_OWNER=shell turns them on; without the flag the
routes relay byte-for-byte, because a job family may only have one ledger.

Nothing real is fetched: the harness owns MANAGER_REPO_DIR (so the download
scripts are its own, and they echo argv) and HOME (so the ComfyUI checkout, the
LocalAI binary and the strata service entry are fixtures). The argv is compared
as a string, because that argv — script path, positional dest, the
`json.dumps(files)` blob, the strata volume name — is what downloads the model.

Run: .venv/bin/python -m pytest tests/test_shell_parity_phase_q5.py
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from test_shell_parity_phase_q4 import Shell, flask_body  # fixture + relay half

REPO = Path(__file__).resolve().parent.parent

DOWNLOAD_ROUTES = [
    "/api/installer/media/download",
    "/api/installer/comfyui/download",
    "/api/installer/paiton-download",
    "/api/installer/radiance/download",
    "/api/installer/strata/download",
]

# The bash half: $0 is the script, the rest is what the shell passed.
FAKE_BASH = """#!/bin/bash
echo "ARGS:$0|$*"
sleep 6
"""
# The python half runs under /usr/bin/python3.14, so the stand-in is python too.
FAKE_PY = """import sys, time
print("ARGS:" + "|".join(sys.argv))
sys.stdout.flush()
time.sleep(6)
"""
SCRIPTS = {
    "download_media_model.py": FAKE_PY,
    "download_comfyui_model.py": FAKE_PY,
    "install_paiton.sh": FAKE_BASH,
    "install_radiance.sh": FAKE_BASH,
    "strata_download_model.sh": FAKE_BASH,
}

# installer.py owns the catalogs the shell mirrors; the drift gate keeps the
# generated Rust tables honest against them.
sys.path.insert(0, str(REPO.parent / "LLM-Manager"))
try:
    import installer as PY
except Exception:  # pragma: no cover - harness-only box
    PY = None


def args_lines(job):
    """The fake script's ARGS line(s), as the script saw them."""
    text = Path(job["log_file"]).read_text()
    return [ln[5:] for ln in text.splitlines() if ln.startswith("ARGS:")]


def command_line(job):
    """The '$ ...' line the job log records — the argv as the shell built it,
    interpreter included (the script's own ARGS line starts at argv[0] of the
    script itself)."""
    for ln in Path(job["log_file"]).read_text().splitlines():
        if ln.startswith("$ "):
            return ln[2:]
    raise AssertionError(f"no '$ ' line in {job['log_file']}")


def job_with_args(sh, job_id, timeout=15):
    """The job once its script has actually recorded argv (the python stand-ins
    take a moment to start, so reading 'running' immediately is too early)."""
    import time
    deadline = time.monotonic() + timeout
    job = None
    while time.monotonic() < deadline:
        job = sh.find(job_id)
        if job and args_lines(job):
            return job
        time.sleep(0.25)
    raise AssertionError(f"job {job_id} never logged argv; job={job} "
                         f"log={Path(job['log_file']).read_text() if job else None!r}")


def installer_path(sh, call):
    """Run an installer.py path helper with HOME pointed at the harness fixture
    tree, which is what the shell subprocess sees."""
    import os
    saved = os.environ.get("HOME")
    os.environ["HOME"] = str(sh.home)
    try:
        return Path(os.path.expanduser(call()))
    finally:
        if saved is not None:
            os.environ["HOME"] = saved


@pytest.fixture()
def live(tmp_path):
    sh = Shell(tmp_path, "q5-live", jobs_owner=True, scripts=SCRIPTS)
    yield sh
    sh.close()


@pytest.fixture()
def relay(tmp_path):
    sh = Shell(tmp_path, "q5-relay", jobs_owner=False, scripts=SCRIPTS)
    yield sh
    sh.close()


def test_generated_download_tables_match_installer_py():
    """The drift gate: re-render the generated tables and compare."""
    r = subprocess.run(
        [str(REPO.parent / "LLM-Manager" / ".venv" / "bin" / "python"),
         "tools/gen_model_catalog.py", "--check"],
        cwd=str(REPO), capture_output=True, text=True,
    )
    assert r.returncode == 0, r.stdout + r.stderr


def test_flag_off_relays_all_five_download_routes(relay):
    for path in DOWNLOAD_ROUTES:
        r = relay.post(path, {"model": "anything"})
        assert r.status_code == 200, r.text
        assert r.text == flask_body({
            "success": True, "job": "vllm-model-1767000000",
            "log_file": "/home/j/logs/vllm_model_1767000000.log",
        }), path
    # every one of them reached Flask, and none of it was answered locally
    assert [p for p, _ in relay.backend.seen] == DOWNLOAD_ROUTES


def test_flag_off_never_answers_from_the_shells_own_catalog(relay):
    r = relay.post("/api/installer/radiance/download", {"model": "nope"})
    assert r.json() == {
        "success": True, "job": "vllm-model-1767000000",
        "log_file": "/home/j/logs/vllm_model_1767000000.log",
    }, r.text


# -- radiance ---------------------------------------------------------------

def test_radiance_pull_runs_install_radiance_sh(live):
    name = "Breeze TTS 2 BF16"
    r = live.post("/api/installer/radiance/download", {"model": name})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["job"].startswith("radiance_dl-")
    assert "radiance_dl_" in data["log_file"] and data["log_file"].endswith(".log")
    job = live.wait_for(data["job"], {"running"})
    assert job["kind"] == "radiance_download"
    assert "model" not in job, "python's radiance job entry has no model key"
    job = job_with_args(live, data["job"])
    if PY:
        cfg = PY.RADIANCE_MODELS[name]
        assert args_lines(job) == [
            f"{live.scripts / 'install_radiance.sh'}|--download {name} "
            f"{cfg['repo']} {cfg['file']}"], args_lines(job)
    done = live.wait_for(data["job"], {"done"}, timeout=30)
    assert "$ " in Path(done["log_file"]).read_text(), "the job log records the command"


def test_radiance_refuses_unknown_names(live):
    for body, msg in (({"model": "nope"}, "Unknown model: nope"),
                      ({"model": None}, "Unknown model: None"),
                      ({}, "Unknown model: "),
                      ({"model": 5}, "Unknown model: 5")):
        r = live.post("/api/installer/radiance/download", body)
        assert r.status_code == 409, r.text
        assert r.json() == {"success": False, "message": msg}, r.text


# -- paiton -----------------------------------------------------------------

def test_paiton_pull_defaults_to_qwen38(live):
    r = live.post("/api/installer/paiton-download", {})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["job"].startswith("paiton-download-")
    job = live.wait_for(data["job"], {"running"})
    assert job["kind"] == "paiton_download"
    assert job["model"] == "qwen38", "`params.get('model') or 'qwen38'`"
    job = job_with_args(live, data["job"])
    assert args_lines(job) == [
        f"{live.scripts / 'install_paiton.sh'}|qwen38  --download-only"
    ], "the empty port argument stays in argv"


def test_paiton_has_no_catalog_check_like_python(live):
    """Paiton hands the body value to the script; the script decides."""
    r = live.post("/api/installer/paiton-download", {"model": "nope"})
    assert r.status_code == 200, r.text
    job = job_with_args(live, r.json()["job"])
    assert job["model"] == "nope"
    assert args_lines(job) == [
        f"{live.scripts / 'install_paiton.sh'}|nope  --download-only"]


def test_paiton_pull_with_a_non_string_model_fails_in_join(live):
    """python registers the job, then `' '.join(cmd)` raises — Popen never runs.

    The entry keeps the raw body value (the dict sits in GET /jobs exactly as it
    sits in python's JOBS dict) and the log holds only the header line, because
    the '$ ' line is what raised.
    """
    r = live.post("/api/installer/paiton-download", {"model": {"a": 1}})
    assert r.status_code == 200, r.text
    job = live.wait_for(r.json()["job"], {"failed"})
    assert job["model"] == {"a": 1}
    assert job["detail"] == "sequence item 2: expected str instance, dict found", job
    text = Path(job["log_file"]).read_text()
    assert text.startswith("=== install started "), text
    assert "$ " not in text, text


def test_a_second_paiton_pull_is_refused_while_one_runs(live):
    first = live.post("/api/installer/paiton-download", {}).json()["job"]
    r = live.post("/api/installer/paiton-download", {})
    assert r.status_code == 409, r.text
    assert r.json()["message"] == f"paiton download already running (job {first})"


# -- strata -----------------------------------------------------------------

STRATA_NAME = "Hy4-Flash SQ-64"
STRATA_KEY = "strata_hy4_flash_sq_64"


def test_strata_refuses_unknown_names_with_repr(live):
    for body, msg in (({"model": "nope"}, "Unknown Strata model: 'nope'"),
                      ({"model": None}, "Unknown Strata model: ''"),
                      ({}, "Unknown Strata model: ''"),
                      ({"model": 5}, "Unknown Strata model: 5")):
        r = live.post("/api/installer/strata/download", body)
        assert r.status_code == 409, r.text
        assert r.json() == {"success": False, "message": msg}, r.text


def test_strata_pull_names_the_volume_and_no_service(live):
    r = live.post("/api/installer/strata/download", {"model": STRATA_NAME})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["job"].startswith("strata-download-")
    job = live.wait_for(data["job"], {"running"})
    assert job["kind"] == "strata_download" and job["model"] == STRATA_NAME
    job = job_with_args(live, data["job"])
    if PY:
        from loaders.strata import STRATA_MODELS
        fam, mdl = STRATA_MODELS[STRATA_NAME]["family"], STRATA_MODELS[STRATA_NAME]["model"]
        assert args_lines(job) == [
            f"{live.scripts / 'strata_download_model.sh'}|{fam} {mdl} "
            f"strata-data-{STRATA_KEY} "], args_lines(job)


def test_strata_passes_the_service_key_when_that_service_exists(live):
    # services.json lives in the shared config tree (LLM_MANAGER_CONFIG_DIR)
    (live.cfg / "services.json").write_text(json.dumps(
        {STRATA_KEY: {"name": "Strata", "managed": True}}))
    r = live.post("/api/installer/strata/download", {"model": STRATA_NAME})
    assert r.status_code == 200, r.text
    job = job_with_args(live, r.json()["job"])
    assert args_lines(job)[0].endswith(f" {STRATA_KEY}"), args_lines(job)
    if PY:
        from loaders.base import make_service_key
        assert make_service_key("strata", STRATA_NAME) == STRATA_KEY


# -- comfyui ----------------------------------------------------------------

COMFY_SLUG = "z-image-turbo"

NO_CHECKOUT = ("No ComfyUI checkout found (looked at the card dir, "
               "~/ComfyUI-Shared, ~/ComfyUI-plain, ~/ComfyUI)")


def test_comfy_pull_resolves_a_checkout_under_home(live):
    r = live.post("/api/installer/comfyui/download", {"model": COMFY_SLUG})
    assert r.status_code == 409 and r.json()["message"] == NO_CHECKOUT, r.text
    root = live.home / "ComfyUI-Shared"
    root.mkdir(parents=True)
    (root / "main.py").write_text("")
    r = live.post("/api/installer/comfyui/download", {"model": COMFY_SLUG})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["job"].startswith("comfyui_dl-")
    job = live.wait_for(data["job"], {"running"})
    assert job["kind"] == "comfyui_download"
    assert (root / "models").is_dir(), "the models dir is created in the request"
    job = job_with_args(live, data["job"])
    if PY:
        assert args_lines(job) == [
            f"{live.scripts / 'download_comfyui_model.py'}|{root / 'models'}|"
            f"{json.dumps(PY.COMFY_MODELS[COMFY_SLUG]['files'])}"
        ], args_lines(job)
        assert command_line(job).startswith("/usr/bin/python3.14 "), command_line(job)


def test_comfy_dir_param_is_bounded(live):
    r = live.post("/api/installer/comfyui/download",
                  {"model": COMFY_SLUG, "dir": "/tmp/a b"})
    assert r.status_code == 409
    assert r.json()["message"] == "invalid ComfyUI dir (no spaces or shell metacharacters)"
    r = live.post("/api/installer/comfyui/download",
                  {"model": COMFY_SLUG, "dir": "/etc"})
    assert r.status_code == 409
    assert r.json()["message"] == "invalid ComfyUI dir (must be inside the home directory)"


def test_comfy_dir_param_selects_the_checkout(live):
    root = live.home / "my-comfy"
    root.mkdir(parents=True)
    (root / "main.py").write_text("")
    r = live.post("/api/installer/comfyui/download", {"model": COMFY_SLUG, "dir": str(root)})
    assert r.status_code == 200, r.text
    job = job_with_args(live, r.json()["job"])
    assert args_lines(job)[0].startswith(f"{live.scripts / 'download_comfyui_model.py'}|"), args_lines(job)
    assert f"|{root / 'models'}|" in args_lines(job)[0], args_lines(job)


# -- media ------------------------------------------------------------------

def _media_entry():
    assert PY, "needs installer.py to read the catalog"
    for slug, tbl in PY.MEDIA_MODELS.items():
        for name, cfg in tbl.items():
            if cfg.get("files") and not cfg.get("gallery") and cfg.get("managed") is not False:
                return slug, name, cfg
    raise AssertionError("no downloadable media entry in installer.py")


def test_media_file_entry_passes_dir_and_the_json_list(live):
    slug, name, cfg = _media_entry()
    r = live.post("/api/installer/media/download", {"slug": slug, "model": name})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["job"].startswith(f"media_dl-{slug}-")
    job = live.wait_for(data["job"], {"running"})
    assert job["kind"] == f"media_dl_{slug}", "one active slot per backend"
    models_dir = installer_path(live, lambda: PY.media_models_dir(slug))
    assert str(models_dir).startswith(str(live.home)) and models_dir.is_dir(), \
        "os.makedirs runs in the request"
    job = job_with_args(live, data["job"])
    assert args_lines(job) == [
        f"{live.scripts / 'download_media_model.py'}|{models_dir}|"
        f"{json.dumps(cfg['files'])}"
    ], args_lines(job)
    assert command_line(job).startswith("/usr/bin/python3.14 "), command_line(job)


def test_media_gallery_entry_runs_the_localai_cli_in_its_checkout(live):
    if not PY:
        pytest.skip("needs installer.py")
    bin_dir = installer_path(live, lambda: PY.MEDIA_BACKENDS["localai"]["dir"])
    assert str(bin_dir).startswith(str(live.home)), bin_dir
    bin_dir.mkdir(parents=True, exist_ok=True)
    fake = bin_dir / "local-ai"
    fake.write_text('#!/bin/bash\necho "ARGS:$0|$*"\nsleep 6\n')
    fake.chmod(0o755)
    entry = next(n for n, c in PY.MEDIA_MODELS["localai"].items() if c.get("gallery"))
    gallery = PY.MEDIA_MODELS["localai"][entry]["gallery"]
    r = live.post("/api/installer/media/download", {"slug": "localai", "model": entry})
    assert r.status_code == 200, r.text
    job = job_with_args(live, r.json()["job"])
    assert args_lines(job) == [f"{fake}|models install {gallery}"], args_lines(job)
    assert (bin_dir / "backends").is_dir() and (bin_dir / "models").is_dir(), \
        "LocalAI's CLI resolves both relative to cwd"


def test_media_gallery_refuses_without_the_binary(live):
    if not PY:
        pytest.skip("needs installer.py")
    entry = next(n for n, c in PY.MEDIA_MODELS["localai"].items() if c.get("gallery"))
    r = live.post("/api/installer/media/download", {"slug": "localai", "model": entry})
    assert r.status_code == 409
    assert r.json()["message"] == "LocalAI is not installed yet — install it first."


def test_media_refuses_unknown_and_unmanaged_entries(live):
    for body, msg in (({"model": "x"}, "Unknown media model: x"),
                      ({"slug": "localai", "model": "x"}, "Unknown localai model: x"),
                      ({"slug": "nope", "model": "x"}, "Unknown nope model: x")):
        r = live.post("/api/installer/media/download", body)
        assert r.status_code == 409, r.text
        assert r.json() == {"success": False, "message": msg}, r.text
    if PY:
        unmanaged = next(((s, n) for s, t in PY.MEDIA_MODELS.items() for n, c in t.items()
                          if c.get("managed") is False), None)
        assert unmanaged, "the catalog lost its unmanaged entries"
        slug, name = unmanaged
        r = live.post("/api/installer/media/download", {"slug": slug, "model": name})
        assert r.status_code == 409
        shown = PY.MEDIA_MODELS[slug][name]["name"]
        assert r.json()["message"] == (
            f"{shown} is downloaded by the app itself on first run "
            "\u2014 nothing to fetch here.")


def test_one_download_per_backend_slot(live):
    slug, name, _ = _media_entry()
    first = live.post("/api/installer/media/download", {"slug": slug, "model": name})
    assert first.status_code == 200, first.text
    r = live.post("/api/installer/media/download", {"slug": slug, "model": name})
    assert r.status_code == 409, r.text
    assert r.json()["message"] == (
        f"{slug} download already running (job {first.json()['job']})")
