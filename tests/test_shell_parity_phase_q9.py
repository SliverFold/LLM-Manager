"""Phase Q.9 contract: the Paiton and Radiance cards' Uninstall buttons run in
the Rust shell.

  * POST /api/installer/paiton/uninstall (app.py 19269 -> installer.uninstall_paiton
    981): containers, plugin images BY ID, cache volumes, the repo clone
    (opt out with remove_repo=false) and ~/.cache/paiton-* weight caches, in that
    message order; 'docker not found' answers before any CLI call;
  * POST /api/installer/radiance/uninstall (app.py 19140 -> uninstall_radiance
    4809): containers, images matched on REPO (stilldeadcode/ prefix + 'radiance'
    anywhere, so the legacy vllm-radiance and digest copies go), volumes — and
    model weights deliberately kept, with the note saying where.

Both write ~/logs/uninstall_<kind>_<ts>.log (the name installer_logs.rs's
last-logs patterns look for) whatever the outcome, and both clear the installer
status cache. They sit on MANAGER_MEDIA_OWNER, NOT MANAGER_JOBS_OWNER: these are
synchronous teardowns with no JOBS entry, unlike /api/installer/uninstall
(phase Q.8). With the flag off both relay byte-for-byte.

Nothing real is touched: docker is a PATH stub whose answers come from files in
Q9_DOCKER_DIR, HOME is the fixture sandbox (so ~/logs, ~/radiance and ~/.cache are
sandbox paths), and paiton_repo is pointed at a sandbox checkout through the
fixture's config/platform.json.

Run: .venv/bin/python -m pytest tests/test_shell_parity_phase_q9.py
(from the repo root — tests/conftest.py's autouse fixture imports app.)
"""
import json
import os
import socket
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import requests

from test_shell_parity_phase_q4 import Shell, flask_body

REPO = Path(__file__).resolve().parent.parent

DOCKER_STUB = """#!/bin/bash
# Answers installer.py's docker calls from files in $Q9_DOCKER_DIR and records
# argv in $Q9_ARGV. Named per filter (ps_<filter>, vols_<filter>) so the paiton
# and radiance sweeps can be staged independently.
D="${Q9_DOCKER_DIR:?}"
[ -n "${Q9_ARGV:-}" ] && echo "docker $*" >> "$Q9_ARGV"
filter=""
for a in "$@"; do
  case "$a" in name=*) filter="${a#name=}" ;; esac
done
case "$1" in
  ps)    [ -f "$D/ps_$filter" ] && cat "$D/ps_$filter" ;;
  rm)    ;;
  images)
    if [ "$3" = "-q" ]; then
      [ -f "$D/img_ids" ] && cat "$D/img_ids"
    else
      [ -f "$D/img_list" ] && cat "$D/img_list"
    fi ;;
  rmi)
    if [ -f "$D/rmi_fail" ] && grep -qxF "$2" "$D/rmi_fail"; then exit 1; fi ;;
  volume)
    case "$2" in
      ls) [ -f "$D/vols_$filter" ] && cat "$D/vols_$filter" ;;
      rm) ;;
    esac ;;
  *) exit 127 ;;
esac
exit 0
"""

WEIGHTS_NOTE = ("\u2014 model weights kept in {home}/radiance "
                "(delete manually to free the disk)")


def docker_state(tmp_path):
    d = tmp_path / "docker-state"
    d.mkdir(exist_ok=True)
    return d


def stage(d, name, lines):
    (d / name).write_text("".join(f"{ln}\n" for ln in lines))


def argv(sh_env_dir):
    f = Path(os.environ["Q9_ARGV"])
    return f.read_text() if f.exists() else ""


def make_shell(tmp_path, monkeypatch, media_owner=True, with_docker=True):
    """One shell over its own sandbox; docker is a PATH stub, media flag on/off."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    if with_docker:
        stub = bin_dir / "docker"
        stub.write_text(DOCKER_STUB)
        stub.chmod(0o755)
    dd = docker_state(tmp_path)
    monkeypatch.setenv("Q9_DOCKER_DIR", str(dd))
    monkeypatch.setenv("Q9_ARGV", str(tmp_path / "docker-argv.log"))
    if with_docker:
        # The stub goes FIRST on PATH and the system PATH stays behind it, so the
        # stub itself can still run cat/grep.
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    else:
        # This host HAS docker, so the missing-docker case needs a PATH that
        # contains nothing but the empty stub dir.
        monkeypatch.setenv("PATH", str(bin_dir))
    if media_owner:
        monkeypatch.setenv("MANAGER_MEDIA_OWNER", "shell")
    else:
        monkeypatch.delenv("MANAGER_MEDIA_OWNER", raising=False)
    sh = Shell(tmp_path, f"q9-{tmp_path.name[-8:]}", jobs_owner=False, scripts={})
    # installer._paiton_repo reads config/platform.json per call, so writing it
    # after the shell starts still lands before the first request.
    repo = sh.root / "paiton-vllm-plugin"
    (sh.cfg / "platform.json").write_text(json.dumps({"paiton_repo": str(repo)}))
    sh.paiton_repo = repo
    sh.docker_state = dd
    return sh


@pytest.fixture()
def paiton(tmp_path, monkeypatch):
    sh = make_shell(tmp_path, monkeypatch)
    stage(sh.docker_state, "ps_paiton", ["paiton-qwen38", "paiton_flux"])
    stage(sh.docker_state, "img_ids", ["6e4f8a9b1c2d3456789abcdef0123456789abcde"])
    stage(sh.docker_state, "vols_paiton", ["paiton-qwen38-cache"])
    # the checkout, marked the way installer.py checks for it
    (sh.paiton_repo / "paiton_vllm_plugin").mkdir(parents=True)
    (sh.paiton_repo / "model-cache").mkdir()
    # everything install_paiton.sh leaves under ~/.cache matches paiton-*, plus a
    # decoy that must survive
    (sh.home / ".cache" / "paiton-qwen38").mkdir(parents=True)
    (sh.home / ".cache" / "paiton-hf-venv").mkdir(parents=True)
    (sh.home / ".cache" / "huggingface").mkdir()
    yield sh
    sh.close()


@pytest.fixture()
def radiance(tmp_path, monkeypatch):
    sh = make_shell(tmp_path, monkeypatch)
    stage(sh.docker_state, "ps_radiance", ["radiance_flux", "radiance_sd"])
    stage(sh.docker_state, "img_list", [
        "stilldeadcode/radiance id-cur",
        "stilldeadcode/vllm-radiance id-legacy",
        "stilldeadcode/other id-other",
        "ghcr.io/stilldeadcode/radiance id-namespaced",
    ])
    stage(sh.docker_state, "rmi_fail", ["id-legacy"])
    stage(sh.docker_state, "vols_radiance", ["radiance_data"])
    yield sh
    sh.close()


# -- paiton ---------------------------------------------------------------

def test_paiton_uninstall_sweeps_every_class_in_message_order(paiton):
    r = paiton.post("/api/installer/paiton/uninstall", {})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["success"] is True, body
    msg = body["message"]
    img12 = "6e4f8a9b1c2d"  # python prints img_id[:12]
    # class order is the sweep order; only the two ~/.cache entries can swap,
    # because readdir order is what both engines walk.
    head = (f"removed 7: container paiton-qwen38, container paiton_flux, image {img12}, "
            f"volume paiton-qwen38-cache, repo {paiton.paiton_repo}, ")
    assert msg.startswith(head), msg
    tail = msg[len(head):]
    assert sorted(tail.split(", ")) == sorted([
        f"cache {paiton.home / '.cache' / 'paiton-qwen38'}",
        f"cache {paiton.home / '.cache' / 'paiton-hf-venv'}",
    ]), tail
    assert not list(paiton.home.glob(".cache/paiton-*"))
    assert (paiton.home / ".cache" / "huggingface").is_dir()
    assert not paiton.paiton_repo.exists()
    text = argv(None)
    for call in ("docker ps -a --filter name=paiton --format {{.Names}}",
                 "docker rm -f paiton_flux",
                 "docker images ghcr.io/eliovp/paiton-vllm-plugin -q",
                 f"docker rmi {'6e4f8a9b1c2d3456789abcdef0123456789abcde'}",
                 "docker volume ls --filter name=paiton --format {{.Name}}",
                 "docker volume rm paiton-qwen38-cache"):
        assert call in text, call


def test_paiton_uninstall_without_the_repo_keeps_the_clone(paiton):
    r = paiton.post("/api/installer/paiton/uninstall", {"remove_repo": False})
    body = r.json()
    assert body["success"] is True and "repo" not in body["message"], body
    assert paiton.paiton_repo.is_dir()
    # containers and caches still go: remove_repo only skips the clone
    assert not (paiton.home / ".cache" / "paiton-hf-venv").exists()


def test_paiton_remove_repo_goes_through_python_truthiness(paiton):
    # bool("0") is True in python — a browser form sending the STRING "0"
    # removes the repo, while 0 / null / "" keep it.
    r = paiton.post("/api/installer/paiton/uninstall", {"remove_repo": "0"})
    assert "repo" in r.json()["message"], r.text
    assert not paiton.paiton_repo.exists()


def test_paiton_uninstall_without_docker_is_a_200_failure(tmp_path, monkeypatch):
    sh = make_shell(tmp_path, monkeypatch, with_docker=False)
    (sh.paiton_repo / "paiton_vllm_plugin").mkdir(parents=True)
    r = sh.post("/api/installer/paiton/uninstall", {})
    assert r.status_code == 200, r.text
    assert r.json() == {"success": False, "message": "docker not found"}, r.text
    assert sh.paiton_repo.is_dir()
    # python logs the attempt whatever the outcome
    logs = list((sh.home / "logs").glob("uninstall_paiton_*.log"))
    assert len(logs) == 1, logs
    assert logs[0].read_text() == "docker not found"
    sh.close()


def test_paiton_repo_failure_reports_the_partial_list_and_the_sudo_hint(paiton):
    # A root-owned file inside model-cache makes the rmtree stop partway: the
    # route must list what DID go and hand over the one command that finishes it.
    root_owned = paiton.paiton_repo / "model-cache" / "root-owned"
    root_owned.mkdir()
    inside = root_owned / "weights.bin"
    inside.write_text("x")
    inside.chmod(0o000)
    root_owned.chmod(0o555)  # not writable: rmtree cannot unlink inside
    r = paiton.post("/api/installer/paiton/uninstall", {})
    body = r.json()
    paiton.paiton_repo.chmod(0o755)
    (paiton.paiton_repo / "model-cache").chmod(0o755)
    root_owned.chmod(0o755)
    inside.chmod(0o600)
    assert body["success"] is False, body
    msg = body["message"]
    assert msg.startswith("removed container paiton-qwen38, container paiton_flux, "), msg
    assert f"\u2014 repo files are root-owned (Docker wrote them); finish with: sudo rm -rf '{paiton.paiton_repo}'" in msg, msg
    # python `return`s inside the except, so the ~/.cache sweep never runs
    assert (paiton.home / ".cache" / "paiton-hf-venv").is_dir(), msg


# -- radiance -------------------------------------------------------------

def test_radiance_uninstall_matches_images_by_repo_not_tag(radiance):
    r = radiance.post("/api/installer/radiance/uninstall", {})
    assert r.status_code == 200, r.text
    body = r.json()
    # id-cur + id-legacy match, id-other and the ghcr.io-namespaced copy don't;
    # id-legacy's rmi fails so it is not counted.
    assert body["success"] is True and body["message"] == "removed 2 container(s), 1 image(s), 1 volume(s)", body
    text = argv(None)
    assert "docker rm -f radiance_flux" in text and "docker rm -f radiance_sd" in text
    assert "docker rmi id-cur" in text and "docker rmi id-legacy" in text
    assert "docker rmi id-other" not in text and "docker rmi id-namespaced" not in text
    assert "docker volume rm radiance_data" in text
    assert list((radiance.home / "logs").glob("uninstall_radiance_*.log"))


def test_radiance_uninstall_keeps_weights_and_says_where(tmp_path, monkeypatch):
    sh = make_shell(tmp_path, monkeypatch)
    (sh.home / "radiance" / "models").mkdir(parents=True)
    (sh.home / "radiance" / "models" / "flux1-dev.rad").write_text("weights")
    r = sh.post("/api/installer/radiance/uninstall", {})
    body = r.json()
    assert body["success"] is True
    assert body["message"] == "nothing to remove " + WEIGHTS_NOTE.format(home=sh.home), body
    assert (sh.home / "radiance" / "models" / "flux1-dev.rad").is_file()
    sh.close()


def test_radiance_uninstall_reports_every_class_it_found(radiance):
    stage(radiance.docker_state, "rmi_fail", [])  # every rmi succeeds
    r = radiance.post("/api/installer/radiance/uninstall", {})
    assert r.json()["message"] == "removed 2 container(s), 2 image(s), 1 volume(s)", r.text


# -- last-logs coupling ---------------------------------------------------

def test_uninstall_moves_the_card_last_run_line(paiton):
    r = paiton.post("/api/installer/paiton/uninstall", {"remove_repo": False})
    assert r.status_code == 200, r.text
    log = next((sh for sh in (paiton.home / "logs").glob("uninstall_paiton_*.log")), None)
    assert log is not None, list((paiton.home / "logs").iterdir())
    got = requests.get(paiton.url("/api/installer/last-logs"), timeout=10).json()
    # installer.py's paiton pattern includes uninstall_paiton_<ts>.log, so the
    # card's "last run" for paiton is this file's mtime AND the action word the
    # card prints flips to 'Uninstalled'.
    entry = got["last"]["paiton"]
    assert entry["action"] == "uninstall", entry
    assert int(entry["ts"]) == int(log.stat().st_mtime), (entry, log.stat().st_mtime)


# -- the flag -------------------------------------------------------------

def test_flag_off_relays_both_uninstall_routes(tmp_path, monkeypatch):
    sh = make_shell(tmp_path, monkeypatch, media_owner=False)
    for path, payload in (("/api/installer/paiton/uninstall", {"remove_repo": False}),
                          ("/api/installer/radiance/uninstall", {})):
        r = sh.post(path, payload)
        assert r.status_code == 200, r.text
        assert r.text == flask_body({
            "success": True, "job": "vllm-model-1767000000",
            "log_file": "/home/j/logs/vllm_model_1767000000.log",
        }), r.text
    assert [p for p, _ in sh.backend.seen] == [
        "/api/installer/paiton/uninstall", "/api/installer/radiance/uninstall"
    ], sh.backend.seen
    assert not (sh.home / "logs").exists()
    sh.close()
